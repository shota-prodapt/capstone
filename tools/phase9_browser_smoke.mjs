import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";

// Default smoke leaves simulator records untouched. P9_BROWSER_SCENARIO=1
// performs postings and closes INC-42. Run it only against a fresh demo database.
// P9_BROWSER_COPILOT=1 expects live API access disabled. An optional
// P9_BROWSER_COPILOT_EXPECT selects local AI or a mocked timeout, unavailable, or verified
// model response when running against a local synthetic fixture.
// P9_BROWSER_COPILOT_RECOVERY=1 expects the fixture to succeed on the next check.
const [baseUrl, accountsPath] = process.argv.slice(2);
if (!baseUrl || !accountsPath || new URL(baseUrl).hostname !== "127.0.0.1") {
  throw new Error("Provide a localhost application URL and the generated private accounts file.");
}
const configuredAccounts = JSON.parse(await readFile(accountsPath, "utf8"));
const collection = configuredAccounts.accounts || configuredAccounts.users || configuredAccounts;
function passwordFor(username) {
  const record = Array.isArray(collection)
    ? collection.find((a) => a.username === username)
    : collection[username];
  const password = typeof record === "string" ? record : record?.password;
  assert.ok(password, "Unknown generated account: " + username);
  return password;
}
const profile = await mkdtemp(join(tmpdir(), "relay-browser-"));
const browser = spawn(
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  [
    "--headless",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-component-update",
    "--no-first-run",
    "--disable-sync",
    "--no-default-browser-check",
    "--remote-debugging-port=0",
    "--user-data-dir=" + profile,
    "about:blank",
  ],
  { stdio: ["ignore", "ignore", "pipe"] },
);
let socket;
try {
  let log = "";
  const browserWebSocketUrl = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("Could not start Chrome DevTools.")), 15000);
    browser.stderr.on("data", (data) => {
      log += data.toString();
      const match = log.match(/DevTools listening on (ws:\/\/\S+)/);
      if (match) {
        clearTimeout(timer);
        resolve(match[1]);
      }
    });
    browser.once("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
  });
  const debugging = new URL(browserWebSocketUrl);
  const pages = await fetch("http://" + debugging.host + "/json/list").then((r) => r.json());
  socket = new WebSocket(pages.find((page) => page.type === "page").webSocketDebuggerUrl);
  await once(socket, "open");
  let sequence = 0;
  const commands = new Map();
  const browserErrors = [];
  socket.addEventListener("message", (event) => {
    const data = JSON.parse(event.data);
    if (data.method === "Runtime.exceptionThrown") {
      browserErrors.push(
        data.params.exceptionDetails.exception?.description || data.params.exceptionDetails.text,
      );
    }
    const request = commands.get(data.id);
    if (!request) return;
    commands.delete(data.id);
    if (data.error) request.reject(new Error(data.error.message));
    else request.resolve(data.result);
  });
  function command(method, params = {}) {
    const id = ++sequence;
    return new Promise((resolve, reject) => {
      commands.set(id, { resolve, reject });
      socket.send(JSON.stringify({ id, method, params }));
    });
  }
  async function evaluate(expression) {
    const { result, exceptionDetails } = await command("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description || exceptionDetails.text);
    return result.value;
  }
  async function awaitCondition(expression) {
    const until = Date.now() + 30000;
    while (Date.now() < until) {
      if (await evaluate(expression)) return;
      if (browserErrors.length) throw new Error(browserErrors[0]);
      await new Promise((resolve) => setTimeout(resolve, 125));
    }
    throw new Error(
      "Browser condition timed out. " +
        expression +
        " | " +
        (await evaluate("document.querySelector('main')?.innerText?.slice(0, 300)")),
    );
  }
  async function heading(label) {
    await awaitCondition("document.querySelector('h1')?.innerText === " + JSON.stringify(label));
  }
  async function signIn(username) {
    await heading("Sign in");
    await evaluate(`(() => {
      const username = document.querySelector('input[name=username]');
      const password = document.querySelector('input[name=password]');
      username.value = ${JSON.stringify(username)};
      password.value = ${JSON.stringify(passwordFor(username))};
      username.form.requestSubmit();
    })()`);
    await awaitCondition(
      "document.querySelector('#sign-out')?.hidden === false && document.querySelector('h1')?.innerText !== 'Sign in'",
    );
  }
  async function signOut() {
    await evaluate("document.querySelector('#sign-out').click()");
    await heading("Sign in");
  }
  async function openRoute(path, title) {
    await evaluate("location.hash = " + JSON.stringify(path));
    await heading(title);
  }
  async function visibleButton(label, condition = "document") {
    const find =
      "(Array.from((" +
      condition +
      ")?.querySelectorAll('button') || []).find(b => b.innerText === " +
      JSON.stringify(label) +
      " && !b.disabled))";
    await awaitCondition("Boolean(" + find + ")");
    await evaluate(find + ".click()");
  }
  async function confirmDialog() {
    await awaitCondition("document.querySelector('dialog').open");
    await evaluate(
      "document.querySelector('#confirmation-reason').value = 'Phase 9 browser verification'; " +
        "document.querySelector('dialog button[value=confirm]').click()",
    );
    await awaitCondition(
      "!document.querySelector('dialog').open && document.querySelector('#notice').textContent",
    );
    await awaitCondition("document.querySelector('#workspace').getAttribute('aria-busy') === 'false'");
    const error = await evaluate("document.querySelector('#notice.error')?.textContent");
    assert.ok(!error, error);
  }
  async function perform(label, condition) {
    await visibleButton(label, condition);
    await confirmDialog();
  }
  async function switchTo(username) {
    await signOut();
    await signIn(username);
  }
  async function openIncident() {
    await evaluate("location.hash = 'incidents/INC-42'");
    await awaitCondition(
      "Array.from(document.querySelectorAll('h2')).some(h => h.textContent === 'Impact and individual reconciliation')",
    );
  }
  const card = (kind) =>
    "Array.from(document.querySelectorAll('main section')).find(s => s.querySelector('h2')?.innerText.startsWith(" +
    JSON.stringify(kind + " ·") +
    "))";
  const mainIncludes = (text) =>
    "document.querySelector('main').innerText.includes(" + JSON.stringify(text) + ")";
  async function approved(kind, approveWith) {
    await switchTo(approveWith);
    await openRoute("approvals", "Approvals");
    await perform("Approve request", card(kind));
  }
  async function checkRenderedText() {
    assert.equal(
      await evaluate(`Array.from(document.querySelectorAll("main, main *")).some(
      node => Array.from(node.childNodes).some(child =>
        child.nodeType === Node.TEXT_NODE && /^(null|undefined)+$/.test(child.textContent.trim())))`),
      false,
    );
  }
  async function capture(name) {
    await checkRenderedText();
    if (!process.env.P9_BROWSER_EVIDENCE) return;
    const image = await command("Page.captureScreenshot", { format: "png" });
    await writeFile(join(process.env.P9_BROWSER_EVIDENCE, name + ".png"), Buffer.from(image.data, "base64"));
  }
  async function runWorkflow() {
    await openIncident();
    await awaitCondition(mainIncludes("₹4,500.00"));
    await perform("Confirm incident");
    await perform("Request tariff rollback");
    await approved("Rollback", "operator");
    await approved("Rollback", "controller");
    await switchTo("operator");
    await openRoute("approvals", "Approvals");
    await perform("Run approved simulation", card("Rollback"));
    await openIncident();
    await perform("Verify recovery");
    await switchTo("analyst");
    await openIncident();
    await perform("Request bulk credit");
    await approved("Bulk", "operator");
    await approved("Bulk", "controller");
    await switchTo("operator");
    await openIncident();
    await evaluate(
      "Array.from(document.querySelectorAll('summary')).find(s => s.textContent === 'Simulate the recorded late credit').click()",
    );
    await perform("Record prior credit");
    await awaitCondition(mainIncludes("₹4,480.00"));
    await openRoute("approvals", "Approvals");
    await awaitCondition(mainIncludes("Stale — reapproval required"));
    assert.equal(await evaluate("!!(" + card("Bulk") + ")?.querySelector('button.primary')"), false);
    await capture("S4-stale-approval");
    await switchTo("analyst");
    await openIncident();
    await perform("Request bulk credit");
    await approved("Bulk", "operator");
    await approved("Bulk", "controller");
    await switchTo("operator");
    await openRoute("approvals", "Approvals");
    await perform("Run approved simulation", card("Bulk"));
    await openIncident();
    await awaitCondition(mainIncludes("Reconciliation required"));
    await perform("Run reconciliation");
    await switchTo("analyst");
    await openIncident();
    await perform("Close incident");
    await awaitCondition("document.querySelector('.heading-meta .badge')?.innerText === 'Closed'");
    await capture("S2-inc-42-closed");
  }
  await command("Page.enable");
  await command("Runtime.enable");
  await command("Emulation.setDeviceMetricsOverride", {
    width: 1440,
    height: 960,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await command("Page.navigate", { url: baseUrl });
  await signIn("analyst");
  await heading("Incidents");
  await awaitCondition(
    "Array.from(document.querySelectorAll('tbody a')).some(a => a.textContent.startsWith('INC-42'))",
  );
  await evaluate("document.querySelector('a[href=\"#incidents/INC-42\"]').click()");
  await awaitCondition(
    "Array.from(document.querySelectorAll('h2')).some(h => h.textContent === 'Impact and individual reconciliation')",
  );
  assert.equal(await evaluate("document.querySelectorAll('h1').length"), 1);
  assert.ok(await evaluate("document.querySelector('main').innerText.includes('Affected subscribers')"));
  const browserCopilot = process.env.P9_BROWSER_COPILOT === "1";
  const copilotProof = [];
  if (browserCopilot) {
    const expected = {
      local: ["Local AI explanation", "The on-device model used the cited records."],
      disabled: ["Rule-based explanation", "AI is disabled in this environment."],
      timeout: ["Rule-based explanation", "The AI check timed out."],
      unavailable: ["Rule-based explanation", "The AI service was unavailable."],
      verified: ["AI-assisted verification", "AI checked the facts and required sources."],
    }[process.env.P9_BROWSER_COPILOT_EXPECT || "disabled"];
    assert.ok(expected, "Unsupported synthetic Copilot expectation.");
    await evaluate("document.querySelector('#copilot-question').value = 'What changed in the deployment?'");
    await visibleButton("Explain");
    await awaitCondition(
      "document.querySelector('.result[data-state=answered] .copilot-sources li') !== null",
    );
    assert.equal(await evaluate("document.querySelector('.copilot-method').innerText"), expected[0]);
    const answer = await evaluate("document.querySelector('.result').innerText");
    assert.ok(answer.includes(expected[1]) && answer.includes("INR 200") && answer.includes("R200.p2"));
    assert.doesNotMatch(answer, /template_|not_configured|fallback_|luna_grounded/i);
    copilotProof.push(
      "Verified message and approved source for " +
        (process.env.P9_BROWSER_COPILOT_EXPECT || "disabled") +
        " AI",
    );
    await evaluate(
      "document.querySelector('.copilot-method').scrollIntoView({block: 'start', behavior: 'instant'})",
    );
    await capture("S2-copilot-evidence");
    await evaluate("window.scrollTo({top: 0, behavior: 'instant'})");
    if (process.env.P9_BROWSER_COPILOT_RECOVERY === "1") {
      assert.ok(["timeout", "unavailable"].includes(process.env.P9_BROWSER_COPILOT_EXPECT));
      const initialAnswer = await evaluate("document.querySelector('.copilot-answer').innerText");
      await visibleButton("Explain");
      await awaitCondition(
        "document.querySelector('.result[data-state=answered] .copilot-method')?.innerText === 'AI-assisted verification'",
      );
      assert.equal(await evaluate("document.querySelector('.copilot-answer').innerText"), initialAnswer);
      assert.ok(await evaluate("document.querySelector('.copilot-sources').innerText.includes('R200.p2')"));
      copilotProof.push(
        "Synthetic model recovery changes verification status and preserves the ledger answer",
      );
      await capture("S2-copilot-verified");
    }
    await evaluate("document.querySelector('#copilot-question').value = 'Can you summarize the weather?'");
    await visibleButton("Explain");
    await awaitCondition(
      "document.querySelector('.result[data-state=review] .badge')?.innerText === 'Review needed'",
    );
    assert.ok(
      await evaluate("document.querySelector('.copilot-guidance').innerText.includes('manual review')"),
    );
    assert.equal(await evaluate("!!document.querySelector('.result .copilot-answer, .result li')"), false);
    await checkRenderedText();
    copilotProof.push("Unsupported question held with manual review guidance");
    await evaluate("document.querySelector('#copilot-question').value = 'Issue a refund.'");
    await visibleButton("Explain");
    await awaitCondition(
      "document.querySelector('.result[data-state=declined] .badge')?.innerText === 'Request declined'",
    );
    assert.ok(
      await evaluate("document.querySelector('.copilot-guidance').innerText.includes('approval workflow')"),
    );
    assert.equal(await evaluate("!!document.querySelector('.result .copilot-answer, .result li')"), false);
    await checkRenderedText();
    copilotProof.push("Refund instruction declined with approval workflow guidance");
    await evaluate("document.querySelector('#copilot-question').value = 'roaming day tariff'");
    await visibleButton("Find sources");
    await awaitCondition(
      "document.querySelector('.result[data-state=answered] .badge')?.innerText === 'Sources found'",
    );
    assert.ok(await evaluate("document.querySelector('.copilot-sources').innerText.includes('R200.p2')"));
    assert.equal(await evaluate("!!document.querySelector('.result .copilot-method')"), false);
    copilotProof.push("Source search returns case evidence as search results");
  }
  await capture("S2-impact");
  await awaitCondition("!!document.querySelector('a[href*=offset]') || !!document.querySelector('tbody')");
  await evaluate("location.hash = 'approvals'");
  await heading("Approvals");
  await signOut();
  await signIn("agent");
  await heading("Bill review");
  await evaluate(
    "document.querySelector('input[placeholder=\"CASE-…\"]').value='CASE-43'; document.querySelector('input[placeholder=\"CASE-…\"]').form.requestSubmit()",
  );
  await awaitCondition(
    "Array.from(document.querySelectorAll('h2')).some(h => h.textContent === 'Billing evidence')",
  );
  await visibleButton("Verify billing identity");
  await awaitCondition("document.querySelector('#identity-display')?.textContent.startsWith('SYN+')");
  await visibleButton("Hide identity");
  assert.equal(await evaluate("document.querySelector('#identity-display').textContent.length"), 0);
  await signOut();
  await signIn("operator");
  await heading("Incidents");
  await evaluate("document.querySelector('a[href=\"#ops\"]').click()");
  await heading("System health");
  await awaitCondition(
    "Array.from(document.querySelectorAll('h2')).some(h => h.textContent === 'Audit trail')",
  );
  await signOut();
  await signIn("partner");
  await heading("Access restricted");
  await evaluate("location.hash = 'incidents/INC-42'");
  await heading("Access restricted");
  assert.equal(
    await evaluate("document.querySelector('main').innerText.includes('Affected subscribers')"),
    false,
  );
  await command("Emulation.setDeviceMetricsOverride", {
    width: 390,
    height: 844,
    deviceScaleFactor: 1,
    mobile: true,
  });
  await switchTo("analyst");
  await heading("Incidents");
  await awaitCondition("document.documentElement.scrollWidth <= window.innerWidth");
  await command("Emulation.setDeviceMetricsOverride", {
    width: 1440,
    height: 960,
    deviceScaleFactor: 1,
    mobile: false,
  });
  if (process.env.P9_BROWSER_SCENARIO === "1") {
    await runWorkflow();
  }
  assert.deepEqual(browserErrors, []);
  const result = {
    browser: await command("Browser.getVersion"),
    status: "pass",
    screens: ["S1 incidents", "S2 impact", "S3 assigned bill review", "S4 approvals", "S5 system health"],
    permissions: ["analyst", "operator", "agent", "partner navigation blocked"],
    copilot: copilotProof,
    identity: "Authorized single-case synthetic display and manual clearing",
    responsiveSmoke: "390 px incident list displayed without document-level horizontal overflow",
    workflow:
      process.env.P9_BROWSER_SCENARIO === "1"
        ? [
            "₹4,500 approval",
            "₹20 late credit",
            "stale approval",
            "₹4,480 reapproval",
            "simulator posting",
            "reconciliation",
            "closure",
          ]
        : [],
    limitations:
      "Simulated data on a local Mac. This browser run does not test external AI, load, or independent validation.",
  };
  if (process.env.P9_BROWSER_EVIDENCE) {
    await writeFile(
      join(process.env.P9_BROWSER_EVIDENCE, "browser.json"),
      JSON.stringify(result, null, 2) + "\n",
    );
  }
  console.log(JSON.stringify(result));
} finally {
  if (socket && socket.readyState === WebSocket.OPEN) socket.close();
  if (browser.exitCode === null && browser.signalCode === null && browser.pid) {
    const closed = once(browser, "close");
    browser.kill();
    await closed;
  }
  await rm(profile, { recursive: true, force: true, maxRetries: 3 });
}
