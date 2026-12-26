// Capture real headless-browser screenshots through Chrome DevTools Protocol.
// Invoked by scripts/capture_workbench_screenshots.py with ISSUELENS_CAPTURE_URL
// (ephemeral canonical synthetic workbench, local reviews enabled) and
// ISSUELENS_SCREENSHOT_DIR (defaults to docs/screenshots).

import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const baseUrl = process.env.ISSUELENS_CAPTURE_URL;
if (!baseUrl) {
  console.error("ISSUELENS_CAPTURE_URL is required; run scripts/capture_workbench_screenshots.py");
  process.exit(2);
}
const repoDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const outputDir = process.env.ISSUELENS_SCREENSHOT_DIR || path.join(repoDir, "docs", "screenshots");
fs.mkdirSync(outputDir, { recursive: true });

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function findBrowser() {
  const fromEnv = process.env.ISSUELENS_BROWSER_PATH;
  if (fromEnv && fs.existsSync(fromEnv)) return fromEnv;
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
    if (fs.existsSync(candidate)) return candidate;
  }
  const pathDirs = (process.env.PATH || "").split(path.delimiter);
  const names = process.platform === "win32"
    ? ["msedge.exe", "chrome.exe"]
    : ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "msedge"];
  for (const directory of pathDirs) {
    for (const name of names) {
      const candidate = path.join(directory, name);
      if (fs.existsSync(candidate)) return candidate;
    }
  }
  return "";
}

const browserPath = findBrowser();
if (!browserPath || typeof WebSocket === "undefined") {
  console.error("No Chromium/Edge browser or WebSocket support available for screenshots");
  process.exit(2);
}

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
      if (!message.id || !this.pending.has(message.id)) return;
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
        if (value) return value;
      } catch (error) {
        lastError = error.message;
      }
      await delay(80);
    }
    throw new Error(`Timed out waiting for ${label}: ${expression}${lastError ? ` (${lastError})` : ""}`);
  }

  async navigate(url, waitExpression, label, timeoutMs = 10000) {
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
    if (!clicked) throw new Error(`click selector not found: ${selector}`);
  }

  async setViewport(width, height) {
    await this.send("Emulation.setDeviceMetricsOverride", {
      width,
      height,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await delay(120);
  }

  async screenshot(fileName) {
    const metrics = await this.send("Page.getLayoutMetrics");
    const content = metrics.cssContentSize || metrics.contentSize;
    const width = Math.max(1, Math.ceil(content.width));
    const height = Math.max(1, Math.ceil(content.height));
    const result = await this.send("Page.captureScreenshot", {
      format: "png",
      captureBeyondViewport: true,
      clip: { x: 0, y: 0, width, height, scale: 1 },
    });
    const target = path.join(outputDir, fileName);
    fs.writeFileSync(target, Buffer.from(result.data, "base64"));
    const size = fs.statSync(target).size;
    if (size < 15_000) {
      throw new Error(`screenshot ${fileName} unexpectedly small (${size} bytes)`);
    }
    console.log(`saved ${path.relative(repoDir, target)} (${size} bytes, ${width}x${height})`);
    return { file: fileName, width, height, bytes: size };
  }

  close() {
    if (this.ws) this.ws.close();
  }
}

let browserProcess = null;
let profileDir = "";
let session = null;
const shots = [];

try {
  profileDir = fs.mkdtempSync(path.join(os.tmpdir(), "issuelens-shots-browser-"));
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
      const lines = fs.readFileSync(portFile, "utf8").trim().split(/\r?\n/);
      if (lines[0]) {
        devtoolsPort = lines[0];
        break;
      }
    }
    if (browserProcess.exitCode !== null) {
      throw new Error(`browser exited early with code ${browserProcess.exitCode}`);
    }
    await delay(80);
  }
  if (!devtoolsPort) throw new Error("browser DevTools port was not ready");
  let target = null;
  const targetStarted = Date.now();
  while (!target && Date.now() - targetStarted < 8000) {
    const response = await fetch(`http://127.0.0.1:${devtoolsPort}/json/list`);
    const targets = await response.json();
    target = targets.find((item) => item.type === "page" && item.webSocketDebuggerUrl);
    if (!target) await delay(100);
  }
  if (!target) throw new Error("browser page target was not found");
  session = new CdpSession(target.webSocketDebuggerUrl);
  await session.open();
  await session.send("Page.enable");
  await session.send("Runtime.enable");
  await session.setViewport(1280, 900);

  // 1. Live first screen with synthetic badge, task sentence and empty prompt.
  await session.navigate(
    `${baseUrl}/`,
    `document.querySelector("#live-panel:not([hidden])") && !document.querySelector("#history-toggle").hidden && document.querySelector("#runtime-badge").dataset.origin === "synthetic_fixture"`,
    "live synthetic workbench",
  );
  await session.evaluate(`document.querySelector("#query-title").focus()`);
  await delay(150);
  shots.push(await session.screenshot("01-live-desktop-empty.png"));

  // 2. Browser-only local text import (fills the form, never auto-searches).
  await session.evaluate(`(async () => {
    const input = document.querySelector("#import-file");
    const transfer = new DataTransfer();
    transfer.items.add(new File([
      "Checkout fails with ERR_PROXY_114\\nAfter enabling rule R-114, checkout requests fail with ERR_PROXY_114.\\n"
    ], "checkout-ticket.txt", { type: "text/plain" }));
    input.files = transfer.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
    await new Promise((resolve) => setTimeout(resolve, 200));
  })()`);
  await session.waitFor(`document.querySelector("#import-status").dataset.tone === "ok"`, 3000, "import status");
  shots.push(await session.screenshot("02-live-local-import.png"));

  // 3. Live search with candidate clues and human review.
  await session.click('[data-preset="code"]');
  await session.click("#search-submit");
  await session.waitFor(
    `document.querySelectorAll("#matches .match").length >= 3 && !document.querySelector("#review-panel").hidden && !document.querySelector("#save-review").hidden`,
    8000,
    "live search results",
  );
  await session.click('#matches input[type="radio"][value="duplicate"]');
  await session.click("#complete-review");
  await session.waitFor(`!document.querySelector("#review-confirmation").hidden`, 3000, "review confirmation");
  shots.push(await session.screenshot("03-live-results-review.png"));

  // 4. Save and open the on-demand review history task entry.
  await session.click("#save-review");
  await session.waitFor(`document.querySelector("#review-save-status").textContent.includes("已保存复核")`, 5000, "save receipt");
  await session.click("#history-toggle");
  await session.waitFor(
    `!document.querySelector("#review-history").hidden && document.querySelectorAll("#review-history-list > li").length === 1`,
    5000,
    "review history list",
  );
  await session.evaluate(`document.querySelector("#review-history").scrollIntoView({ block: "start" })`);
  await delay(150);
  shots.push(await session.screenshot("04-live-history.png"));

  // 5. Static read-only replay (desktop) with the first fixed case.
  await session.navigate(
    `${baseUrl}/?mode=static`,
    `document.querySelectorAll("#case-picker button").length === 5 && !document.querySelector("#result-summary").hidden`,
    "static replay",
  );
  shots.push(await session.screenshot("05-static-desktop.png"));

  // 6. Static low-confidence state: candidates and clues only, no verdict UI.
  await session.click("#case-picker li:nth-child(4) button");
  await session.waitFor(
    `document.querySelector("#result-summary").innerText.includes("匹配线索较少") && document.querySelector("#matches .match")`,
    3000,
    "static low confidence",
  );
  shots.push(await session.screenshot("06-static-low-confidence.png"));

  // 7. Live 320px narrow viewport with candidates (no horizontal overflow).
  await session.setViewport(320, 800);
  await session.navigate(
    `${baseUrl}/`,
    `document.querySelector("#live-panel:not([hidden])") && !document.querySelector("#history-toggle").hidden`,
    "live workbench on narrow viewport",
  );
  await session.click('[data-preset="code"]');
  await session.click("#search-submit");
  await session.waitFor(`document.querySelectorAll("#matches .match").length >= 3`, 8000, "narrow live results");
  const narrow = await session.evaluate(`({
    documentWidth: document.documentElement.scrollWidth,
    bodyWidth: document.body.scrollWidth,
    viewport: window.innerWidth,
  })`);
  if (narrow.documentWidth > 320 || narrow.bodyWidth > 320) {
    throw new Error(`narrow viewport overflows: ${JSON.stringify(narrow)}`);
  }
  shots.push(await session.screenshot("07-live-mobile-320.png"));

  console.log(JSON.stringify({ status: "ok", screenshots: shots }));
} finally {
  try {
    if (session) session.close();
  } catch (error) {
    // Ignore cleanup errors.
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
}
