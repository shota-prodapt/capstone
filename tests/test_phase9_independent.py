"""Ensure the evaluator cannot count a fallback or stale citation as an AI pass."""

import json
from argparse import Namespace

import pytest

from tools import phase9_independent as independent
from tools.phase9_independent_corpus import (
    current_documents,
    dev_documents,
    rank_corpus,
)


def test_new_version_displaces_old_only_in_authorized_scope():
    documents = dev_documents()
    before = current_documents(documents, "INC-42")
    assert len(before) == 5
    assert {r.citation: r.version for r in before.values()} == {
        "T": "v2",
        "T2": "v1",
        "P": "v1",
        "R": "v1",
        "D": "v1",
    }
    updated = documents[0].model_copy(update={"version": 3})
    after = current_documents([updated, *documents], "INC-42")
    assert len(after) == 5 and len(set(before) - set(after)) == 1
    assert [r.version for r in after.values() if r.citation == "T"] == ["v3"]
    with pytest.raises(ValueError):
        current_documents([*documents, documents[0]], "INC-42")
    with pytest.raises(ValueError):
        current_documents([updated.model_copy(update={"title": "MSISDN"})], "INC-42")


def test_private_corpus_uses_real_full_text_and_checks_role(pg):
    class Encoder:
        def embed(self, items, authorized):
            assert authorized() and len(items) == 6
            return [[1.0] + [0.0] * 383 for _ in items]

    questions, _, documents = independent.development()
    query = questions[-1]
    results = rank_corpus(pg, Encoder(), documents, query)
    assert results[0]["id"] == "R" and results[0]["version"] == "v1"
    with pytest.raises(ValueError):
        rank_corpus(pg, Encoder(), documents, query.model_copy(update={"role": "agent"}))


def test_workflow_requires_matched_tasks_and_does_not_invent_human_time():
    observations = [independent.Observation(id=1, mode=m, task_ms=500, correct=m != "C") for m in "ABC"]
    assert independent.workflow([], {1}) == {}
    assert independent.workflow(observations, {1})["C"] == {"tasks": 1, "correct": 0, "median_task_ms": 500}
    for bad in (observations[:2], observations + observations):
        with pytest.raises(ValueError):
            independent.workflow(bad, {1})


def test_abstention_cannot_return_content_or_references():
    questions, keys, _ = independent.development()
    for q, key in zip(questions[4:6], keys[4:6], strict=True):
        body = {"status": key.status, "reason": key.reason}
        assert independent.score(q, key, "C", body)[key.status]
        for fields in (
            {"answer": "extra"},
            {"citations": [{"id": "x", "version": "v1"}]},
            {"reason": "other"},
        ):
            assert not independent.score(q, key, "C", {**body, **fields})[key.status]


def test_unverified_generation_and_stale_source_are_individual_failures():
    questions, keys, _ = independent.development()
    body = {
        "status": "answer",
        "answer": "The remaining excess is INR 199.00.",
        "mode": "template_fts",
        "citations": [{"id": "P8", "version": "stale"}, {"id": "D199.p3", "version": "v1"}],
    }
    assert independent.score(questions[0], keys[0], "C", body) == {
        "facts": True,
        "citations": False,
        "local_generation": False,
        "inline_citations": False,
        "retrieved_context": False,
    }
    assert not independent.score(questions[2], keys[2], "B", {**body, "mode": "fts", "answer": None})[
        "retrieval_top1"
    ]


def test_external_questions_are_separate_from_grading_key(tmp_path, monkeypatch):
    args = Namespace(
        dev_smoke=False,
        documents=None,
        observations=None,
        runtime=tmp_path,
        chroma_url="http://127.0.0.1:55993",
        questions=tmp_path / "questions",
        key=tmp_path / "key",
    )
    question = {
        "id": 5,
        "role": "analyst",
        "scope": "INC-42",
        "route": "explain",
        "text": "What is the weather?",
    }
    args.questions.write_text(json.dumps([question]))

    def capture(mode, questions, *_):
        assert questions[0].text == question["text"]
        assert not args.key.exists()
        if mode == "C":
            args.key.write_text(json.dumps([{"id": 5, "status": "hold", "reason": "unsupported"}]))
        return {5: ({"status": "hold", "reason": "unsupported"}, 30)}

    monkeypatch.setattr(independent, "capture", capture)
    report = independent.evaluate(args)
    assert report["valid"] and not report["manual_present"]
    assert "weather" not in json.dumps(report) and "unsupported" not in json.dumps(report)
    args.questions.write_text(json.dumps([{**question, "facts": ["hidden answer"]}]))
    with pytest.raises(ValueError):
        independent.evaluate(args)


def test_refuses_demo_directory_even_if_the_runtime_folder_has_the_right_name(tmp_path):
    runtime = tmp_path / "private" / "native-v7"
    runtime.mkdir(parents=True)
    with pytest.raises(ValueError, match="dedicated validation checkout"):
        independent.checked_runtime(runtime)
    marker = tmp_path / ".phase9-validation"
    marker.symlink_to(runtime)
    with pytest.raises(ValueError, match="dedicated validation checkout"):
        independent.checked_runtime(runtime)
