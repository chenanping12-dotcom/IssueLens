// 零依赖无头浏览器回归：通过 Chrome DevTools Protocol 直接驱动本机 Edge/Chrome。
// 覆盖 live 首次焦点、重新检索 loading 清理与超时重试、响应体永不结束的超时、
// 非回环 hostname 的 /health 头到但 body 挂起的超时与重试、复核完成后改判/清空
// 重置确认摘要、来源分级（合成/自定义/未知 fail closed）、低置信中性展示文案、
// 静态完整性 global-error 持久阻断、empty 与 low-confidence 保持未知、
// aria-invalid 与 320px 无横向溢出。
// 由 tests/test_workbench.py 在存在 Node.js 与 Chromium/Edge 时调用。

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const webDir = process.env.ISSUELENS_WEB_DIR
  || path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "issuelens", "resources", "web");
let assertions = 0;

function check(condition, message) {
  assertions += 1;
  assert.ok(condition, message);
}

function checkEqual(actual, expected, message) {
  assertions += 1;
  assert.deepStrictEqual(actual, expected, message);
}

function findBrowser() {
  const fromEnv = process.env.ISSUELENS_BROWSER_PATH;
  if (fromEnv && fs.existsSync(fromEnv)) {
    return fromEnv;
  }
  const candidates = [];
  if (process.platform === "win32") {
    candidates.push(
      "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
      "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
      "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
      "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
    );
  } else if (process.platform === "darwin") {
    candidates.push(
      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
      "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    );
  } else {
    candidates.push(
      "/usr/bin/google-chrome",
      "/usr/bin/google-chrome-stable",
      "/usr/bin/chromium",
      "/usr/bin/chromium-browser",
    );
  }
  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  const pathDirs = (process.env.PATH || "").split(path.delimiter);
  const names = process.platform === "win32"
    ? ["msedge.exe", "chrome.exe"]
    : ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "msedge"];
  for (const directory of pathDirs) {
    for (const name of names) {
      const candidate = path.join(directory, name);
      if (fs.existsSync(candidate)) {
        return candidate;
      }
    }
  }
  return "";
}

const browserPath = findBrowser();
if (!browserPath || typeof WebSocket === "undefined") {
  console.log("workbench browser tests skipped (no browser or WebSocket support)");
  process.exit(0);
}

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const MIME_TYPES = Object.freeze({
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
});

function readStaticAsset(relative) {
  return fs.readFileSync(path.join(webDir, relative));
}

function serveStatic(req, res, { tamperBundle = false } = {}) {
  const parsed = new URL(req.url, "http://127.0.0.1");
  let pathname = decodeURIComponent(parsed.pathname);
  if (pathname === "/") {
    pathname = "/index.html";
  }
  const relative = pathname.replace(/^\/+/, "");
  if (!relative || relative.includes("..") || path.isAbsolute(relative)) {
    res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
    res.end("not found");
    return false;
  }
  const target = path.join(webDir, relative);
  if (!target.startsWith(path.resolve(webDir) + path.sep) && target !== path.resolve(webDir)) {
    res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
    res.end("not found");
    return false;
  }
  if (!fs.existsSync(target) || !fs.statSync(target).isFile()) {
    res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
    res.end("not found");
    return false;
  }
  let body = fs.readFileSync(target);
  if (tamperBundle && relative === "data/demo_bundle.json") {
    body = Buffer.concat([body, Buffer.from(" ")]);
  }
  res.writeHead(200, {
    "Content-Type": MIME_TYPES[path.extname(relative)] || "application/octet-stream",
    "Content-Length": String(body.length),
    "Cache-Control": "no-store",
  });
  res.end(body);
  return true;
}

async function startServer(handler, host = "127.0.0.1", urlHost = host) {
  const server = http.createServer((req, res) => {
    try {
      handler(req, res);
    } catch (error) {
      res.writeHead(500, { "Content-Type": "text/plain; charset=utf-8" });
      res.end("server error");
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, host, resolve);
  });
  const { port } = server.address();
  return {
    url: `http://${urlHost}:${port}`,
    close: () => new Promise((resolve) => {
      if (typeof server.closeAllConnections === "function") {
        server.closeAllConnections();
      }
      server.close(() => resolve());
    }),
  };
}

function makeSearchPayload(status, results = [], emptyReason = null) {
  return JSON.stringify({
    status,
    low_confidence: status === "low_confidence",
    empty_reason: emptyReason,
    retriever: "stage2",
    retrieval_version: "test",
    retrieval_sha256: "test",
    candidate_sha256: "test",
    cutoff_utc: "2021-07-01T00:00:00Z",
    candidate_count: 10,
    top_k: 3,
    results,
  });
}

let liveMode = "ok";
const SYNTHETIC_PROVENANCE = {
  data_origin: "synthetic_fixture",
  synthetic: true,
  public_demo_eligible: true,
};
const CUSTOM_PROVENANCE = {
  data_origin: "custom_corpus",
  synthetic: false,
  public_demo_eligible: false,
};
// 字段矛盾时必须 fail closed 为 unknown，不能显示合成标识。
const CONTRADICTORY_PROVENANCE = {
  data_origin: "synthetic_fixture",
  synthetic: false,
  public_demo_eligible: false,
};
let liveProvenance = SYNTHETIC_PROVENANCE;

const liveServer = await startServer(async (req, res) => {
  const parsed = new URL(req.url, "http://127.0.0.1");
  const pathname = parsed.pathname;
  if (req.method === "GET" && pathname === "/health") {
    res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify({
      status: "ok",
      service: "issuelens-query",
      ...liveProvenance,
    }));
    return;
  }
  if (req.method === "GET" && pathname === "/ready") {
    res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify({
      status: "ready",
      ready: true,
      service: "issuelens-query",
      ...liveProvenance,
    }));
    return;
  }
  if (req.method === "POST" && pathname === "/search") {
    let size = 0;
    const chunks = [];
    req.on("data", (chunk) => { size += chunk.length; chunks.push(chunk); });
    await new Promise((resolve) => req.on("end", resolve));
    if (liveMode === "hang-search") {
      // 响应头与部分 body 已到达，但响应体永不结束：客户端超时必须覆盖 json() 解析。
      res.writeHead(200, {
        "Content-Type": "application/json",
        "Content-Length": "100000",
        "Cache-Control": "no-store",
      });
      res.write('{"status":"ok","results":[');
      return;
    }
    if (liveMode === "ok") {
      const payload = makeSearchPayload("ok", [{
        rank: 1,
        id: "900003",
        score: 0.42,
        evidence: {
          title: "ERR_PROXY_114 after reconnect",
          snippet: "Proxy error ERR_PROXY_114 shown when reconnecting.",
        },
      }]);
      res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
      res.end(payload);
      return;
    }
    if (liveMode === "empty") {
      res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
      res.end(makeSearchPayload("empty", [], "no_matching_terms"));
      return;
    }
    res.writeHead(500, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "internal" }));
    return;
  }
  if (req.method === "GET") {
    serveStatic(req, res);
    return;
  }
  res.writeHead(405, { "Content-Type": "text/plain; charset=utf-8" });
  res.end("method not allowed");
});

const staticServer = await startServer((req, res) => {
  if (req.method !== "GET") {
    res.writeHead(405, { "Content-Type": "text/plain; charset=utf-8" });
    res.end("method not allowed");
    return;
  }
  serveStatic(req, res);
});

const tamperedServer = await startServer((req, res) => {
  if (req.method !== "GET") {
    res.writeHead(405, { "Content-Type": "text/plain; charset=utf-8" });
    res.end("method not allowed");
    return;
  }
  serveStatic(req, res, { tamperBundle: true });
});

// 非回环 hostname（浏览器经 --host-resolver-rules 解析到本机测试服务）：
// 初始 /health 发送 200 响应头与部分 body 后永不结束，验证真实浏览器 fetch/AbortSignal
// 全生命周期超时、明确提示与重试恢复（恢复后以自定义来源服务 live 检索）。
let probeHealthMode = "hang";
let probeHealthRequests = 0;
let probeSearchRequests = 0;
const probeServer = await startServer(async (req, res) => {
  const parsed = new URL(req.url, "http://127.0.0.1");
  const pathname = parsed.pathname;
  if (req.method === "GET" && pathname === "/health") {
    probeHealthRequests += 1;
    if (probeHealthMode === "hang") {
      res.writeHead(200, {
        "Content-Type": "application/json",
        "Content-Length": "100000",
        "Cache-Control": "no-store",
      });
      res.write('{"service":"issuelens-query","status":"');
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify({
      status: "ok",
      service: "issuelens-query",
      ...CUSTOM_PROVENANCE,
    }));
    return;
  }
  if (req.method === "GET" && pathname === "/ready") {
    res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(JSON.stringify({
      status: "ready",
      ready: true,
      service: "issuelens-query",
      ...CUSTOM_PROVENANCE,
    }));
    return;
  }
  if (req.method === "POST" && pathname === "/search") {
    probeSearchRequests += 1;
    let size = 0;
    for await (const chunk of req) {
      size += chunk.length;
    }
    res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "no-store" });
    res.end(makeSearchPayload("ok", [{
      rank: 1,
      id: "900003",
      score: 0.4,
      evidence: {
        title: "Retry recovered query",
        snippet: "Recovered after timeout.",
      },
    }]));
    return;
  }
  if (req.method === "GET") {
    serveStatic(req, res);
    return;
  }
  res.writeHead(405, { "Content-Type": "text/plain; charset=utf-8" });
  res.end("method not allowed");
}, "127.0.0.1", "issuelens-probe.test");

class CdpSession {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.nextId = 0;
    this.pending = new Map();
    this.ws = null;
  }

  async open() {
    this.ws = new WebSocket(this.wsUrl);
    await new Promise((resolve, reject) => {
      this.ws.addEventListener("open", resolve, { once: true });
      this.ws.addEventListener("error", () => reject(new Error("CDP websocket failed")), { once: true });
    });
    this.ws.addEventListener("message", (event) => {
      let message;
      try {
        message = JSON.parse(String(event.data));
      } catch (error) {
        return;
      }
      if (!message.id || !this.pending.has(message.id)) {
        return;
      }
      const { resolve, reject } = this.pending.get(message.id);
      this.pending.delete(message.id);
      if (message.error) {
        reject(new Error(`CDP error ${message.error.code}: ${message.error.message}`));
      } else {
        resolve(message.result);
      }
    });
  }

  send(method, params = {}) {
    const id = ++this.nextId;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const result = await this.send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (result.exceptionDetails) {
      const description = result.exceptionDetails.exception?.description
        || result.exceptionDetails.text
        || "evaluation failed";
      throw new Error(description);
    }
    return result.result.value;
  }

  async waitFor(expression, timeoutMs, label) {
    const started = Date.now();
    let lastError = "";
    while (Date.now() - started < timeoutMs) {
      try {
        const value = await this.evaluate(expression);
        if (value) {
          return value;
        }
      } catch (error) {
        lastError = error.message;
      }
      await delay(80);
    }
    throw new Error(`Timed out waiting for ${label}: ${expression}${lastError ? ` (${lastError})` : ""}`);
  }

  async navigate(url, waitExpression, label, timeoutMs = 8000) {
    await this.send("Page.navigate", { url });
    await this.waitFor(
      `document.readyState === "complete" && Boolean(${waitExpression})`,
      timeoutMs,
      label,
    );
  }

  async click(selector) {
    const clicked = await this.evaluate(`(() => {
      const element = document.querySelector(${JSON.stringify(selector)});
      if (!element) return false;
      element.click();
      return true;
    })()`);
    check(clicked, `click selector ${selector}`);
  }

  async fill(selector, value) {
    const result = await this.evaluate(`(() => {
      const element = document.querySelector(${JSON.stringify(selector)});
      if (!element) return null;
      element.value = ${JSON.stringify(value)};
      element.dispatchEvent(new Event("input", { bubbles: true }));
      return element.value;
    })()`);
    checkEqual(result, value, `fill selector ${selector}`);
  }

  close() {
    if (this.ws) {
      this.ws.close();
    }
  }
}

let browserProcess = null;
let profileDir = "";
let session = null;

async function launchBrowser() {
  profileDir = fs.mkdtempSync(path.join(os.tmpdir(), "issuelens-browser-"));
  const args = [
    "--headless=new",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--no-proxy-server",
    "--host-resolver-rules=MAP issuelens-probe.test 127.0.0.1",
    "--remote-debugging-port=0",
    `--user-data-dir=${profileDir}`,
    "about:blank",
  ];
  browserProcess = spawn(browserPath, args, { stdio: "ignore", windowsHide: true });
  const portFile = path.join(profileDir, "DevToolsActivePort");
  const started = Date.now();
  let devtoolsPort = "";
  while (Date.now() - started < 12000) {
    if (fs.existsSync(portFile)) {
      const text = fs.readFileSync(portFile, "utf8").trim().split(/\r?\n/);
      if (text[0]) {
        devtoolsPort = text[0];
        break;
      }
    }
    if (browserProcess.exitCode !== null) {
      throw new Error(`browser exited early with code ${browserProcess.exitCode}`);
    }
    await delay(80);
  }
  if (!devtoolsPort) {
    throw new Error("browser DevTools port was not ready");
  }
  let target = null;
  const targetStarted = Date.now();
  while (!target && Date.now() - targetStarted < 8000) {
    const response = await fetch(`http://127.0.0.1:${devtoolsPort}/json/list`);
    const targets = await response.json();
    target = targets.find((item) => item.type === "page" && item.webSocketDebuggerUrl);
    if (!target) {
      await delay(100);
    }
  }
  if (!target) {
    throw new Error("browser page target was not found");
  }
  session = new CdpSession(target.webSocketDebuggerUrl);
  await session.open();
  await session.send("Page.enable");
  await session.send("Runtime.enable");
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: 900,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false,
  });
}

async function cleanup() {
  try {
    if (session) {
      session.close();
    }
  } catch (error) {
    // 忽略清理错误。
  }
  if (browserProcess && browserProcess.exitCode === null) {
    browserProcess.kill();
    await Promise.race([
      new Promise((resolve) => browserProcess.once("exit", resolve)),
      delay(3000),
    ]);
  }
  if (profileDir) {
    for (let attempt = 0; attempt < 5; attempt += 1) {
      try {
        fs.rmSync(profileDir, { recursive: true, force: true });
        break;
      } catch (error) {
        await delay(200);
      }
    }
  }
  await Promise.all([liveServer.close(), staticServer.close(), tamperedServer.close(), probeServer.close()]);
}

const liveViewport = 900;

try {
  await launchBrowser();

  // 1. live 首次加载：焦点在表单首个输入控件，空结果标题不抢焦点。
  await session.navigate(`${liveServer.url}/`, `document.querySelector("#live-panel:not([hidden])")`, "live panel");
  const initialFocus = await session.waitFor(
    `document.activeElement && document.activeElement.id === "query-title" ? document.activeElement.id : ""`,
    3000,
    "initial live focus",
  );
  checkEqual(initialFocus, "query-title", "live initial focus is first input");
  checkEqual(
    await session.evaluate(`document.querySelector("#results-heading") === document.activeElement`),
    false,
    "live initial focus is not empty result heading",
  );
  await session.waitFor(
    `document.querySelector("#runtime-badge").dataset.origin === "synthetic_fixture"`,
    3000,
    "live synthetic provenance badge",
  );
  const syntheticSourceState = await session.evaluate(`(() => ({
    badge: document.querySelector("#runtime-badge").textContent,
    origin: document.querySelector("#runtime-badge").dataset.origin,
    description: document.querySelector("#source-description").textContent,
  }))()`);
  check(syntheticSourceState.badge.includes("合成"), "canonical synthetic live badge says synthetic");
  checkEqual(syntheticSourceState.origin, "synthetic_fixture", "canonical synthetic origin recorded");
  check(syntheticSourceState.description.includes("canonical 合成夹具"), "canonical synthetic source description");

  // 2. 正常检索 -> 复核默认不选/完成后改判与清空，再次检索进入 body 卡住的 loading。
  await session.fill("#query-title", "ERR_PROXY_114");
  await session.click("#search-submit");
  await session.waitFor(
    `document.querySelector("#result-summary:not([hidden])") && document.querySelectorAll("#matches .match").length === 1`,
    5000,
    "live ok result",
  );
  checkEqual(await session.evaluate(`document.querySelector("#review-panel").hidden`), false, "ok live shows review panel");
  checkEqual(await session.evaluate(`document.querySelectorAll("#matches input[type=radio]:checked").length`), 0, "review defaults unchecked");
  checkEqual(await session.evaluate(`document.querySelector("#complete-review").disabled`), true, "complete disabled before selection");
  checkEqual(await session.evaluate(`document.querySelectorAll("#restart-review").length`), 0, "review has no duplicate restart button");
  await session.click("#matches input[type=radio][value='duplicate']");
  checkEqual(await session.evaluate(`document.querySelector("#complete-review").disabled`), false, "complete enabled after selection");
  await session.click("#complete-review");
  await session.waitFor(`!document.querySelector("#review-confirmation").hidden`, 2000, "review confirmation");
  const firstConfirmation = await session.evaluate(`(() => ({
    confirmation: document.querySelector("#review-confirmation").textContent,
    summary: document.querySelector("#review-summary").textContent,
    hidden: document.querySelector("#review-confirmation").hidden,
  }))()`);
  check(firstConfirmation.confirmation.includes("重复 1"), "first confirmation has duplicate count");
  check(firstConfirmation.summary.includes("重复 1"), "first summary has duplicate count");
  checkEqual(firstConfirmation.hidden, false, "first confirmation visible");

  // 完成后改判：确认摘要必须立即隐藏/清空，摘要计数同步重算，不得残留旧确认。
  await session.click("#matches input[type=radio][value='similar']");
  let changedReview = await session.evaluate(`(() => ({
    confirmationHidden: document.querySelector("#review-confirmation").hidden,
    confirmationText: document.querySelector("#review-confirmation").textContent,
    summary: document.querySelector("#review-summary").textContent,
    completeDisabled: document.querySelector("#complete-review").disabled,
  }))()`);
  checkEqual(changedReview.confirmationHidden, true, "verdict change hides stale confirmation");
  checkEqual(changedReview.confirmationText, "", "verdict change clears stale confirmation text");
  check(changedReview.summary.includes("相似 1") && changedReview.summary.includes("重复 0"), "verdict change recalculates summary");
  checkEqual(changedReview.completeDisabled, false, "verdict change keeps complete enabled with selection");

  await session.click("#matches input[type=radio][value='unknown']");
  changedReview = await session.evaluate(`(() => ({
    confirmationHidden: document.querySelector("#review-confirmation").hidden,
    confirmationText: document.querySelector("#review-confirmation").textContent,
    summary: document.querySelector("#review-summary").textContent,
  }))()`);
  checkEqual(changedReview.confirmationHidden, true, "second verdict change keeps confirmation hidden");
  checkEqual(changedReview.confirmationText, "", "second verdict change keeps confirmation empty");
  check(changedReview.summary.includes("未知 1") && changedReview.summary.includes("相似 0"), "second verdict change recalculates summary");
  await session.click("#complete-review");
  await session.waitFor(`!document.querySelector("#review-confirmation").hidden`, 2000, "review confirmation after change");
  const secondConfirmation = await session.evaluate(`document.querySelector("#review-confirmation").textContent`);
  check(secondConfirmation.includes("未知 1") && secondConfirmation.includes("相似 0"), "re-completed confirmation derives new counts only");
  check(!secondConfirmation.includes("重复 1"), "re-completed confirmation has no stale duplicate count");

  await session.click("#matches input[type=radio][value='irrelevant']");
  checkEqual(await session.evaluate(`document.querySelector("#review-confirmation").hidden`), true, "third verdict change resets confirmation");
  await session.click("#complete-review");
  await session.click("#live-reset");
  const clearedReview = await session.evaluate(`(() => ({
    confirmationHidden: document.querySelector("#review-confirmation").hidden,
    confirmationText: document.querySelector("#review-confirmation").textContent,
    reviewHidden: document.querySelector("#review-panel").hidden,
    completeDisabled: document.querySelector("#complete-review").disabled,
    summaryText: document.querySelector("#review-summary").textContent,
    resultHidden: document.querySelector("#result-summary").hidden,
    matches: document.querySelectorAll("#matches .match").length,
    titleValue: document.querySelector("#query-title").value,
    checkedRadios: document.querySelectorAll("#matches input[type=radio]:checked").length,
  }))()`);
  checkEqual(clearedReview.confirmationHidden, true, "clear hides review confirmation");
  checkEqual(clearedReview.confirmationText, "", "clear wipes confirmation text");
  checkEqual(clearedReview.reviewHidden, true, "clear hides review panel");
  checkEqual(clearedReview.completeDisabled, true, "clear disables complete button");
  checkEqual(clearedReview.summaryText, "尚未做出复核选择。", "clear resets review summary");
  checkEqual(clearedReview.resultHidden, true, "clear hides result summary");
  checkEqual(clearedReview.matches, 0, "clear removes matches and radios");
  checkEqual(clearedReview.titleValue, "", "clear empties query title");
  checkEqual(clearedReview.checkedRadios, 0, "clear resets checked verdicts");

  liveMode = "hang-search";
  await session.fill("#query-title", "second query while old result exists");
  await session.click("#search-submit");
  await delay(150);
  const loadingState = await session.evaluate(`(() => {
    const prompt = document.querySelector("#empty-prompt");
    const review = document.querySelector("#review-panel");
    const rect = prompt.getBoundingClientRect();
    return {
      busy: document.querySelector("#results-region").getAttribute("aria-busy"),
      submitDisabled: document.querySelector("#search-submit").disabled,
      resetDisabled: document.querySelector("#live-reset").disabled,
      matches: document.querySelectorAll("#matches .match").length,
      summaryHidden: document.querySelector("#result-summary").hidden,
      reviewHidden: review.hidden,
      nextStepsHidden: document.querySelector("#next-steps").hidden,
      promptHidden: prompt.hidden,
      promptText: prompt.textContent,
      promptVisible: rect.top >= 0 && rect.bottom <= window.innerHeight + 1,
      activeId: document.activeElement ? document.activeElement.id : "",
    };
  })()`);
  checkEqual(loadingState.busy, "true", "loading sets aria-busy");
  checkEqual(loadingState.submitDisabled, true, "loading disables submit");
  checkEqual(loadingState.resetDisabled, true, "loading disables reset");
  checkEqual(loadingState.matches, 0, "loading clears old matches");
  checkEqual(loadingState.summaryHidden, true, "loading hides old summary");
  checkEqual(loadingState.reviewHidden, true, "loading hides old review panel");
  checkEqual(loadingState.nextStepsHidden, true, "loading hides old next steps");
  checkEqual(loadingState.promptHidden, false, "loading prompt visible");
  checkEqual(loadingState.promptText, "正在查找相似工单…", "loading prompt text");
  check(loadingState.promptVisible, "loading prompt is in viewport");
  checkEqual(loadingState.activeId, "results-heading", "loading focuses results heading");

  // 3. timeout-json-hang：响应头已到但 body 永不结束，12s 后必须显示超时错误并允许重试。
  await session.waitFor(
    `!document.querySelector("#result-summary").hidden && document.querySelector('#next-step-actions button[data-action="retry"]')`,
    16000,
    "timeout error with retry",
  );
  const timeoutState = await session.evaluate(`(() => ({
    busy: document.querySelector("#results-region").getAttribute("aria-busy"),
    submitDisabled: document.querySelector("#search-submit").disabled,
    resetDisabled: document.querySelector("#live-reset").disabled,
    summary: document.querySelector("#result-summary").innerText,
    matches: document.querySelectorAll("#matches .match").length,
    reviewHidden: document.querySelector("#review-panel").hidden,
    retryCount: document.querySelectorAll('#next-step-actions button[data-action="retry"]').length,
    staticRequested: performance.getEntriesByType("resource").some((entry) => entry.name.includes("demo_bundle") || entry.name.includes("manifest")),
    staticLoadedInText: document.body.innerText.includes("错误码匹配") || document.body.innerText.includes("同义改写"),
  }))()`);
  checkEqual(timeoutState.busy, "false", "timeout clears busy");
  checkEqual(timeoutState.submitDisabled, false, "timeout re-enables submit");
  checkEqual(timeoutState.resetDisabled, false, "timeout re-enables reset");
  check(timeoutState.summary.includes("超时"), "timeout copy shown");
  check(timeoutState.summary.includes("本机检索服务响应超时"), "timeout copy explicit");
  checkEqual(timeoutState.matches, 0, "timeout has no old matches");
  checkEqual(timeoutState.reviewHidden, true, "timeout hides review panel");
  checkEqual(timeoutState.retryCount, 1, "timeout provides single retry CTA");
  checkEqual(timeoutState.staticRequested, false, "live page never requests static bundle/manifest");
  checkEqual(timeoutState.staticLoadedInText, false, "live failure never renders static demo labels");

  // 4. 超时后点击重试，服务恢复后界面回到可用结果且复核仍默认不选。
  liveMode = "ok";
  await session.click('#next-step-actions button[data-action="retry"]');
  await session.waitFor(
    `!document.querySelector("#result-summary").hidden && document.querySelectorAll("#matches .match").length === 1`,
    5000,
    "retry ok result",
  );
  checkEqual(await session.evaluate(`document.querySelector("#review-panel").hidden`), false, "retry restores review panel");
  checkEqual(await session.evaluate(`document.querySelectorAll("#matches input[type=radio]:checked").length`), 0, "retry review still unchecked");
  checkEqual(await session.evaluate(`document.querySelector("#complete-review").disabled`), true, "retry complete still disabled");
  checkEqual(
    await session.evaluate(`document.querySelectorAll('#next-step-actions button[data-action="retry"]').length`),
    0,
    "successful retry removes timeout retry CTA",
  );
  checkEqual(
    await session.evaluate(`document.querySelectorAll('#next-step-actions button[data-action="focus-description"]').length`),
    1,
    "successful retry shows normal next steps",
  );
  checkEqual(await session.evaluate(`document.querySelector("#result-summary").innerText.includes("超时")`), false, "successful retry replaces timeout summary");

  // 5. 表单校验设置 aria-invalid 并聚焦，输入后清除；不产生额外 live region 文案重复。
  await session.fill("#query-title", "");
  await session.click("#search-submit");
  await session.waitFor(`!document.querySelector("#form-error").hidden`, 2000, "validation error");
  const validationState = await session.evaluate(`(() => ({
    errorText: document.querySelector("#form-error").textContent,
    invalid: document.querySelector("#query-title").getAttribute("aria-invalid"),
    activeId: document.activeElement.id,
  }))()`);
  check(validationState.errorText.includes("请先填写标题"), "validation message Chinese");
  checkEqual(validationState.invalid, "true", "empty title sets aria-invalid");
  checkEqual(validationState.activeId, "query-title", "validation focuses title");
  await session.fill("#query-title", "valid title");
  checkEqual(await session.evaluate(`document.querySelector("#query-title").hasAttribute("aria-invalid")`), false, "input clears aria-invalid");
  checkEqual(await session.evaluate(`document.querySelector("#form-error").hidden`), true, "input clears form error");

  // 5b. live 来源分级 UI：自定义语料不显示合成标识，矛盾来源 fail closed 为未知。
  liveProvenance = CUSTOM_PROVENANCE;
  await session.navigate(`${liveServer.url}/?mode=live`, `document.querySelector("#live-panel:not([hidden])")`, "custom live panel");
  await session.waitFor(`document.querySelector("#runtime-badge").dataset.origin === "custom_corpus"`, 3000, "custom provenance");
  const customSource = await session.evaluate(`(() => ({
    badge: document.querySelector("#runtime-badge").textContent,
    origin: document.querySelector("#runtime-badge").dataset.origin,
    description: document.querySelector("#source-description").textContent,
    liveHidden: document.querySelector("#live-panel").hidden,
    staticHidden: document.querySelector("#static-panel").hidden,
  }))()`);
  check(customSource.badge.includes("自定义"), "custom live badge identifies custom corpus");
  check(!customSource.badge.includes("合成"), "custom live badge has no synthetic label");
  check(!customSource.description.includes("合成"), "custom source description has no synthetic claim");
  checkEqual(customSource.origin, "custom_corpus", "custom origin recorded on badge");
  checkEqual(customSource.liveHidden, false, "custom live keeps live panel");
  checkEqual(customSource.staticHidden, true, "custom live hides static panel");
  await session.fill("#query-title", "custom query");
  await session.click("#search-submit");
  await session.waitFor(
    `document.querySelector("#result-summary:not([hidden])") && document.querySelectorAll("#matches .match").length === 1`,
    5000,
    "custom live query result",
  );
  checkEqual(await session.evaluate(`document.querySelector("#runtime-badge").dataset.origin`), "custom_corpus", "custom provenance persists after ready/search");
  check(!(await session.evaluate(`document.querySelector("#runtime-badge").textContent`)).includes("合成"), "custom search result keeps non-synthetic badge");

  liveProvenance = CONTRADICTORY_PROVENANCE;
  await session.navigate(`${liveServer.url}/?mode=live`, `document.querySelector("#live-panel:not([hidden])")`, "unknown live panel");
  await session.waitFor(`document.querySelector("#runtime-badge").dataset.origin === "unknown"`, 3000, "contradictory provenance fail closed");
  const unknownSource = await session.evaluate(`(() => ({
    badge: document.querySelector("#runtime-badge").textContent,
    origin: document.querySelector("#runtime-badge").dataset.origin,
    description: document.querySelector("#source-description").textContent,
  }))()`);
  check(unknownSource.badge.includes("来源未确认"), "contradictory source badge says unknown");
  check(!unknownSource.badge.includes("合成"), "contradictory source badge has no synthetic label");
  check(!unknownSource.description.includes("合成"), "contradictory source description has no synthetic claim");
  checkEqual(unknownSource.origin, "unknown", "contradictory source fails closed to unknown");

  // 5c. 非回环 hostname：/health 已返回 200 头与部分 body 后挂住，页面不能无限 loading；
  // 浏览器真实 fetch/AbortSignal 全生命周期超时后显示明确提示，重试后可恢复 live 并使用来源分级。
  liveProvenance = SYNTHETIC_PROVENANCE;
  const probeStarted = Date.now();
  await session.navigate(
    `${probeServer.url}/`,
    `document.querySelector("#result-summary:not([hidden])") && document.querySelector('#next-step-actions button[data-action="retry"]')`,
    "non-loopback probe timeout error",
    6000,
  );
  const probeElapsed = Date.now() - probeStarted;
  check(probeElapsed >= 1000, `probe timeout waited for full-lifecycle timeout (${probeElapsed}ms)`);
  check(probeElapsed < 6000, `probe timeout did not hang indefinitely (${probeElapsed}ms)`);
  check(probeHealthRequests >= 1, "non-loopback browser actually fetched /health");
  const probeTimeoutState = await session.evaluate(`(() => ({
    summary: document.querySelector("#result-summary").innerText,
    loadingHidden: document.querySelector("#global-loading").hidden,
    liveHidden: document.querySelector("#live-panel").hidden,
    staticHidden: document.querySelector("#static-panel").hidden,
    retryCount: document.querySelectorAll('#next-step-actions button[data-action="retry"]').length,
    busy: document.querySelector("#results-region").getAttribute("aria-busy"),
    badge: document.querySelector("#runtime-badge").textContent,
    origin: document.querySelector("#runtime-badge").dataset.origin,
    description: document.querySelector("#source-description").textContent,
    staticRequested: performance.getEntriesByType("resource").some((entry) => entry.name.includes("demo_bundle") || entry.name.includes("manifest")),
  }))()`);
  check(probeTimeoutState.summary.includes("超时"), "probe timeout shows explicit timeout summary");
  check(probeTimeoutState.summary.includes("本机检索服务响应超时"), "probe timeout copy explicit");
  checkEqual(probeTimeoutState.loadingHidden, true, "probe timeout stops global loading");
  checkEqual(probeTimeoutState.liveHidden, true, "probe timeout hides live form");
  checkEqual(probeTimeoutState.staticHidden, true, "probe timeout does not fall back to static panel");
  checkEqual(probeTimeoutState.retryCount, 1, "probe timeout provides retry CTA");
  checkEqual(probeTimeoutState.busy, "false", "probe timeout clears aria-busy");
  checkEqual(probeTimeoutState.origin, "unknown", "probe timeout source fails closed to unknown");
  check(!probeTimeoutState.badge.includes("合成"), "probe timeout badge has no synthetic label");
  check(!probeTimeoutState.description.includes("合成"), "probe timeout description has no synthetic claim");
  checkEqual(probeTimeoutState.staticRequested, false, "probe timeout never loads static bundle/manifest");

  probeHealthMode = "healthy";
  await session.click('#next-step-actions button[data-action="retry"]');
  await session.waitFor(
    `document.querySelector("#live-panel:not([hidden])") && document.querySelector("#runtime-badge").dataset.origin === "custom_corpus"`,
    6000,
    "probe retry recovers live custom source",
  );
  const recoveredFocus = await session.evaluate(`document.activeElement && document.activeElement.id`);
  checkEqual(recoveredFocus, "query-title", "probe retry recovery focuses live form");
  const recoveredBadge = await session.evaluate(`(() => ({
    badge: document.querySelector("#runtime-badge").textContent,
    origin: document.querySelector("#runtime-badge").dataset.origin,
  }))()`);
  check(recoveredBadge.badge.includes("自定义") && !recoveredBadge.badge.includes("合成"), "probe recovered source uses non-synthetic custom badge");
  checkEqual(recoveredBadge.origin, "custom_corpus", "probe recovered source classified custom");
  await session.fill("#query-title", "retry recovered query");
  await session.click("#search-submit");
  await session.waitFor(
    `document.querySelector("#result-summary:not([hidden])") && document.querySelectorAll("#matches .match").length === 1`,
    5000,
    "probe recovered search result",
  );
  check(probeSearchRequests >= 1, "probe retry restored working live search");

  // 6. 静态页面：复核启用规则、low-confidence/empty 隐藏复核并保持未知、无重复 CTA。
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: liveViewport,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await session.navigate(`${staticServer.url}/?mode=static`, `document.querySelectorAll("#case-picker button").length === 5`, "static cases");
  const staticSourceBadge = await session.evaluate(`(() => ({
    badge: document.querySelector("#runtime-badge").textContent,
    origin: document.querySelector("#runtime-badge").dataset.origin,
    description: document.querySelector("#source-description").textContent,
  }))()`);
  check(staticSourceBadge.badge.includes("静态合成回放"), "verified static replay badge says synthetic replay");
  checkEqual(staticSourceBadge.origin, "synthetic_fixture", "verified static replay origin recorded");
  check(staticSourceBadge.description.includes("canonical 合成夹具哈希校验"), "static source description explains canonical verification");
  checkEqual(await session.evaluate(`document.querySelector("#live-panel").hidden`), true, "static hides live panel");
  checkEqual(await session.evaluate(`document.querySelector("#static-panel").hidden`), false, "static shows static panel");
  checkEqual(await session.evaluate(`document.querySelector("#review-panel").hidden`), false, "static ok shows review panel");
  checkEqual(await session.evaluate(`document.querySelectorAll("#matches input[type=radio]:checked").length`), 0, "static review defaults unchecked");
  checkEqual(await session.evaluate(`document.querySelector("#complete-review").disabled`), true, "static complete disabled before selection");
  checkEqual(await session.evaluate(`document.querySelectorAll("#restart-review").length`), 0, "static review has no duplicate restart");
  checkEqual(
    await session.evaluate(`Array.from(document.querySelectorAll("#next-step-actions button")).filter((button) => button.textContent === "重新开始").length`),
    1,
    "static next steps has one restart CTA",
  );
  const staticRendered = await session.evaluate(`document.body.innerText`);
  for (const forbidden of ["900003", "900002", "score", "retrieval_sha256", "candidate_sha256", "candidate_count", "qrels"]) {
    check(!staticRendered.toLowerCase().includes(forbidden.toLowerCase()), `static rendered text contains no ${forbidden}`);
  }

  await session.click("#case-picker li:nth-child(1) button");
  await session.waitFor(`document.querySelector("#result-summary").innerText.includes("可能重复")`, 3000, "error-code case");
  checkEqual(await session.evaluate(`document.querySelector("#review-panel").hidden`), false, "error-code case review enabled");
  checkEqual(await session.evaluate(`document.querySelectorAll("#matches input[type=radio]:checked").length`), 0, "error-code case review unchecked");

  // 静态复核：完成后改判/重新完成/切换示例均原子重置确认摘要。
  await session.click("#matches input[type=radio][value='duplicate']");
  await session.click("#complete-review");
  await session.waitFor(`!document.querySelector("#review-confirmation").hidden`, 2000, "static review confirmation");
  check(
    (await session.evaluate(`document.querySelector("#review-confirmation").textContent`)).includes("重复 1"),
    "static confirmation has duplicate count",
  );
  await session.click("#matches input[type=radio][value='similar']");
  const staticChanged = await session.evaluate(`(() => ({
    hidden: document.querySelector("#review-confirmation").hidden,
    text: document.querySelector("#review-confirmation").textContent,
    summary: document.querySelector("#review-summary").textContent,
    completeDisabled: document.querySelector("#complete-review").disabled,
  }))()`);
  checkEqual(staticChanged.hidden, true, "static verdict change hides stale confirmation");
  checkEqual(staticChanged.text, "", "static verdict change clears stale confirmation text");
  check(staticChanged.summary.includes("相似 1") && staticChanged.summary.includes("重复 0"), "static verdict change recalculates summary");
  checkEqual(staticChanged.completeDisabled, false, "static verdict change keeps complete enabled");
  await session.click("#complete-review");
  await session.waitFor(`!document.querySelector("#review-confirmation").hidden`, 2000, "static review reconfirmation");
  const staticSecond = await session.evaluate(`document.querySelector("#review-confirmation").textContent`);
  check(staticSecond.includes("相似 1") && staticSecond.includes("重复 0"), "static reconfirmation derives new counts");
  check(!staticSecond.includes("重复 1"), "static reconfirmation has no stale duplicate count");

  await session.click("#case-picker li:nth-child(4) button");
  await session.waitFor(`document.querySelector("#result-summary").innerText.includes("检索信号较弱") && document.querySelector("#matches .match")`, 3000, "low-confidence case");
  const lowState = await session.evaluate(`(() => ({
    summary: document.querySelector("#result-summary").innerText,
    reviewHidden: document.querySelector("#review-panel").hidden,
    radios: document.querySelectorAll("#matches input[type=radio]").length,
    matches: document.querySelectorAll("#matches .match").length,
    matchText: document.querySelector("#matches").innerText,
    queryText: document.querySelector("#static-query").innerText,
    confirmationHidden: document.querySelector("#review-confirmation").hidden,
    confirmationText: document.querySelector("#review-confirmation").textContent,
    completeDisabled: document.querySelector("#complete-review").disabled,
  }))()`);
  check(lowState.summary.includes("证据不足"), "low confidence summary says insufficient evidence");
  check(lowState.summary.includes("未知"), "low confidence summary stays unknown");
  checkEqual(lowState.reviewHidden, true, "low confidence hides review panel");
  checkEqual(lowState.radios, 0, "low confidence has no review radios");
  check(lowState.matches > 0, "low confidence still shows candidates");
  check(lowState.matchText.includes("证据不足") && lowState.matchText.includes("未知"), "low confidence cards remain insufficient/unknown");
  // 低置信普通 UI 不显示原 stopword 查询、内部 ID/词表，而显示中性可理解演示文案。
  check(!lowState.queryText.toLowerCase().includes("the and of"), "low confidence query card hides raw stopword query");
  check(!lowState.queryText.includes("900104"), "low confidence query card hides internal query id");
  check(!lowState.queryText.includes("low-confidence"), "low confidence query card hides internal case id");
  check(lowState.queryText.includes("信息不足的模糊描述"), "low confidence query card shows neutral title");
  check(lowState.queryText.includes("常见虚词"), "low confidence query card shows understandable description");
  check(!(await session.evaluate(`document.body.innerText`)).toLowerCase().includes("the and of"), "low confidence rendered UI hides raw stopword query");
  checkEqual(lowState.confirmationHidden, true, "switching to low confidence hides review confirmation");
  checkEqual(lowState.confirmationText, "", "switching to low confidence clears confirmation text");
  checkEqual(lowState.completeDisabled, true, "switching to low confidence disables complete");

  // 切回 ok 示例也必须清空上一轮复核选择与确认。
  await session.click("#case-picker li:nth-child(1) button");
  await session.waitFor(`document.querySelector("#result-summary").innerText.includes("可能重复")`, 3000, "error-code case after low-confidence");
  const staticResetAfterSwitch = await session.evaluate(`(() => ({
    checked: document.querySelectorAll("#matches input[type=radio]:checked").length,
    confirmationHidden: document.querySelector("#review-confirmation").hidden,
    confirmationText: document.querySelector("#review-confirmation").textContent,
    completeDisabled: document.querySelector("#complete-review").disabled,
    summary: document.querySelector("#review-summary").textContent,
    reviewHidden: document.querySelector("#review-panel").hidden,
  }))()`);
  checkEqual(staticResetAfterSwitch.reviewHidden, false, "switching back to ok case shows review panel");
  checkEqual(staticResetAfterSwitch.checked, 0, "switching case clears previous review radios");
  checkEqual(staticResetAfterSwitch.confirmationHidden, true, "switching case hides confirmation");
  checkEqual(staticResetAfterSwitch.confirmationText, "", "switching case clears confirmation text");
  checkEqual(staticResetAfterSwitch.completeDisabled, true, "switching case disables complete");
  checkEqual(staticResetAfterSwitch.summary, "尚未做出复核选择。", "switching case resets review summary");

  await session.click("#case-picker li:nth-child(5) button");
  await session.waitFor(`document.querySelector("#result-summary").innerText.includes("参考时间之前没有历史工单")`, 3000, "no-history case");
  const emptyState = await session.evaluate(`(() => ({
    summary: document.querySelector("#result-summary").innerText,
    reviewHidden: document.querySelector("#review-panel").hidden,
    radios: document.querySelectorAll("#matches input[type=radio]").length,
    matches: document.querySelectorAll("#matches .match").length,
    restartButtons: Array.from(document.querySelectorAll("button")).filter((button) => button.textContent === "重新开始").length,
  }))()`);
  check(emptyState.summary.includes("未知"), "no history stays unknown");
  checkEqual(emptyState.reviewHidden, true, "no history hides review panel");
  checkEqual(emptyState.radios, 0, "no history has no review radios");
  checkEqual(emptyState.matches, 0, "no history has no matches");
  checkEqual(emptyState.restartButtons, 1, "no history has single restart CTA");

  await session.send("Emulation.setDeviceMetricsOverride", {
    width: 320,
    height: 800,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await delay(120);
  const overflow = await session.evaluate(`(() => ({
    documentWidth: document.documentElement.scrollWidth,
    bodyWidth: document.body.scrollWidth,
  }))()`);
  check(overflow.documentWidth <= 320, `static 320px document scrollWidth=${overflow.documentWidth}`);
  check(overflow.bodyWidth <= 320, `static 320px body scrollWidth=${overflow.bodyWidth}`);

  // 7. 静态完整性错误：global-error 持久可见、隐藏不可信示例、不渲染 demo。
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: 900,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await session.navigate(`${tamperedServer.url}/?mode=static`, `document.querySelector("#global-error:not([hidden])")`, "tampered static error");
  await delay(250);
  const integrityState = await session.evaluate(`(() => ({
    errorVisible: !document.querySelector("#global-error").hidden,
    errorText: document.querySelector("#global-error").textContent,
    staticPanelHidden: document.querySelector("#static-panel").hidden,
    caseButtons: document.querySelectorAll("#case-picker button").length,
    staticQueryText: document.querySelector("#static-query").textContent,
    matches: document.querySelectorAll("#matches .match").length,
    reviewHidden: document.querySelector("#review-panel").hidden,
    resultText: document.body.innerText,
    reloadButtons: document.querySelectorAll('#next-step-actions button[data-action="reload"]').length,
    demoLabelsShown: document.body.innerText.includes("错误码匹配") || document.body.innerText.includes("同义改写") || document.body.innerText.includes("低置信"),
    badge: document.querySelector("#runtime-badge").textContent,
    origin: document.querySelector("#runtime-badge").dataset.origin,
    description: document.querySelector("#source-description").textContent,
  }))()`);
  checkEqual(integrityState.errorVisible, true, "global-error persists after renderProduct");
  check(integrityState.errorText.includes("完整性校验失败"), "integrity error copy shown");
  check(integrityState.errorText.includes("未展示任何示例"), "integrity error says no demo shown");
  checkEqual(integrityState.staticPanelHidden, true, "integrity error hides static panel");
  checkEqual(integrityState.caseButtons, 0, "integrity error renders no case buttons");
  checkEqual(integrityState.staticQueryText.trim(), "", "integrity error leaves query card empty");
  checkEqual(integrityState.matches, 0, "integrity error has no matches");
  checkEqual(integrityState.reviewHidden, true, "integrity error hides review panel");
  checkEqual(integrityState.reloadButtons, 1, "integrity error offers safe reload");
  checkEqual(integrityState.demoLabelsShown, false, "integrity error blocks untrusted demo labels");
  checkEqual(integrityState.origin, "unknown", "integrity failure resets source origin to unknown");
  check(!integrityState.badge.includes("合成"), "integrity failure badge has no synthetic label");
  check(integrityState.description.includes("完整性校验失败"), "integrity failure source description explains failure");

  console.log(`workbench browser tests passed (${assertions} assertions)`);
} finally {
  await cleanup();
}
