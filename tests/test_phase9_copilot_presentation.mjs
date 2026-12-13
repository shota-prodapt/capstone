import assert from "node:assert/strict";
import test from "node:test";

import { describeCopilotResult } from "../app/web/copilot-presentation.js";

const source = { id: "R200.p2", title: "Approved tariff", excerpt: "Roaming is INR 200.", version: "v3" };
const answer = {
  status: "answer",
  answer: "The approved charge was INR 200.",
  citations: [source],
  mode: "template_fts",
};

test("offline explanation names its method and preserves the source", () => {
  const view = describeCopilotResult(
    {
      ...answer,
      dependencies: { llm: "not_configured", vector_search: "not_configured" },
    },
    "explain",
  );
  assert.equal(view.method, "Rule-based explanation");
  assert.match(view.availability, /AI is disabled/);
  assert.equal(view.answer, answer.answer);
  assert.deepEqual(view.citations, [source]);
  assert.doesNotMatch(JSON.stringify(view), /template_fts|not_configured/);
});

test("the same explanation distinguishes timeout, outage, and successful AI verification", () => {
  const timeout = describeCopilotResult({ ...answer, llm_verification: "fallback_timeout" }, "explain");
  const outage = describeCopilotResult({ ...answer, llm_verification: "fallback_provider" }, "explain");
  const mismatch = describeCopilotResult({ ...answer, llm_verification: "fallback_mismatch" }, "explain");
  const recovered = describeCopilotResult(
    {
      ...answer,
      mode: "luna_grounded",
      llm_verification: "verified",
      dependencies: { llm: "healthy" },
    },
    "explain",
  );
  assert.equal(timeout.method, "Rule-based explanation");
  assert.match(timeout.availability, /timed out/);
  assert.match(outage.availability, /service was unavailable/);
  assert.match(mismatch.availability, /did not match the records/);
  assert.equal(recovered.method, "AI-assisted verification");
  assert.match(recovered.availability, /application calculated the amounts/);
  for (const view of [timeout, outage, mismatch, recovered]) {
    assert.equal(view.answer, answer.answer);
    assert.deepEqual(view.citations, [source]);
  }
  const legacy = describeCopilotResult({ ...answer, mode: "luna_and_fts" }, "explain");
  assert.equal(legacy.method, "AI-assisted verification");
});

test("evidence search labels a keyword fallback, with no AI verification claim", () => {
  const view = describeCopilotResult({ ...answer, dependencies: { vector_search: "unavailable" } }, "search");
  assert.equal(view.label, "Sources found");
  assert.match(view.availability, /keyword search/);
  assert.equal(view.answer, undefined);
  assert.equal(view.method, undefined);
  assert.deepEqual(view.citations, [source]);
});

test("hold, privacy block, and refund denial withhold any attached answer", () => {
  for (const [status, reason, guidance] of [
    ["denied", "read_only", "approval workflow"],
    ["hold", "privacy_boundary_blocked", "data protection check"],
    ["hold", "evidence_changed", "Refresh the case"],
    ["hold", "question_requires_review", "manual review"],
  ]) {
    const view = describeCopilotResult({ ...answer, status, reason }, "explain");
    assert.match(view.reason, new RegExp(guidance));
    assert.equal(view.answer, undefined);
    assert.equal(view.method, undefined);
    assert.deepEqual(view.citations, []);
  }
});

test("missing citations and unknown internal states yield safe plain-language messages", () => {
  const noCitations = describeCopilotResult({ ...answer, citations: [] }, "explain");
  assert.equal(noCitations.label, "Review needed");
  assert.equal(noCitations.answer, undefined);
  const unknown = describeCopilotResult({ ...answer, status: "hold", reason: "__proto__" }, "explain");
  assert.match(unknown.reason, /sources could not be verified/);
  assert.doesNotMatch(JSON.stringify(unknown), /__proto__/);
  const blocked = describeCopilotResult({ ...answer, llm_verification: "privacy_blocked" }, "explain");
  assert.equal(blocked.label, "Review needed");
  assert.equal(blocked.answer, undefined);
});

test("AI mode and search method remain visible when cloud or local services fail", () => {
  const rag = { retrieval: "hybrid_semantic", cloud: "fallback_provider", local: "verified" };
  const local = describeCopilotResult(
    { ...answer, rag, mode: "local_grounded", llm_verification: "verified" },
    "explain",
  );
  assert.equal(local.method, "Local AI explanation");
  assert.match(local.availability, /cloud check/);
  assert.match(local.searchNote, /semantic/);
  const cloud = describeCopilotResult(
    {
      ...answer,
      rag: { ...rag, cloud: "verified", local: "not_attempted" },
      mode: "luna_grounded",
      llm_verification: "verified",
    },
    "explain",
  );
  assert.equal(cloud.method, "Cloud AI explanation");
  const rules = describeCopilotResult(
    {
      ...answer,
      rag: { ...rag, retrieval: "fts", local: "fallback_timeout" },
      dependencies: { local_embedding: "unavailable" },
    },
    "explain",
  );
  assert.equal(rules.method, "Rule-based explanation");
  assert.match(rules.availability, /timed out/);
  assert.match(rules.searchNote, /keyword/);
  for (const result of [cloud, local, rules]) {
    assert.equal(result.answer, answer.answer);
    assert.deepEqual(result.citations, answer.citations);
  }
});
