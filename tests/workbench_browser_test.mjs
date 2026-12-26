// 零依赖无头浏览器回归：通过 Chrome DevTools Protocol 直接驱动本机 Edge/Chrome。
// 覆盖查重页首屏单句、桌面/窄屏布局、键盘 Tab 顺序、浏览器内本地文本导入不自动检索、
// live 首次焦点、重新检索 loading 清理与超时重试、响应体永不结束的超时、
// 非回环 hostname 的 /health 头到但 body 挂起的超时与重试、复核完成后改判/清空
// 重置确认摘要、来源分级（合成/自定义/未知 fail closed）、低置信中性展示文案、
// 静态完整性 global-error 持久阻断、empty 与 low-confidence 保持内部未知、
// aria-invalid、按需打开的复核历史（刷新/重启后可见）与 320px 无横向溢出。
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

async function readJsonBody(req) {
  const chunks = [];
  for await (const chunk of req) {
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch (error) {
    return null;
  }
}

function sendJson(res, status, payload) {
  res.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store" });
  res.end(JSON.stringify(payload));
}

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
let liveSearchRequests = 0;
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
    liveSearchRequests += 1;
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
          created_utc: "2020-03-01T00:00:00Z",
          source: "合成演示夹具",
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
        created_utc: "2021-03-01T00:00:00Z",
        source: "probe_tickets.jsonl",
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

// 本机数据集导入/切换/复核绑定 UI 回归：独立 mock 服务，模拟本机 SQLite 行为。
const dsInitial = {
  dataset_id: "1".repeat(64),
  dataset_name: "合成演示夹具",
  data_origin: "synthetic_fixture",
  reports: 34,
  time_min: "2020-01-01T00:00:00Z",
  time_max: "2021-07-02T00:00:00Z",
  review_binding: "dataset_id",
};
let dsCurrent = { ...dsInitial };
let dsSaved = [];
let dsReviews = [];
let dsPending = new Map();
let dsReviewSeq = 0;
let dsSearchSeq = 0;

function dsOriginMeta(dataset) {
  const synthetic = dataset.data_origin === "synthetic_fixture";
  return {
    data_origin: dataset.data_origin,
    synthetic,
    public_demo_eligible: synthetic,
  };
}

function dsTitle() {
  return dsCurrent.data_origin === "custom_corpus"
    ? "Upload timeout with ERR_UPLOAD_500"
    : "Proxy rule R-114 blocks local traffic";
}

const datasetServer = await startServer(async (req, res) => {
  const parsed = new URL(req.url, "http://127.0.0.1");
  const pathname = parsed.pathname;
  if (req.method === "GET" && (pathname === "/health" || pathname === "/ready")) {
    sendJson(res, 200, {
      status: pathname === "/ready" ? "ready" : "ok",
      ready: true,
      service: "issuelens-query",
      ...dsOriginMeta(dsCurrent),
      local_reviews: true,
      dataset: dsCurrent,
    });
    return;
  }
  if (req.method === "GET" && pathname === "/workbench/datasets") {
    sendJson(res, 200, { current: dsCurrent, initial: dsInitial, saved: dsSaved });
    return;
  }
  if (req.method === "POST" && pathname === "/workbench/dataset") {
    const body = await readJsonBody(req);
    if (!body || typeof body.filename !== "string" || typeof body.content !== "string") {
      sendJson(res, 400, { error: "invalid_dataset", detail: "导入请求需要 filename 和 content 两个字段。" });
      return;
    }
    if (!/\.(jsonl|ndjson|json|csv)$/i.test(body.filename)) {
      sendJson(res, 400, { error: "invalid_dataset", detail: "仅支持 .jsonl、.json 或 .csv 工单文件。" });
      return;
    }
    if (body.content.includes("bad-record")) {
      sendJson(res, 400, { error: "invalid_dataset", detail: "第 1 条记录字段不符：缺少 body。" });
      return;
    }
    let rows;
    try {
      rows = body.content.split(/\r?\n/).filter((line) => line.trim()).map((line) => JSON.parse(line));
    } catch (error) {
      sendJson(res, 400, { error: "invalid_dataset", detail: "第 1 行不是合法 JSON。" });
      return;
    }
    if (rows.length < 1) {
      sendJson(res, 400, { error: "invalid_dataset", detail: "文件中没有可用的工单记录。" });
      return;
    }
    const times = rows.map((row) => String(row.created_utc || "2024-01-01T00:00:00Z")).sort();
    dsReviewSeq = 0;
    dsCurrent = {
      dataset_id: "c".repeat(63) + ((dsSaved.length + 1) % 16).toString(16),
      dataset_name: body.filename,
      data_origin: "custom_corpus",
      reports: rows.length,
      time_min: times[0],
      time_max: times[times.length - 1],
      review_binding: "dataset_id",
    };
    if (!dsSaved.some((item) => item.dataset_id === dsCurrent.dataset_id)) {
      dsSaved = [...dsSaved, dsCurrent];
    }
    dsPending = new Map();
    sendJson(res, 201, { dataset: dsCurrent, local_reviews: true });
    return;
  }
  if (req.method === "POST" && pathname === "/workbench/dataset/select") {
    const body = await readJsonBody(req);
    const id = body && body.dataset_id;
    let next = null;
    if (id === dsInitial.dataset_id) {
      next = dsInitial;
    } else {
      next = dsSaved.find((item) => item.dataset_id === id) || null;
    }
    if (!next) {
      sendJson(res, 404, { error: "dataset_not_found", detail: "未找到该本地数据集，请重新选择或导入。" });
      return;
    }
    dsCurrent = { ...next };
    dsPending = new Map();
    sendJson(res, 200, { dataset: dsCurrent, local_reviews: true });
    return;
  }
  if (req.method === "POST" && pathname === "/search") {
    const body = await readJsonBody(req);
    dsSearchSeq += 1;
    const reviewId = "e".repeat(31) + (dsSearchSeq % 16).toString(16);
    dsPending.set(reviewId, {
      dataset_id: dsCurrent.dataset_id,
      cutoff_utc: body && body.cutoff ? body.cutoff : "2021-07-01T00:00:00Z",
      candidate_id: "101",
      title: dsTitle(),
    });
    sendJson(res, 200, {
      status: "ok",
      low_confidence: false,
      empty_reason: null,
      retriever: "stage2",
      retrieval_version: "test",
      retrieval_sha256: "test",
      candidate_sha256: "test",
      cutoff_utc: dsPending.get(reviewId).cutoff_utc,
      candidate_count: 1,
      top_k: 3,
      results: [{
        rank: 1,
        id: "101",
        score: 0.42,
        evidence: {
          title: dsPending.get(reviewId).title,
          snippet: "Uploads fail with ERR_UPLOAD_500 when payload exceeds 8 MB.",
          created_utc: "2024-01-05T09:00:00Z",
          source: dsCurrent.dataset_name,
        },
      }],
      review_id: reviewId,
    });
    return;
  }
  if (req.method === "GET" && pathname === "/workbench/reviews") {
    const visible = dsReviews
      .filter((review) => review.dataset_id === dsCurrent.dataset_id)
      .map((review) => ({
        ...review,
        decisions: review.decisions.map((decision) => ({
          ...decision,
          candidate_title: dsTitle(),
          candidate_created_utc: "2024-01-05T09:00:00Z",
        })),
      }));
    sendJson(res, 200, { reviews: visible });
    return;
  }
  if (req.method === "POST" && pathname === "/workbench/reviews") {
    const body = await readJsonBody(req);
    if (!body || !Array.isArray(body.decisions) || body.decisions.length !== 1) {
      sendJson(res, 400, { error: "invalid_request", detail: "请求需要复核编号和判定列表。" });
      return;
    }
    const reviewId = body.review_id;
    const previous = dsReviews.find((review) => review.review_id === reviewId);
    const verdict = body.decisions[0].verdict;
    if (previous) {
      if (previous.dataset_id !== dsCurrent.dataset_id) {
        sendJson(res, 409, { error: "review_expired", detail: "本轮候选已失效，请重新查找。" });
        return;
      }
      if (previous.decisions[0].verdict !== verdict) {
        sendJson(res, 409, { error: "review_conflict", detail: "本轮已有不同的判定，请查看历史。" });
        return;
      }
      sendJson(res, 200, { review: previous });
      return;
    }
    const pending = dsPending.get(reviewId);
    if (!pending || pending.dataset_id !== dsCurrent.dataset_id) {
      sendJson(res, 409, { error: "review_expired", detail: "本轮候选已失效，请重新查找。" });
      return;
    }
    dsReviewSeq += 1;
    const record = {
      schema: "issuelens-workbench-review/v1",
      dataset_id: dsCurrent.dataset_id,
      dataset_name: dsCurrent.dataset_name,
      data_origin: dsCurrent.data_origin,
      corpus_sha256: dsCurrent.dataset_id,
      retrieval_sha256: "test",
      cutoff_utc: pending.cutoff_utc,
      review_id: reviewId,
      reviewed_at: `2024-03-01T10:00:0${dsReviewSeq}+00:00`,
      returned_candidates: 1,
      decisions: [{ rank: 1, candidate_id: pending.candidate_id, verdict }],
    };
    dsReviews = [...dsReviews, record];
    sendJson(res, 201, { review: record });
    return;
  }
  if (req.method === "GET") {
    serveStatic(req, res);
    return;
  }
  res.writeHead(405, { "Content-Type": "text/plain; charset=utf-8" });
  res.end("method not allowed");
});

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

  async pressKey(key, code) {
    const keyCodes = { Tab: 9, Enter: 13 };
    const params = {
      key,
      code: code || key,
      windowsVirtualKeyCode: keyCodes[key] || 0,
      nativeVirtualKeyCode: keyCodes[key] || 0,
    };
    await this.send("Input.dispatchKeyEvent", { type: "rawKeyDown", ...params });
    await this.send("Input.dispatchKeyEvent", { type: "keyUp", ...params });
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
  await Promise.all([
    liveServer.close(),
    staticServer.close(),
    tamperedServer.close(),
    probeServer.close(),
    datasetServer.close(),
  ]);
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
  check(syntheticSourceState.description.includes("本机实时模式使用合成演示数据"), "canonical synthetic source description");
  check(syntheticSourceState.description.includes("静态演示只提供固定 5 个只读示例"), "live source description states static scope in one sentence");
  const firstScreen = await session.evaluate(`(() => ({
    tagline: document.querySelector("#hero-heading + .tagline").textContent.trim(),
    hasViewSwitch: Boolean(document.querySelector("#view-user") || document.querySelector("#view-tech")),
    hasTechShowcase: Boolean(document.querySelector("#tech-showcase")),
    hasImport: Boolean(document.querySelector("#import-button") && !document.querySelector("#import-button").hidden),
    language: document.querySelector("#language-note").textContent,
    liveLeft: document.querySelector("#live-panel").getBoundingClientRect().left,
    resultsLeft: document.querySelector("#results-region").getBoundingClientRect().left,
    liveTop: document.querySelector("#live-panel").getBoundingClientRect().top,
    resultsTop: document.querySelector("#results-region").getBoundingClientRect().top,
    scrollWidth: document.documentElement.scrollWidth,
    desktopWidth: window.innerWidth,
    searchBottom: document.querySelector("#search-submit").getBoundingClientRect().bottom,
    viewportHeight: window.innerHeight,
  }))()`);
  checkEqual(firstScreen.tagline, "输入工单标题和描述，查找可能重复或相似的历史工单。", "first screen states the task in one sentence");
  checkEqual(firstScreen.hasViewSwitch, false, "user page has no technical/interview view switch");
  checkEqual(firstScreen.hasTechShowcase, false, "user page has no technical showcase");
  checkEqual(firstScreen.hasImport, true, "live page exposes local text import");
  check(firstScreen.language.includes("仅支持英文工单检索") && firstScreen.language.includes("暂不支持中文分词"), "language support note matches actual tokenizer");
  check(firstScreen.liveLeft < firstScreen.resultsLeft && Math.abs(firstScreen.liveTop - firstScreen.resultsTop) < 24, "desktop live layout shows form and results side by side");
  check(firstScreen.scrollWidth <= firstScreen.desktopWidth, "desktop viewport has no horizontal overflow");
  check(
    firstScreen.searchBottom <= firstScreen.viewportHeight,
    "desktop search submit is reachable on the first screen",
  );

  // 键盘顺序：主操作紧跟描述之后，时间范围与本地导入作为后续可选项。
  await session.pressKey("Tab");
  checkEqual(await session.evaluate(`document.activeElement && document.activeElement.id`), "query-description", "Tab moves from title to description");
  await session.pressKey("Tab");
  checkEqual(await session.evaluate(`document.activeElement && document.activeElement.id`), "search-submit", "Tab moves from description to search submit");
  await session.pressKey("Tab");
  checkEqual(await session.evaluate(`document.activeElement && document.activeElement.id`), "live-reset", "Tab moves from search submit to reset");
  await session.pressKey("Tab");
  const keyboardSummary = await session.evaluate(`(() => {
    const active = document.activeElement;
    return { tag: active ? active.tagName : "", details: active && active.closest("details") ? active.closest("details").id : "" };
  })()`);
  checkEqual(keyboardSummary, { tag: "SUMMARY", details: "time-details" }, "Tab moves from reset to time range summary");
  await session.pressKey("Tab");
  checkEqual(await session.evaluate(`document.activeElement && document.activeElement.id`), "import-button", "Tab moves from time summary to local import");

  // 2a. 本地文本导入只在浏览器读取并填表，不自动上传或检索。
  const searchesBeforeImport = liveSearchRequests;
  const imported = await session.evaluate(`(async () => {
    const input = document.querySelector("#import-file");
    const transfer = new DataTransfer();
    transfer.items.add(new File(["Imported title line\\nSecond line detail ERR_PROXY_114\\n"], "ticket.txt", { type: "text/plain" }));
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 150));
    return {
      title: document.querySelector("#query-title").value,
      description: document.querySelector("#query-description").value,
      status: document.querySelector("#import-status").textContent,
      tone: document.querySelector("#import-status").dataset.tone || "",
      activeId: document.activeElement.id,
      resultsHidden: document.querySelector("#result-summary").hidden,
      prompt: document.querySelector("#empty-prompt").textContent,
    };
  })()`);
  checkEqual(imported.title, "Imported title line", "local import fills title from first non-empty line");
  checkEqual(imported.description, "Second line detail ERR_PROXY_114", "local import fills description from remaining lines");
  check(imported.status.includes("文件仅在浏览器内读取") && imported.status.includes("未上传"), "import status says browser-only read");
  checkEqual(imported.tone, "ok", "import success status tone");
  checkEqual(imported.activeId, "search-submit", "import moves focus to search submit");
  checkEqual(imported.resultsHidden, true, "import does not render results");
  check(imported.prompt.includes("已从本地文件填入"), "import leaves a prompt until user submits");
  await delay(120);
  checkEqual(liveSearchRequests, searchesBeforeImport, "import never uploads or searches automatically");
  const rejectedImport = await session.evaluate(`(async () => {
    const input = document.querySelector("#import-file");
    const transfer = new DataTransfer();
    transfer.items.add(new File([new Uint8Array(17 * 1024)], "too-big.txt", { type: "text/plain" }));
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 100));
    return {
      status: document.querySelector("#import-status").textContent,
      tone: document.querySelector("#import-status").dataset.tone || "",
      title: document.querySelector("#query-title").value,
    };
  })()`);
  check(rejectedImport.status.includes("16 KB") && rejectedImport.tone === "error", "oversize import is rejected with a recoverable message");
  checkEqual(rejectedImport.title, "Imported title line", "rejected import keeps previous form values");

  // 2. 正常检索 -> 复核默认不选/完成后改判与清空，再次检索进入 body 卡住的 loading。
  await session.fill("#query-title", "ERR_PROXY_114");
  await session.click("#search-submit");
  await session.waitFor(
    `document.querySelector("#result-summary:not([hidden])") && document.querySelectorAll("#matches .match").length === 1`,
    5000,
    "live ok result",
  );
  checkEqual(await session.evaluate(`document.querySelector("#review-panel").hidden`), false, "ok live shows review panel");
  const liveCandidateText = await session.evaluate(`document.querySelector("#matches .match").innerText`);
  check(
    liveCandidateText.includes("工单编号") && liveCandidateText.includes("900003"),
    "live candidate shows identifiable business ticket number",
  );
  check(
    liveCandidateText.includes("来源") && liveCandidateText.includes("合成演示夹具"),
    "live candidate shows verifiable source",
  );
  check(
    liveCandidateText.includes("创建时间（UTC）")
      && liveCandidateText.includes("2020-03-01T00:00:00Z")
      && liveCandidateText.includes("创建时间早于参考截止时间 2021-07-01T00:00:00Z"),
    "live candidate shows creation time and strict cutoff check",
  );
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
  await session.click('[data-preset="cutoff"]');
  const cutoffPreset = await session.evaluate(`(() => ({
    title: document.querySelector("#query-title").value,
    cutoff: document.querySelector("#query-cutoff").value,
    timeOpen: document.querySelector("#time-details").open,
    activeId: document.activeElement.id,
    matches: document.querySelectorAll("#matches .match").length,
    confirmation: document.querySelector("#review-confirmation").textContent,
    reviewHidden: document.querySelector("#review-panel").hidden,
  }))()`);
  checkEqual(cutoffPreset, {
    title: "Pinned tabs lost after restart", cutoff: "2021-05-01T00:00:00Z",
    timeOpen: true, activeId: "search-submit", matches: 0, confirmation: "",
    reviewHidden: true,
  }, "cutoff preset fills editable input and clears completed review");
  await session.click("#search-submit");
  await session.waitFor(
    `document.querySelector("#result-summary:not([hidden])") && !document.querySelector("#review-panel").hidden`,
    5000,
    "fresh review after changing presets",
  );
  await session.click("#matches input[type=radio][value='irrelevant']");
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
  await session.fill("#query-description", "repro steps while service is slow");
  await session.fill("#query-cutoff", "2021-04-01T00:00:00Z");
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
    titleValue: document.querySelector("#query-title").value,
    descriptionValue: document.querySelector("#query-description").value,
    cutoffValue: document.querySelector("#query-cutoff").value,
    staticRequested: performance.getEntriesByType("resource").some((entry) => entry.name.includes("demo_bundle") || entry.name.includes("manifest")),
    staticLoadedInText: Boolean(document.querySelector("#case-picker button")) || document.body.innerText.includes("固定示例"),
  }))()`);
  checkEqual(timeoutState.busy, "false", "timeout clears busy");
  checkEqual(timeoutState.titleValue, "second query while old result exists", "timeout preserves the title input");
  checkEqual(timeoutState.descriptionValue, "repro steps while service is slow", "timeout preserves the description input");
  checkEqual(timeoutState.cutoffValue, "2021-04-01T00:00:00Z", "timeout preserves the cutoff input");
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
  checkEqual(await session.evaluate(`({
    title: document.querySelector("#query-title").value,
    description: document.querySelector("#query-description").value,
    cutoff: document.querySelector("#query-cutoff").value,
  })`), {
    title: "second query while old result exists",
    description: "repro steps while service is slow",
    cutoff: "2021-04-01T00:00:00Z",
  }, "successful retry keeps the preserved inputs");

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

  // 5a. 无效截止时间：在字段旁 inline 提示、展开时间范围并聚焦实际字段，不发起请求。
  const cutoffSearchesBefore = liveSearchRequests;
  await session.evaluate(`(() => {
    document.querySelector("#query-cutoff").value = "2021-02-30T00:00:00Z";
    document.querySelector("#time-details").open = false;
  })()`);
  await session.click("#search-submit");
  await session.waitFor(`!document.querySelector("#cutoff-error").hidden`, 2000, "cutoff inline error");
  const cutoffValidation = await session.evaluate(`(() => ({
    errorText: document.querySelector("#cutoff-error").textContent,
    errorHidden: document.querySelector("#cutoff-error").hidden,
    invalid: document.querySelector("#query-cutoff").getAttribute("aria-invalid"),
    activeId: document.activeElement.id,
    timeOpen: document.querySelector("#time-details").open,
    formErrorHidden: document.querySelector("#form-error").hidden,
  }))()`);
  check(cutoffValidation.errorText.includes("不是有效的 UTC 时间") && cutoffValidation.errorText.includes("2021-07-01T00:00:00Z"), "invalid cutoff shows example ISO time inline");
  checkEqual(cutoffValidation.errorHidden, false, "invalid cutoff inline error is visible");
  checkEqual(cutoffValidation.invalid, "true", "invalid cutoff sets aria-invalid on the actual field");
  checkEqual(cutoffValidation.activeId, "query-cutoff", "invalid cutoff focuses the actual field");
  checkEqual(cutoffValidation.timeOpen, true, "invalid cutoff expands time range to reveal the field");
  checkEqual(cutoffValidation.formErrorHidden, true, "cutoff inline error does not duplicate the generic form error");
  checkEqual(liveSearchRequests, cutoffSearchesBefore, "invalid cutoff does not send a search request");
  await session.fill("#query-cutoff", "2021-07-01T00:00:00+08:00");
  await session.click("#search-submit");
  await session.waitFor(`!document.querySelector("#cutoff-error").hidden`, 2000, "cutoff timezone error");
  const cutoffZoneError = await session.evaluate(`document.querySelector("#cutoff-error").textContent`);
  check(cutoffZoneError.includes("带 UTC 时区"), "non-UTC cutoff explains the UTC timezone requirement");
  await session.fill("#query-cutoff", "2021-07-01T00:00:00Z");
  checkEqual(await session.evaluate(`document.querySelector("#cutoff-error").hidden`), true, "valid cutoff input clears inline error");
  checkEqual(await session.evaluate(`document.querySelector("#query-cutoff").hasAttribute("aria-invalid")`), false, "valid cutoff input clears aria-invalid");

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
  checkEqual(await session.evaluate(`document.querySelector("#demo-presets").hidden`), true, "custom live hides synthetic presets");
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
  checkEqual(await session.evaluate(`document.querySelector("#demo-presets").hidden`), true, "unknown live hides synthetic presets");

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
  check(staticSourceBadge.description.includes("静态演示只提供固定 5 个只读示例"), "static source description states static scope");
  check(staticSourceBadge.description.includes("不支持自由输入、导入数据集或保存复核"), "static source description states read-only and no dataset import");
  check(staticSourceBadge.description.includes("本机实时模式才会检索你填写的工单"), "static source description states live scope");
  const staticPageText = await session.evaluate(`document.body.innerText`);
  check(staticPageText.includes("公开静态回放（只读）") && staticPageText.includes("不支持自由输入、导入数据集或保存复核"), "static panel explicitly states public read-only scope");
  checkEqual(await session.evaluate(`document.querySelector("#history-toggle").hidden`), true, "static view hides history entry");
  checkEqual(await session.evaluate(`document.querySelector("#live-panel").hidden`), true, "static view hides dataset tools with the live panel");
  checkEqual(await session.evaluate(`document.querySelector("#dataset-panel").hidden`), true, "static view has no dataset import panel");
  checkEqual(await session.evaluate(`document.querySelector("#import-button").getClientRects().length`), 0, "static view hides the live-only import control");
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
  for (const forbidden of ["score", "retrieval_sha256", "candidate_sha256", "candidate_count", "qrels"]) {
    check(!staticRendered.toLowerCase().includes(forbidden.toLowerCase()), `static rendered text contains no ${forbidden}`);
  }
  check(
    staticRendered.includes("工单编号") && staticRendered.includes("900003"),
    "static initial case shows its business ticket metadata",
  );

  await session.click("#case-picker li:nth-child(1) button");
  await session.waitFor(
    `!document.querySelector("#result-summary").hidden && document.querySelector("#matches .match") && !document.querySelector("#review-panel").hidden`,
    3000,
    "error-code case",
  );
  const errorCodeState = await session.evaluate(`(() => ({
    summary: document.querySelector("#result-summary").innerText,
    pageText: document.body.innerText,
    matchKeys: Object.keys(document.querySelector("#matches .match")).sort(),
    matchText: document.querySelector("#matches .match").innerText,
  }))()`);
  check(
    /找到\s*\d+\s*条候选/.test(errorCodeState.summary)
      && errorCodeState.summary.includes("以下候选均创建于参考截止时间 2021-03-01T00:00:00Z 之前"),
    "ok result summary explains the strict candidate cutoff",
  );
  check(!["证据充分", "初步判断", "强线索", "弱线索", "为何相似", "你的复核判定"].some((word) => errorCodeState.pageText.includes(word)), "ok result shows no verdict/evidence badges or tutorial narrative");
  check(errorCodeState.matchText.includes("匹配线索") && errorCodeState.matchText.includes("ERR_PROXY_114"), "candidate card shows only candidate, clues and review controls");
  check(
    errorCodeState.matchText.includes("工单编号") && errorCodeState.matchText.includes("900003"),
    "static candidate shows its business ticket number",
  );
  check(
    errorCodeState.matchText.includes("来源") && errorCodeState.matchText.includes("合成演示夹具"),
    "static candidate shows its synthetic fixture source",
  );
  check(
    errorCodeState.matchText.includes("创建时间（UTC）")
      && errorCodeState.matchText.includes("2020-03-01T00:00:00Z")
      && errorCodeState.matchText.includes("创建时间早于参考截止时间 2021-03-01T00:00:00Z"),
    "static candidate shows and checks its creation time against the cutoff",
  );
  check(
    !errorCodeState.matchText.includes("retrieval_sha256")
      && !errorCodeState.matchText.toLowerCase().includes("score"),
    "candidate card hides internal diagnostic keys",
  );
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
  await session.waitFor(`document.querySelector("#result-summary").innerText.includes("匹配线索较少") && document.querySelector("#matches .match")`, 3000, "low-confidence case");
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
  check(lowState.summary.includes("匹配线索较少") && lowState.summary.includes("不能据此判定"), "low confidence summary explains weak match without tutorial jargon");
  check(!lowState.summary.includes("泛词"), "low confidence summary drops generic-word narrative");
  checkEqual(lowState.reviewHidden, true, "low confidence hides review panel");
  checkEqual(lowState.radios, 0, "low confidence has no review radios");
  check(lowState.matches > 0, "low confidence still shows candidates");
  check(!lowState.matchText.includes("证据不足") && !lowState.matchText.includes("初步判断") && lowState.matchText.includes("匹配线索"), "low confidence cards show only candidate and clues");
  check(
    lowState.matchText.includes("工单编号") && lowState.matchText.includes("来源")
      && lowState.matchText.includes("创建时间（UTC）") && lowState.matchText.includes("创建时间早于参考截止时间"),
    "low confidence candidates still expose verification fields and cutoff check",
  );
  // 低置信普通 UI 不显示原 stopword 查询、内部 ID/词表，而显示中性可理解演示文案。
  check(!lowState.queryText.toLowerCase().includes("the and of"), "low confidence query card hides raw stopword query");
  check(!lowState.queryText.includes("900104"), "low confidence query card hides internal query id");
  check(!lowState.queryText.includes("low-confidence"), "low confidence query card hides internal case id");
  check(lowState.queryText.includes("Application will not start"), "low confidence query card shows neutral title");
  check(lowState.queryText.includes("no message is shown"), "low confidence query card shows neutral description");
  check(!(await session.evaluate(`document.body.innerText`)).toLowerCase().includes("the and of"), "low confidence rendered UI hides raw stopword query");
  checkEqual(lowState.confirmationHidden, true, "switching to low confidence hides review confirmation");
  checkEqual(lowState.confirmationText, "", "switching to low confidence clears confirmation text");
  checkEqual(lowState.completeDisabled, true, "switching to low confidence disables complete");
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: 390,
    height: 844,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await delay(150);
  await session.evaluate(`window.scrollTo(0, 0)`);
  const lowNarrow = await session.evaluate(`(() => {
    const layoutWidth = document.documentElement.clientWidth;
    const visibleButtons = [...document.querySelectorAll("button")]
      .filter((el) => el.getClientRects().length > 0)
      .map((el) => {
        const r = el.getBoundingClientRect();
        return {
          text: el.textContent.trim(),
          left: r.left, right: r.right, top: r.top, bottom: r.bottom,
          clientWidth: el.clientWidth, scrollWidth: el.scrollWidth,
        };
      });
    return {
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
      layoutWidth,
      documentWidth: document.documentElement.scrollWidth,
      bodyWidth: document.body.scrollWidth,
      buttons: visibleButtons,
      clippedButtons: visibleButtons.filter((button) => (
        button.left < -0.5 || button.right > layoutWidth + 0.5
        || button.scrollWidth > button.clientWidth + 1
      )),
      nextStepButtons: [...document.querySelectorAll("#next-step-actions button")].map((el) => el.textContent.trim()),
      reviewHidden: document.querySelector("#review-panel").hidden,
      summary: document.querySelector("#result-summary").innerText,
      candidateMeta: document.querySelector("#matches .match").innerText,
    };
  })()`);
  checkEqual(lowNarrow.viewportWidth, 390, "static low-confidence 390px viewport applied");
  check(lowNarrow.documentWidth <= lowNarrow.viewportWidth, `static low-confidence 390px document scrollWidth=${lowNarrow.documentWidth}`);
  check(lowNarrow.bodyWidth <= lowNarrow.viewportWidth, `static low-confidence 390px body scrollWidth=${lowNarrow.bodyWidth}`);
  check(lowNarrow.buttons.length > 0 && lowNarrow.clippedButtons.length === 0, `static low-confidence 390px buttons are not clipped: ${JSON.stringify(lowNarrow.clippedButtons)}`);
  checkEqual(lowNarrow.reviewHidden, true, "static low-confidence 390px keeps review hidden");
  check(lowNarrow.summary.includes("匹配线索较少") && lowNarrow.summary.includes("不能据此判定"), "static low-confidence 390px keeps neutral explanation");
  check(
    lowNarrow.candidateMeta.includes("工单编号") && lowNarrow.candidateMeta.includes("创建时间（UTC）")
      && lowNarrow.candidateMeta.includes("创建时间早于参考截止时间"),
    "static low-confidence 390px keeps candidate verification fields",
  );
  checkEqual(lowNarrow.nextStepButtons, ["查看下一个示例", "重新开始"], "static low-confidence 390px keeps both next-step actions");
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: 900,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await delay(80);

  // 切回 ok 示例也必须清空上一轮复核选择与确认。
  await session.click("#case-picker li:nth-child(1) button");
  await session.waitFor(
    `!document.querySelector("#result-summary").hidden && document.querySelector("#matches .match") && !document.querySelector("#review-panel").hidden`,
    3000,
    "error-code case after low-confidence",
  );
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
  check(emptyState.summary.includes("无法判断"), "no history copy avoids auto verdict");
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
    demoLabelsShown: document.body.innerText.includes("同义改写") || document.body.innerText.includes("线索不足"),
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

  // Use the real Python workbench and an isolated SQLite file for the persistence path.
  const reviewUrl = process.env.ISSUELENS_LIVE_REVIEW_URL;
  if (reviewUrl) {
    await session.send("Emulation.setDeviceMetricsOverride", {
      width: 1280,
      height: 900,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await session.navigate(reviewUrl, `!document.querySelector("#history-toggle").hidden`, "live reviews entry enabled");
    checkEqual(await session.evaluate(`document.querySelector("#review-history").hidden`), true, "history panel stays closed until requested");
    checkEqual(await session.evaluate(`document.querySelector("#history-toggle").getAttribute("aria-expanded")`), "false", "history entry starts collapsed");
    checkEqual(
      await session.evaluate(`performance.getEntriesByType("resource").some((entry) => entry.name.includes("workbench/reviews"))`),
      false,
      "history is not fetched before user opens it",
    );
    const desktopLayout = await session.evaluate(`(() => {
      const form = document.querySelector("#live-panel").getBoundingClientRect();
      const results = document.querySelector("#results-region").getBoundingClientRect();
      return {
        width: window.innerWidth,
        scrollWidth: document.documentElement.scrollWidth,
        sideBySide: form.left < results.left && Math.abs(form.top - results.top) < 24,
        firstScreenTask: document.querySelector("#hero-heading + .tagline").textContent.trim(),
        historyButtonVisible: !document.querySelector("#history-toggle").hidden,
        searchBottom: document.querySelector("#search-submit").getBoundingClientRect().bottom,
        viewportHeight: window.innerHeight,
      };
    })()`);
    checkEqual(desktopLayout.width, 1280, "real browser desktop width applied");
    check(desktopLayout.scrollWidth <= 1280, "desktop 1280px has no horizontal overflow");
    checkEqual(desktopLayout.sideBySide, true, "desktop layout keeps input and results side by side");
    checkEqual(desktopLayout.historyButtonVisible, true, "local review history is a visible task entry");
    check(
      desktopLayout.searchBottom <= desktopLayout.viewportHeight,
      "1280px desktop search submit is reachable on the first screen",
    );
    await session.send("Emulation.setDeviceMetricsOverride", {
      width: 390,
      height: 844,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await delay(150);
    await session.evaluate(`window.scrollTo(0, 0)`);
    const narrow390 = await session.evaluate(`(() => {
      const layoutWidth = document.documentElement.clientWidth;
      const action = (selector) => {
        const el = document.querySelector(selector);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        const middleRightHit = document.elementFromPoint(r.right - 4, r.top + r.height / 2);
        const bottomMiddleHit = document.elementFromPoint(r.left + r.width / 2, r.bottom - 4);
        const inside = (hit) => Boolean(hit && (el === hit || el.contains(hit)));
        return {
          left: r.left, top: r.top, right: r.right, bottom: r.bottom,
          width: r.width, height: r.height,
          clientWidth: el.clientWidth, scrollWidth: el.scrollWidth,
          clientHeight: el.clientHeight, scrollHeight: el.scrollHeight,
          middleRightHitInside: inside(middleRightHit),
          bottomMiddleHitInside: inside(bottomMiddleHit),
        };
      };
      return {
        viewportWidth: window.innerWidth,
        viewportHeight: window.innerHeight,
        layoutWidth,
        documentWidth: document.documentElement.scrollWidth,
        bodyWidth: document.body.scrollWidth,
        search: action("#search-submit"),
        reset: action("#live-reset"),
        historyToggle: action("#history-toggle"),
        datasetToggle: action("#dataset-toggle"),
      };
    })()`);
    checkEqual(narrow390.viewportWidth, 390, "live 390px viewport applied");
    check(narrow390.documentWidth <= narrow390.viewportWidth, `live 390px document scrollWidth=${narrow390.documentWidth}`);
    check(narrow390.bodyWidth <= narrow390.viewportWidth, `live 390px body scrollWidth=${narrow390.bodyWidth}`);
    for (const [name, action] of Object.entries({
      search: narrow390.search,
      reset: narrow390.reset,
      historyToggle: narrow390.historyToggle,
      datasetToggle: narrow390.datasetToggle,
    })) {
      check(
        action.left >= 0 && action.right <= narrow390.layoutWidth + 0.5
          && action.scrollWidth <= action.clientWidth + 1 && action.scrollHeight <= action.clientHeight + 1,
        `live 390px ${name} action is not clipped horizontally or in its text (right=${action.right}, layout=${narrow390.layoutWidth})`,
      );
      check(action.middleRightHitInside && action.bottomMiddleHitInside, `live 390px ${name} action tail stays hit-testable`);
    }
    check(
      narrow390.search.bottom <= narrow390.viewportHeight && narrow390.reset.bottom <= narrow390.viewportHeight,
      `390px live primary actions stay on the first screen (bottom=${Math.round(narrow390.search.bottom)})`,
    );
    await session.send("Emulation.setDeviceMetricsOverride", {
      width: 1280,
      height: 900,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await delay(100);
    await session.click('[data-preset="code"]');
    await session.click("#search-submit");
    await session.waitFor(`document.querySelector('#matches input[value="duplicate"]') && !document.querySelector("#save-review").hidden`, 5000, "reviewable real results");
    checkEqual(await session.evaluate(`document.querySelector("#save-review").disabled`), true, "unconfirmed review cannot be saved");
    await session.click('#matches input[value="duplicate"]');
    await session.click("#complete-review");
    const preSave = await session.evaluate(`(() => ({
      confirmation: document.querySelector("#review-confirmation").textContent,
      saveDisabled: document.querySelector("#save-review").disabled,
      saveLabel: document.querySelector("#save-review").textContent,
    }))()`);
    check(preSave.confirmation.includes("可点击“保存到本机”"), "pre-save confirmation points to the enabled save button");
    checkEqual(preSave.saveDisabled, false, "completed review enables save");
    checkEqual(preSave.saveLabel, "保存到本机", "unsaved button is labelled as the save action");
    await session.send("Emulation.setDeviceMetricsOverride", {
      width: 390,
      height: 844,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await delay(150);
    const narrowReview = await session.evaluate(`(() => {
      const layoutWidth = document.documentElement.clientWidth;
      const box = (selector) => {
        const el = document.querySelector(selector);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return {
          text: el.textContent.trim(),
          left: r.left, top: r.top, right: r.right, bottom: r.bottom,
          width: r.width, height: r.height,
          clientWidth: el.clientWidth, scrollWidth: el.scrollWidth,
          clientHeight: el.clientHeight, scrollHeight: el.scrollHeight,
          hidden: el.hidden, disabled: el.disabled,
        };
      };
      return {
        viewportWidth: window.innerWidth,
        layoutWidth,
        documentWidth: document.documentElement.scrollWidth,
        complete: box("#complete-review"),
        save: box("#save-review"),
        reviewActions: box(".review-actions"),
        confirmation: box("#review-confirmation"),
      };
    })()`);
    checkEqual(narrowReview.viewportWidth, 390, "review 390px viewport applied");
    check(narrowReview.documentWidth <= narrowReview.viewportWidth, `review 390px document scrollWidth=${narrowReview.documentWidth}`);
    for (const [name, action] of Object.entries({ complete: narrowReview.complete, save: narrowReview.save })) {
      check(
        action.left >= 0 && action.right <= narrowReview.layoutWidth + 0.5
          && action.scrollWidth <= action.clientWidth + 1 && action.scrollHeight <= action.clientHeight + 1
          && action.right <= narrowReview.reviewActions.right + 0.5,
        `390px ${name} main action fits its row without clipping (right=${action.right}, row=${narrowReview.reviewActions.right})`,
      );
      check(!action.hidden && action.disabled === false && action.text.length > 0, `390px ${name} action remains labelled and usable before save`);
    }
    await session.click("#save-review");
    await session.waitFor(`document.querySelector("#review-save-status").textContent.includes("已保存复核")`, 5000, "SQLite save receipt");
    const receipt = await session.evaluate(`document.querySelector("#review-save-status").textContent`);
    const receiptId = receipt.match(/复核 ([a-f0-9]{8})/)[1];
    await session.waitFor(
      `document.querySelector("#status-announcer").textContent.includes(${JSON.stringify(receiptId)})`,
      1500,
      "save screen-reader announcement",
    );
    const savedAnnouncement = await session.evaluate(`(() => {
      const announcer = document.querySelector("#status-announcer");
      const status = document.querySelector("#review-save-status");
      return {
        announcer: announcer.textContent,
        role: announcer.getAttribute("role"),
        live: announcer.getAttribute("aria-live"),
        atomic: announcer.getAttribute("aria-atomic"),
        statusText: status.textContent,
        statusRole: status.getAttribute("role"),
        statusHidden: status.hidden,
      };
    })()`);
    check(savedAnnouncement.announcer.includes(receiptId) && savedAnnouncement.announcer.includes("复核历史"), "save success updates the shared screen-reader announcer with the receipt and history path");
    check(!savedAnnouncement.announcer.includes("可保存到本机") && !savedAnnouncement.announcer.includes("可点击"), "save announcement drops the stale pre-save instruction");
    checkEqual(savedAnnouncement.role, "status", "screen-reader announcer keeps the status role");
    checkEqual(savedAnnouncement.live, "polite", "screen-reader announcer keeps polite live updates");
    checkEqual(savedAnnouncement.atomic, "true", "screen-reader announcer replaces stale output atomically");
    check(savedAnnouncement.statusText.includes(receiptId) && savedAnnouncement.statusRole === "status" && savedAnnouncement.statusHidden === false, "inline save receipt stays visible and labelled with the same receipt");
    checkEqual(await session.evaluate(`document.querySelector('#matches input[value="duplicate"]').disabled`), true, "saved review is locked");
    const savedState = await session.evaluate(`(() => ({
      confirmation: document.querySelector("#review-confirmation").textContent,
      summary: document.querySelector("#review-summary").textContent,
      saveLabel: document.querySelector("#save-review").textContent,
      saveDisabled: document.querySelector("#save-review").disabled,
      historyVisible: !document.querySelector("#history-toggle").hidden,
      historyDisabled: document.querySelector("#history-toggle").disabled,
      historyExpanded: document.querySelector("#history-toggle").getAttribute("aria-expanded"),
    }))()`);
    check(savedState.confirmation.includes("已保存到本机") && savedState.confirmation.includes("复核历史"), "saved confirmation points to history instead of the save button");
    check(!savedState.confirmation.includes("可点击“保存到本机”"), "saved confirmation drops stale save-button instruction");
    check(savedState.summary.includes("已保存到本机") && !savedState.summary.includes("完成本轮复核后可保存到本机"), "saved summary matches locked save controls");
    checkEqual(savedState.saveLabel, "已保存到本机", "save button label reflects saved state");
    checkEqual(savedState.saveDisabled, true, "saved save button is disabled");
    checkEqual(savedState.historyVisible, true, "saved confirmation has a visible history entry");
    checkEqual(savedState.historyDisabled, false, "history entry remains actionable after save");
    checkEqual(savedState.historyExpanded, "false", "history entry remains ready to open after save");
    const saved390 = await session.evaluate(`(() => {
      const button = document.querySelector("#save-review");
      const r = button.getBoundingClientRect();
      return {
        viewportWidth: window.innerWidth,
        layoutWidth: document.documentElement.clientWidth,
        documentWidth: document.documentElement.scrollWidth,
        right: r.right,
        left: r.left,
        label: button.textContent.trim(),
        clientWidth: button.clientWidth,
        scrollWidth: button.scrollWidth,
        clientHeight: button.clientHeight,
        scrollHeight: button.scrollHeight,
        hidden: button.hidden,
        disabled: button.disabled,
      };
    })()`);
    checkEqual(saved390.viewportWidth, 390, "saved review stays at 390px viewport");
    check(
      saved390.documentWidth <= 390 && saved390.left >= 0 && saved390.right <= saved390.layoutWidth + 0.5
        && saved390.scrollWidth <= saved390.clientWidth + 1 && saved390.scrollHeight <= saved390.clientHeight + 1,
      `390px saved-state primary action is not clipped (right=${saved390.right}, layout=${saved390.layoutWidth})`,
    );
    check(saved390.label === "已保存到本机" && saved390.disabled && saved390.hidden === false, "390px saved-state button remains visible, labelled and disabled");
    await session.navigate(reviewUrl, `!document.querySelector("#history-toggle").hidden`, "fresh workbench with history");
    checkEqual(await session.evaluate(`document.querySelector("#review-history").hidden`), true, "reloaded workbench keeps history closed until requested");
    await session.click("#history-toggle");
    await session.waitFor(
      `!document.querySelector("#review-history").hidden && document.querySelectorAll("#review-history-list > li").length === 1`,
      5000,
      "saved review visible after reload",
    );
    const history = await session.evaluate(`document.querySelector("#review-history-list").textContent`);
    check(history.includes("重复") && receipt.includes(history.match(/复核 ([a-f0-9]{8})/)[1]), "history displays saved choice and matching receipt");
    check(history.includes("Proxy rule R-114 blocks local traffic"), "history resolves candidate title on read without storing text");
    check(history.includes("工单 900003") && history.includes("创建于 2020-03-01T00:00:00Z"), "history shows the candidate business id and creation time read from its dataset");
    check(!history.includes("ERR_PROXY_114"), "history omits issue text");
    check(history.includes("参考截止时间"), "history keeps cutoff context");
    await session.click("#close-review-history");
    checkEqual(await session.evaluate(`document.querySelector("#review-history").hidden`), true, "history panel can be closed again");
    checkEqual(await session.evaluate(`document.querySelector("#history-toggle").getAttribute("aria-expanded")`), "false", "history entry collapses with panel");
    await session.send("Emulation.setDeviceMetricsOverride", {
      width: 320,
      height: 800,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await delay(150);
    await session.evaluate(`window.scrollTo(0, 0)`);
    const narrowSearch = await session.evaluate(`(() => ({
      searchBottom: document.querySelector("#search-submit").getBoundingClientRect().bottom,
      viewportHeight: window.innerHeight,
      scrollWidth: document.documentElement.scrollWidth,
    }))()`);
    check(narrowSearch.scrollWidth <= 320, `narrow live form document scrollWidth=${narrowSearch.scrollWidth}`);
    check(
      narrowSearch.searchBottom <= narrowSearch.viewportHeight,
      `320px search submit is reachable on the first screen (bottom=${Math.round(narrowSearch.searchBottom)})`,
    );
    await session.click("#history-toggle");
    await session.waitFor(
      `!document.querySelector("#review-history").hidden && document.querySelectorAll("#review-history-list > li").length === 1`,
      5000,
      "history visible on narrow viewport",
    );
    const narrowHistory = await session.evaluate(`(() => {
      const box = (el) => {
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
      };
      const item = document.querySelector("#review-history-list > li");
      const candidate = item ? item.querySelector(".history-candidate") : null;
      return {
        viewportHeight: window.innerHeight,
        documentWidth: document.documentElement.scrollWidth,
        bodyWidth: document.body.scrollWidth,
        historyVisible: !document.querySelector("#review-history").hidden,
        historyText: document.querySelector("#review-history").innerText,
        firstItem: box(item),
        candidate: box(candidate),
        candidateText: candidate ? candidate.textContent : "",
      };
    })()`);
    check(narrowHistory.documentWidth <= 320, `narrow history document scrollWidth=${narrowHistory.documentWidth}`);
    check(narrowHistory.bodyWidth <= 320, `narrow history body scrollWidth=${narrowHistory.bodyWidth}`);
    check(narrowHistory.historyVisible && narrowHistory.historyText.includes("Proxy rule R-114 blocks local traffic"), "narrow viewport keeps saved review readable");
    check(
      narrowHistory.candidate && narrowHistory.candidate.height > 0
        && narrowHistory.candidate.top >= 0 && narrowHistory.candidate.bottom <= narrowHistory.viewportHeight + 0.5,
      `320px history candidate details are scrolled into the viewport (top=${narrowHistory.candidate && Math.round(narrowHistory.candidate.top)}, bottom=${narrowHistory.candidate && Math.round(narrowHistory.candidate.bottom)})`,
    );
    check(
      narrowHistory.firstItem && narrowHistory.firstItem.top >= 0
        && narrowHistory.firstItem.bottom <= narrowHistory.viewportHeight + 0.5,
      `320px history item is fully visible after loading (top=${narrowHistory.firstItem && Math.round(narrowHistory.firstItem.top)}, bottom=${narrowHistory.firstItem && Math.round(narrowHistory.firstItem.bottom)})`,
    );
    check(
      narrowHistory.candidateText.includes("工单 900003") && narrowHistory.candidateText.includes("创建于 2020-03-01T00:00:00Z")
        && narrowHistory.candidateText.includes("Proxy rule R-114 blocks local traffic"),
      "narrow history detail keeps business id, creation time and title",
    );
    await session.send("Emulation.setDeviceMetricsOverride", {
      width: 390,
      height: 844,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await delay(150);
    await session.navigate(reviewUrl, `!document.querySelector("#history-toggle").hidden`, "390px live workbench with history");
    await session.click("#history-toggle");
    await session.waitFor(
      `!document.querySelector("#review-history").hidden && document.querySelectorAll("#review-history-list > li").length === 1`,
      5000,
      "390px saved review history",
    );
    const history390 = await session.evaluate(`(() => {
      const box = (el) => {
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
      };
      const item = document.querySelector("#review-history-list > li");
      const candidate = item ? item.querySelector(".history-candidate") : null;
      const actionBudget = (selector) => {
        const el = document.querySelector(selector);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return {
          left: r.left, right: r.right, clientWidth: el.clientWidth, scrollWidth: el.scrollWidth,
          clientHeight: el.clientHeight, scrollHeight: el.scrollHeight,
        };
      };
      return {
        viewportWidth: window.innerWidth,
        viewportHeight: window.innerHeight,
        layoutWidth: document.documentElement.clientWidth,
        documentWidth: document.documentElement.scrollWidth,
        bodyWidth: document.body.scrollWidth,
        firstItem: box(item),
        candidate: box(candidate),
        candidateText: candidate ? candidate.textContent : "",
        historyText: document.querySelector("#review-history").innerText,
        toggleText: document.querySelector("#history-toggle").textContent,
        toggleExpanded: document.querySelector("#history-toggle").getAttribute("aria-expanded"),
        refreshAction: actionBudget("#refresh-review-history"),
        closeAction: actionBudget("#close-review-history"),
      };
    })()`);
    checkEqual(history390.viewportWidth, 390, "390px history viewport applied");
    check(history390.documentWidth <= 390 && history390.bodyWidth <= 390, `390px history has no horizontal overflow (document=${history390.documentWidth}, body=${history390.bodyWidth})`);
    checkEqual(history390.toggleExpanded, "true", "390px history toggle reflects open state");
    check(history390.toggleText.includes("收起"), "390px history toggle keeps an actionable close label");
    for (const [name, action] of Object.entries({ refresh: history390.refreshAction, close: history390.closeAction })) {
      check(
        action && action.left >= 0 && action.right <= history390.layoutWidth + 0.5
          && action.scrollWidth <= action.clientWidth + 1 && action.scrollHeight <= action.clientHeight + 1,
        `390px history ${name} action is not clipped (right=${action && action.right}, layout=${history390.layoutWidth})`,
      );
    }
    check(
      history390.firstItem && history390.firstItem.top >= 0
        && history390.firstItem.bottom <= history390.viewportHeight + 0.5,
      `390px history item is fully visible after loading (top=${history390.firstItem && Math.round(history390.firstItem.top)}, bottom=${history390.firstItem && Math.round(history390.firstItem.bottom)})`,
    );
    check(
      history390.candidate && history390.candidate.height > 0
        && history390.candidate.top >= 0 && history390.candidate.bottom <= history390.viewportHeight + 0.5,
      `390px history candidate details are visible in the viewport (top=${history390.candidate && Math.round(history390.candidate.top)}, bottom=${history390.candidate && Math.round(history390.candidate.bottom)})`,
    );
    check(
      history390.historyText.includes(receiptId) && history390.historyText.includes("工单 900003")
        && history390.historyText.includes("创建于 2020-03-01T00:00:00Z") && history390.historyText.includes("参考截止时间"),
      "390px history keeps receipt, business id, creation time and cutoff about the saved review",
    );
    await session.navigate(`${reviewUrl}/?mode=static`, `document.querySelectorAll("#case-picker button").length === 5`, "static view on live server");
    checkEqual(await session.evaluate(`document.querySelector("#review-history").hidden`), true, "static view hides local review history");
    checkEqual(await session.evaluate(`document.querySelector("#history-toggle").hidden`), true, "static view hides history entry");
    checkEqual(await session.evaluate(`performance.getEntriesByType("resource").some((entry) => entry.name.includes("workbench/reviews"))`), false, "static view never requests local history");
    await session.send("Emulation.setDeviceMetricsOverride", {
      width: liveViewport,
      height: 900,
      deviceScaleFactor: 1,
      mobile: false,
    });
  }

  // 7. 本机自有工单数据集：当前数据集标记、可复制示例、校验错误、导入、切换与复核绑定。
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: 1280,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await session.navigate(
    `${datasetServer.url}/`,
    `!document.querySelector("#dataset-toggle").hidden && document.querySelector("#dataset-name").textContent.includes("合成演示夹具")`,
    "dataset initial live",
  );
  const initialDataset = await session.evaluate(`(() => ({
    name: document.querySelector("#dataset-name").textContent,
    meta: document.querySelector("#dataset-meta").textContent,
    panelHidden: document.querySelector("#dataset-panel").hidden,
    exampleVisible: document.querySelector("#dataset-example").getClientRects().length > 0,
    historyVisible: !document.querySelector("#history-toggle").hidden,
    toggleExpanded: document.querySelector("#dataset-toggle").getAttribute("aria-expanded"),
  }))()`);
  check(initialDataset.name.includes("合成演示夹具"), "current dataset name is visible before import");
  check(initialDataset.meta.includes("34 条历史工单"), "dataset meta shows report count");
  check(initialDataset.meta.includes("时间边界") && initialDataset.meta.includes("2021-07-02T00:00:00Z"), "dataset meta shows persisted time range");
  check(initialDataset.meta.includes("合成演示数据") && initialDataset.meta.includes("复核与当前数据集绑定"), "dataset meta shows origin and review binding");
  checkEqual(initialDataset.panelHidden, true, "dataset import panel starts hidden");
  checkEqual(initialDataset.exampleVisible, false, "copyable example is not visible until panel opens");
  checkEqual(initialDataset.historyVisible, true, "local review history remains the task entry");
  checkEqual(initialDataset.toggleExpanded, "false", "dataset toggle starts collapsed");

  await session.click("#dataset-toggle");
  await session.waitFor(
    `!document.querySelector("#dataset-panel").hidden && document.querySelectorAll("#dataset-select option").length >= 1`,
    3000,
    "dataset panel open",
  );
  const exampleState = await session.evaluate(`(() => ({
    text: document.querySelector("#dataset-example").textContent,
    lines: document.querySelector("#dataset-example").textContent.trim().split("\\n").length,
    copyVisible: document.querySelector("#copy-dataset-example").getClientRects().length > 0,
    selectHidden: document.querySelector("#dataset-select").hidden,
    options: Array.from(document.querySelectorAll("#dataset-select option")).map((option) => option.textContent),
  }))()`);
  check(exampleState.text.includes('"id":"1001"') && exampleState.text.includes("ERR_PROXY_114"), "copyable JSONL example is visible in the import panel");
  checkEqual(exampleState.lines, 3, "copyable example has three JSONL records");
  checkEqual(exampleState.copyVisible, true, "copy example button is visible");
  check(!exampleState.selectHidden, "saved dataset selector is visible");
  check(exampleState.options.some((label) => label.includes("初始数据集：合成演示夹具")), "dataset selector lists the initial dataset");
  await session.click("#copy-dataset-example");
  await session.waitFor(`document.querySelector("#dataset-import-status").textContent.trim().length > 0`, 2000, "copy example feedback");
  const copyStatus = await session.evaluate(`document.querySelector("#dataset-import-status").textContent`);
  check(copyStatus.includes("示例") || copyStatus.includes("Ctrl+C") || copyStatus.includes("手动"), "copy example gives recoverable feedback");

  // 表单输入在数据集操作出错后保留。
  await session.fill("#query-title", "Preserved while importing");
  const badExtension = await session.evaluate(`(async () => {
    const input = document.querySelector("#dataset-file");
    const transfer = new DataTransfer();
    transfer.items.add(new File(["title,body\\n"], "tickets.txt", { type: "text/plain" }));
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 150));
    return {
      status: document.querySelector("#dataset-import-status").textContent,
      tone: document.querySelector("#dataset-import-status").dataset.tone || "",
      name: document.querySelector("#dataset-name").textContent,
      title: document.querySelector("#query-title").value,
    };
  })()`);
  check(badExtension.status.includes("仅支持 .jsonl"), "unsupported dataset extension is rejected with copy");
  checkEqual(badExtension.tone, "error", "unsupported extension shows error tone");
  checkEqual(badExtension.name, initialDataset.name, "rejected extension keeps current dataset");
  checkEqual(badExtension.title, "Preserved while importing", "rejected dataset import preserves ticket input");

  const oversizeDataset = await session.evaluate(`(async () => {
    const input = document.querySelector("#dataset-file");
    const transfer = new DataTransfer();
    transfer.items.add(new File([new Uint8Array(2 * 1024 * 1024 + 1)], "too-big.jsonl", { type: "application/json" }));
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 150));
    return {
      status: document.querySelector("#dataset-import-status").textContent,
      tone: document.querySelector("#dataset-import-status").dataset.tone || "",
      name: document.querySelector("#dataset-name").textContent,
    };
  })()`);
  check(oversizeDataset.status.includes("2 MB") && oversizeDataset.tone === "error", "oversize dataset is rejected before upload");
  checkEqual(oversizeDataset.name, initialDataset.name, "oversize dataset keeps current dataset");

  const invalidServerDataset = await session.evaluate(`(async () => {
    const input = document.querySelector("#dataset-file");
    const transfer = new DataTransfer();
    transfer.items.add(new File(['{"id":"1","title":"x"}\\nbad-record\\n'], "bad.jsonl", { type: "application/json" }));
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 400));
    return {
      status: document.querySelector("#dataset-import-status").textContent,
      tone: document.querySelector("#dataset-import-status").dataset.tone || "",
      name: document.querySelector("#dataset-name").textContent,
      panelHidden: document.querySelector("#dataset-panel").hidden,
      title: document.querySelector("#query-title").value,
    };
  })()`);
  check(invalidServerDataset.status.includes("导入失败") && invalidServerDataset.status.includes("缺少 body"), "server validation error detail is shown");
  checkEqual(invalidServerDataset.tone, "error", "server validation error uses error tone");
  checkEqual(invalidServerDataset.name, initialDataset.name, "server-rejected import keeps current dataset");
  checkEqual(invalidServerDataset.panelHidden, false, "server validation error keeps import panel open");
  checkEqual(invalidServerDataset.title, "Preserved while importing", "server-rejected import preserves ticket input");

  await session.evaluate(`(async () => {
    const input = document.querySelector("#dataset-file");
    const text = document.querySelector("#dataset-example").textContent;
    const transfer = new DataTransfer();
    transfer.items.add(new File([text], "team_upload.jsonl", { type: "application/x-ndjson" }));
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  await session.waitFor(
    `document.querySelector("#dataset-name").textContent === "team_upload.jsonl" && document.querySelector("#runtime-badge").dataset.origin === "custom_corpus" && document.querySelector("#dataset-panel").hidden`,
    6000,
    "dataset imported and active",
  );
  const importedState = await session.evaluate(`(() => ({
    name: document.querySelector("#dataset-name").textContent,
    meta: document.querySelector("#dataset-meta").textContent,
    badge: document.querySelector("#runtime-badge").textContent,
    origin: document.querySelector("#runtime-badge").dataset.origin,
    description: document.querySelector("#source-description").textContent,
    prompt: document.querySelector("#empty-prompt").textContent,
    panelHidden: document.querySelector("#dataset-panel").hidden,
    historyVisible: !document.querySelector("#history-toggle").hidden,
    focusedId: document.activeElement.id,
  }))()`);
  checkEqual(importedState.name, "team_upload.jsonl", "imported dataset becomes the current dataset");
  check(importedState.meta.includes("3 条历史工单") && importedState.meta.includes("自定义本地工单"), "current dataset meta updates after import");
  check(importedState.meta.includes("时间边界") && importedState.meta.includes("2024-03-01T08:15:00Z"), "imported dataset meta shows its own time range");
  check(importedState.meta.includes("复核与当前数据集绑定"), "custom dataset meta states review binding");
  checkEqual(importedState.origin, "custom_corpus", "imported dataset classified custom");
  check(importedState.badge.includes("自定义") && !importedState.badge.includes("合成"), "custom dataset badge has no synthetic wording");
  check(importedState.description.includes("本地工单数据集") && !importedState.description.includes("合成演示数据检索"), "custom source description names local dataset workflow");
  check(importedState.prompt.includes("已导入并切换到数据集") && importedState.prompt.includes("team_upload.jsonl"), "import success prompt names the active dataset");
  checkEqual(importedState.panelHidden, true, "successful import closes panel");
  checkEqual(importedState.historyVisible, true, "custom dataset keeps local review history available");
  checkEqual(importedState.focusedId, "query-title", "successful import focuses the ticket form");

  // 自定义数据集上的检索、人工判定与保存，历史明确标注所属数据集。
  await session.fill("#query-title", "Upload timeout with ERR_UPLOAD_500");
  await session.click("#time-details summary");
  await session.fill("#query-cutoff", "2024-07-01T00:00:00Z");
  await session.click("#search-submit");
  await session.waitFor(
    `document.querySelector("#result-summary:not([hidden])") && document.querySelectorAll("#matches .match").length === 1 && !document.querySelector("#save-review").hidden`,
    5000,
    "custom dataset search",
  );
  const customResult = await session.evaluate(`(() => ({
    title: document.querySelector("#matches .match h3").textContent,
    text: document.querySelector("#matches").innerText,
    summary: document.querySelector("#result-summary").innerText,
  }))()`);
  check(customResult.title.includes("Upload timeout with ERR_UPLOAD_500"), "custom dataset result shows candidate title");
  check(customResult.text.includes("ERR_UPLOAD_500"), "custom dataset evidence shows error code");
  check(
    customResult.text.includes("工单编号") && customResult.text.includes("101")
      && customResult.text.includes("来源") && customResult.text.includes("team_upload.jsonl"),
    "custom candidate shows its own business ticket number and dataset source",
  );
  check(
    customResult.text.includes("创建时间（UTC）") && customResult.text.includes("2024-01-05T09:00:00Z")
      && customResult.text.includes("创建时间早于参考截止时间 2024-07-01T00:00:00Z"),
    "custom candidate shows and verifies its creation time against the selected cutoff",
  );
  check(customResult.summary.includes("以下候选均创建于参考截止时间 2024-07-01T00:00:00Z 之前"), "custom result summary states its cutoff");
  check(
    !["score", "retrieval_sha256", "candidate_sha256", "candidate_count"].some((word) => customResult.text.toLowerCase().includes(word)),
    "custom candidate card hides internal diagnostics",
  );
  await session.click('#matches input[value="duplicate"]');
  await session.click("#complete-review");
  await session.click("#save-review");
  await session.waitFor(`document.querySelector("#review-save-status").textContent.includes("已保存复核")`, 5000, "custom review save receipt");
  const customReceipt = await session.evaluate(`document.querySelector("#review-save-status").textContent`);
  const customReceiptId = customReceipt.match(/复核 ([a-f0-9]{8})/)[1];
  await session.click("#history-toggle");
  await session.waitFor(
    `!document.querySelector("#review-history").hidden && document.querySelectorAll("#review-history-list > li").length === 1`,
    5000,
    "custom dataset history",
  );
  const customHistory = await session.evaluate(`document.querySelector("#review-history-list").textContent`);
  check(customHistory.includes("数据集 team_upload.jsonl"), "history labels the dataset binding");
  check(customHistory.includes("Upload timeout with ERR_UPLOAD_500"), "history resolves custom candidate title");
  check(customHistory.includes("工单 101") && customHistory.includes("创建于 2024-01-05T09:00:00Z"), "history shows the custom candidate business id and creation time");
  check(customHistory.includes(`复核 ${customReceiptId}`), "history shows the same receipt as save confirmation");
  check(customHistory.includes("重复"), "history shows saved verdict");
  await session.click("#close-review-history");

  // 切换数据集：历史只显示所属数据集的记录；切回后同一回执重新可见。
  await session.click("#dataset-toggle");
  await session.waitFor(`!document.querySelector("#dataset-panel").hidden && document.querySelectorAll("#dataset-select option").length >= 2 && !document.querySelector("#dataset-select-button").disabled`, 3000, "dataset switch options");
  await delay(200);
  await session.evaluate(`(() => {
    const select = document.querySelector("#dataset-select");
    const option = Array.from(select.options).find((item) => item.textContent.includes("初始数据集："));
    select.value = option.value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  await session.waitFor(`!document.querySelector("#dataset-select-button").disabled`, 2000, "initial dataset switch enabled");
  await session.click("#dataset-select-button");
  await session.waitFor(
    `document.querySelector("#dataset-name").textContent.includes("合成演示夹具") && document.querySelector("#runtime-badge").dataset.origin === "synthetic_fixture" && document.querySelector("#dataset-panel").hidden && document.querySelector("#dataset-import-status").textContent.includes("已切换到数据集")`,
    5000,
    "switch back to initial dataset",
  );
  checkEqual(await session.evaluate(`document.querySelectorAll("#matches .match").length`), 0, "dataset switch clears previous dataset results");
  await session.click("#history-toggle");
  await session.waitFor(
    `!document.querySelector("#review-history").hidden && document.querySelector("#review-history-status").textContent.includes("还没有保存的复核")`,
    5000,
    "initial dataset has no custom review history",
  );
  checkEqual(await session.evaluate(`document.querySelectorAll("#review-history-list > li").length`), 0, "custom review hidden under other dataset");
  await session.click("#close-review-history");
  await session.click("#dataset-toggle");
  await session.waitFor(`!document.querySelector("#dataset-panel").hidden && document.querySelectorAll("#dataset-select option").length >= 2 && !document.querySelector("#dataset-select-button").disabled`, 3000, "saved dataset option");
  await delay(200);
  await session.evaluate(`(() => {
    const select = document.querySelector("#dataset-select");
    const option = Array.from(select.options).find((item) => item.textContent.includes("已保存：team_upload.jsonl"));
    select.value = option.value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  await session.waitFor(`!document.querySelector("#dataset-select-button").disabled`, 2000, "saved dataset switch enabled");
  await session.click("#dataset-select-button");
  await session.waitFor(
    `document.querySelector("#dataset-name").textContent === "team_upload.jsonl" && document.querySelector("#runtime-badge").dataset.origin === "custom_corpus" && document.querySelector("#dataset-panel").hidden && document.querySelector("#dataset-import-status").textContent.includes("已切换到数据集")`,
    5000,
    "reselect saved custom dataset",
  );
  await session.click("#history-toggle");
  await session.waitFor(
    `!document.querySelector("#review-history").hidden && document.querySelectorAll("#review-history-list > li").length === 1`,
    5000,
    "saved review returns after reselect",
  );
  const reselectedHistory = await session.evaluate(`document.querySelector("#review-history-list").textContent`);
  check(reselectedHistory.includes(`复核 ${customReceiptId}`) && reselectedHistory.includes("数据集 team_upload.jsonl"), "reselect restores same receipt bound to dataset");
  await session.click("#close-review-history");

  // 重载页面：当前数据集与复核回执仍绑定一致。
  await session.navigate(
    `${datasetServer.url}/`,
    `document.querySelector("#dataset-name").textContent === "team_upload.jsonl" && !document.querySelector("#history-toggle").hidden`,
    "dataset reload with active custom data",
  );
  checkEqual(await session.evaluate(`document.querySelector("#runtime-badge").dataset.origin`), "custom_corpus", "reload keeps active custom dataset");
  await session.click("#history-toggle");
  await session.waitFor(
    `!document.querySelector("#review-history").hidden && document.querySelectorAll("#review-history-list > li").length === 1`,
    5000,
    "reload history",
  );
  check((await session.evaluate(`document.querySelector("#review-history-list").textContent`)).includes(`复核 ${customReceiptId}`), "reload shows the same saved receipt in history");

  // 320px 窄屏下数据集面板与示例仍不产生横向溢出。
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: 320,
    height: 800,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await delay(120);
  await session.click("#close-review-history");
  await session.evaluate(`window.scrollTo(0, 0)`);
  const narrowCustomSearch = await session.evaluate(`(() => ({
    searchBottom: document.querySelector("#search-submit").getBoundingClientRect().bottom,
    viewportHeight: window.innerHeight,
    scrollWidth: document.documentElement.scrollWidth,
  }))()`);
  check(
    narrowCustomSearch.searchBottom <= narrowCustomSearch.viewportHeight,
    `320px custom-dataset search submit is reachable on the first screen (bottom=${Math.round(narrowCustomSearch.searchBottom)})`,
  );
  check(narrowCustomSearch.scrollWidth <= 320, "custom dataset first screen has no horizontal overflow");
  await session.click("#dataset-toggle");
  await session.waitFor(`!document.querySelector("#dataset-panel").hidden && document.querySelectorAll("#dataset-select option").length >= 2`, 3000, "narrow dataset panel");
  const narrowDataset = await session.evaluate(`(() => ({
    documentWidth: document.documentElement.scrollWidth,
    bodyWidth: document.body.scrollWidth,
    exampleVisible: document.querySelector("#dataset-example").getClientRects().length > 0,
  }))()`);
  check(narrowDataset.documentWidth <= 320, `narrow dataset document scrollWidth=${narrowDataset.documentWidth}`);
  check(narrowDataset.bodyWidth <= 320, `narrow dataset body scrollWidth=${narrowDataset.bodyWidth}`);
  checkEqual(narrowDataset.exampleVisible, true, "narrow dataset panel keeps copyable example visible");
  await session.evaluate(`document.querySelector("#dataset-select").scrollIntoView({ block: "center" })`);
  await delay(100);
  const narrowDatasetPair = await session.evaluate(`(() => {
    const box = (el) => {
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return {
        left: r.left, top: r.top, right: r.right, bottom: r.bottom,
        width: r.width, height: r.height, visible: el.getClientRects().length > 0,
      };
    };
    const label = document.querySelector('label[for="dataset-select"]');
    const select = document.querySelector("#dataset-select");
    return {
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
      layoutWidth: document.documentElement.clientWidth,
      documentWidth: document.documentElement.scrollWidth,
      labelText: label ? label.textContent.trim() : null,
      label: box(label),
      select: box(select),
      labelControlMatches: !!(label && label.control === select),
      labelFor: label ? label.getAttribute("for") : null,
      selectId: select ? select.id : null,
      selectSelectedText: select && select.selectedOptions[0] ? select.selectedOptions[0].textContent : null,
      panelHidden: document.querySelector("#dataset-panel").hidden,
    };
  })()`);
  checkEqual(narrowDatasetPair.viewportWidth, 320, "320px dataset viewport applied");
  check(narrowDatasetPair.documentWidth <= 320, `320px dataset paired label/select has no horizontal overflow (${narrowDatasetPair.documentWidth})`);
  check(!narrowDatasetPair.panelHidden, "320px dataset panel remains open while checking the selector");
  checkEqual(narrowDatasetPair.labelText, "已保存数据集", "320px dataset selector keeps its label copy");
  check(narrowDatasetPair.labelFor === narrowDatasetPair.selectId && narrowDatasetPair.labelControlMatches, "320px dataset label stays programmatically paired with the select");
  check(
    narrowDatasetPair.label.visible && narrowDatasetPair.select.visible
      && narrowDatasetPair.label.top >= 0 && narrowDatasetPair.select.bottom <= narrowDatasetPair.viewportHeight + 0.5,
    "320px dataset label and select are both visible after revealing the selector",
  );
  check(
    Math.abs(narrowDatasetPair.label.left - narrowDatasetPair.select.left) <= 1
      && Math.abs(narrowDatasetPair.label.right - narrowDatasetPair.select.right) <= 1
      && narrowDatasetPair.select.left >= 0 && narrowDatasetPair.select.right <= narrowDatasetPair.layoutWidth + 0.5,
    "320px dataset label and select share the same narrow column",
  );
  check(
    narrowDatasetPair.label.bottom <= narrowDatasetPair.select.top + 0.5
      && narrowDatasetPair.select.top - narrowDatasetPair.label.bottom <= 16,
    "320px dataset label stays directly above its select box",
  );
  check(narrowDatasetPair.selectSelectedText && narrowDatasetPair.selectSelectedText.includes("team_upload.jsonl"), "320px dataset select still shows the saved custom dataset");
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: 390,
    height: 844,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await delay(150);
  await session.evaluate(`window.scrollTo(0, 0)`);
  const pair390 = await session.evaluate(`(() => {
    const box = (el) => {
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return {
        left: r.left, top: r.top, right: r.right, bottom: r.bottom,
        width: r.width, height: r.height, visible: el.getClientRects().length > 0,
      };
    };
    const label = document.querySelector('label[for="dataset-select"]');
    const select = document.querySelector("#dataset-select");
    return {
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
      layoutWidth: document.documentElement.clientWidth,
      documentWidth: document.documentElement.scrollWidth,
      labelText: label ? label.textContent.trim() : null,
      label: box(label),
      select: box(select),
      labelControlMatches: !!(label && label.control === select),
      selectSelectedText: select && select.selectedOptions[0] ? select.selectedOptions[0].textContent : null,
      panelHidden: document.querySelector("#dataset-panel").hidden,
    };
  })()`);
  checkEqual(pair390.viewportWidth, 390, "390px dataset viewport applied");
  check(pair390.documentWidth <= 390, `390px dataset paired label/select has no horizontal overflow (${pair390.documentWidth})`);
  check(!pair390.panelHidden && pair390.labelText === "已保存数据集" && pair390.labelControlMatches, "390px dataset label remains paired with the select");
  check(
    pair390.label.visible && pair390.select.visible
      && pair390.label.top >= 0 && pair390.select.bottom <= pair390.viewportHeight + 0.5,
    `390px dataset label and select are visible together at the narrow fold (label=${pair390.label && Math.round(pair390.label.top)}, selectBottom=${pair390.select && Math.round(pair390.select.bottom)})`,
  );
  check(
    Math.abs(pair390.label.left - pair390.select.left) <= 1
      && Math.abs(pair390.label.right - pair390.select.right) <= 1
      && pair390.select.right <= pair390.layoutWidth + 0.5
      && pair390.label.bottom <= pair390.select.top + 0.5
      && pair390.select.top - pair390.label.bottom <= 16,
    "390px dataset label sits directly above the same-width select box",
  );
  check(pair390.selectSelectedText && pair390.selectSelectedText.includes("team_upload.jsonl"), "390px dataset select keeps the saved custom dataset paired with its label");
  await session.send("Emulation.setDeviceMetricsOverride", {
    width: liveViewport,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false,
  });

  console.log(`workbench browser tests passed (${assertions} assertions)`);
} finally {
  await cleanup();
}
