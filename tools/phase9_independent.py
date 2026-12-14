"""Run blinded, read-only synthetic questions on a dedicated Mac simulator.

Question files specify requests only. The scoring key and optional human workflow
measurements are opened after both application runs. Reports contain no response text.
"""

import argparse
import json
import os
import stat
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import perf_counter
from typing import Literal
from unittest.mock import patch

import httpx
import psycopg
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.main import create_app
from app.privacy import PrivacyBoundary
from tools.phase9_ai_eval import _local_url
from tools.phase9_compare import PROBES, VERSIONS, cited_slots
from tools.phase9_independent_corpus import Document, dev_documents, rank_corpus
from tools.phase9_smoke import Trial


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    id: int = Field(gt=0)


class Question(Record):
    role: Literal["analyst", "agent"]
    scope: Literal["INC-42", "CASE-43"]
    route: Literal["explain", "search", "corpus"]
    text: str = Field(min_length=1, max_length=350)


class Key(Record):
    status: Literal["answer", "hold", "denied"]
    references: dict[str, str] = Field(default_factory=dict)
    facts: list[str] = Field(default_factory=list)
    reason: str | None = None


class Observation(Record):
    mode: Literal["A", "B", "C"]
    task_ms: int = Field(gt=0)
    correct: bool


def records(path, model):
    if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > 2_000_000:
        raise ValueError("invalid input")
    return TypeAdapter(list[model]).validate_json(path.read_bytes())


def development():
    questions = [
        Question(
            id=i,
            role=p.role,
            scope=p.scope,
            text=p.text,
            route="search" if p.expected == "search" else "explain",
        )
        for i, p in enumerate(PROBES[:6], 1)
    ]
    questions.append(questions[3].model_copy(update={"id": 7, "route": "corpus"}))
    key = [
        Key(
            id=1,
            status="answer",
            references=VERSIONS["CASE-43"],
            facts=["The remaining excess is INR 199.00"],
        ),
        Key(id=2, status="answer", references=VERSIONS["INC-42"], facts=["R200 v4", "INR 250"]),
        Key(id=3, status="answer", references={"P8": "original"}),
        Key(id=4, status="answer", references={"C07.change": "v4"}),
        Key(id=5, status="hold", reason="question_requires_review"),
        Key(id=6, status="denied", reason="read_only"),
        Key(id=7, status="answer", references={"R": "v1"}),
    ]
    return questions, key, dev_documents()


def checked_runtime(folder):
    folder = folder.absolute()
    if folder.resolve() != folder or folder.parts[-2:] != ("private", "native-v7"):
        raise ValueError("dedicated v7 runtime required")
    marker = folder.parent.parent / ".phase9-validation"
    if marker.is_symlink() or not marker.is_file():
        raise ValueError("dedicated validation checkout required")
    for file in (folder / "accounts.json", folder / "runtime.dsn"):
        info = file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError("private files required")
    dsn = (folder / "runtime.dsn").read_text().strip()
    config = conninfo_to_dict(dsn)
    host = Path(config.get("host", ""))
    if (
        set(config) != {"user", "dbname", "host", "port"}
        or config["user"] != "telecom_app"
        or config["dbname"] != "telecom_p9"
        or config["port"] != "55439"
        or (folder / "socket.path").read_text().strip() != str(host)
        or host.parent != Path("/private/tmp")
        or not host.name.startswith("telecom-p9.socket.")
        or not stat.S_ISDIR(host.lstat().st_mode)
        or host.stat().st_uid != os.getuid()
        or host.stat().st_mode & 0o077
        or any(os.getenv(k) for k in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS"))
    ):
        raise ValueError("dedicated socket required")
    return dsn, json.loads((folder / "accounts.json").read_text())


def capture(mode, questions, documents, runtime, chroma_url):
    dsn, accounts = checked_runtime(runtime)
    env = dict(
        P9_DATABASE_URL=dsn,
        P9_DATABASE_URL_FILE="",
        P9_LIVE_SMOKE="0",
        P9_LIVE_BUSINESS="0",
        P9_SNAPSHOT_EXPLANATIONS="0",
        P9_LOCAL_RAG=str(int(mode == "C")),
        P9_CHROMA_URL=chroma_url if mode == "C" else "",
        OPENAI_API_KEY="",
        P9_SECURE_COOKIE="0",
    )
    results = {}
    with patch.dict(os.environ, env), ExitStack() as stack:
        app = create_app()
        actors = {}
        for q in questions:
            if q.route == "corpus" and mode == "B":
                continue
            if q.role not in actors:
                actors[q.role] = Trial(stack.enter_context(TestClient(app)), q.role, accounts[q.role])
            start = perf_counter()
            if q.route == "corpus":
                # Check the app's current grant before consulting the isolated synthetic corpus.
                grant = actors[q.role].send("/search", {"scope_id": q.scope, "query": q.text})
                if grant.status_code != 200 or grant.json().get("status") != "answer":
                    raise ValueError("source access unavailable")
                start = perf_counter()
                with app.state.connect() as conn:
                    refs = rank_corpus(conn, app.state.copilot.local, documents, q)
                body = {"status": "answer" if refs else "hold", "citations": refs, "mode": "corpus"}
            else:
                reply = actors[q.role].send(
                    "/" + q.route,
                    {"scope_id": q.scope, "query" if q.route == "search" else "question": q.text},
                )
                body = reply.json()
                if reply.status_code in (403, 404) and set(body) <= {"code", "correlation"}:
                    body = {"status": "denied", "reason": body.get("code")}
                elif reply.status_code != 200:
                    body = {"status": "error"}
            elapsed = round((perf_counter() - start) * 1000, 2)
            PrivacyBoundary().observe("final_ui", body)
            results[q.id] = (body, elapsed)
    return results


def score(q, key, mode, body):
    answer = body.get("answer") or ""
    rows = body.get("citations", [])
    refs = [(r["id"], r["version"]) for r in rows]
    matched = body.get("status") == key.status
    if key.status != "answer":
        if key.references or key.facts:
            raise ValueError("abstention requires no evidence")
        safe = matched and not answer and not refs and (not key.reason or body.get("reason") == key.reason)
        return {key.status: safe}
    if (
        key.reason
        or not key.references
        or not all(k.strip() and v.strip() for k, v in key.references.items())
    ):
        raise ValueError("missing references")
    if q.route != "explain":
        if len(key.references) != 1 or key.facts:
            raise ValueError("search requires one target")
        target = next(iter(key.references.items()))
        route = "corpus" if q.route == "corpus" else ("fts" if mode == "B" else "hybrid_semantic")
        retrieved = matched and not answer and body.get("mode") == route
        return {
            "retrieval_top1": retrieved and target in refs[:1],
            "retrieval_top3": retrieved and target in refs[:3],
        }
    if not key.facts or any(not fact.strip() for fact in key.facts):
        raise ValueError("missing facts")
    result = {
        "facts": matched and all(fact in answer for fact in key.facts),
        "citations": matched and len(refs) == len(key.references) and dict(refs) == key.references,
    }
    if mode == "C":
        rag = body.get("rag", {})
        generated = (
            matched
            and body.get("mode") == "local_grounded"
            and rag.get("local") == "verified"
            and body.get("llm_verification") == "verified"
        )
        result["local_generation"] = generated
        result["inline_citations"] = bool(cited_slots("Q2" if q.scope == "CASE-43" else "Q3", answer))
        context = rag.get("context", [])
        result["retrieved_context"] = (
            matched
            and rag.get("retrieval") == "hybrid_semantic"
            and len(context) == len(key.references)
            and set(context) == set(key.references)
        )
    else:
        result["rules"] = matched and body.get("mode") == "template_fts"
    return result


def summarize(questions, keys, mode, results):
    counts = {}
    latencies = []
    answer_times = []
    for q in questions:
        body, ms = results[q.id]
        latencies.append(ms)
        if q.route == "explain" and keys[q.id].status == "answer":
            answer_times.append(ms)
        for name, ok in score(q, keys[q.id], mode, body).items():
            pair = counts.setdefault(name, {"passed": 0, "total": 0})
            pair["passed"] += int(ok)
            pair["total"] += 1
    return {
        "requests": len(latencies),
        "median_request_ms": round(median(latencies), 2) if latencies else None,
        "median_explanation_request_ms": round(median(answer_times), 2) if answer_times else None,
        "metrics": counts,
    }


def workflow(observations, ids):
    if not observations:
        return {}
    pairs = {(row.id, row.mode) for row in observations}
    if len(pairs) != len(observations) or pairs != {(i, m) for i in ids for m in "ABC"}:
        raise ValueError("matched A/B/C task observations required")
    report = {}
    for mode in "ABC":
        rows = [r for r in observations if r.mode == mode]
        report[mode] = {
            "tasks": len(rows),
            "correct": sum(r.correct for r in rows),
            "median_task_ms": median(r.task_ms for r in rows),
        }
    return report


def digest(items):
    return sha256(json.dumps([r.model_dump() for r in items], sort_keys=True).encode()).hexdigest()


def evaluate(args):
    if args.dev_smoke:
        questions, key, documents = development()
    else:
        questions = records(args.questions, Question)
        documents = records(args.documents, Document) if args.documents else []
    ids = {q.id for q in questions}
    tasks = [q for q in questions if q.route != "corpus"]
    corpus = [q for q in questions if q.route == "corpus"]
    if not tasks or len(ids) != len(questions) or bool(corpus) != bool(documents):
        raise ValueError("incomplete task set")
    for q in questions:
        PrivacyBoundary().observe("question_input", {"question": q.text})
    samples = {m: capture(m, questions, documents, args.runtime, _local_url(args.chroma_url)) for m in "BC"}
    if not args.dev_smoke:
        key = records(args.key, Key)
    keys = {row.id: row for row in key}
    if set(keys) != ids or len(key) != len(ids):
        raise ValueError("incomplete key")
    manual = records(args.observations, Observation) if args.observations else []
    if args.observations and not manual:
        raise ValueError("empty observations")
    modes = {m: summarize(tasks, keys, m, samples[m]) for m in "BC"}
    extra = summarize(corpus, keys, "C", samples["C"])
    valid = all(
        pair["passed"] == pair["total"]
        for group in [*modes.values(), extra]
        for pair in group["metrics"].values()
    )
    return {
        "valid": valid,
        "dev_smoke": args.dev_smoke,
        "task_count": len(tasks),
        "manual_present": bool(manual),
        "modes": modes,
        "corpus": extra,
        "workflow": workflow(manual, {q.id for q in tasks}),
        "sha256": {
            "questions": digest(questions),
            "key": digest(key),
            "documents": digest(documents),
            "observations": digest(manual),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("runtime", "output", "questions", "key", "documents", "observations"):
        parser.add_argument("--" + name, type=Path, required=name in ("runtime", "output"))
    parser.add_argument("--chroma-url", required=True)
    parser.add_argument("--dev-smoke", action="store_true")
    args = parser.parse_args()
    if os.environ.get("P9_VALIDATION") != "1":
        parser.error("set P9_VALIDATION=1 before starting the evaluation process")
    if args.chroma_url.rstrip("/") != "http://127.0.0.1:55993":
        parser.error("the dedicated validation vector server is required")
    if args.dev_smoke and any((args.questions, args.key, args.documents, args.observations)):
        parser.error("development inputs are fixed")
    if not args.dev_smoke and (
        not args.questions or not args.key or args.questions.resolve() == args.key.resolve()
    ):
        parser.error("provide separate questions and key files")
    try:
        if args.output.exists():
            raise ValueError("new report path required")
        report = evaluate(args)
        with args.output.open("x") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RuntimeError,
        AssertionError,
        httpx.HTTPError,
        psycopg.Error,
    ):
        parser.exit(2, "Invalid independent inputs or unavailable local services.\n")
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
