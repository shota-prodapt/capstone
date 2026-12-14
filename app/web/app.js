import { describeCopilotResult } from "./copilot-presentation.js";

const workspace = document.querySelector("#workspace");
const navigation = document.querySelector("#navigation");
const notice = document.querySelector("#notice");
const signOut = document.querySelector("#sign-out");
const confirmation = document.querySelector("#confirmation");
const reasonField = document.querySelector("#confirmation-reason");
const numberFormat = new Intl.NumberFormat("en-IN");
const moneyFormat = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const timeFormat = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata",
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  timeZoneName: "short",
});
const roleLabel = {
  ra: "Revenue Assurance",
  ops: "Operations",
  finance: "Finance",
  care: "Customer Support",
  security: "Security",
  partner: "Partner",
  retail: "Retail",
};
const permissions = {
  ra: [
    ["incidents", "Incidents"],
    ["approvals", "Approvals"],
  ],
  ops: [
    ["incidents", "Incidents"],
    ["approvals", "Approvals"],
    ["ops", "System health"],
  ],
  finance: [
    ["approvals", "Approvals"],
    ["incidents", "Incidents"],
    ["ops", "System health"],
  ],
  care: [
    ["cases", "Bill review"],
    ["approvals", "Approvals"],
  ],
  security: [["ops", "System health"]],
  partner: [],
  retail: [],
};
const labels = {
  local_llm: "Local language model",
  local_embedding: "Local text encoder",
  llm: "Cloud language model",
  stale: "Stale — reapproval required",
  pending_ops: "Pending Operations",
  pending_finance: "Pending Finance",
  posted: "Posted — verify reconciliation",
  reconciliation_pending: "Reconciliation pending",
  pending_recovery: "Recovery verification pending",
  reconciliation_required: "Reconciliation required",
};
let session = null;
let renderGeneration = 0;
let transition = false;

function element(tag, options = {}, ...contents) {
  const node = document.createElement(tag);
  if (options.className) node.className = options.className;
  for (const [name, value] of Object.entries(options.attributes || {})) node.setAttribute(name, value);
  if (options.onClick) node.addEventListener("click", options.onClick);
  for (const value of contents.flat()) {
    if (value !== null && value !== undefined) node.append(value instanceof Node ? value : String(value));
  }
  return node;
}

function display(value) {
  if (value === null || value === undefined || value === "") return "Unavailable";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value)) return value.map(display).join(", ");
  return String(value);
}

function human(value) {
  const code = String(value ?? "").toLowerCase();
  if (!code) return "Unavailable";
  return labels[code] ?? code.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
}

function amount(value) {
  return Number.isSafeInteger(value) ? moneyFormat.format(value / 100) : "Unavailable";
}

function count(value) {
  return Number.isSafeInteger(value) ? numberFormat.format(value) : "Unavailable";
}

function timestamp(value) {
  const time = typeof value === "string" ? new Date(value) : null;
  return time && !Number.isNaN(time.getTime()) ? timeFormat.format(time) : "Unavailable";
}

function badge(value) {
  const code = String(value ?? "").toLowerCase();
  const type = /stale|rejected|critical|p1|urgent/.test(code)
    ? "alert"
    : /pending|warning/.test(code)
      ? "warn"
      : "";
  return element("span", { className: "badge " + type }, human(value));
}

function heading(title, description, ...meta) {
  return element(
    "div",
    { className: "heading" },
    meta.length ? element("div", { className: "heading-meta" }, meta) : null,
    element("h1", {}, title),
    description && element("p", { className: "muted" }, description),
  );
}

function panel(title, ...contents) {
  return element("section", { className: "panel" }, element("h2", {}, title), contents);
}

function metric(label, value, description) {
  return element(
    "div",
    { className: "metric" },
    element("span", { className: "metric-label" }, label),
    element("span", { className: "metric-value" }, value),
    description && element("span", { className: "context" }, description),
  );
}

function metrics(...children) {
  return element("div", { className: "metrics" }, children);
}

function button(label, onClick, className = "") {
  return element("button", { className, attributes: { type: "button" }, onClick }, label);
}

function link(label, destination, className = "") {
  return element("a", { className, attributes: { href: "#" + destination } }, label);
}

function makeTable(columns, rows, emptyText = "No results.", caption = "") {
  if (!rows.length) return element("p", { className: "empty" }, emptyText);
  return element(
    "div",
    {
      className: "table-scroll",
      attributes: { tabindex: "0", role: "region", "aria-label": caption || "Results table" },
    },
    element(
      "table",
      {},
      caption && element("caption", {}, caption),
      element(
        "thead",
        {},
        element(
          "tr",
          {},
          columns.map((label) => element("th", { attributes: { scope: "col" } }, label)),
        ),
      ),
      element(
        "tbody",
        {},
        rows.map((row) =>
          element(
            "tr",
            {},
            row.map((cell) => element("td", {}, cell)),
          ),
        ),
      ),
    ),
  );
}

function showNotice(message, failed = false) {
  notice.textContent = message;
  notice.hidden = !message;
  notice.classList.toggle("error", failed);
}

const errorMessages = {
  401: "Sign in with a valid local simulator account.",
  403: "Your current role does not have permission for this action.",
  404: "This item is unavailable in your current scope.",
  409: "The source state or approval version changed, or a prerequisite is still pending. Reload and review the latest state.",
  422: "Check the input fields and try again.",
  503: "The service is temporarily unavailable. Try again after it recovers.",
};
const errorCodes = {
  approved_bulk_required: "The prior credit fixture requires a fully approved bulk credit.",
  fixture_event_already_recorded: "The prior credit has already been recorded.",
  fixture_event_not_applicable: "This fixture applies only to the recorded late credit in INC-42.",
  invalid_note: "Enter a short, single-line reason without personal or secret information.",
  open_adjustment: "Finish or reject the pending adjustment before reconciliation.",
  rollback_and_controls_required:
    "Run the approved rollback and confirm that both control transactions balance.",
  root_cause_pending: "The available evidence cannot yet identify a unique cause.",
  stale_approval: "The approved scope changed. Ask Revenue Assurance to submit the current version.",
  target_reserved: "An active request already covers this scope. Review existing approvals.",
  unresolved_transaction:
    "Some transactions still have unresolved differences. Review individual signed deltas.",
  login_rate_limited: "Too many sign-in attempts. Wait briefly and try again.",
  no_eligible_transactions: "There are no outstanding transactions eligible for this request.",
};

class RequestError extends Error {
  constructor(status, correlation, code) {
    const suffix =
      correlation && /^[a-zA-Z0-9-]{1,100}$/.test(correlation) ? " Reference " + correlation + "." : "";
    super((errorCodes[code] || errorMessages[status] || "The request could not be completed.") + suffix);
    this.status = status;
  }
}

async function request(path, { method = "GET", data, version, signal } = {}) {
  let response;
  const headers = { Accept: "application/json" };
  if (data !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") {
    headers["Idempotency-Key"] = crypto.randomUUID();
    if (session?.csrf) headers["X-CSRF-Token"] = session.csrf;
    if (version !== undefined && version !== null) headers["If-Match"] = String(version);
  }
  try {
    response = await fetch(path, {
      method,
      headers,
      signal,
      credentials: "same-origin",
      body: data === undefined ? undefined : JSON.stringify(data),
    });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new RequestError(503);
  }
  const content = response.headers.get("content-type") || "";
  const payload = content.includes("application/json") ? await response.json() : null;
  if (!response.ok)
    throw new RequestError(
      response.status,
      response.headers.get("X-Correlation-ID") || payload?.correlation,
      payload?.code || payload?.error?.code,
    );
  return payload;
}

const post = (path, data, version) => request(path, { method: "POST", data, version });
const segment = (value) => encodeURIComponent(String(value));
const matches = (value, expected) => String(value ?? "").toLowerCase() === expected;

function readRoute() {
  const value = location.hash.replace(/^#/, "");
  const [path, query] = value.split("?", 2);
  const [tab, key = ""] = path.split("/", 2);
  try {
    return { tab, key: decodeURIComponent(key), query: new URLSearchParams(query) };
  } catch {
    return { tab, key: "", query: new URLSearchParams() };
  }
}

function refreshNav(tab) {
  navigation.replaceChildren();
  const options = permissions[session?.role] || [];
  for (const [path, label] of options) {
    const item = link(label, path);
    if (path === tab) item.setAttribute("aria-current", "page");
    navigation.append(item);
  }
  navigation.hidden = options.length === 0;
  signOut.hidden = !session;
  document.querySelector("#identity").textContent = session ? roleLabel[session.role] || "Signed in" : "";
}

function loginPage() {
  const username = element("input", {
    attributes: { name: "username", autocomplete: "username", required: "" },
  });
  const password = element("input", {
    attributes: { name: "password", type: "password", autocomplete: "current-password", required: "" },
  });
  const submit = element("button", { className: "primary", attributes: { type: "submit" } }, "Sign in");
  const form = element(
    "form",
    { className: "panel form" },
    element("h1", {}, "Sign in"),
    element("p", { className: "muted" }, "Use your local simulator account."),
    element("label", {}, "Username", username),
    element("label", {}, "Password", password),
    submit,
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    showNotice("");
    try {
      session = await post("/session", { username: username.value, password: password.value });
      password.value = "";
      const first = permissions[session.role]?.[0]?.[0] || "restricted";
      if (location.hash !== "#" + first) location.hash = first;
      else await render();
    } catch (error) {
      showNotice(error.message, true);
    } finally {
      submit.disabled = false;
    }
  });
  return form;
}

signOut.addEventListener("click", async () => {
  signOut.disabled = true;
  try {
    await request("/session", { method: "DELETE" });
    session = null;
    showNotice("Signed out.");
    await render();
  } catch (error) {
    if (error.status === 401) {
      session = null;
      await render();
    } else showNotice(error.message, true);
  } finally {
    signOut.disabled = false;
  }
});

function confirmChange(title, description, requiresReason = true) {
  document.querySelector("#confirmation-title").textContent = title;
  document.querySelector("#confirmation-description").textContent = description;
  document.querySelector("#confirmation-reason-label").hidden = !requiresReason;
  reasonField.value = "";
  reasonField.required = requiresReason;
  reasonField.setCustomValidity("");
  confirmation.returnValue = "";
  return new Promise((resolve) => {
    confirmation.addEventListener(
      "close",
      () => {
        resolve(confirmation.returnValue === "confirm" ? reasonField.value.trim() : null);
      },
      { once: true },
    );
    confirmation.showModal();
  });
}

reasonField.addEventListener("input", () => reasonField.setCustomValidity(""));
confirmation.querySelector("form").addEventListener("submit", (event) => {
  if (event.submitter?.value === "confirm" && reasonField.required && reasonField.value.trim().length < 3) {
    event.preventDefault();
    reasonField.setCustomValidity("Enter a reason for this change.");
    reasonField.reportValidity();
  }
});

async function change({ title, description, execute, message, destination }) {
  if (transition) return;
  transition = true;
  showNotice("");
  try {
    const reason = await confirmChange(title, description);
    if (reason === null) return;
    await execute(reason);
    showNotice(message);
    if (destination && location.hash !== "#" + destination) location.hash = destination;
    else await render();
  } catch (error) {
    if (error.status === 401) {
      session = null;
      await render();
    } else if (error.status === 409) await render();
    showNotice(error.message, true);
  } finally {
    transition = false;
  }
}

async function incidentList() {
  const { items = [], alarm_count: alarms } = await request("/incidents");
  const circles = [...new Set(items.map((item) => item.circle).filter(Boolean))].sort();
  const circle = element(
    "select",
    {},
    element("option", { attributes: { value: "" } }, "All circles"),
    circles.map((value) => element("option", { attributes: { value } }, value)),
  );
  const filter = element("input", { attributes: { type: "search", placeholder: "Incident ID or title" } });
  const sort = element(
    "select",
    {},
    ...[
      ["priority", "Priority"],
      ["alarms", "Alarm count"],
      ["outstanding", "Outstanding"],
    ].map(([value, label]) => element("option", { attributes: { value } }, label)),
  );
  const results = element("div");
  const update = () => {
    const query = filter.value.trim().toLowerCase();
    const visible = items.filter(
      (item) =>
        (!circle.value || item.circle === circle.value) &&
        (!query || [item.id, item.title].some((value) => String(value).toLowerCase().includes(query))),
    );
    if (sort.value === "alarms") visible.sort((a, b) => b.alarm_count - a.alarm_count);
    if (sort.value === "outstanding") visible.sort((a, b) => b.outstanding_paise - a.outstanding_paise);
    results.replaceChildren(
      makeTable(
        ["Incident", "Circle", "Priority", "Status", "Alarms", "Outstanding"],
        visible.map((item) => [
          link(item.id + " · " + item.title, "incidents/" + segment(item.id)),
          display(item.circle),
          badge(item.severity),
          badge(item.status),
          count(item.alarm_count),
          amount(item.outstanding_paise),
        ]),
        "No incidents match these filters.",
        "Incident groups",
      ),
    );
  };
  filter.addEventListener("input", update);
  circle.addEventListener("change", update);
  sort.addEventListener("change", update);
  update();
  return [
    heading("Incidents", "Investigate abnormal charges, verify recovery, and track customer remediation."),
    metrics(
      metric("Primary incident window", count(alarms), "Alarms across accessible circles"),
      metric("Incidents in your scope", count(items.length), "Accessible incident groups"),
      metric(
        "Outstanding customer credits",
        amount(items.reduce((sum, item) => sum + (item.outstanding_paise || 0), 0)),
        "Sum of outstanding amounts in accessible incidents",
      ),
      metric(
        "Detected revenue leakage",
        amount(items.reduce((sum, item) => sum + (item.leakage_paise || 0), 0)),
        "Separate from customer credits",
      ),
    ),
    panel(
      "Incident groups",
      element(
        "div",
        { className: "filters" },
        element("label", {}, "Find an incident", filter),
        element("label", {}, "Circle", circle),
        element("label", {}, "Sort by", sort),
      ),
      results,
    ),
  ];
}

function incidentAction(item, label, action, description, fields = {}) {
  return button(
    label,
    () =>
      change({
        title: label,
        description: item.id + " · version " + item.version + ". " + description,
        execute: (reason) =>
          post("/incidents/" + segment(item.id) + "/actions", { action, reason, ...fields }, item.version),
        message: "Incident updated.",
      }),
    "primary",
  );
}

function adjustmentButton(item, kind, label, { transactionId, priorId, total, scopeId } = {}) {
  return button(
    label,
    async () => {
      try {
        const version = item.version ?? (await request("/incidents/" + segment(item.id))).version;
        const description = [
          item.id,
          item.plan,
          "version " + version,
          total === undefined ? "The server will calculate the permitted scope and amount." : amount(total),
        ]
          .filter(Boolean)
          .join(" · ");
        await change({
          title: label,
          description,
          execute: (reason) =>
            post(
              "/adjustments",
              {
                kind,
                scope_id: scopeId || item.id,
                reason,
                plan: item.plan,
                ...(transactionId ? { transaction_id: transactionId } : {}),
                ...(priorId ? { prior_id: priorId } : {}),
              },
              version,
            ),
          message: "Adjustment submitted for review.",
          destination: "approvals",
        });
      } catch (error) {
        showNotice(error.message, true);
      }
    },
    "primary",
  );
}

function nextIncidentAction(item) {
  const status = String(item.status || "").toLowerCase();
  const recovery = Boolean(item.recovery_verified);
  const reconciled = Boolean(item.reconciled) || status === "reconciled";
  const sourceHold = item.scope_confirmed === false || item.unverified_count > 0;
  if (status === "closed") {
    const result = sourceHold
      ? "The closed record has unresolved source evidence. Reopen the incident to review the affected entries."
      : item.loss_acknowledged
        ? "Finance acknowledged " +
          amount(item.leakage_paise) +
          " in unrecovered revenue. The incident is closed with that exception."
        : "Closed. Recovery and reconciliation were confirmed for this version.";
    return [
      result,
      session.role === "ra"
        ? incidentAction(item, "Reopen incident", "reopen", "Review a new or late entry.")
        : null,
    ];
  }
  if (sourceHold) {
    return [
      "Review missing or inconsistent source records before confirming, approving, or closing this incident.",
      null,
    ];
  }
  if (status === "open" || status === "detected" || status === "unassigned" || status === "investigating") {
    return [
      "Revenue Assurance confirms the incident scope and root cause.",
      session.role === "ra"
        ? incidentAction(item, "Confirm incident", "confirm", "Confirm the current evidence and scope.")
        : null,
    ];
  }
  if (!recovery) {
    if (matches(item.cause, "tariff_error") && !item.rollback_done) {
      return [
        "Revenue Assurance requests a tariff rollback. Operations and Finance must approve it before execution.",
        session.role === "ra"
          ? adjustmentButton(item, "rollback", "Request tariff rollback", { total: 0 })
          : null,
      ];
    }
    return [
      "Operations must verify recovery. For a tariff rollback, complete the separately approved simulation first.",
      session.role === "ops"
        ? incidentAction(
            item,
            "Verify recovery",
            "recover",
            "Record recovery verification against the current version.",
          )
        : null,
    ];
  }
  if (item.outstanding_paise > 0) {
    return [
      "Customer credits remain outstanding. Review the adjustment or submit its current scope for approval.",
      session.role === "ra"
        ? adjustmentButton(item, "bulk", "Request bulk credit", { total: item.outstanding_paise })
        : null,
    ];
  }
  if (matches(item.cause, "mediation_drop") && item.leakage_paise > 0 && !item.loss_acknowledged) {
    return [
      "Finance must review the remaining revenue loss before reconciliation.",
      session.role === "finance"
        ? incidentAction(
            item,
            "Acknowledge unrecovered revenue",
            "acknowledge_loss",
            "Record the remaining loss of " + amount(item.leakage_paise) + ".",
          )
        : null,
    ];
  }
  if (!reconciled) {
    return [
      "Operations reconciles every affected transaction before closure.",
      session.role === "ops"
        ? incidentAction(
            item,
            "Run reconciliation",
            "reconcile",
            "Verify signed deltas and outstanding items.",
          )
        : null,
    ];
  }
  return [
    "Revenue Assurance can close the verified and reconciled incident.",
    session.role === "ra"
      ? incidentAction(item, "Close incident", "close", "Close this case in the simulator.")
      : null,
  ];
}

function priorRefund(item) {
  const transaction = "T011";
  const paise = 2000;
  const simulate = incidentAction(
    item,
    "Record prior credit",
    "record_prior_refund",
    transaction + " · " + amount(paise) + ". This credit invalidates the approved bulk request.",
    { transaction_id: transaction, amount_paise: paise },
  );
  return element(
    "details",
    {},
    element("summary", {}, "Simulate the recorded late credit"),
    element(
      "div",
      {},
      element(
        "p",
        { className: "context" },
        "Use the INC-42 prior-credit fixture after a bulk credit has been approved.",
      ),
      simulate,
    ),
  );
}

function copilot(scopeId) {
  const question = element("textarea", {
    attributes: { id: "copilot-question", rows: "3", required: "", maxlength: "350" },
  });
  const submit = element("button", { className: "primary", attributes: { type: "submit" } }, "Explain");
  const result = element("div", {
    className: "result",
    attributes: { "aria-live": "polite", "aria-atomic": "true" },
  });
  question.addEventListener("input", () => question.setCustomValidity(""));
  async function run(mode) {
    const input = question.value.trim();
    if (!input) question.setCustomValidity("Enter a question about this case.");
    if (!question.reportValidity()) return;
    submit.disabled = true;
    search.disabled = true;
    result.textContent = "Retrieving evidence…";
    result.dataset.state = "loading";
    result.setAttribute("aria-busy", "true");
    try {
      const data = await post("/" + mode, {
        scope_id: scopeId,
        [mode === "search" ? "query" : "question"]: input,
      });
      const view = describeCopilotResult(data, mode);
      result.dataset.state = view.status;
      result.replaceChildren(
        ...[
          element("p", {}, element("span", { className: "badge " + view.tone }, view.label)),
          view.method ? element("p", { className: "copilot-method" }, view.method) : null,
          view.availability ? element("p", { className: "context" }, view.availability) : null,
          view.answer ? element("p", { className: "copilot-answer" }, view.answer) : null,
          view.reason ? element("p", { className: "copilot-guidance" }, view.reason) : null,
          view.searchNote ? element("p", { className: "context" }, view.searchNote) : null,
          view.citations.length ? element("h3", {}, "Sources") : null,
          view.citations.length
            ? element(
                "ol",
                { className: "copilot-sources" },
                view.citations.map((citation) =>
                  element(
                    "li",
                    {},
                    element("strong", {}, display(citation.title || citation.id)),
                    element(
                      "div",
                      { className: "context" },
                      [citation.id, citation.version].filter(Boolean).join(" · "),
                    ),
                    citation.excerpt ? element("p", {}, citation.excerpt) : null,
                  ),
                ),
              )
            : null,
        ].filter(Boolean),
      );
    } catch (error) {
      result.dataset.state = "unavailable";
      const guidance =
        error.status === 503
          ? "This service is temporarily unavailable. Continue reviewing the case records and try again later."
          : error.message;
      result.replaceChildren(element("p", { className: "notice error" }, guidance));
    } finally {
      submit.disabled = false;
      search.disabled = false;
      result.setAttribute("aria-busy", "false");
    }
  }
  const search = button("Find sources", () => run("search"));
  const form = element(
    "form",
    {},
    element("label", {}, "Ask about this case", question),
    element("div", { className: "actions" }, submit, search),
    result,
  );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    run("explain");
  });
  return panel(
    "Copilot",
    element(
      "p",
      { className: "context" },
      "Ask about this case or find sources. Use the case records and approval workflow to make adjustments.",
    ),
    form,
  );
}

function reportFieldList(rows) {
  return element(
    "dl",
    { className: "fields" },
    rows.flatMap(([label, value]) => [
      element("dt", {}, label),
      element("dd", {}, value instanceof Node ? value : display(value)),
    ]),
  );
}

async function incidentDetails(id, query) {
  const limit = 25;
  const rawOffset = Number(query.get("offset") || 0);
  const offset = Number.isSafeInteger(rawOffset) ? Math.max(0, rawOffset) : 0;
  const route = "incidents/" + segment(id);
  const endpoint = "/incidents/" + segment(id);
  const [item, alarmResult] = await Promise.all([
    request(endpoint + "?limit=" + limit + "&offset=" + offset),
    request(endpoint + "/alarms").catch((error) => ({ error })),
  ]);
  const [instruction, next] = nextIncidentAction(item);
  const rows = item.items || [];
  const last = item.total_items ?? item.total ?? item.affected_count;
  const candidates = item.root_candidates || [];
  const showPriorCredit =
    session.role === "ops" &&
    item.id === "INC-42" &&
    matches(item.status, "confirmed") &&
    item.scope_confirmed !== false &&
    !(item.unverified_count > 0);
  const transactions = makeTable(
    ["Transaction", "Subscriber", "Approved", "Debited", "Credited", "Signed delta"],
    rows.map((row) => [
      display(row.id ?? row.transaction_id),
      display(row.subscriber_token),
      amount(row.expected_paise),
      amount(row.actual_paise),
      amount(row.credit_paise),
      amount(row.delta_paise),
    ]),
    "No affected transactions on this page.",
    "Impact and individual reconciliation",
  );
  const alarms = alarmResult.items || [];
  const alarmDisplay = alarmResult.error
    ? element("p", { className: "notice error" }, alarmResult.error.message)
    : makeTable(
        ["Alarm", "Transaction", "Type", "Observed"],
        alarms.map((row) => [
          display(row.id),
          display(row.transaction_id),
          human(row.kind || row.reason || row.code || row.signal),
          timestamp(row.observed_at || row.occurred_at),
        ]),
        "No alarms are visible for this incident.",
        "Incident alarms",
      );
  return [
    heading(
      item.title || id,
      "Review recovery and customer impact for the incident’s current version.",
      link("All incidents", "incidents"),
      element("span", {}, id + " · " + item.circle + " · " + item.plan),
      badge(item.status),
    ),
    item.scope_confirmed === false || item.unverified_count > 0
      ? element(
          "p",
          { className: "notice error" },
          "Source coverage needs review. Check the affected scope and " +
            count(item.unverified_count) +
            " unverified transactions before using these totals.",
        )
      : null,
    item.loss_acknowledged
      ? element("p", { className: "notice" }, "Finance accepted the unresolved loss. No recovery was booked.")
      : null,
    metrics(
      metric("Incident alarms", count(item.alarm_count), "Linked signals only"),
      Number.isSafeInteger(item.window_alarm_count)
        ? metric(
            "All alarms in window",
            count(item.window_alarm_count),
            "Authorized circles during the incident window",
          )
        : null,
      metric(
        "Affected subscribers",
        count(item.affected_count),
        Number.isSafeInteger(item.silent_count)
          ? count(item.silent_count) + " affected without an alarm"
          : "Includes customers without an alarm",
      ),
      metric("Gross overcharge", amount(item.gross_overcharge_paise), "Before any credits"),
      metric("Outstanding credits", amount(item.outstanding_paise), "Current customer credits due"),
      metric("Detected revenue leakage", amount(item.leakage_paise), "Separate from overcharges"),
      metric(
        "Recovery",
        item.recovery_verified ? "Verified" : "Pending",
        "Check independently of customer credits",
      ),
      metric("Posting", human(item.posting_status), "See individual signed deltas before closure"),
    ),
    element(
      "div",
      { className: "split" },
      element(
        "div",
        { className: "stack" },
        panel(
          "Next action",
          element("p", {}, instruction),
          element("div", { className: "actions" }, next, link("Review approvals", "approvals", "button")),
          showPriorCredit ? priorRefund(item) : null,
        ),
        panel(
          "Evidence and root cause",
          reportFieldList([
            ["Cause", human(item.cause)],
            ["Approved tariff", item.approved_version],
            ["Active deployment", item.deployed_version],
            ["Affected period starts", timestamp(item.occurred_at)],
            ["Cutoff", timestamp(item.cutoff_at)],
            ["Incident version", item.version],
          ]),
          candidates.length
            ? element(
                "ol",
                {},
                candidates.map((candidate) =>
                  typeof candidate === "string"
                    ? element("li", {}, human(candidate))
                    : element(
                        "li",
                        {},
                        element(
                          "strong",
                          {},
                          human(candidate.cause || candidate.code || candidate.label || candidate.id),
                        ),
                        Number.isFinite(candidate.score) ? " · score " + count(candidate.score) : null,
                        candidate.evidence ? element("p", {}, display(candidate.evidence)) : null,
                      ),
                ),
              )
            : null,
        ),
        panel(
          "Impact and individual reconciliation",
          transactions,
          element(
            "div",
            { className: "actions" },
            offset > 0 ? link("Previous", route + "?offset=" + Math.max(0, offset - limit), "button") : null,
            rows.length
              ? element(
                  "span",
                  { className: "context" },
                  "Showing " + count(offset + 1) + "–" + count(offset + rows.length),
                )
              : null,
            (Number.isSafeInteger(last) ? offset + rows.length < last : rows.length === limit)
              ? link("Next", route + "?offset=" + (offset + limit), "button")
              : null,
          ),
        ),
        panel(
          "Incident alarms",
          element(
            "details",
            {},
            element("summary", {}, "View linked alarm records"),
            element("div", {}, alarmDisplay),
          ),
        ),
      ),
      element("div", { className: "stack" }, copilot(id)),
    ),
  ];
}

function temporaryIdentity(caseId) {
  const output = element("output", { attributes: { "aria-live": "polite", id: "identity-display" } });
  let revision = 0;
  let timer;
  const hide = () => {
    revision++;
    clearTimeout(timer);
    output.textContent = "";
    document.removeEventListener("visibilitychange", hide);
  };
  const reveal = button("Verify billing identity", async () => {
    hide();
    const active = revision;
    document.addEventListener("visibilitychange", hide, { once: true });
    reveal.disabled = true;
    try {
      const result = await post("/unmask", { case_id: caseId, purpose: "verify_billing_identity" });
      if (revision !== active || !output.isConnected || document.hidden) return;
      output.textContent = result.display;
      timer = setTimeout(hide, Math.min(15, result.expires_in) * 1000);
    } catch (err) {
      showNotice(err.message, true);
    } finally {
      reveal.disabled = false;
    }
  });
  return element("div", { className: "actions" }, reveal, output, button("Hide identity", hide));
}

function caseLookup(id) {
  const input = element("input", { attributes: { required: "", placeholder: "CASE-…", maxlength: "64" } });
  input.value = id || "";
  const form = element(
    "form",
    { className: "filters" },
    element("label", {}, "Case ID", input),
    element("button", { className: "primary", attributes: { type: "submit" } }, "Open bill case"),
  );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const key = input.value.trim().toUpperCase();
    if (/^[A-Z0-9-]{1,64}$/.test(key)) {
      if (key === id) render();
      else location.hash = "cases/" + segment(key);
    } else showNotice("Enter a case ID using letters, numbers, or hyphens.", true);
  });
  return panel("Assigned case", form);
}

async function billReview(id) {
  const opening = [
    heading(
      "Bill review",
      "Review the assigned case, explain the charges, and request an individual credit.",
    ),
    caseLookup(id),
  ];
  if (!id) return opening;
  let item;
  try {
    item = await request("/cases/" + segment(id));
  } catch (error) {
    if (error.status === 401) throw error;
    return [
      ...opening,
      panel("Case unavailable", element("p", { className: "notice error" }, error.message)),
    ];
  }
  const rows = item.items || item.transactions || [item];
  const line = rows.find((row) => (row.delta_paise ?? row.outstanding_paise ?? 0) > 0) || rows[0];
  const outstanding = item.outstanding_paise ?? line?.outstanding_paise ?? line?.delta_paise;
  const transactionId = line?.transaction_id || (line === item ? item.transaction_id : line?.id);
  const caseId = item.id || id;
  const target = {
    id: caseId,
    plan: item.plan || line?.plan || item.contract_plan,
    version: item.version ?? item.incident_version,
  };
  return [
    ...opening,
    element(
      "div",
      { className: "split content-section" },
      element(
        "div",
        { className: "stack" },
        panel(
          "Billing evidence",
          reportFieldList([
            ["Case", caseId],
            ["Incident", item.incident_id],
            ["Subscriber", item.subscriber_token || line?.subscriber_token],
            ["Plan", target.plan],
            ["Status", human(item.status)],
            ["Outstanding credit", amount(outstanding)],
            ["Opening balance", amount(item.opening_paise)],
            ["Recorded balance", amount(item.balance_paise)],
          ]),
          makeTable(
            ["Transaction", "Approved", "Debited", "Credited", "Signed delta"],
            rows.map((row) => [
              display(row.transaction_id || (row === item ? null : row.id)),
              amount(row.expected_paise),
              amount(row.actual_paise),
              amount(row.credit_paise),
              amount(row.delta_paise),
            ]),
            "No billing entries are visible.",
            "Assigned billing entries",
          ),
          item.can_unmask ? temporaryIdentity(caseId) : null,
          item.postings?.length
            ? element(
                "details",
                {},
                element("summary", {}, "Charging system postings"),
                makeTable(
                  ["Posting", "Type", "Amount", "Posted"],
                  item.postings.map((posting) => [
                    display(posting.id),
                    human(posting.kind),
                    amount(posting.amount_paise),
                    timestamp(posting.posted_at),
                  ]),
                  "",
                  "Charging system postings",
                ),
              )
            : null,
          item.recharges?.length
            ? element(
                "details",
                {},
                element("summary", {}, "Recent recharges"),
                makeTable(
                  ["Recharge", "Channel", "Amount", "Posted"],
                  item.recharges.map((recharge) => [
                    display(recharge.id),
                    human(recharge.channel),
                    amount(recharge.amount_paise),
                    timestamp(recharge.posted_at),
                  ]),
                  "",
                  "Recent recharges",
                ),
              )
            : null,
        ),
        panel(
          "Next action",
          outstanding > 0 && transactionId && matches(item.status, "confirmed")
            ? element(
                "div",
                {},
                element("p", {}, "Submit the displayed transaction for an independent review."),
                adjustmentButton(target, "single", "Request single credit", {
                  transactionId,
                  total: outstanding,
                  scopeId: caseId,
                }),
              )
            : element("p", { className: "muted" }, "No eligible credit is visible for this case."),
        ),
      ),
      element("div", { className: "stack" }, copilot(caseId)),
    ),
  ];
}

function decisionButton(item, decision) {
  const label = decision === "approve" ? "Approve request" : "Reject request";
  return button(
    label,
    () =>
      change({
        title: label,
        description: [item.id, item.incident_id, amount(item.amount_paise), "version " + item.version].join(
          " · ",
        ),
        execute: (reason) =>
          post(
            "/adjustments/" + segment(item.id) + "/decisions",
            { decision, hash: item.hash, reason },
            item.version,
          ),
        message: decision === "approve" ? "Approval recorded." : "Rejection recorded.",
      }),
    decision === "approve" ? "primary" : "danger",
  );
}

function executeButton(item) {
  return button(
    "Run approved simulation",
    () =>
      change({
        title: "Run approved simulation",
        description:
          [item.id, item.incident_id, amount(item.amount_paise), "version " + item.version].join(" · ") +
          ". The server will recheck the current scope before posting.",
        execute: (reason) => post("/adjustments/" + segment(item.id) + "/execute", { reason }, item.version),
        message: "Simulation executed. Open the incident to review reconciliation.",
      }),
    "primary",
  );
}

function approvalCard(item) {
  const status = String(item.status || "").toLowerCase();
  const nextRole = String(
    item.next_role || (status === "pending_ops" ? "ops" : status === "pending_finance" ? "finance" : ""),
  ).toLowerCase();
  const decisionPending = ["pending_ops", "pending_finance"].includes(status);
  const canDecide = decisionPending && session.role === nextRole;
  const canOpenIncident = ["ra", "ops"].includes(session.role);
  const canReverse =
    status === "posted" &&
    session.role === "ra" &&
    ["single", "bulk"].includes(String(item.kind).toLowerCase());
  const reverseTarget = { id: item.incident_id, plan: item.plan, version: item.incident_version };
  const nextText =
    {
      stale: "Return to the incident and request a fresh approval for the current scope.",
      approved: "Operations can execute the approved simulation.",
      posted: "Review individual reconciliation before closing the incident.",
      rejected: "The requester can review the decision and the current incident state.",
    }[status] || (nextRole ? roleLabel[nextRole] + " must review the current request." : "");
  return panel(
    human(item.kind) + " · " + (item.incident_id || "Adjustment"),
    element("p", {}, badge(item.status), " ", element("span", { className: "context" }, display(item.id))),
    reportFieldList([
      ["Amount", amount(item.amount_paise)],
      ["Scope size", count(item.item_count)],
      ...(item.rollback_target
        ? [
            [
              "Tariff rollback",
              [
                item.rollback_target.circle,
                item.rollback_target.plan,
                item.rollback_target.from,
                "→",
                item.rollback_target.restore,
              ].join(" "),
            ],
          ]
        : []),
      ...(item.kind === "bulk"
        ? [
            ["Posted", count(item.posted_item_count)],
            ["Remaining", count(item.remaining_item_count)],
          ]
        : []),
      ["Request version", item.version],
      ["Requested by", item.requestor],
      ["Reason", item.reason],
    ]),
    item.items?.length
      ? element(
          "details",
          {},
          element("summary", {}, "View permitted transaction scope"),
          makeTable(
            ["Transaction", "Amount"],
            item.items.map((line) => [display(line.transaction_id || line.id), amount(line.amount_paise)]),
            "",
            "Adjustment scope",
          ),
        )
      : null,
    item.decisions?.length
      ? element(
          "details",
          {},
          element("summary", {}, "Approval history"),
          makeTable(
            ["Role", "Decision", "Recorded"],
            item.decisions.map((decision) => [
              roleLabel[decision.role] || human(decision.role),
              human(decision.decision),
              timestamp(decision.decided_at),
            ]),
            "",
            "Approval history",
          ),
        )
      : null,
    nextText ? element("p", { className: "muted" }, nextText) : null,
    element(
      "div",
      { className: "actions" },
      canDecide ? [decisionButton(item, "approve"), decisionButton(item, "reject")] : [],
      status === "approved" && session.role === "ops" ? executeButton(item) : null,
      canReverse
        ? adjustmentButton(reverseTarget, "reverse", "Request reversal", {
            priorId: item.id,
            total: item.amount_paise,
          })
        : null,
      canOpenIncident ? link("Open incident", "incidents/" + segment(item.incident_id), "button") : null,
    ),
  );
}

async function approvals() {
  const { items = [] } = await request("/adjustments");
  const filter = element(
    "select",
    {},
    element("option", { attributes: { value: "" } }, "All statuses"),
    [...new Set(items.map((item) => item.status).filter(Boolean))]
      .sort()
      .map((status) => element("option", { attributes: { value: status } }, human(status))),
  );
  const results = element("div", { className: "stack content-section" });
  const update = () => {
    const visible = items.filter((item) => !filter.value || item.status === filter.value);
    results.replaceChildren(
      ...(visible.length
        ? visible.map(approvalCard)
        : [
            panel(
              "Adjustment requests",
              element("p", { className: "empty" }, "No requests match your current view."),
            ),
          ]),
    );
  };
  filter.addEventListener("change", update);
  update();
  return [
    heading("Approvals", "Review the approved scope and amount before any simulator posting."),
    element("label", { className: "selector" }, "Filter by status", filter),
    results,
  ];
}

const operationalMetricNames = {
  request_count: "Requests",
  error_count: "Failed requests",
  p95_ms: "Response P95 (ms)",
  open_alerts: "Open alerts",
  outstanding_paise: "Outstanding credits",
  leakage_paise: "Detected revenue leakage",
  trace_count: "Trace records",
  input_tokens: "AI input tokens",
  output_tokens: "AI output tokens",
  llm_cost: "AI estimated cost",
  audit_verified: "Audit chain verified",
  requests: "Requests observed",
  errors: "Server errors",
  ai_requests: "AI service attempts",
  ai_tokens: "AI tokens recorded",
  ai_cost: "AI cost",
  ai_cost_usd: "Estimated AI cost (USD)",
  ai_priced_attempts: "Priced AI attempts",
  stream_pending: "Pending usage batches",
  stream_completed: "Completed usage batches",
  stream_held: "Held usage batches",
  stream_lag_seconds: "Oldest pending usage batch",
  stream_max_wait_seconds: "Longest completed queue wait",
  at_risk_revenue_paise: "Unrecovered revenue at risk",
  recovered_revenue_paise: "Evidence-backed revenue recovery",
  open_incidents: "Open incidents",
  complaint_count: "Complaints registered",
  server_error_rate_pct: "Server error rate",
  p50_ms: "Response P50 (ms)",
  copilot_samples: "Copilot requests observed",
  copilot_p95_ms: "Copilot response P95 (ms)",
};

function operationalValue(key, value) {
  if (value === null || value === undefined) return "Unavailable";
  if (key.endsWith("_paise")) return amount(value);
  if (key === "ai_cost_usd")
    return "USD " + new Intl.NumberFormat("en", { maximumFractionDigits: 6 }).format(value);
  if (key.endsWith("_seconds")) {
    if (value > 0 && value < 0.001) return "<0.001 s";
    return numberFormat.format(value) + " s";
  }
  if (key.endsWith("_pct")) return numberFormat.format(value) + "%";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  return typeof value === "number" ? numberFormat.format(value) : display(value);
}

function operationalMetrics(stats, keys) {
  return metrics(
    ...keys
      .filter((key) => Object.hasOwn(stats, key))
      .map((key) => metric(operationalMetricNames[key] || human(key), operationalValue(key, stats[key]))),
  );
}

function acknowledgeAlert(item) {
  return button("Acknowledge", () =>
    change({
      title: "Acknowledge alert",
      description: item.id + " · version " + item.version,
      execute: (reason) => post("/ops/alerts/" + segment(item.id) + "/ack", { reason }, item.version),
      message: "Alert acknowledged.",
    }),
  );
}

function alertAction(item) {
  if (matches(item.status, "open") && session.role === "ops") return acknowledgeAlert(item);
  if (matches(item.status, "ack") && item.successes === 3 && ["security", "finance"].includes(session.role)) {
    return button("Approve recovery", () =>
      change({
        title: "Approve recovery",
        description: item.id + " · three successful checks",
        execute: (reason) => post("/ops/alerts/" + segment(item.id) + "/resolve", { reason }, item.version),
        message: "Recovery approved.",
      }),
    );
  }
  return "—";
}

function operationsAudit(events) {
  const flows = [...new Set(events.flatMap((event) => event.flows || []))].sort();
  const filter = element(
    "select",
    {},
    element("option", { attributes: { value: "" } }, "All recent flows"),
    flows.map((flow) => element("option", { attributes: { value: flow } }, flow)),
  );
  const results = element("div");
  const renderRows = () => {
    const rows = events.filter((event) => !filter.value || event.flows?.includes(filter.value));
    results.replaceChildren(
      makeTable(
        ["Time", "Action", "Outcome", "Reference", "Linked flows"],
        rows.map((item) => [
          timestamp(item.recorded_at || item.created_at || item.at || item.occurred_at),
          human(item.action),
          human(item.result || item.outcome),
          display(item.correlation_id || item.correlation || item.id),
          display(item.flows?.join(" ")),
        ]),
        "No recent audit events match this view.",
        "Audit events",
      ),
    );
  };
  filter.addEventListener("change", renderRows);
  renderRows();
  return panel(
    "Audit trail",
    flows.length ? element("label", { className: "selector" }, "Filter by linked flow", filter) : null,
    results,
  );
}

function timingPanel(stats) {
  const rows = [
    ["Source event", "Usage to arrival", "event_arrival", "transactions"],
    ["Processing", "Queue entry to first assessment", "detection", "incidents"],
    ["Processing", "Assessment duration", "assessment", "batches"],
    ["Workflow", "Alarm correlation to incident association", "alarm_to_association", "incidents"],
    ["Workflow", "Association to cause confirmation", "association_to_confirm", "incidents"],
    ["Workflow", "Confirmation to verified recovery", "confirm_to_recovery", "incidents"],
    ["Workflow", "Alarm correlation to verified rollback", "alarm_to_rollback", "incidents"],
    ["Workflow", "Confirmation to reconciled customer credits", "confirm_to_relief", "incidents"],
  ];
  return panel(
    "Elapsed time",
    makeTable(
      ["Clock", "Interval", "Mean", "Observations"],
      rows.map(([clock, label, key, unit]) => {
        const field = "mean_" + key + (key === "assessment" ? "_ms" : "_seconds");
        const value = stats[field];
        const duration =
          key === "assessment" && value != null
            ? numberFormat.format(value) + " ms"
            : operationalValue(field, value);
        return [clock, label, duration, count(stats[key + "_samples"]) + " " + unit];
      }),
    ),
    element(
      "p",
      { className: "context" },
      "Source times come from synthetic records. Processing uses observed queue and assessment times. Workflow intervals use paired audit events in the current incident lifecycle.",
    ),
  );
}

async function systemHealth() {
  const data = await request("/ops");
  const stats = data.metrics || {};
  const audit = Array.isArray(data.audit) ? data.audit : data.audit?.items || [];
  const alerts = Array.isArray(data.alerts) ? data.alerts : data.alerts?.items || [];
  const dependencies = Array.isArray(data.dependencies) ? data.dependencies : [];
  return [
    heading(
      "System health",
      "Live measurements, operational alerts, and audit events for your role.",
      button("Refresh status", () => render()),
    ),
    Object.keys(stats).length
      ? panel(
          "Business indicators",
          operationalMetrics(stats, [
            "at_risk_revenue_paise",
            "recovered_revenue_paise",
            "outstanding_paise",
            "open_incidents",
            "complaint_count",
          ]),
        )
      : null,
    Object.hasOwn(stats, "detection_samples") ? timingPanel(stats) : null,
    Object.keys(stats).length
      ? panel(
          "Usage processing",
          operationalMetrics(stats, [
            "stream_pending",
            "stream_completed",
            "stream_held",
            "stream_lag_seconds",
            "stream_max_wait_seconds",
          ]),
          element(
            "p",
            { className: "context" },
            "Queue age is measured from accepted usage registration. Held batches require review.",
          ),
        )
      : null,
    Object.keys(stats).length
      ? panel(
          "API service and AI usage",
          operationalMetrics(stats, [
            "requests",
            "errors",
            "server_error_rate_pct",
            "p50_ms",
            "p95_ms",
            "copilot_samples",
            "copilot_p95_ms",
            "ai_requests",
            "ai_tokens",
            "ai_priced_attempts",
            "ai_cost_usd",
          ]),
          element(
            "p",
            { className: "context" },
            "API timing uses this process’s recent requests. AI request, token and cost totals cover cloud calls only. Local model health appears under Dependencies.",
          ),
        )
      : null,
    dependencies.length
      ? panel(
          "Dependencies",
          makeTable(
            ["Component", "Latest probe", "Observed"],
            dependencies.map((item) => [
              human(item.component),
              badge(item.last_state),
              timestamp(item.last_observed_at),
            ]),
            "No dependency observations.",
            "Dependency probes",
          ),
        )
      : null,
    panel(
      "Operational alerts",
      makeTable(
        [
          "Alert",
          "Component",
          "Priority",
          "Status",
          "Checks",
          "Local delivery",
          "Last update",
          "Next action",
        ],
        alerts.map((item) => [
          display(item.id),
          human(item.component),
          badge(item.severity || item.priority),
          badge(item.status),
          count(item.successes) + " / 3",
          item.delivered ? "Delivered" : "Pending",
          timestamp(item.changed_at || item.updated_at || item.created_at),
          alertAction(item),
        ]),
        "No operational alerts are visible.",
        "Operational alerts",
      ),
    ),
    operationsAudit(audit),
  ];
}

async function render() {
  const generation = ++renderGeneration;
  const route = readRoute();
  const allowed = permissions[session?.role] || [];
  let tab = route.tab || allowed[0]?.[0] || "restricted";
  if (!route.tab && session && allowed.length) {
    history.replaceState(null, "", "#" + tab);
  }
  refreshNav(tab);
  workspace.setAttribute("aria-busy", "true");
  workspace.replaceChildren(element("p", { role: "status" }, "Loading workspace…"));
  try {
    let page;
    if (!session) page = loginPage();
    else if (!allowed.some(([path]) => path === tab)) {
      if (tab === "restricted" && allowed.length) tab = allowed[0][0];
      else
        page = [heading("Access restricted", "Choose one of the workspaces available to your current role.")];
    }
    if (!page && tab === "incidents")
      page = route.key ? await incidentDetails(route.key, route.query) : await incidentList();
    if (!page && tab === "cases") page = await billReview(route.key);
    if (!page && tab === "approvals") page = await approvals();
    if (!page && tab === "ops") page = await systemHealth();
    if (generation === renderGeneration)
      workspace.replaceChildren(...(Array.isArray(page) ? page : [page]).filter(Boolean));
  } catch (error) {
    if (generation !== renderGeneration) return;
    if (error.status === 401) {
      session = null;
      return render();
    }
    workspace.replaceChildren(
      panel(
        "Workspace unavailable",
        element("p", { className: "notice error" }, error.message),
        button("Retry", render),
      ),
    );
  } finally {
    if (generation === renderGeneration) workspace.setAttribute("aria-busy", "false");
  }
}

window.addEventListener("hashchange", () => {
  render();
});
try {
  session = await request("/session");
} catch (error) {
  if (error.status !== 401) showNotice(error.message, true);
}
await render();
