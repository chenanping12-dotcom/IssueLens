// 用 Node.js 执行零依赖前端 adapter / 数据源测试（不依赖任何 npm 包）。
// 由 tests/test_workbench.py 在存在 node 时调用；也设置 WORKBENCH_BASE_URL
// 对真实本机 HTTP 服务逐场景比较静态回放与 live 产品结果。

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";

const webDir = process.env.ISSUELENS_WEB_DIR || path.resolve("issuelens/resources/web");
const baseUrlEnv = process.env.ISSUELENS_WORKBENCH_BASE_URL || "";
let assertions = 0;

function check(condition, message) {
  assertions += 1;
  assert.ok(condition, message);
}

function checkEqual(actual, expected, message) {
  assertions += 1;
  assert.deepStrictEqual(actual, expected, message);
}

function checkContractError(fn, message) {
  assertions += 1;
  assert.throws(fn, (error) => error instanceof ContractError && error.code === "bad_response", message);
}

async function settleWithin(promise, ms, label) {
  let timer = null;
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`${label} did not settle within ${ms}ms`)), ms);
  });
  try {
    return await Promise.race([promise, guard]);
  } finally {
    clearTimeout(timer);
  }
}

async function importWebModule(relative) {
  return import(pathToFileURL(path.join(webDir, relative)).href);
}

const { sha256Hex } = await importWebModule("lib/sha256.js");
const {
  PRODUCT_SCHEMA,
  LIVE_DEFAULT_CUTOFF,
  LIVE_DEFAULT_TOP_K,
  DATA_ORIGINS,
  classifyDataSource,
  adaptSearchResponse,
  adaptErrorResult,
  buildClues,
  ContractError,
} = await importWebModule("lib/contract.js");
const {
  createStaticSource,
  StaticSourceError,
  ALLOWED_RELEASE_FILES,
  CANONICAL_SYNTHETIC_CORPUS_SHA256,
} = await importWebModule("lib/static-source.js");
const { createLiveClient, LiveRequestError } = await importWebModule("lib/live-source.js");

// 1. SHA-256 与 Node crypto 对照，确保静态清单 hash-bound 校验可靠。
checkEqual(
  sha256Hex(new TextEncoder().encode("abc")),
  "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
  "sha256 abc",
);
checkEqual(
  sha256Hex(""),
  "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "sha256 empty",
);
for (const length of [1, 55, 56, 63, 64, 65, 127, 128, 129, 300, 1000]) {
  const bytes = crypto.randomBytes(length);
  checkEqual(sha256Hex(new Uint8Array(bytes)), crypto.createHash("sha256").update(bytes).digest("hex"), `sha256 length ${length}`);
}

// 2. 清单与已提交静态资源哈希一致、只含白名单合成资源。
const manifestPath = path.join(webDir, "release_manifest.json");
const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
checkEqual(manifest.schema, "issuelens-static-release/v1", "manifest schema");
checkEqual(manifest.synthetic_only, true, "manifest synthetic only");
checkEqual(manifest.data_origin, "synthetic_fixture", "manifest data origin");
checkEqual(manifest.public_data_policy, "synthetic_fixture_only", "manifest public data policy");
checkEqual(
  manifest.files.map((entry) => entry.path).sort(),
  [...ALLOWED_RELEASE_FILES].sort(),
  "manifest whitelist matches client allowlist",
);
for (const entry of manifest.files) {
  const bytes = fs.readFileSync(path.join(webDir, entry.path));
  checkEqual(sha256Hex(new Uint8Array(bytes)), entry.sha256, `manifest digest ${entry.path}`);
}
const bundlePath = path.join(webDir, "data", "demo_bundle.json");
const bundleBytes = fs.readFileSync(bundlePath);
const bundle = JSON.parse(bundleBytes.toString("utf8"));
checkEqual(bundle.schema, "issuelens-demo-bundle/v1", "bundle schema");
checkEqual(bundle.synthetic, true, "bundle synthetic");
checkEqual(bundle.data_origin, "synthetic_fixture", "bundle data origin");
checkEqual(bundle.product_schema, PRODUCT_SCHEMA, "bundle product schema");
checkEqual(bundle.cases.length, 5, "bundle has five fixed cases");
checkEqual(bundle.corpus_sha256, CANONICAL_SYNTHETIC_CORPUS_SHA256, "bundle canonical corpus hash");
checkEqual(manifest.bundle.corpus_sha256, CANONICAL_SYNTHETIC_CORPUS_SHA256, "manifest canonical corpus hash");
checkEqual(manifest.bundle.data_origin, "synthetic_fixture", "manifest bundle data origin");
checkEqual(sha256Hex(new Uint8Array(bundleBytes)), manifest.bundle.sha256, "manifest bundle digest");
checkEqual(bundle.corpus_sha256, manifest.bundle.corpus_sha256, "manifest corpus identity");
checkEqual(bundle.retrieval.retrieval_sha256, manifest.bundle.retrieval_sha256, "manifest retrieval identity");
checkEqual(LIVE_DEFAULT_CUTOFF, bundle.live_defaults.cutoff, "live default cutoff matches bundle");
checkEqual(LIVE_DEFAULT_TOP_K, bundle.live_defaults.top_k, "live default top_k matches bundle");

// 3. 静态数据源在 Node 中用 file fetch 加载并通过哈希校验；篡改必须失败。
const siteBase = new URL("./", pathToFileURL(path.join(webDir, "index.html")));
function makeFileFetch(tamper = {}) {
  const calls = [];
  const fetchImpl = async (url) => {
    calls.push(String(url));
    const parsed = new URL(String(url));
    if (parsed.protocol !== "file:") {
      throw new Error("unexpected protocol");
    }
    const filePath = fileURLToPath(parsed);
    if (Object.prototype.hasOwnProperty.call(tamper, filePath)) {
      return new Response(tamper[filePath], { status: 200 });
    }
    if (!fs.existsSync(filePath)) {
      return new Response("missing", { status: 404 });
    }
    return new Response(fs.readFileSync(filePath), { status: 200 });
  };
  return { fetchImpl, calls };
}

{
  const { fetchImpl } = makeFileFetch();
  const source = createStaticSource({ baseUrl: siteBase, fetchImpl });
  const loaded = await source.load();
  checkEqual(loaded.bundle.cases.length, 5, "static source loads 5 cases");
  checkEqual(loaded.bundle.synthetic, true, "static source synthetic");
}
{
  const tamperedBundle = Buffer.from(bundleBytes.toString("utf8").replace('"synthetic": true', '"synthetic": false'));
  const { fetchImpl } = makeFileFetch({ [bundlePath]: tamperedBundle });
  const source = createStaticSource({ baseUrl: siteBase, fetchImpl });
  await assert.rejects(
    () => source.load(),
    (error) => error instanceof StaticSourceError && error.code === "static_integrity",
  );
  assertions += 1;
}
{
  const tamperedManifest = Buffer.from(JSON.stringify({ ...manifest, synthetic_only: false }));
  const { fetchImpl } = makeFileFetch({
    [path.join(webDir, "release_manifest.json")]: tamperedManifest,
  });
  const source = createStaticSource({ baseUrl: siteBase, fetchImpl });
  await assert.rejects(
    () => source.load(),
    (error) => error instanceof StaticSourceError && error.code === "static_integrity",
  );
  assertions += 1;
}
{
  // 自定义/非 canonical bundle 即使重算全部哈希与 data_origin、synthetic 标志也必须拒绝。
  const forgedBundle = {
    ...bundle,
    data_origin: "custom_corpus",
    corpus_sha256: "0".repeat(64),
  };
  const forgedBundleBytes = Buffer.from(JSON.stringify(forgedBundle));
  const forgedManifest = {
    ...manifest,
    data_origin: "custom_corpus",
    bundle: {
      ...manifest.bundle,
      sha256: sha256Hex(new Uint8Array(forgedBundleBytes)),
      data_origin: "custom_corpus",
      corpus_sha256: forgedBundle.corpus_sha256,
    },
    files: manifest.files.map((entry) => entry.path === "data/demo_bundle.json"
      ? { ...entry, sha256: sha256Hex(new Uint8Array(forgedBundleBytes)), bytes: forgedBundleBytes.length }
      : entry),
  };
  const { fetchImpl } = makeFileFetch({
    [bundlePath]: forgedBundleBytes,
    [path.join(webDir, "release_manifest.json")]: Buffer.from(JSON.stringify(forgedManifest)),
  });
  const source = createStaticSource({ baseUrl: siteBase, fetchImpl });
  await assert.rejects(
    () => source.load(),
    (error) => error instanceof StaticSourceError && error.code === "static_integrity",
  );
  assertions += 1;
}
{
  // 发布清单本身缺少/伪造 provenance 时 fail closed。
  const forgedManifest = {
    ...manifest,
    data_origin: "custom_corpus",
    bundle: { ...manifest.bundle, data_origin: "custom_corpus", corpus_sha256: "0".repeat(64) },
  };
  const { fetchImpl } = makeFileFetch({
    [path.join(webDir, "release_manifest.json")]: Buffer.from(JSON.stringify(forgedManifest)),
  });
  const source = createStaticSource({ baseUrl: siteBase, fetchImpl });
  await assert.rejects(
    () => source.load(),
    (error) => error instanceof StaticSourceError && error.code === "static_integrity",
  );
  assertions += 1;
}
{
  // 静态资源 12s 全生命周期超时同样覆盖 response.arrayBuffer() 挂起。
  const fetchImpl = async () => ({ ok: true, status: 200, arrayBuffer: () => new Promise(() => {}) });
  const source = createStaticSource({ baseUrl: siteBase, fetchImpl, timeoutMs: 25 });
  const started = Date.now();
  await assert.rejects(
    () => source.load(),
    (error) => error instanceof StaticSourceError && error.code === "static_unavailable",
  );
  check(Date.now() - started < 1000, "static fetch timeout covers body lifecycle");
}

// 4. 产品结果契约：五种场景 + 禁止字段泄漏 + 低置信/空结果不误导。
const expectedStatus = {
  "error-code-match": "ok",
  "paraphrase": "ok",
  "time-cutoff": "ok",
  "low-confidence": "low_confidence",
  "no-history": "empty",
};
const forbiddenProductStrings = [
  "score", "retrieval_sha256", "candidate_sha256",
  "candidate_count", "rrf", "qrels",
];
for (const caseDef of bundle.cases) {
  const query = {
    title: caseDef.request.title,
    description: caseDef.request.body,
    cutoff: caseDef.request.cutoff,
  };
  const product = adaptSearchResponse(caseDef.response, { mode: "static", query });
  checkEqual(product.schema, PRODUCT_SCHEMA, `${caseDef.id} product schema`);
  checkEqual(product.status, expectedStatus[caseDef.id], `${caseDef.id} status`);
  checkEqual(product.mode, "static", `${caseDef.id} mode`);
  checkEqual(product.matches.length, caseDef.response.results.length, `${caseDef.id} match count`);
  for (const match of product.matches) {
    checkEqual(
      Object.keys(match).sort(),
      [
        "clues", "createdUtc", "description", "evidence", "explanation", "judgment",
        "key", "position", "source", "ticketId", "title",
      ],
      `${caseDef.id} match keys`,
    );
  }
  for (let index = 0; index < product.matches.length; index += 1) {
    const match = product.matches[index];
    const rawResult = caseDef.response.results[index];
    checkEqual(match.ticketId, rawResult.id, `${caseDef.id} match ${index + 1} business ticket id`);
    checkEqual(match.createdUtc, rawResult.evidence.created_utc, `${caseDef.id} match ${index + 1} created time`);
    checkEqual(match.source, rawResult.evidence.source, `${caseDef.id} match ${index + 1} source`);
    check(match.createdUtc < caseDef.request.cutoff, `${caseDef.id} match ${index + 1} created before cutoff`);
    check(/^\d{1,64}$/.test(match.ticketId), `${caseDef.id} match ${index + 1} business id only`);
  }
  const rendered = JSON.stringify(product);
  for (const forbidden of forbiddenProductStrings) {
    check(!rendered.toLowerCase().includes(forbidden.toLowerCase()), `${caseDef.id} leaked ${forbidden}`);
  }
  if (caseDef.id === "error-code-match") {
    checkEqual(product.evidence, "sufficient", "error-code evidence sufficient");
    checkEqual(product.judgment, "duplicate", "error-code duplicate suggestion");
    const clueTexts = product.matches[0].clues.map((clue) => clue.text);
    check(clueTexts.includes("ERR_PROXY_114"), "error-code clue visible");
    check(clueTexts.includes("R-114"), "rule id clue visible");
  }
  if (caseDef.id === "paraphrase") {
    checkEqual(product.evidence, "sufficient", "paraphrase evidence sufficient");
    checkEqual(product.judgment, "duplicate", "paraphrase duplicate suggestion");
    check(product.matches[0].clues.some((clue) => clue.kind === "keyword"), "paraphrase keyword clue");
  }
  if (caseDef.id === "time-cutoff") {
    checkEqual(product.judgment, "duplicate", "cutoff duplicate suggestion");
    for (const result of caseDef.response.results) {
      check(!["900109", "900110", "900111"].includes(result.id), "cutoff excludes self/same/future");
    }
  }
  if (caseDef.id === "low-confidence") {
    checkEqual(caseDef.request.title, "the and of", "low confidence raw fixture request retained internally");
    check(caseDef.display_request && typeof caseDef.display_request.title === "string", "low confidence has neutral display request");
    const shownText = `${caseDef.display_request.title}\n${caseDef.display_request.body}`.toLowerCase();
    check(!shownText.includes(caseDef.request.title.toLowerCase()), "low confidence display hides raw stopword query");
    check(!shownText.includes(caseDef.id), "low confidence display hides internal case id");
    check(!shownText.includes("900104"), "low confidence display hides internal query id");
    checkEqual(product.evidence, "insufficient", "low confidence evidence insufficient");
    checkEqual(product.judgment, "unknown", "low confidence judgment unknown");
    for (const match of product.matches) {
      checkEqual(match.evidence, "insufficient", "low confidence match insufficient");
      checkEqual(match.judgment, "unknown", "low confidence match unknown");
    }
    check(product.message.includes("不能据此判定"), "low confidence wording avoids misleading verdict");
    check(!product.message.includes("泛词"), "low confidence wording drops generic-word tutorial copy");
    check(!JSON.stringify(product.nextSteps).includes("错误码"), "low confidence next steps avoid fixture-specific words");
    checkEqual(product.matches[0].clues.length, 0, "stopword-only query has no clues");
    check(!["duplicate", "similar", "irrelevant"].includes(product.judgment), "low confidence not misleading");
  }
  if (caseDef.id === "no-history") {
    checkEqual(product.evidence, "none", "empty evidence none");
    checkEqual(product.judgment, "unknown", "empty judgment unknown");
    checkEqual(product.matches.length, 0, "empty matches none");
    checkEqual(product.empty.reason, "no_candidates_before_cutoff", "empty reason");
    check(product.message.includes("无法判断"), "empty message avoids misleading verdict");
    check(product.nextSteps.some((step) => step.kind === "next-case"), "static next steps");
  }
}
{
  const base = {
    status: "ok",
    results: [{
      rank: 1,
      id: "900002",
      score: 0.1,
      evidence: {
        title: "t",
        snippet: "s",
        created_utc: "2020-02-01T00:00:00Z",
        source: "test_fixture",
      },
    }],
  };
  const missingId = {
    ...base,
    results: [{ ...base.results[0], id: "" }],
  };
  const missingCreated = {
    ...base,
    results: [{ ...base.results[0], evidence: { ...base.results[0].evidence, created_utc: "" } }],
  };
  const badCreated = {
    ...base,
    results: [{
      ...base.results[0],
      evidence: { ...base.results[0].evidence, created_utc: "2020-02-01 00:00:00" },
    }],
  };
  const missingSource = {
    ...base,
    results: [{ ...base.results[0], evidence: { ...base.results[0].evidence, source: "" } }],
  };
  for (const [name, raw] of [
    ["missing business ticket id", missingId],
    ["missing candidate created time", missingCreated],
    ["non-UTC candidate created time", badCreated],
    ["missing candidate source", missingSource],
  ]) {
    checkContractError(
      () => adaptSearchResponse(raw, { mode: "live", query: { title: "x", description: "", cutoff: LIVE_DEFAULT_CUTOFF } }),
      `contract rejects ${name}`,
    );
  }
  const verified = adaptSearchResponse(base, {
    mode: "live",
    query: { title: "x", description: "", cutoff: LIVE_DEFAULT_CUTOFF },
  });
  checkEqual(verified.matches[0].ticketId, "900002", "business ticket id reaches product match");
  checkEqual(verified.matches[0].createdUtc, "2020-02-01T00:00:00Z", "created time reaches product match");
  checkEqual(verified.matches[0].source, "test_fixture", "source reaches product match");
  const serialized = JSON.stringify(verified);
  check(!serialized.includes("score") && !serialized.includes("rank"), "rank and score remain hidden from product");
}

// no_matching_terms 状态同样保持未知且给出下一步。
{
  const product = adaptSearchResponse(
    { status: "empty", low_confidence: false, empty_reason: "no_matching_terms", results: [] },
    { mode: "live", query: { title: "zzz", description: "", cutoff: LIVE_DEFAULT_CUTOFF } },
  );
  checkEqual(product.schema, PRODUCT_SCHEMA, "no_matching_terms schema");
  checkEqual(product.status, "empty", "no_matching_terms status");
  checkEqual(product.judgment, "unknown", "no_matching_terms judgment");
  checkEqual(product.evidence, "none", "no_matching_terms evidence");
  check(product.message.includes("无法判断"), "no_matching_terms message");
  check(!product.message.includes("泛词"), "no_matching_terms drops generic-word tutorial copy");
  check(product.nextSteps.some((step) => step.kind === "focus-title"), "no_matching_terms next step");
}
{
  const clues = buildClues("the and of", "anything");
  checkEqual(clues.clues.length, 0, "stopword clues empty");
  checkEqual(clues.sufficient, false, "stopword evidence insufficient");
}

// 4b. live 来源分级 fail closed：只有 canonical 合成字段完整且一致才显示合成。
checkEqual(DATA_ORIGINS.includes("unknown"), true, "data origins include unknown");
{
  const basePayload = { service: "issuelens-query" };
  const matrix = [
    [{ ...basePayload, data_origin: "synthetic_fixture", synthetic: true, public_demo_eligible: true }, "synthetic_fixture", "valid synthetic"],
    [{ ...basePayload, data_origin: "custom_corpus", synthetic: false, public_demo_eligible: false }, "custom_corpus", "valid custom"],
    [{ ...basePayload, data_origin: "local_real", synthetic: false, public_demo_eligible: false }, "local_real", "valid local real"],
    [{ ...basePayload, data_origin: "synthetic_fixture", synthetic: false, public_demo_eligible: false }, "unknown", "synthetic flag mismatch"],
    [{ ...basePayload, data_origin: "synthetic_fixture", synthetic: true, public_demo_eligible: false }, "unknown", "synthetic eligibility mismatch"],
    [{ ...basePayload, data_origin: "custom_corpus", synthetic: true, public_demo_eligible: false }, "unknown", "custom claimed synthetic"],
    [{ ...basePayload, data_origin: "local_real", synthetic: false, public_demo_eligible: true }, "unknown", "local real public eligible"],
    [{ ...basePayload, data_origin: "custom_corpus", synthetic: false }, "unknown", "custom missing eligibility"],
    [{ ...basePayload, data_origin: "something_else", synthetic: true, public_demo_eligible: true }, "unknown", "unknown origin"],
    [{ ...basePayload }, "unknown", "missing provenance"],
    [{ service: "other", data_origin: "synthetic_fixture", synthetic: true, public_demo_eligible: true }, "unknown", "wrong service"],
    [null, "unknown", "null payload"],
    [[], "unknown", "array payload"],
  ];
  for (const [payload, expected, name] of matrix) {
    checkEqual(classifyDataSource(payload), expected, `source classification ${name}`);
  }
}

// 5. live client：成功、未就绪、400/413/503/网络/超时/坏响应，且绝不回退静态 bundle。
function makeFetchStub(handler) {
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    calls.push({ url: String(url), init });
    return handler(String(url), init, calls);
  };
  return { fetchImpl, calls };
}
const liveBase = "http://live.test/app/";
const okSearchResponse = {
  status: "ok",
  results: [{
    rank: 1,
    id: "900002",
    score: 0.1,
    evidence: {
      title: "t",
      snippet: "s",
      created_utc: "2020-02-01T00:00:00Z",
      source: "test_fixture",
    },
  }],
};
{
  const { fetchImpl, calls } = makeFetchStub((url, init) => {
    if (url === `${liveBase}ready`) {
      return new Response(JSON.stringify({ status: "ready", ready: true }), { status: 200 });
    }
    if (url === `${liveBase}search` && init.method === "POST") {
      return new Response(JSON.stringify(okSearchResponse), { status: 200 });
    }
    return new Response("unexpected", { status: 500 });
  });
  const client = createLiveClient({ baseUrl: liveBase, fetchImpl, timeoutMs: 500 });
  const raw = await client.search({ title: "x", body: "", cutoff: LIVE_DEFAULT_CUTOFF, top_k: 3, include_evidence: true });
  checkEqual(raw, okSearchResponse, "live search raw response");
  checkEqual(calls.map((call) => new URL(call.url).pathname), ["/app/ready", "/app/search"], "live endpoints used");
  checkEqual(calls[1].init.method, "POST", "live search POST");
  check(JSON.parse(calls[1].init.body).include_evidence === true, "live requests evidence");
  check(!calls.some((call) => call.url.includes("demo_bundle") || call.url.includes("manifest")), "live never touches static bundle");
}

{
  // 来源回调：ready 与 health 都上报原始来源 payload；回调异常不影响请求。
  const reported = [];
  const calls = [];
  const readyPayload = {
    status: "ready", ready: true, service: "issuelens-query",
    data_origin: "synthetic_fixture", synthetic: true, public_demo_eligible: true,
  };
  const healthPayload = {
    status: "ok", service: "issuelens-query",
    data_origin: "custom_corpus", synthetic: false, public_demo_eligible: false,
  };
  const fetchImpl = async (url) => {
    calls.push(new URL(String(url)).pathname);
    if (String(url).endsWith("/ready")) {
      return new Response(JSON.stringify(readyPayload), { status: 200 });
    }
    if (String(url).endsWith("/health")) {
      return new Response(JSON.stringify(healthPayload), { status: 200 });
    }
    return new Response("unexpected", { status: 500 });
  };
  const client = createLiveClient({
    baseUrl: liveBase,
    fetchImpl,
    timeoutMs: 500,
    onSource: (payload) => reported.push(payload),
  });
  await client.checkReady();
  const health = await client.health();
  checkEqual(reported.length, 2, "live source callback called for ready and health");
  checkEqual(classifyDataSource(reported[0]), "synthetic_fixture", "ready source reported");
  checkEqual(classifyDataSource(health), "custom_corpus", "health custom source reported");
  checkEqual(calls, ["/app/ready", "/app/health"], "live health endpoint used");
  const tolerant = createLiveClient({
    baseUrl: liveBase,
    fetchImpl,
    timeoutMs: 500,
    onSource: () => { throw new Error("render failed"); },
  });
  const stillHealth = await tolerant.health();
  checkEqual(stillHealth, healthPayload, "source callback failure does not break request");
}

const errorCases = [
  {
    name: "not_ready",
    handler: () => new Response(JSON.stringify({ status: "not_ready", ready: false }), { status: 503 }),
    code: "not_ready",
  },
  {
    name: "400",
    handler: () => new Response(JSON.stringify({ error: "invalid_request", detail: "SECRET_DETAIL" }), { status: 400 }),
    code: "invalid_request",
  },
  {
    name: "413",
    handler: () => new Response(JSON.stringify({ error: "payload_too_large", detail: "SECRET_DETAIL" }), { status: 413 }),
    code: "payload_too_large",
  },
  {
    name: "500",
    handler: () => new Response(JSON.stringify({ error: "internal", detail: "SECRET_DETAIL" }), { status: 500 }),
    code: "http_error",
  },
  {
    name: "bad_json",
    handler: () => new Response("not-json", { status: 200 }),
    code: "bad_response",
  },
  {
    name: "network",
    handler: () => { throw new TypeError("connection refused"); },
    code: "network",
  },
];

for (const [status, code] of [[409, "review_expired"], [409, "review_conflict"], [503, "review_unavailable"]]) {
  const { fetchImpl, calls } = makeFetchStub(() =>
    new Response(JSON.stringify({ error: code }), { status }));
  const client = createLiveClient({ baseUrl: liveBase, fetchImpl, timeoutMs: 500 });
  await assert.rejects(client.saveReview({ review_id: "r", decisions: [] }), { code });
  checkEqual(new URL(calls[0].url).pathname, "/app/workbench/reviews", "review uses its own endpoint");
}
{
  const datasetPayload = {
    dataset_id: "a".repeat(64), dataset_name: "team_upload.jsonl",
    data_origin: "custom_corpus", reports: 3,
  };
  const { fetchImpl, calls } = makeFetchStub((url, init = {}) => {
    if (url === `${liveBase}workbench/datasets` && !init.method) {
      return new Response(JSON.stringify({
        current: { ...datasetPayload, dataset_name: "合成演示夹具", data_origin: "synthetic_fixture" },
        initial: { ...datasetPayload, dataset_name: "合成演示夹具", data_origin: "synthetic_fixture" },
        saved: [],
      }), { status: 200 });
    }
    if (url === `${liveBase}workbench/dataset` && init.method === "POST") {
      return new Response(JSON.stringify({ dataset: datasetPayload, local_reviews: true }), { status: 201 });
    }
    if (url === `${liveBase}workbench/dataset/select` && init.method === "POST") {
      return new Response(JSON.stringify({ dataset: datasetPayload, local_reviews: true }), { status: 200 });
    }
    return new Response("unexpected", { status: 500 });
  });
  const client = createLiveClient({ baseUrl: liveBase, fetchImpl, timeoutMs: 500 });
  const listed = await client.listDatasets();
  checkEqual(listed.current.dataset_name, "合成演示夹具", "listDatasets returns current dataset");
  const imported = await client.importDataset("team_upload.jsonl", '{"id":"1"}');
  checkEqual(imported.dataset.dataset_name, "team_upload.jsonl", "importDataset returns imported dataset");
  const selected = await client.selectDataset(datasetPayload.dataset_id);
  checkEqual(selected.local_reviews, true, "selectDataset returns local review state");
  checkEqual(
    calls.map((call) => new URL(call.url).pathname),
    ["/app/workbench/datasets", "/app/workbench/dataset", "/app/workbench/dataset/select"],
    "dataset endpoints use local workbench paths",
  );
  checkEqual(JSON.parse(calls[1].init.body), {
    filename: "team_upload.jsonl", content: '{"id":"1"}',
  }, "importDataset posts filename and content");
  checkEqual(JSON.parse(calls[2].init.body), { dataset_id: datasetPayload.dataset_id }, "selectDataset posts dataset id");
}
for (const [status, code] of [[400, "invalid_dataset"], [503, "dataset_unavailable"], [404, "dataset_not_found"]]) {
  const { fetchImpl } = makeFetchStub(() =>
    new Response(JSON.stringify({ error: code, detail: "DETAIL" }), { status }));
  const client = createLiveClient({ baseUrl: liveBase, fetchImpl, timeoutMs: 500 });
  const action = code === "dataset_not_found"
    ? client.selectDataset("missing")
    : client.importDataset("team.jsonl", "x");
  await assert.rejects(action, (error) => {
    checkEqual(error.code, code, `${code} error code`);
    checkEqual(error.status, status, `${code} status`);
    checkEqual(error.detail, "DETAIL", `${code} detail captured`);
    return true;
  });
}
for (const testCase of errorCases) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push(String(url));
    if (String(url).endsWith("/ready") && testCase.name !== "not_ready" && testCase.name !== "network") {
      return new Response(JSON.stringify({ status: "ready", ready: true }), { status: 200 });
    }
    return testCase.handler(url, init);
  };
  const client = createLiveClient({ baseUrl: liveBase, fetchImpl, timeoutMs: 500 });
  let caught = null;
  try {
    await client.search({ title: "x" });
  } catch (error) {
    caught = error;
  }
  checkEqual(caught?.code, testCase.code, `${testCase.name} code`);
  check(caught instanceof LiveRequestError, `${testCase.name} error class`);
  const product = adaptErrorResult(caught, { mode: "live", query: { title: "x" } });
  checkEqual(product.schema, PRODUCT_SCHEMA, `${testCase.name} error product schema`);
  checkEqual(product.status, "error", `${testCase.name} error status`);
  checkEqual(product.evidence, "none", `${testCase.name} error evidence`);
  checkEqual(product.judgment, "unknown", `${testCase.name} error judgment`);
  checkEqual(product.matches.length, 0, `${testCase.name} error no matches`);
  check(!product.message.includes("SECRET_DETAIL"), `${testCase.name} error message safe`);
  check(product.nextSteps.length > 0, `${testCase.name} error next steps`);
  check(!calls.some((url) => url.includes("demo_bundle") || url.includes("manifest")), `${testCase.name} no static fallback`);
}
{
  const fetchImpl = async () => new Promise(() => {});
  const client = createLiveClient({ baseUrl: liveBase, fetchImpl, timeoutMs: 25 });
  let caught = null;
  const started = Date.now();
  try {
    await client.checkReady();
  } catch (error) {
    caught = error;
  }
  check(caught?.code === "timeout", "timeout code");
  check(Date.now() - started < 2000, "timeout returns promptly");
  const product = adaptErrorResult(caught, { mode: "live", query: { title: "x" } });
  checkEqual(product.status, "error", "timeout product error");
  checkEqual(product.nextSteps[0].kind, "retry", "timeout retry next step");
}

// 5b. 响应头先到、响应体 json() 永不 resolve：超时必须覆盖 body 读取，
// 超时后界面可按 retry 恢复，且完成的请求不能在事后误触发超时/中止。
{
  const calls = [];
  const signals = [];
  let mode = "hang-ready";
  const fetchImpl = async (url, init = {}) => {
    calls.push(String(url));
    signals.push(init.signal);
    if (mode === "hang-ready") {
      return { ok: true, status: 200, json: () => new Promise(() => {}) };
    }
    if (String(url).endsWith("/ready")) {
      return { ok: true, status: 200, json: async () => ({ status: "ready", ready: true }) };
    }
    if (mode === "hang-search") {
      return { ok: true, status: 200, json: () => new Promise(() => {}) };
    }
    if (mode === "hang-error-body") {
      return { ok: false, status: 503, json: () => new Promise(() => {}) };
    }
    return { ok: true, status: 200, json: async () => okSearchResponse };
  };
  const client = createLiveClient({ baseUrl: liveBase, fetchImpl, timeoutMs: 30 });

  const readyStarted = Date.now();
  let caught = null;
  try {
    await settleWithin(client.checkReady(), 500, "ready body hang");
  } catch (error) {
    caught = error;
  }
  check(caught instanceof LiveRequestError && caught.code === "timeout", "ready body hang timeout code");
  check(Date.now() - readyStarted >= 20, "ready body hang waits for timeout");
  check(signals[0] instanceof AbortSignal && signals[0].aborted, "ready body hang aborts signal");
  const readyProduct = adaptErrorResult(caught, { mode: "live", query: { title: "x" } });
  checkEqual(readyProduct.nextSteps[0].kind, "retry", "ready body hang retry next step");
  check(!calls.some((url) => url.includes("demo_bundle") || url.includes("manifest")), "ready body hang no static fallback");

  mode = "hang-search";
  const searchStarted = Date.now();
  caught = null;
  try {
    await settleWithin(client.search({ title: "x" }), 500, "search body hang");
  } catch (error) {
    caught = error;
  }
  check(caught instanceof LiveRequestError && caught.code === "timeout", "search body hang timeout code");
  check(Date.now() - searchStarted >= 20, "search body hang waits for timeout");
  check(signals[signals.length - 1]?.aborted === true, "search body hang aborts response signal");
  const searchProduct = adaptErrorResult(caught, { mode: "live", query: { title: "x" } });
  checkEqual(searchProduct.nextSteps[0].kind, "retry", "search body hang retry next step");

  mode = "hang-error-body";
  caught = null;
  try {
    await settleWithin(client.search({ title: "x" }), 500, "error response body hang");
  } catch (error) {
    caught = error;
  }
  check(caught instanceof LiveRequestError && caught.code === "timeout", "error body hang timeout code");
  check(signals[signals.length - 1]?.aborted === true, "error body hang aborts response signal");
  check(!calls.some((url) => url.includes("demo_bundle") || url.includes("manifest")), "body hangs never fallback static");

  // 同一 client 在超时后重试正常响应即可成功，页面无需刷新且状态已恢复。
  mode = "ok";
  const retried = await settleWithin(client.search({ title: "x" }), 500, "retry after body timeout");
  checkEqual(retried, okSearchResponse, "retry after body timeout succeeds");
  const retrySignal = signals[signals.length - 1];
  check(retrySignal instanceof AbortSignal && retrySignal.aborted === false, "retry uses fresh signal");
  await new Promise((resolve) => setTimeout(resolve, 80));
  // 已结束请求的 timeout timer 必须已清除，不能事后触发 abort。
  check(retrySignal.aborted === false, "completed request clears timeout timer");
  check(!calls.some((url) => url.includes("demo_bundle") || url.includes("manifest")), "retry never touches static bundle");
}

// 6. 静态完整性错误产品结果不带任何回放内容。
{
  const product = adaptErrorResult(new StaticSourceError("static_integrity"), {
    mode: "static",
    query: { title: "x" },
  });
  checkEqual(product.status, "error", "static integrity error status");
  checkEqual(product.matches.length, 0, "static integrity no matches");
  checkEqual(product.judgment, "unknown", "static integrity unknown");
  checkEqual(product.nextSteps.length, 1, "static integrity has single safe action");
  checkEqual(product.nextSteps[0].kind, "reload", "static integrity reload");
}

// 7. 若提供了本机 HTTP 服务，逐场景比较静态 bundle 与 live 接口/产品结果。
if (baseUrlEnv) {
  const base = baseUrlEnv.endsWith("/") ? baseUrlEnv : `${baseUrlEnv}/`;
  for (const caseDef of bundle.cases) {
    const response = await fetch(`${base}search`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(caseDef.request),
    });
    check(response.ok, `live HTTP ${caseDef.id} status`);
    const liveRaw = await response.json();
    checkEqual(liveRaw, caseDef.response, `live HTTP raw equality ${caseDef.id}`);
    const query = {
      title: caseDef.request.title,
      description: caseDef.request.body,
      cutoff: caseDef.request.cutoff,
    };
    const staticProduct = adaptSearchResponse(caseDef.response, { mode: "static", query });
    const liveProduct = adaptSearchResponse(liveRaw, { mode: "live", query });
    // 两种模式共用 schema/状态/证据/判定/候选展示；模式标签与下一步可各自适配。
    checkEqual(liveProduct.schema, staticProduct.schema, `cross-mode schema ${caseDef.id}`);
    checkEqual(liveProduct.status, staticProduct.status, `cross-mode status ${caseDef.id}`);
    checkEqual(liveProduct.evidence, staticProduct.evidence, `cross-mode evidence ${caseDef.id}`);
    checkEqual(liveProduct.judgment, staticProduct.judgment, `cross-mode judgment ${caseDef.id}`);
    checkEqual(liveProduct.headline, staticProduct.headline, `cross-mode headline ${caseDef.id}`);
    checkEqual(liveProduct.message, staticProduct.message, `cross-mode message ${caseDef.id}`);
    checkEqual(liveProduct.matches, staticProduct.matches, `cross-mode matches ${caseDef.id}`);
    checkEqual(liveProduct.empty, staticProduct.empty, `cross-mode empty ${caseDef.id}`);
    checkEqual(liveProduct.mode, "live", `live mode tag ${caseDef.id}`);
    check(staticProduct.nextSteps.some((step) => step.kind === "next-case"), `static next step ${caseDef.id}`);
    check(liveProduct.nextSteps.length > 0, `live next step ${caseDef.id}`);
  }
}

console.log(`workbench JS tests passed (${assertions} assertions)`);
