// 产品结果契约（issuelens-product-result/v1）。
// 原始 /search 响应（分数、哈希、候选规模、合成编号等）只停留在 transport 层；
// 普通用户界面只接收本 adapter 产出的产品结果。静态回放与 live 请求共用本文件。

export const PRODUCT_SCHEMA = "issuelens-product-result/v1";
export const DATA_ORIGINS = Object.freeze([
  "synthetic_fixture",
  "custom_corpus",
  "local_real",
  "unknown",
]);
// live 来源分级必须 fail closed：缺失/矛盾/未知字段一律按 unknown，不能当作合成示例。
export function classifyDataSource(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return "unknown";
  }
  if (payload.service !== "issuelens-query") {
    return "unknown";
  }
  const origin = payload.data_origin;
  const syntheticFlag = payload.synthetic;
  const publicEligibleFlag = payload.public_demo_eligible;
  if (origin === "synthetic_fixture") {
    return syntheticFlag === true && publicEligibleFlag === true ? "synthetic_fixture" : "unknown";
  }
  if (origin === "custom_corpus" || origin === "local_real") {
    return syntheticFlag === false && publicEligibleFlag === false ? origin : "unknown";
  }
  return "unknown";
}
export const VERDICTS = Object.freeze(["duplicate", "similar", "irrelevant", "unknown"]);
export const VERDICT_LABELS = Object.freeze({
  duplicate: "重复",
  similar: "相似",
  irrelevant: "无关",
  unknown: "未知",
});
export const EVIDENCE_LABELS = Object.freeze({
  sufficient: "证据充分",
  insufficient: "证据不足",
  none: "无结果",
});
export const LIVE_DEFAULT_CUTOFF = "2021-07-01T00:00:00Z";
export const LIVE_DEFAULT_TOP_K = 3;

export const ERROR_COPY = Object.freeze({
  network: "无法连接本机检索服务，请确认工作台仍在运行，或稍后重试。",
  timeout: "本机检索服务响应超时，请稍后重试。",
  not_ready: "本机检索服务尚未准备就绪，请稍候重试。",
  invalid_request: "输入内容不符合要求，请检查标题、描述与时间格式后重试。",
  payload_too_large: "输入内容过长，请精简标题或描述后重试。",
  http_error: "本机检索服务暂时不可用，请稍后重试。",
  bad_response: "收到无法识别的检索响应，为避免误导，未展示结果。",
  contract_error: "检索结果不符合结果契约，为避免误导，未展示结果。",
  static_integrity: "固定示例数据完整性校验失败，未展示任何示例或结果。",
  static_unavailable: "无法加载固定示例数据，请稍后重试。",
  invalid_input: "请填写标题，并检查标题与描述长度。",
  invalid_dataset: "本地工单数据集不符合要求，请按示例修正后重试。",
  dataset_unavailable: "本机数据集存储暂不可用，请检查应用数据目录后重试。",
  dataset_not_found: "未找到该本地数据集，请重新选择或导入。",
});

export class ContractError extends Error {
  constructor(code, message) {
    super(message || code);
    this.name = "ContractError";
    this.code = code;
  }
}

const STOPWORDS = new Set([
  "the", "and", "for", "are", "but", "not", "you", "all", "any", "can", "had", "her",
  "was", "one", "our", "out", "has", "his", "how", "its", "may", "new", "now", "old",
  "see", "two", "way", "who", "did", "get", "let", "put", "say", "she", "too", "use",
  "with", "from", "that", "this", "these", "those", "then", "than", "when", "where",
  "while", "after", "before", "into", "onto", "over", "under", "again", "also", "about",
  "above", "below", "between", "through", "during", "without", "within", "would", "could",
  "should", "will", "just", "only", "very", "some", "such", "each", "other", "more",
  "most", "been", "being", "have", "does", "doing", "done", "were", "what", "which",
  "whom", "whose", "why", "them", "they", "their", "there", "here", "your", "yours",
  "because", "until", "once", "same", "both", "few", "nor", "own", "off", "per", "via",
]);

const CODE_WITH_LETTER = /\b[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)+\b/g;
const VERSION_TOKEN = /\b\d+\.\d+(?:\.\d+)+\b/g;
const LETTER_WORD = /\b[A-Za-z]{3,}\b/g;

function normalizeQuery(query) {
  const source = query && typeof query === "object" ? query : {};
  return {
    title: typeof source.title === "string" ? source.title : "",
    description: typeof source.description === "string" ? source.description : "",
    cutoff: typeof source.cutoff === "string" ? source.cutoff : "",
  };
}

function collectMatches(text, pattern) {
  const found = [];
  pattern.lastIndex = 0;
  let match;
  while ((match = pattern.exec(text)) !== null) {
    found.push(match[0]);
  }
  return found;
}

function extractCodes(text) {
  const found = [];
  for (const token of collectMatches(text, CODE_WITH_LETTER)) {
    found.push(token);
  }
  for (const token of collectMatches(text, VERSION_TOKEN)) {
    found.push(token);
  }
  return found;
}

function stripCodeTokens(text) {
  CODE_WITH_LETTER.lastIndex = 0;
  VERSION_TOKEN.lastIndex = 0;
  return text
    .replace(CODE_WITH_LETTER, " ")
    .replace(VERSION_TOKEN, " ");
}

function uniqueCaseInsensitive(tokens) {
  const seen = new Set();
  const result = [];
  for (const token of tokens) {
    const key = token.toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      result.push(token);
    }
  }
  return result;
}

function extractKeywords(text) {
  const stripped = stripCodeTokens(text);
  const result = [];
  LETTER_WORD.lastIndex = 0;
  let match;
  while ((match = LETTER_WORD.exec(stripped)) !== null) {
    const word = match[0].toLowerCase();
    if (STOPWORDS.has(word)) {
      continue;
    }
    result.push(word);
  }
  return uniqueCaseInsensitive(result);
}

// 只从可见的查询文本与候选标题/描述中提取线索，普通用户可逐字核对。
export function buildClues(queryText, candidateText) {
  const queryCodes = uniqueCaseInsensitive(extractCodes(queryText));
  const candidateCodes = uniqueCaseInsensitive(extractCodes(candidateText));
  const candidateCodeMap = new Map(
    candidateCodes.map((token) => [token.toLowerCase(), token]),
  );
  const codeClues = [];
  for (const queryCode of queryCodes) {
    const visibleToken = candidateCodeMap.get(queryCode.toLowerCase());
    if (visibleToken) {
      codeClues.push({
        kind: "code",
        label: "相同错误码/标识",
        text: visibleToken,
      });
    }
  }
  const queryKeywords = extractKeywords(queryText);
  const candidateKeywords = new Set(extractKeywords(candidateText));
  const matchedKeywordList = queryKeywords.filter((word) => candidateKeywords.has(word));
  const keywordClues = [];
  if (matchedKeywordList.length > 0) {
    keywordClues.push({
      kind: "keyword",
      label: "共同关键词",
      text: matchedKeywordList.slice(0, 4).join("、"),
    });
  }
  const codeCount = codeClues.length;
  const matchedCount = matchedKeywordList.length;
  const queryKeywordCount = queryKeywords.length;
  const sufficient = codeCount > 0
    || matchedCount >= 2
    || (matchedCount === 1 && queryKeywordCount === 1);
  let judgment = "unknown";
  let explanation = "可见标题和描述中没有足够的可核对线索，暂不判断；常见泛词重合不构成重复证据。";
  if (sufficient) {
    if (codeCount > 0) {
      judgment = "duplicate";
      explanation = "出现相同的错误码或标识，可作为人工核对线索，但仍需人工确认是否重复。";
    } else if (matchedCount === queryKeywordCount && matchedCount >= 2) {
      judgment = "duplicate";
      explanation = "查询中的可见关键词在候选里全部出现，可作为核对线索；常见泛词或通用词的重合不单独证明重复。";
    } else if (matchedCount >= 5 && matchedCount / queryKeywordCount >= 0.35) {
      judgment = "duplicate";
      explanation = "多个可见关键词一致，可作为核对线索；仍需人工确认是否重复，泛词重合不能单独作为依据。";
    } else {
      judgment = "similar";
      explanation = "只有少量可见关键词一致，可能只是相似问题；请人工核对，勿仅凭泛词重合判定。";
    }
  }
  return {
    clues: [...codeClues, ...keywordClues],
    sufficient,
    judgment,
    explanation,
    matchedKeywords: matchedCount,
    codeMatches: codeCount,
  };
}

const CANDIDATE_CREATED_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/;

function validateRawResponse(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new ContractError("bad_response", "响应不是 JSON 对象");
  }
  const status = raw.status;
  if (!["ok", "low_confidence", "empty"].includes(status)) {
    throw new ContractError("bad_response", "未知响应状态");
  }
  if (!Array.isArray(raw.results)) {
    throw new ContractError("bad_response", "结果列表缺失");
  }
  if (status === "empty" && raw.results.length !== 0) {
    throw new ContractError("bad_response", "空结果状态却包含结果项");
  }
  if ((status === "ok" || status === "low_confidence") && raw.results.length === 0) {
    throw new ContractError("bad_response", "有结果状态却没有任何结果项");
  }
  for (const item of raw.results) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      throw new ContractError("bad_response", "结果项格式非法");
    }
    const ticketId = typeof item.id === "string" ? item.id.trim() : "";
    if (!ticketId || ticketId.length > 64 || /[\u0000-\u001f\u007f]/.test(ticketId)) {
      throw new ContractError("bad_response", "结果项缺少可识别的工单编号");
    }
    const evidence = item.evidence;
    if (!evidence || typeof evidence !== "object" || Array.isArray(evidence)
      || typeof evidence.title !== "string" || typeof evidence.snippet !== "string") {
      throw new ContractError("bad_response", "结果项缺少可展示的标题或描述");
    }
    const createdUtc = typeof evidence.created_utc === "string" ? evidence.created_utc.trim() : "";
    if (!CANDIDATE_CREATED_RE.test(createdUtc) || !Number.isFinite(Date.parse(createdUtc))) {
      throw new ContractError("bad_response", "结果项缺少可核对的候选创建时间");
    }
    const source = typeof evidence.source === "string" ? evidence.source.trim() : "";
    if (!source || source.length > 160 || /[\u0000-\u001f\u007f]/.test(source)) {
      throw new ContractError("bad_response", "结果项缺少可核对的来源");
    }
  }
  return status;
}

// 候选核对字段来自原始结果，但只保留业务编号、来源与创建时间；
// 内部 rank/score/哈希/候选规模仍不得进入产品结果。
function buildMatch(item, index, queryText) {
  const candidateText = `${item.evidence.title}\n${item.evidence.snippet}`;
  const clueResult = buildClues(queryText, candidateText);
  return {
    key: `match-${index + 1}`,
    position: index + 1,
    ticketId: item.id.trim(),
    source: item.evidence.source.trim(),
    createdUtc: item.evidence.created_utc.trim(),
    title: item.evidence.title,
    description: item.evidence.snippet,
    clues: clueResult.clues,
    evidence: clueResult.sufficient ? "sufficient" : "insufficient",
    judgment: clueResult.sufficient ? clueResult.judgment : "unknown",
    explanation: clueResult.explanation,
  };
}

function buildEmptyCopy(emptyReason) {
  if (emptyReason === "no_candidates_before_cutoff") {
    return {
      headline: "参考时间之前没有历史工单",
      message: "所选参考时间早于全部历史工单，没有可比较的对象，当前无法判断是否重复；可调整参考时间后重试。",
    };
  }
  if (emptyReason === "no_matching_terms") {
    return {
      headline: "没有找到匹配的历史工单",
      message: "历史工单中没有与当前标题或描述匹配的内容，当前无法判断是否重复；可补充更具体的词或标识后重试。",
    };
  }
  return {
    headline: "没有找到可参考的历史工单",
    message: "当前无法判断是否重复；请人工核对或调整输入后重试。",
  };
}

function buildNextSteps({ mode, status, emptyReason, errorCode, hasMatches }) {
  if (status === "error") {
    if (mode === "static") {
      return [{ id: "reload", label: "重新加载并重新校验", kind: "reload" }];
    }
    if (["invalid_request", "invalid_input"].includes(errorCode)) {
      return [
        { id: "focus-title", label: "修改标题", kind: "focus-title" },
        { id: "focus-description", label: "修改描述", kind: "focus-description" },
      ];
    }
    if (errorCode === "payload_too_large") {
      return [
        { id: "focus-title", label: "缩短标题", kind: "focus-title" },
        { id: "focus-description", label: "缩短描述", kind: "focus-description" },
      ];
    }
    if (["network", "timeout", "not_ready", "http_error", "bad_response", "contract_error"].includes(errorCode)) {
      return [{ id: "retry", label: "重试", kind: "retry" }];
    }
    return [{ id: "retry", label: "重试", kind: "retry" }];
  }
  if (mode === "static") {
    return [
      { id: "next-case", label: "查看下一个示例", kind: "next-case" },
      { id: "restart", label: "重新开始", kind: "restart" },
    ];
  }
  if (status === "low_confidence") {
    return [
      { id: "focus-title", label: "补充更具体的标题或标识", kind: "focus-title" },
      { id: "focus-description", label: "补充现象描述", kind: "focus-description" },
      { id: "restart", label: "清空并重新开始", kind: "restart" },
    ];
  }
  if (status === "empty") {
    if (emptyReason === "no_candidates_before_cutoff") {
      return [
        { id: "focus-cutoff", label: "调整参考时间", kind: "focus-cutoff" },
        { id: "focus-description", label: "补充现象描述", kind: "focus-description" },
        { id: "restart", label: "清空并重新开始", kind: "restart" },
      ];
    }
    return [
      { id: "focus-title", label: "补充更具体的词或标识", kind: "focus-title" },
      { id: "focus-description", label: "补充现象描述", kind: "focus-description" },
      { id: "restart", label: "清空并重新开始", kind: "restart" },
    ];
  }
  return [
    { id: "focus-description", label: "补充描述后重新检索", kind: "focus-description" },
    { id: "restart", label: "清空并重新开始", kind: "restart" },
  ];
}

// 原始 /search 响应 -> 产品结果契约。只复制可核对的业务编号、来源与创建时间；
// 原分数、内部序号/哈希与候选规模等诊断键仍停留在 transport 层。
export function adaptSearchResponse(raw, options = {}) {
  const mode = options.mode === "live" ? "live" : "static";
  const query = normalizeQuery(options.query);
  const status = validateRawResponse(raw);
  const queryText = `${query.title}\n${query.description}`.trim();

  if (status === "low_confidence") {
    const matches = raw.results.map((item, index) => ({
      ...buildMatch(item, index, queryText),
      evidence: "insufficient",
      judgment: "unknown",
      explanation: "匹配线索较少，不能据此判定；请人工核对或补充更具体的描述。",
    }));
    return {
      schema: PRODUCT_SCHEMA,
      mode,
      status,
      evidence: "insufficient",
      judgment: "unknown",
      headline: "匹配线索较少",
      message: "找到的候选与输入匹配较弱，不能据此判定；请人工核对，或补充更具体的标题和描述后重试。",
      query,
      matches,
      empty: null,
      error: null,
      nextSteps: buildNextSteps({ mode, status, emptyReason: null, errorCode: null, hasMatches: matches.length > 0 }),
    };
  }

  if (status === "empty") {
    const emptyReason = typeof raw.empty_reason === "string" ? raw.empty_reason : null;
    const copy = buildEmptyCopy(emptyReason);
    return {
      schema: PRODUCT_SCHEMA,
      mode,
      status,
      evidence: "none",
      judgment: "unknown",
      headline: copy.headline,
      message: copy.message,
      query,
      matches: [],
      empty: { reason: emptyReason || "unknown", message: copy.message },
      error: null,
      nextSteps: buildNextSteps({ mode, status, emptyReason, errorCode: null, hasMatches: false }),
    };
  }

  const matches = raw.results.map((item, index) => buildMatch(item, index, queryText));
  const hasSufficient = matches.some((match) => match.evidence === "sufficient");
  const hasDuplicate = matches.some((match) => match.judgment === "duplicate");
  const hasSimilar = matches.some((match) => match.judgment === "similar");
  let judgment = "unknown";
  if (hasDuplicate) {
    judgment = "duplicate";
  } else if (hasSimilar) {
    judgment = "similar";
  }
  const headline = "找到历史候选";
  const message = "请核对候选的标题、描述与匹配线索，再人工决定是否关联。";
  return {
    schema: PRODUCT_SCHEMA,
    mode,
    status,
    evidence: hasSufficient ? "sufficient" : "insufficient",
    judgment,
    headline,
    message,
    query,
    matches,
    empty: null,
    error: null,
    nextSteps: buildNextSteps({ mode, status, emptyReason: null, errorCode: null, hasMatches: matches.length > 0 }),
  };
}

export function adaptErrorResult(error, options = {}) {
  const mode = options.mode === "live" ? "live" : "static";
  const query = normalizeQuery(options.query);
  const rawCode = error && typeof error.code === "string" ? error.code : "contract_error";
  const code = Object.prototype.hasOwnProperty.call(ERROR_COPY, rawCode)
    ? rawCode
    : "contract_error";
  const message = ERROR_COPY[code];
  return {
    schema: PRODUCT_SCHEMA,
    mode,
    status: "error",
    evidence: "none",
    judgment: "unknown",
    headline: "暂时无法完成查找",
    message,
    query,
    matches: [],
    empty: null,
    error: { code, message },
    nextSteps: buildNextSteps({ mode, status: "error", emptyReason: null, errorCode: code, hasMatches: false }),
  };
}
