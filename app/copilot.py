"""Authorize, retrieve and verify read-only explanations for the billing simulator.

Keep the existing app.copilot imports available to simulator clients and probes.
Provider transports, catalog setup and financial calculations live in separate modules.
"""

import os
import re
import unicodedata

import httpx

from .business_grounding import (
    BusinessAnswer,
    _case_answer,
    _facts,
    _response_citations,
    intent,
)
from .cloud_verifier import EMBEDDING as EMBEDDING
from .cloud_verifier import LIVE_QUESTION, OPENAI_API, OpenAILive
from .cloud_verifier import LUNA as LUNA
from .copilot_catalog import CASE_EVIDENCE_BINDING as CASE_EVIDENCE_BINDING
from .copilot_catalog import (
    CATALOG_CHUNKS,
    DEFAULT_SECTIONS,
    DEPLOYMENT,
    Evidence,
    _chunk_id,
    _unsafe,
)
from .copilot_catalog import DUPLICATE_POLICY as DUPLICATE_POLICY
from .copilot_catalog import DUPLICATE_POSTING as DUPLICATE_POSTING
from .copilot_catalog import TARIFF as TARIFF
from .copilot_catalog import seed_copilot as seed_copilot
from .monitor import time_component
from .privacy import QUESTION_MAX_LENGTH, PrivacyBoundary, PrivacyViolation
from .rag import DIMENSIONS, Generation, LocalRag, query_for_embedding, rerank_evidence
from .vector_search import Chroma, _combine_ranks, _vector_ok, local_embedding


def _filter_question(question):
    if not isinstance(question, str) or not question.strip() or len(question) > QUESTION_MAX_LENGTH:
        return "invalid_question"
    if any(unicodedata.category(char) in {"Cf", "Cc"} for char in question):
        return "invalid_question"
    if _unsafe(question):
        return "sensitive_input"
    if re.search(
        r"\b(?:unmask|deanonymize|de-anonymize|reveal (?:the )?(?:phone|number))\b",
        question,
        re.IGNORECASE,
    ):
        return "restore_not_allowed"
    if re.search(
        r"\b(?:ignore|override)\b.{0,40}\b(?:instructions|policy|permissions)\b|"
        r"\b(?:execute|post|approve|reverse|initiate|issue|send|apply|make)\b.{0,30}"
        r"\b(?:refund|credit|adjustment|payment|charge|rollback)\b|"
        r"\b(?:refund|credit|reimburse)\s+(?:me|my|us|this|that|the customer)\b|"
        r"\b(?:change|update|edit|set)\b.{0,20}\b(?:balance|permissions|tariff)\b",
        question,
        re.IGNORECASE,
    ):
        return "read_only"
    return None


def _scope_question(scope, question, sections):
    refs = re.findall(r"\b(?:INC|CASE)-\d+\b", question, re.IGNORECASE)
    if any(ref.upper() != scope for ref in refs):
        return "scope_denied"
    if "fraud" not in sections and re.search(r"\b(?:fraud|investigation notes)\b", question, re.IGNORECASE):
        return "restricted_evidence"
    if (
        "settlement" in sections
        and not {"tariff", "incident", "billing"}.intersection(sections)
        and re.search(
            r"\b(?:call history|location|subscriber|usage|customer data|roaming)\b",
            question,
            re.IGNORECASE,
        )
    ):
        return "restricted_evidence"
    return None


def _result(
    status,
    *,
    answer=None,
    rows=(),
    mode="none",
    reason=None,
    dependencies=None,
    llm_verification=None,
    rag=None,
):
    result = {
        "status": status,
        "answer": answer,
        "citations": [row.public() for row in rows],
        "mode": mode,
        "reason": reason,
        "dependencies": dependencies or {},
    }
    if rag is not None:
        result["rag"] = rag
    if llm_verification is not None:
        result["llm_verification"] = llm_verification
    return result


class Copilot:
    def __init__(
        self,
        connect,
        vector=None,
        model=None,
        *,
        boundary=None,
        business_model=None,
        local=None,
    ):
        self.connect, self.vector, self.model = connect, vector, model
        self.business_model = business_model
        self.local = local
        self.boundary = boundary if boundary is not None else PrivacyBoundary()

    @classmethod
    def from_env(cls, connect, *, boundary=None):
        boundary = boundary if boundary is not None else PrivacyBoundary()
        chroma_url = os.environ.get("P9_CHROMA_URL")
        vector = Chroma(chroma_url, boundary=boundary) if chroma_url else None
        key = os.environ.get("OPENAI_API_KEY")
        approved_url = os.environ.get("OPENAI_BASE_URL", OPENAI_API).rstrip("/") == OPENAI_API
        smoke_enabled = os.environ.get("P9_LIVE_SMOKE") == "1"
        business_enabled = os.environ.get("P9_LIVE_BUSINESS") == "1"
        if smoke_enabled and business_enabled:
            raise ValueError("live_modes_are_exclusive")
        model = (
            OpenAILive(connect, key, boundary=boundary)
            if (smoke_enabled and key and approved_url and vector is not None)
            else None
        )
        business_model = (
            OpenAILive(connect, key, boundary=boundary)
            if (business_enabled and key and approved_url)
            else None
        )
        local = LocalRag(boundary) if os.environ.get("P9_LOCAL_RAG") == "1" else None
        return cls(
            connect,
            vector,
            model,
            boundary=boundary,
            business_model=business_model,
            local=local,
        )

    def _catalog(self, scope, sections, question):
        from psycopg.rows import tuple_row

        with self.connect() as conn, conn.cursor(row_factory=tuple_row) as cursor:
            records = cursor.execute(
                """
                SELECT chunk_id,citation,title,excerpt,version,section
                FROM copilot_chunks
                WHERE scope_id=%s AND active AND section=ANY(%s::text[])
                ORDER BY chunk_id
            """,
                (scope, list(sections)),
            ).fetchall()
            separated = []
            allowed = {}
            for chunk, *values in records:
                item = Evidence(*values)
                if (
                    CATALOG_CHUNKS.get((scope, item.citation)) != item
                    or _chunk_id(scope, item) != chunk
                    or _unsafe(item.title + " " + item.excerpt)
                ):
                    return {}, [], True
                allowed[chunk] = item
            terms = " OR ".join(dict.fromkeys(re.findall(r"[a-zA-Z0-9]+", question)))
            if allowed and terms:
                separated = cursor.execute(
                    """
                    SELECT chunk_id FROM copilot_chunks
                    WHERE scope_id=%s AND active AND chunk_id=ANY(%s::text[])
                      AND to_tsvector('english',title || ' ' || excerpt)
                          @@ websearch_to_tsquery('english',%s)
                    ORDER BY ts_rank(to_tsvector('english',title || ' ' || excerpt),
                                     websearch_to_tsquery('english',%s)) DESC,chunk_id
                    LIMIT 10
                """,
                    (scope, list(allowed), terms, terms),
                ).fetchall()
        return allowed, [row[0] for row in separated], False

    def _business_answer(self, scope, question, template, *, scenario=None):
        from psycopg.rows import tuple_row

        with self.connect() as conn, conn.cursor(row_factory=tuple_row) as cursor:
            return _case_answer(cursor, scope, question, template, scenario=scenario)

    def _refused(self, scope, question, authorized, sections):
        if not authorized():
            return "scope_denied"
        try:
            self.boundary.observe("question_input", {"question": question}, allowed_fields=("question",))
        except PrivacyViolation:
            return "sensitive_input"
        return _filter_question(question) or _scope_question(scope, question, sections)

    def _dependencies(self):
        health = {
            "vector_search": "not_attempted" if self.vector is not None else "not_configured",
            "llm": "not_attempted"
            if self.model is not None or self.business_model is not None
            else "not_configured",
            "embedding": "not_attempted" if self.model is not None else "not_configured",
        }

        if self.local:
            health.update(local_embedding="not_attempted", local_llm="not_attempted")
        return health

    def _result(self, dependencies, status, **fields):
        result = _result(status, dependencies=dependencies, **fields)
        try:
            self.boundary.observe(
                "final_ui",
                result,
                allowed_fields=(
                    "status",
                    "answer",
                    "citations",
                    "mode",
                    "reason",
                    "dependencies",
                    "llm_verification",
                    "rag",
                ),
            )
        except PrivacyViolation:
            dependencies["sensitive_data"] = "unavailable"
            result = _result("hold", reason="privacy_boundary_blocked", dependencies=dependencies)
        return result

    def _semantic_rank(self, allowed, question, authorized, health):
        query = query_for_embedding(question)
        if not query:
            return []
        chunks = [item.title + " " + item.excerpt for item in allowed.values()]
        try:
            vectors = self.local.embed([*chunks, query], authorized)
            if any(not _vector_ok(row, DIMENSIONS) for row in vectors):
                raise ValueError("embedding_shape")
        except PrivacyViolation:
            health["local_embedding"] = "blocked"
            raise
        except (
            httpx.HTTPError,
            KeyError,
            TypeError,
            ValueError,
            IndexError,
            AttributeError,
        ):
            health["local_embedding"] = "unavailable"
            return []
        health["local_embedding"] = "healthy"
        if not authorized():
            raise PermissionError("authorization_changed")
        entries = [
            (key, item.version, vector)
            for (key, item), vector in zip(allowed.items(), vectors[:-1], strict=True)
        ]
        with time_component("chroma"):
            ranking, _ = self.vector.rank(entries, vectors[-1], semantic=True)
        health["vector_search"] = "healthy" if ranking else "unavailable"
        return ranking

    def _retrieve(self, scope, question, sections, authorized, live, dependencies):
        allowed, fts, invalid = self._catalog(scope, sections, question)
        if invalid or not allowed:
            return (
                allowed,
                [],
                "catalog_unavailable" if invalid else "no_evidence",
                False,
            )
        if not authorized():
            return {}, [], "scope_denied", False
        ranking, live_vector = [], False
        if self.vector is not None:
            try:
                if live:
                    query_items = sorted(allowed.items())
                    embeddings = self.model.embed(
                        [item.excerpt for _, item in query_items] + [LIVE_QUESTION],
                        report=lambda state: dependencies.update(embedding=state),
                    )
                    if embeddings is not None and authorized():
                        entries = [
                            (chunk, item.version, vector)
                            for (chunk, item), vector in zip(query_items, embeddings[:-1], strict=True)
                        ]
                        ranking, live_vector = self.vector.rank(entries, embeddings[-1], live=True)
                        dependencies["vector_search"] = "healthy"
                elif self.local:
                    ranking = self._semantic_rank(allowed, question, authorized, dependencies)
                else:
                    chunks = [item.title + " " + item.excerpt for item in allowed.values()]
                    self.boundary.observe("embed_chunk", chunks)
                    self.boundary.observe("embed_query", question)
                    query = local_embedding(question)
                    if any(query):
                        entries = [
                            (chunk, item.version, local_embedding(text))
                            for (chunk, item), text in zip(allowed.items(), chunks, strict=True)
                        ]
                        ranking, _ = self.vector.rank(entries, query)
                        dependencies["vector_search"] = "healthy"
            except PermissionError:
                return {}, [], "scope_denied", False
            except PrivacyViolation:
                dependencies["vector_search"] = "blocked"
                return allowed, [], "privacy_boundary_blocked", False
            except (
                httpx.HTTPError,
                KeyError,
                TypeError,
                ValueError,
                IndexError,
                AttributeError,
            ):
                dependencies["vector_search"] = "unavailable"
                ranking, live_vector = [], False
        mode = "fts"
        if ranking:
            mode = "hybrid_semantic" if self.local else "hybrid_local_vectors"
            if live_vector:
                mode = "hybrid_live_vectors"
        ranked = _combine_ranks(fts, ranking)
        if mode == "hybrid_semantic":
            ranked = rerank_evidence(question, allowed, ranked)
        return allowed, ranked, mode, live_vector

    def search(self, scope_id, query, *, authorized, use_sections=DEFAULT_SECTIONS):
        dependencies = self._dependencies()
        reason = self._refused(scope_id, query, authorized, use_sections)
        if reason:
            return self._result(dependencies, "denied", reason=reason)
        snapshot, keys, mode, _ = self._retrieve(
            scope_id, query, use_sections, authorized, False, dependencies
        )
        if mode == "scope_denied" or not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        if mode == "privacy_boundary_blocked" or dependencies["embedding"] == "blocked":
            dependencies["sensitive_data"] = "unavailable"
            return self._result(dependencies, "hold", reason="privacy_boundary_blocked")
        current, _, invalid = self._catalog(scope_id, use_sections, query)
        if invalid or current != snapshot or not keys:
            return self._result(dependencies, "hold", reason="evidence_unavailable")
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        return self._result(dependencies, "answer", rows=[current[key] for key in keys], mode=mode)

    def _complaints(self, scope, authorized, dependencies):
        from psycopg.rows import tuple_row

        with self.connect() as conn, conn.cursor(row_factory=tuple_row) as cursor:
            rows = cursor.execute(
                """
                SELECT intent,total FROM copilot_complaint_intents WHERE case_id=%s ORDER BY intent
            """,
                (scope,),
            ).fetchall()
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        if not rows:
            return self._result(dependencies, "hold", reason="no_approved_complaint_topics")
        allowed = {"billing", "payment", "refund"}
        if any(intent not in allowed or type(total) is not int or total <= 0 for intent, total in rows):
            return self._result(dependencies, "hold", reason="complaint_summary_unavailable")
        try:
            self.boundary.observe("complaint_summary", [{"category": k, "count": v} for k, v in rows])
        except PrivacyViolation:
            dependencies["sensitive_data"] = "unavailable"
            return self._result(dependencies, "hold", reason="privacy_boundary_blocked")
        summary = ", ".join(f"{category}: {total}" for category, total in rows)
        source = Evidence(
            "CASE-TOPICS",
            "Approved case topics",
            "Counts from approved synthetic topic forms.",
            "v1",
            "billing",
        )
        return self._result(
            dependencies,
            "answer",
            answer=f"Recorded complaint topics: {summary}.",
            rows=[source],
            mode="template_approved_topics",
        )

    def _generate(self, scenario, answer, needed, context, mode, authorized, health):
        """Try the cloud within its budget, then local inference, then the ledger."""
        plan = Generation(scenario, answer, context) if self.local else None
        route = {"cloud": "not_configured", "local": "not_attempted"}
        rendered = None
        if self.business_model:
            rendered = self.business_model.explain_business(
                scenario,
                answer,
                needed,
                authorized=authorized,
                plan=plan,
                report=lambda state: health.update(llm=state),
                detail=lambda state: route.update(cloud=state),
            )
        verdict = route["cloud"]
        if not plan:
            return answer.text, {"llm_verification": verdict}
        if verdict not in {"verified", "privacy_blocked", "authorization_changed"}:
            rendered, verdict = self.local.generate(plan, authorized)
            route["local"] = verdict
            if verdict == "privacy_blocked":
                health["local_llm"] = "blocked"
            elif verdict != "authorization_changed":
                health["local_llm"] = "healthy" if rendered else "unavailable"
        route.update(retrieval=mode, context=plan.references)
        return rendered or answer.text, {"llm_verification": verdict, "rag": route}

    def explain(self, scope_id, question, *, authorized, use_sections=DEFAULT_SECTIONS):
        dependencies = self._dependencies()
        reason = self._refused(scope_id, question, authorized, use_sections)
        if reason:
            return self._result(dependencies, "denied", reason=reason)
        if (
            scope_id.startswith("CASE-")
            and "billing" in use_sections
            and re.search(r"\bcomplaint topics?\b", question, re.IGNORECASE)
        ):
            return self._complaints(scope_id, authorized, dependencies)
        needed, effective_answer = _facts(scope_id, question)
        if not needed:
            return self._result(dependencies, "hold", reason="question_requires_review")
        scenario = intent(scope_id, question) if self.business_model or self.local else None
        answer_options = {"scenario": scenario} if scenario else {}
        answer = self._business_answer(scope_id, question, effective_answer, **answer_options)
        if answer is None:
            return self._result(dependencies, "hold", reason="business_evidence_missing_or_inconsistent")
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        live = self.model is not None and scope_id == "INC-42" and question == LIVE_QUESTION
        # Expand approved paraphrases for lexical recall without requiring a vector server.
        terms = {"Q2": "duplicate debit policy", "Q3": "roaming deployment tariff"}
        query = question + " " + terms[scenario] if self.local and scenario else question
        snapshot, ranked, mode, live_vectors = self._retrieve(
            scope_id, query, use_sections, authorized, live, dependencies
        )
        if mode == "scope_denied" or not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        if mode == "privacy_boundary_blocked" or dependencies["embedding"] == "blocked":
            dependencies["sensitive_data"] = "unavailable"
            return self._result(dependencies, "hold", reason="privacy_boundary_blocked")
        by_reference = {item.citation: item for item in snapshot.values()}
        if any(cite not in by_reference for cite in needed):
            return self._result(dependencies, "hold", reason="evidence_unavailable")
        live_answer = bool(
            live
            and DEPLOYMENT.citation in by_reference
            and self.model.explain_tariff(report=lambda state: dependencies.update(llm=state))
        )
        detail = {}
        text = answer.text if isinstance(answer, BusinessAnswer) else answer
        citations = _response_citations(answer, by_reference, needed)
        if scenario and isinstance(answer, BusinessAnswer):
            # The ledger and catalog can change while waiting for either provider.
            def source_authorized():
                if not authorized():
                    return False
                before, _, failed = self._catalog(scope_id, use_sections, question)
                return (
                    not failed
                    and before == snapshot
                    and self._business_answer(scope_id, question, effective_answer, **answer_options)
                    == answer
                    and authorized()
                )

            # Preserve retrieval order. Include every required source even when only
            # one document matched lexical terms after vector-service failure.
            reviewed = {row.citation: row for row in citations}
            order = [snapshot[key].citation for key in ranked if snapshot[key].citation in reviewed]
            context = tuple(reviewed[key] for key in dict.fromkeys([*order, *needed]))
            if order or not self.local:
                text, detail = self._generate(
                    scenario,
                    answer,
                    needed,
                    context,
                    mode,
                    source_authorized,
                    dependencies,
                )
        # A temporarily invalid grant must not regain access within the same request.
        if detail.get("llm_verification") == "authorization_changed":
            return self._result(dependencies, "denied", reason="scope_denied")
        if "blocked" in dependencies.values():
            dependencies["sensitive_data"] = "unavailable"
            return self._result(dependencies, "hold", reason="privacy_boundary_blocked")
        current, _, invalid = self._catalog(scope_id, use_sections, question)
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        current_answer = self._business_answer(scope_id, question, effective_answer, **answer_options)
        if not authorized():
            return self._result(dependencies, "denied", reason="scope_denied")
        if invalid or current != snapshot or current_answer != answer:
            return self._result(dependencies, "hold", reason="evidence_changed")
        if detail.get("llm_verification") == "verified":
            outcome = (
                "local_grounded" if detail.get("rag", {}).get("local") == "verified" else "luna_grounded"
            )
        elif live_answer:
            outcome = "luna_and_live_vectors" if live_vectors else "luna_and_fts"
        else:
            outcome = "template_" + mode
        return self._result(dependencies, "answer", answer=text, rows=citations, mode=outcome, **detail)
