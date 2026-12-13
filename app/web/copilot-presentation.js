const VERIFY_FAILURE = {
  fallback_timeout: "The AI check timed out. This explanation uses the listed records and application rules.",
  fallback_provider:
    "The AI service was unavailable. This explanation uses the listed records and application rules.",
  fallback_invalid_response:
    "The AI check could not be completed. This explanation uses the listed records and application rules.",
  fallback_mismatch:
    "The AI check did not match the records. This explanation uses the listed records and application rules.",
  budget_exhausted:
    "The AI check is unavailable under the current usage limit. This explanation uses the listed records and application rules.",
};

const REASONS = {
  business_evidence_missing_or_inconsistent:
    "The required billing or tariff records are missing or disagree. Review the case before explaining charges.",
  complaint_summary_unavailable: "The complaint summary could not be verified. Review the case records.",
  evidence_changed: "The records changed during this request. Refresh the case and try again.",
  evidence_unavailable:
    "The required sources could not be verified for this case. Review the available records or ask a narrower question.",
  invalid_question: "Enter a question about the current case using ordinary text.",
  no_approved_complaint_topics: "There are no approved complaint topics for this case.",
  privacy_boundary_blocked:
    "The result was withheld by a data protection check. Continue with the case records.",
  question_requires_review:
    "This question needs manual review. Check the case records or ask about a specific charge.",
  read_only:
    "Copilot can explain charges and find sources. Use the approval workflow for credits, refunds, and other changes.",
  restore_not_allowed: "Use the case’s identity verification process if your role allows it.",
  restricted_evidence:
    "Your role cannot use the requested evidence. Try a question within your assigned case.",
  scope_denied: "The requested information is outside your current case access.",
  sensitive_input: "Remove personal information from the question and try again.",
};

const ASSISTED_MODES = new Set(["luna_grounded", "luna_and_fts", "luna_and_live_vectors"]);

function knownMessage(messages, key) {
  return Object.hasOwn(messages, key) ? messages[key] : undefined;
}

function explanationMethod(data) {
  const verification = data.llm_verification;
  const dependencies = data.dependencies || {};
  if (data.mode === "local_grounded" && verification === "verified") {
    const cloud = data.rag?.cloud;
    const reason = knownMessage(VERIFY_FAILURE, cloud);
    return {
      method: "Local AI explanation",
      availability: [
        reason ? "The cloud check did not complete successfully." : "",
        "The on-device model used the cited records. The application checked the facts and calculated the amounts.",
      ]
        .filter(Boolean)
        .join(" "),
    };
  }
  if (data.rag && data.mode === "luna_grounded" && verification === "verified") {
    return {
      method: "Cloud AI explanation",
      availability:
        "The cloud model used the cited facts. The application verified the references and calculated the amounts.",
    };
  }
  if (data.rag && data.mode?.startsWith("template_")) {
    return {
      method: "Rule-based explanation",
      availability:
        knownMessage(VERIFY_FAILURE, data.rag.local) ||
        "The AI checks did not confirm this answer. It uses the listed records and application rules.",
    };
  }
  if (verification === "verified" || (!verification && ASSISTED_MODES.has(data.mode))) {
    return {
      method: "AI-assisted verification",
      availability:
        "AI checked the facts and required sources. The application calculated the amounts from the verified records.",
    };
  }
  const failure = knownMessage(VERIFY_FAILURE, verification);
  if (failure) return { method: "Rule-based explanation", availability: failure };
  if (dependencies.llm === "unavailable") {
    return { method: "Rule-based explanation", availability: VERIFY_FAILURE.fallback_provider };
  }
  if (dependencies.llm === "not_configured") {
    return {
      method: "Rule-based explanation",
      availability:
        "AI is disabled in this environment. This explanation uses the listed records and application rules.",
    };
  }
  return {
    method: "Rule-based explanation",
    availability:
      "This explanation uses the listed records and application rules. It did not require an AI check.",
  };
}

function retrievalNote(data) {
  if (data.mode === "hybrid_semantic" || data.rag?.retrieval === "hybrid_semantic") {
    return "Sources ranked by keyword and semantic search within your access.";
  }
  if (
    data.dependencies?.local_embedding === "unavailable" ||
    data.dependencies?.vector_search === "unavailable"
  ) {
    return "Enhanced search was unavailable. Results came from keyword search within this case.";
  }
  return undefined;
}

export function describeCopilotResult(payload, operation) {
  const data = payload || {};
  const reason = data.llm_verification === "privacy_blocked" ? "privacy_boundary_blocked" : data.reason;
  const citations = Array.isArray(data.citations)
    ? data.citations.filter(
        (citation) => citation && typeof citation.id === "string" && citation.id.length > 0,
      )
    : [];
  if (data.status === "denied") {
    return {
      status: "declined",
      label: "Request declined",
      tone: "alert",
      reason:
        knownMessage(REASONS, reason) || "This request cannot be handled within your current case access.",
      citations: [],
    };
  }
  if (
    data.status !== "answer" ||
    reason === "privacy_boundary_blocked" ||
    !citations.length ||
    (operation === "explain" && (typeof data.answer !== "string" || !data.answer.trim()))
  ) {
    return {
      status: "review",
      label: "Review needed",
      tone: "warn",
      reason: knownMessage(REASONS, reason) || REASONS.evidence_unavailable,
      citations: [],
    };
  }
  if (operation === "search") {
    return {
      status: "answered",
      label: "Sources found",
      tone: "",
      availability: retrievalNote(data),
      citations,
    };
  }
  return {
    status: "answered",
    label: "Explanation available",
    tone: "",
    answer: data.answer,
    ...explanationMethod(data),
    searchNote: retrievalNote(data),
    citations,
  };
}
