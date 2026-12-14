"""Evaluate extra synthetic documents without installing them in the application's catalog."""

import math
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.copilot_catalog import Evidence, _chunk_id, _unsafe
from app.rag import DIMENSIONS, query_for_embedding, rerank_evidence
from app.vector_search import _combine_ranks, _vector_ok


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope: Literal["CASE-43", "INC-42"]
    citation: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_.-]{0,31}$")
    version: int = Field(ge=1, le=999)
    section: Literal["tariff", "billing", "incident"]
    title: str = Field(min_length=1, max_length=100)
    excerpt: str = Field(min_length=1, max_length=240)


def dev_documents():
    return [
        Document(scope=scope, citation=citation, title=title, excerpt=text, version=version, section=section)
        for scope, citation, title, text, version, section in (
            ("INC-42", "T", "Roaming tariff", "Approved roaming rate for R200.", 1, "tariff"),
            ("INC-42", "T", "Roaming tariff", "Approved travel rate for R200.", 2, "tariff"),
            ("INC-42", "T2", "Domestic tariff", "Domestic prepaid rate for voice.", 1, "tariff"),
            ("INC-42", "P", "Debit record", "The sample debit used the new rate.", 1, "billing"),
            ("INC-42", "R", "Roaming deployment", "Roaming plan rolled out last week.", 1, "incident"),
            ("INC-42", "D", "Refund history", "Previous credit issued.", 1, "billing"),
            ("CASE-43", "R", "Roaming deployment", "Roaming plan rolled out last week.", 2, "incident"),
        )
    ]


def current_documents(documents, scope):
    """The evaluator receives pre-approved synthetic revisions. Highest revision is current."""
    current = {}
    seen = set()
    for doc in documents:
        if doc.scope != scope:
            continue
        identity = (doc.citation, doc.version)
        if identity in seen or _unsafe(doc.title + " " + doc.excerpt):
            raise ValueError("invalid synthetic corpus")
        seen.add(identity)
        if doc.citation not in current or doc.version > current[doc.citation].version:
            current[doc.citation] = doc
    rows = [Evidence(d.citation, d.title, d.excerpt, f"v{d.version}", d.section) for d in current.values()]
    if len(rows) > 32:
        raise ValueError("too many active documents")
    return {_chunk_id(scope, row): row for row in rows}


def cosine(a, b):
    return math.fsum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))


def rank_corpus(conn, encoder, documents, question):
    """Rebuild a scoped in-memory cosine index per probe. SQL uses only parameter values."""
    if (question.scope, question.role) not in {("INC-42", "analyst"), ("CASE-43", "agent")}:
        raise ValueError("unavailable synthetic scope")
    allowed = current_documents(documents, question.scope)
    query = query_for_embedding(question.text)
    if not query or not allowed:
        return []
    texts = [row.title + " " + row.excerpt for row in allowed.values()]
    terms = " OR ".join(dict.fromkeys(re.findall(r"[a-zA-Z0-9]+", question.text)))
    lexical = conn.execute(
        """
        WITH chunks AS (
          SELECT id, to_tsvector('english', body) AS tokens
          FROM unnest(%s::text[],%s::text[]) AS input(id,body)
        )
        SELECT id FROM chunks CROSS JOIN websearch_to_tsquery('english',%s) AS q
        WHERE tokens @@ q ORDER BY ts_rank(tokens,q) DESC,id LIMIT 10
    """,
        (list(allowed), texts, terms),
    ).fetchall()
    vectors = encoder.embed([*texts, query], lambda: True)
    if len(vectors) != len(allowed) + 1 or not all(_vector_ok(v, DIMENSIONS) for v in vectors):
        raise ValueError("invalid embeddings")
    scores = {k: cosine(v, vectors[-1]) for k, v in zip(allowed, vectors[:-1], strict=True)}
    semantic = sorted(scores, key=lambda k: (-scores[k], k))[:10]
    ranked = _combine_ranks([r["id"] for r in lexical], semantic)
    keys = rerank_evidence(question.text, allowed, ranked)
    return [allowed[k].public() for k in keys]
