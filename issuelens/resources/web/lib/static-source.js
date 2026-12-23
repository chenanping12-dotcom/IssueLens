// GitHub Pages 静态 hash-bound 合成回放数据源。
// 只读取发布清单列出的合成资源；先校验清单哈希再解析 bundle，校验失败即报错，
// 绝不在校验失败时把数据当作成功结果展示。

import { sha256Hex } from "./sha256.js";

export const CANONICAL_SYNTHETIC_CORPUS_SHA256 =
  "19eff4be8473d4c7665472fd33ef71209d00b5918af5106f5aea2493649384d4";
export const STATIC_TIMEOUT_MS = 12000;

export const ALLOWED_RELEASE_FILES = Object.freeze([
  "app.js",
  "data/demo_bundle.json",
  "index.html",
  "lib/contract.js",
  "lib/live-source.js",
  "lib/sha256.js",
  "lib/static-source.js",
  "styles.css",
]);

export class StaticSourceError extends Error {
  constructor(code, message) {
    super(message || code);
    this.name = "StaticSourceError";
    this.code = code;
  }
}

function normalizeBase(baseUrl) {
  let base = baseUrl instanceof URL
    ? new URL(baseUrl.href)
    : new URL(baseUrl || "./", globalThis.location?.href || "https://localhost/");
  if (!base.pathname.endsWith("/")) {
    base.pathname += "/";
  }
  return base;
}

export function createStaticSource(options = {}) {
  const base = normalizeBase(options.baseUrl);
  const fetchImpl = options.fetchImpl || globalThis.fetch?.bind(globalThis);
  if (typeof fetchImpl !== "function") {
    throw new StaticSourceError("static_unavailable", "fetch unavailable");
  }
  const timeoutMs = Number.isFinite(options.timeoutMs) && options.timeoutMs > 0
    ? options.timeoutMs
    : STATIC_TIMEOUT_MS;

  async function fetchBytes(relative) {
    const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
    let timer = null;
    let timedOut = false;
    const timeoutPromise = new Promise((_, reject) => {
      timer = setTimeout(() => {
        timedOut = true;
        if (controller) {
          try {
            controller.abort();
          } catch (error) {
            // abort 本身不应阻止超时拒绝。
          }
        }
        reject(new StaticSourceError("static_unavailable", "static asset timeout"));
      }, timeoutMs);
    });
    const operation = (async () => {
      let response;
      try {
        response = await fetchImpl(new URL(relative, base).toString(), {
          cache: "no-store",
          signal: controller ? controller.signal : undefined,
        });
      } catch (error) {
        throw new StaticSourceError("static_unavailable", "fetch failed");
      }
      if (!response || !response.ok) {
        throw new StaticSourceError("static_unavailable", "static asset unavailable");
      }
      try {
        return new Uint8Array(await response.arrayBuffer());
      } catch (error) {
        throw new StaticSourceError("static_unavailable", "static asset unreadable");
      }
    })();
    operation.catch(() => {});
    try {
      return await Promise.race([operation, timeoutPromise]);
    } catch (error) {
      if (error instanceof StaticSourceError) {
        throw error;
      }
      throw new StaticSourceError("static_unavailable", timedOut ? "static asset timeout" : "fetch failed");
    } finally {
      clearTimeout(timer);
    }
  }

  function parseJson(bytes, label) {
    try {
      return JSON.parse(new TextDecoder().decode(bytes));
    } catch (error) {
      throw new StaticSourceError("static_integrity", `${label} is not valid JSON`);
    }
  }

  async function load() {
    const manifestBytes = await fetchBytes("release_manifest.json");
    const manifest = parseJson(manifestBytes, "manifest");
    if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)
      || manifest.schema !== "issuelens-static-release/v1"
      || manifest.synthetic_only !== true
      || manifest.data_origin !== "synthetic_fixture"
      || manifest.public_data_policy !== "synthetic_fixture_only"
      || manifest.product_schema !== "issuelens-product-result/v1"
      || !Array.isArray(manifest.files)) {
      throw new StaticSourceError("static_integrity", "manifest schema mismatch");
    }
    const allowed = new Set(ALLOWED_RELEASE_FILES);
    const entries = new Map();
    for (const entry of manifest.files) {
      if (!entry || typeof entry !== "object"
        || typeof entry.path !== "string"
        || !allowed.has(entry.path)
        || typeof entry.sha256 !== "string"
        || !/^[0-9a-f]{64}$/.test(entry.sha256)
        || entries.has(entry.path)) {
        throw new StaticSourceError("static_integrity", "manifest file whitelist mismatch");
      }
      entries.set(entry.path, entry);
    }
    const expectedPaths = [...ALLOWED_RELEASE_FILES].sort();
    const listedPaths = [...entries.keys()].sort();
    if (entries.size !== manifest.files.length
      || JSON.stringify(listedPaths) !== JSON.stringify(expectedPaths)) {
      throw new StaticSourceError("static_integrity", "manifest file whitelist mismatch");
    }
    // 清单里的每个白名单资源都重新取字节并校验 SHA-256，避免只校验 bundle 而让
    // 被篡改的脚本/样式/页面继续被执行或展示。
    let bundleBytes = null;
    for (const relative of expectedPaths) {
      const bytes = await fetchBytes(relative);
      const expectedDigest = entries.get(relative).sha256;
      if (sha256Hex(bytes) !== expectedDigest) {
        throw new StaticSourceError("static_integrity", `digest mismatch: ${relative}`);
      }
      if (relative === "data/demo_bundle.json") {
        bundleBytes = bytes;
      }
    }
    if (!bundleBytes) {
      throw new StaticSourceError("static_integrity", "bundle missing from manifest");
    }
    const bundleDigest = sha256Hex(bundleBytes);
    const bundle = parseJson(bundleBytes, "bundle");
    if (!bundle || typeof bundle !== "object" || Array.isArray(bundle)
      || bundle.schema !== "issuelens-demo-bundle/v1"
      || bundle.synthetic !== true
      || bundle.data_origin !== "synthetic_fixture"
      || bundle.corpus_sha256 !== CANONICAL_SYNTHETIC_CORPUS_SHA256
      || bundle.product_schema !== "issuelens-product-result/v1"
      || !Array.isArray(bundle.cases)
      || bundle.cases.length !== 5) {
      throw new StaticSourceError("static_integrity", "bundle schema mismatch");
    }
    const meta = manifest.bundle;
    if (!meta || typeof meta !== "object"
      || meta.path !== "data/demo_bundle.json"
      || meta.sha256 !== bundleDigest
      || meta.case_count !== bundle.cases.length
      || meta.data_origin !== "synthetic_fixture"
      || meta.corpus_sha256 !== CANONICAL_SYNTHETIC_CORPUS_SHA256
      || meta.corpus_sha256 !== bundle.corpus_sha256
      || meta.retrieval_sha256 !== bundle.retrieval?.retrieval_sha256
      || meta.candidate_sha256 !== bundle.retrieval?.candidate_sha256) {
      throw new StaticSourceError("static_integrity", "bundle identity mismatch");
    }
    const caseIds = new Set();
    for (const caseDef of bundle.cases) {
      if (!caseDef || typeof caseDef !== "object"
        || typeof caseDef.id !== "string"
        || typeof caseDef.label !== "string"
        || typeof caseDef.description !== "string"
        || !caseDef.request || typeof caseDef.request !== "object"
        || !caseDef.response || typeof caseDef.response !== "object"
        || caseIds.has(caseDef.id)) {
        throw new StaticSourceError("static_integrity", "bundle case malformed");
      }
      if (Object.prototype.hasOwnProperty.call(caseDef, "display_request")) {
        const shown = caseDef.display_request;
        if (!shown || typeof shown !== "object" || Array.isArray(shown)
          || typeof shown.title !== "string" || !shown.title.trim()
          || typeof shown.body !== "string") {
          throw new StaticSourceError("static_integrity", "display request malformed");
        }
        const shownText = `${shown.title}\n${shown.body}`.toLowerCase();
        for (const hidden of [caseDef.request.title, caseDef.request.body, caseDef.id]) {
          if (typeof hidden === "string" && hidden.trim()
            && shownText.includes(hidden.trim().toLowerCase())) {
            throw new StaticSourceError("static_integrity", "display request exposes raw fixture text");
          }
        }
      }
      if (caseDef.id === "low-confidence" && !caseDef.display_request) {
        throw new StaticSourceError("static_integrity", "low-confidence display request missing");
      }
      caseIds.add(caseDef.id);
    }
    return { manifest, bundle };
  }

  return { mode: "static", load };
}
