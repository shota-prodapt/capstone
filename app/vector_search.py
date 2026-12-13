"""Loopback Chroma client with independent collections per embedding model."""

import hashlib
import ipaddress
import math
import re
import uuid
from urllib.parse import urlsplit

import httpx

from .privacy import PrivacyBoundary, PrivacyViolation
from .rag import DIMENSIONS


def _vector_ok(vector, size):
    return (
        isinstance(vector, list)
        and len(vector) == size
        and all(type(value) in (int, float) and abs(value) < 1e6 and math.isfinite(value) for value in vector)
        and any(vector)
    )


def local_embedding(text):
    """Deterministic fallback vectors for development when the API is disabled."""
    values = [0.0] * 128
    for word in re.findall(r"[a-z0-9]+", text.casefold()):
        digest = hashlib.sha256(word.encode()).digest()
        values[digest[0] % len(values)] += 1.0 if digest[1] % 2 else -1.0
    magnitude = math.sqrt(sum(value * value for value in values))
    return [value / magnitude for value in values] if magnitude else values


class Chroma:
    BASE = "/api/v2/tenants/default_tenant/databases/default_database/collections"

    def __init__(self, url, *, transport=None, boundary=None):
        parsed = urlsplit(url)
        try:
            local = bool(parsed.hostname and ipaddress.ip_address(parsed.hostname).is_loopback)
        except ValueError:
            local = False
        if (
            parsed.scheme != "http"
            or not local
            or not parsed.port
            or parsed.path not in ("", "/")
            or any((parsed.username, parsed.password, parsed.query, parsed.fragment))
        ):
            raise ValueError("chroma_endpoint")
        self.url = url.rstrip("/")
        self.transport = transport
        self.boundary = boundary if boundary is not None else PrivacyBoundary()

    def rank(self, sources, query, *, live=False, semantic=False):
        if not sources:
            return [], False
        if semantic:
            size, collection_name = DIMENSIONS, "ra-p9-semantic-v1"
        elif live:
            size, collection_name = 1536, "ra-p9-embedding-v1"
        else:
            size, collection_name = 128, "ra-p9-offline-v1"
        if len({row[0] for row in sources}) != len(sources) or any(
            not re.fullmatch(r"[a-f0-9]{64}", chunk) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,32}", version)
            for chunk, version, _ in sources
        ):
            raise PrivacyViolation()
        if not _vector_ok(query, size) or any(not _vector_ok(row[2], size) for row in sources):
            raise ValueError("invalid_vectors")
        with httpx.Client(
            base_url=self.url,
            timeout=1.5,
            trust_env=False,
            follow_redirects=False,
            transport=self.transport,
        ) as client:

            def post(
                path,
                body,
                *,
                request_point=None,
                response_point=None,
                allowed_fields=None,
            ):
                request = client.build_request("POST", path, json=body)
                if request_point is not None:
                    self.boundary.observe(request_point, request.content, allowed_fields=allowed_fields)
                response = client.send(request)
                if response_point is not None:
                    self.boundary.observe(response_point, response.content)
                response.raise_for_status()
                return response.json()

            collection = post(
                self.BASE,
                {
                    "name": collection_name,
                    "metadata": {"hnsw:space": "cosine"},
                    "get_or_create": True,
                },
            )
            if collection.get("metadata", {}).get("hnsw:space") != "cosine":
                raise ValueError("chroma_distance")
            path = self.BASE + "/" + str(uuid.UUID(collection["id"]))
            versions = {key: version for key, version, _ in sources}
            vectors = {key: vector for key, _, vector in sources}
            upsert = {
                "ids": list(versions),
                "embeddings": list(vectors.values()),
                "metadatas": [{"version": value} for value in versions.values()],
            }
            self.boundary.observe("reindex", upsert, allowed_fields=("ids", "embeddings", "metadatas"))
            post(
                path + "/upsert",
                upsert,
                request_point="vector_write",
                allowed_fields=("ids", "embeddings", "metadatas"),
            )
            result = post(
                path + "/get",
                {
                    "ids": list(versions),
                    "include": ["embeddings", "documents", "metadatas"],
                },
                response_point="vector_read",
            )
            lengths = {len(result[key]) for key in ("ids", "metadatas", "documents", "embeddings")}
            if lengths != {len(versions)} or set(result["ids"]) != set(versions):
                raise ValueError("chroma_readback")
            for key, meta, document, vector in zip(
                result["ids"],
                result["metadatas"],
                result["documents"],
                result["embeddings"],
                strict=True,
            ):
                if meta != {"version": versions[key]} or document is not None or not _vector_ok(vector, size):
                    raise ValueError("chroma_readback")
                if any(
                    not math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-7)
                    for a, b in zip(vector, vectors[key], strict=True)
                ):
                    raise ValueError("chroma_vector")
            raw = post(
                path + "/query",
                {
                    "query_embeddings": [query],
                    "n_results": min(len(versions), 10),
                    "ids": list(versions),
                    "include": ["metadatas"],
                },
                request_point="vector_query",
                response_point="vector_result",
                allowed_fields=("query_embeddings", "n_results", "ids", "include"),
            )
            ids = raw["ids"][0]
            meta = raw["metadatas"][0]
            if (
                len(ids) != len(set(ids))
                or len(ids) > 10
                or any(
                    key not in versions or value != {"version": versions[key]}
                    for key, value in zip(ids, meta, strict=True)
                )
            ):
                raise ValueError("chroma_scope")
            return ids, bool(ids)


def _combine_ranks(fts, vector):
    """Reciprocal rank fusion. Break ties by stable, scoped chunk ID."""
    scores = {}
    for rank in (fts, vector):
        for index, chunk in enumerate(rank, 1):
            scores[chunk] = scores.get(chunk, 0) + 1 / (60 + index)
    return sorted(scores, key=lambda chunk: (-scores[chunk], chunk))[:4]
