import { createStaticSource } from "./lib/static-source.js";
import { createLiveClient } from "./lib/live-source.js";
import {
  PRODUCT_SCHEMA,
  VERDICTS,
  VERDICT_LABELS,
  EVIDENCE_LABELS,
  LIVE_DEFAULT_CUTOFF,
  LIVE_DEFAULT_TOP_K,
  classifyDataSource,
  adaptSearchResponse,
  adaptErrorResult,
} from "./lib/contract.js";

const els = {
  runtimeBadge: document.getElementById("runtime-badge"),
  viewUser: document.getElementById("view-user"),
  viewTech: document.getElementById("view-tech"),
  heroCta: document.getElementById("hero-cta"),
  heroTechCta: document.getElementById("hero-tech-cta"),
  techShowcase: document.getElementById("tech-showcase"),
  techBack: document.getElementById("tech-back"),
  globalLoading: document.getElementById("global-loading"),
  globalError: document.getElementById("global-error"),
  livePanel: document.getElementById("live-panel"),
  staticPanel: document.getElementById("static-panel"),
  searchForm: document.getElementById("search-form"),
  queryTitle: document.getElementById("query-title"),
  queryDescription: document.getElementById("query-description"),
  queryCutoff: document.getElementById("query-cutoff"),
  timeDetails: document.getElementById("time-details"),
  formError: document.getElementById("form-error"),
  searchSubmit: document.getElementById("search-submit"),
  liveReset: document.getElementById("live-reset"),
  casePicker: document.getElementById("case-picker"),
  staticQuery: document.getElementById("static-query"),
  resultsRegion: document.getElementById("results-region"),
  resultsHeading: document.getElementById("results-heading"),
  statusAnnouncer: document.getElementById("status-announcer"),
  resultSummary: document.getElementById("result-summary"),
  matches: document.getElementById("matches"),
  reviewPanel: document.getElementById("review-panel"),
  reviewProgressLabel: document.getElementById("review-progress-label"),
  reviewProgressBar: document.getElementById("review-progress-bar"),
  completeReview: document.getElementById("complete-review"),
  reviewSummary: document.getElementById("review-summary"),
  reviewConfirmation: document.getElementById("review-confirmation"),
  nextSteps: document.getElementById("next-steps"),
  nextStepActions: document.getElementById("next-step-actions"),
  emptyPrompt: document.getElementById("empty-prompt"),
  sourceDescription: document.getElementById("source-description"),
};

const state = {
  mode: null,
  view: "user",
  source: null,
  bundle: null,
  cases: [],
  currentCaseId: null,
  caseButtons: new Map(),
  lastRequest: null,
  lastQuery: null,
  review: new Map(),
  reviewable: false,
  reviewCompleted: false,
  loading: false,
  integrityBlocked: false,
  lastProduct: null,
};

let probedHealth = null;

// 本机 live 模式的快捷预填示例（均来自真实可解释场景，不含机械虚词夹具原文）。
const LIVE_PRESETS = Object.freeze({
  code: {
    title: "Proxy failure with ERR_PROXY_114",
    description: "Requests fail with ERR_PROXY_114 when rule R-114 is enabled.",
    cutoff: "2021-03-01T00:00:00Z",
    label: "代理错误码示例",
  },
  paraphrase: {
    title: "Bookmarks pinned favorites gone after reopening browser",
    description: "The pinned tab bar is empty and favorites vanish after restart; session restore no longer keeps them.",
    cutoff: "2021-02-01T00:00:00Z",
    label: "标签页改写示例",
  },
  vague: {
    title: "Please check issue",
    description: "Something happened earlier today.",
    cutoff: "2021-07-01T00:00:00Z",
    label: "信息不足示例",
  },
  empty: {
    title: "Check earlier history",
    description: "Testing a cutoff earlier than the first historical ticket.",
    cutoff: "2020-01-01T00:00:00Z",
    label: "无历史窗口示例",
  },
});

const SOURCE_UI = Object.freeze({
  synthetic_fixture: {
    badge: "本机实时检索（合成夹具）",
    description: "当前本机 live 模式挂载的是 canonical 合成夹具，仅用于合成演示，不是真实工单、真实用户数据或真实标注；输入只发往本机检索服务，不保存、不导出。",
  },
  custom_corpus: {
    badge: "本机实时检索（自定义语料）",
    description: "当前本机 live 模式挂载的是自定义语料，属于非公开演示数据；该来源不具备公开演示资格，也不能据此生成公开静态示例包。输入与结果仅在本机展示，不保存、不导出。",
  },
  local_real: {
    badge: "本机实时检索（本地真实数据）",
    description: "当前本机 live 模式挂载的是本地真实语料，该来源不具备公开演示资格，也不能生成公开静态示例包；输入与结果仅在本机处理，不上传、不保存、不导出。",
  },
  unknown: {
    badge: "本机实时检索（来源未确认）",
    description: "当前本机 live 模式的语料来源尚未确认；为避免误导，页面不将该来源视为公开演示数据，也不能生成公开静态示例包。",
  },
});

const STATIC_SOURCE_DESCRIPTION = "静态站点只展示随发布清单提供的固定 5 个只读合成回放示例，不提供自由输入，也不包含真实工单文本、真实标签、私有报告或任何导入能力；回放数据已通过发布清单与 canonical 合成夹具哈希校验。";

function siteBase() {
  return new URL("./", document.baseURI || window.location.href);
}

function isLoopbackHost(hostname) {
  return hostname === "localhost"
    || hostname === "127.0.0.1"
    || hostname === "::1"
    || hostname === "[::1]";
}

async function probeHealth(timeoutMs = 1500) {
  if (typeof fetch !== "function") {
    return { kind: "static" };
  }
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
      reject(Object.assign(new Error("probe timeout"), { code: "timeout" }));
    }, timeoutMs);
  });
  // 单一超时覆盖 fetch 头部、response.json() 响应体流与 CORS 失败路径；
  // 不能在 fetch resolve 后提前清 timer，否则响应头到了而 body 挂住时会无限 loading。
  const operation = (async () => {
    let response;
    try {
      response = await fetch(new URL("health", siteBase()).toString(), {
        cache: "no-store",
        headers: { Accept: "application/json" },
        signal: controller ? controller.signal : undefined,
      });
    } catch (error) {
      if (timedOut || (error && (error.name === "AbortError" || error.code === "ABORT_ERR"))) {
        return { kind: "timeout" };
      }
      return { kind: "static" };
    }
    if (!response || !response.ok) {
      return { kind: "static" };
    }
    let data;
    try {
      data = await response.json();
    } catch (error) {
      if (timedOut || (error && (error.name === "AbortError" || error.code === "ABORT_ERR"))) {
        return { kind: "timeout" };
      }
      return { kind: "static" };
    }
    if (data && data.service === "issuelens-query") {
      return { kind: "live", health: data };
    }
    return { kind: "static" };
  })();
  operation.catch(() => {});
  try {
    return await Promise.race([operation, timeoutPromise]);
  } catch (error) {
    if (timedOut || error?.code === "timeout"
      || (error && (error.name === "AbortError" || error.code === "ABORT_ERR"))) {
      return { kind: "timeout" };
    }
    return { kind: "static" };
  } finally {
    clearTimeout(timer);
  }
}

async function detectMode() {
  probedHealth = null;
  const params = new URLSearchParams(window.location.search);
  const requested = params.get("mode");
  if (requested === "static" || requested === "live") {
    return requested;
  }
  // 回环地址默认按本机 live 处理：即使 API 随后中断，也只会显示错误，
  // 不会悄悄切回静态回放。静态本地预览可显式加 ?mode=static。
  if (isLoopbackHost(window.location.hostname)) {
    return "live";
  }
  const probe = await probeHealth(1500);
  if (probe.kind === "live") {
    probedHealth = probe.health;
    return "live";
  }
  if (probe.kind === "timeout") {
    // 非回环来源的 /health 已返回头但 body 挂住：不能继续无限 loading，也不能
    // 静默把未知来源当作静态合成回放，明确提示超时并提供重试。
    return "probe_timeout";
  }
  return "static";
}

function setRuntimeBadge(text, origin = "unknown") {
  if (els.runtimeBadge) {
    els.runtimeBadge.textContent = text;
    els.runtimeBadge.dataset.origin = origin;
  }
}

function setSourceDescription(text) {
  if (els.sourceDescription) {
    els.sourceDescription.textContent = text;
  }
}

function setViewMode(view, { scrollToPanel = false } = {}) {
  const nextView = view === "tech" ? "tech" : "user";
  state.view = nextView;
  const isTech = nextView === "tech";
  if (els.viewUser) {
    els.viewUser.setAttribute("aria-pressed", isTech ? "false" : "true");
  }
  if (els.viewTech) {
    els.viewTech.setAttribute("aria-pressed", isTech ? "true" : "false");
  }
  if (els.techShowcase) {
    els.techShowcase.hidden = !isTech;
  }
  if (isTech && scrollToPanel && els.techShowcase) {
    els.techShowcase.scrollIntoView({ behavior: "smooth", block: "start" });
  }
  syncScriptJumpButtons();
  announce(isTech ? "已切换到技术说明与面试演示视图。" : "已返回普通用户视图。");
}

function syncScriptJumpButtons() {
  const buttons = document.querySelectorAll(".script-jump");
  for (const button of buttons) {
    button.hidden = state.mode !== "static" || state.integrityBlocked;
  }
}

function syncHeroCta() {
  if (!els.heroCta) {
    return;
  }
  if (state.mode === "static") {
    els.heroCta.textContent = "查看演示示例";
  } else {
    els.heroCta.textContent = "开始查重";
  }
}

function applyLiveSource(payload) {
  const origin = classifyDataSource(payload);
  const copy = SOURCE_UI[origin] || SOURCE_UI.unknown;
  const resolvedOrigin = Object.prototype.hasOwnProperty.call(SOURCE_UI, origin) ? origin : "unknown";
  setRuntimeBadge(copy.badge, resolvedOrigin);
  setSourceDescription(copy.description);
}

function showProbeTimeout() {
  state.mode = "live";
  state.loading = false;
  state.lastRequest = null;
  state.lastQuery = null;
  if (els.globalLoading) {
    els.globalLoading.hidden = true;
  }
  if (els.globalError) {
    els.globalError.hidden = true;
    els.globalError.textContent = "";
  }
  if (els.livePanel) {
    els.livePanel.hidden = true;
  }
  if (els.staticPanel) {
    els.staticPanel.hidden = true;
  }
  syncHeroCta();
  syncScriptJumpButtons();
  setRuntimeBadge("本机检索来源未确认", "unknown");
  setSourceDescription(SOURCE_UI.unknown.description);
  renderProduct(adaptErrorResult({ code: "timeout" }, { mode: "live", query: {} }));
  if (els.resultsHeading) {
    els.resultsHeading.focus({ preventScroll: true });
  }
}

function announce(text) {
  if (!els.statusAnnouncer) {
    return;
  }
  els.statusAnnouncer.textContent = "";
  window.setTimeout(() => {
    els.statusAnnouncer.textContent = text;
  }, 30);
}

function showFormError(text) {
  if (!els.formError) {
    return;
  }
  els.formError.textContent = text;
  els.formError.hidden = false;
}

function clearFormError() {
  if (!els.formError) {
    return;
  }
  els.formError.textContent = "";
  els.formError.hidden = true;
}

function clearFieldInvalid(field) {
  if (field) {
    field.removeAttribute("aria-invalid");
  }
}

function clearAllFieldInvalid() {
  for (const field of [els.queryTitle, els.queryDescription, els.queryCutoff]) {
    clearFieldInvalid(field);
  }
}

function markFieldInvalid(field) {
  if (field) {
    field.setAttribute("aria-invalid", "true");
  }
}

function resetResults(promptText) {
  state.review = new Map();
  state.reviewCompleted = false;
  state.reviewable = false;
  state.lastProduct = null;
  if (els.resultSummary) {
    els.resultSummary.hidden = true;
    els.resultSummary.textContent = "";
    els.resultSummary.removeAttribute("data-tone");
  }
  if (els.matches) {
    els.matches.textContent = "";
  }
  if (els.reviewPanel) {
    els.reviewPanel.hidden = true;
  }
  syncReviewUi();
  if (els.nextSteps) {
    els.nextSteps.hidden = true;
  }
  if (els.nextStepActions) {
    els.nextStepActions.textContent = "";
  }
  if (els.emptyPrompt) {
    els.emptyPrompt.hidden = !promptText;
    els.emptyPrompt.textContent = promptText || "";
  }
}

function summaryTone(product) {
  if (product.status === "error") {
    return "error";
  }
  if (product.evidence === "sufficient") {
    return "ok";
  }
  if (product.evidence === "insufficient") {
    return "warn";
  }
  return "neutral";
}

function evidenceBadgeClass(product) {
  if (product.status === "error") {
    return "badge-error";
  }
  if (product.evidence === "sufficient") {
    return "badge-ok";
  }
  if (product.evidence === "insufficient") {
    return "badge-warn";
  }
  return "badge-neutral";
}

function evidenceLabel(product) {
  if (product.status === "error") {
    return "无法完成";
  }
  return EVIDENCE_LABELS[product.evidence] || "未知";
}

function suggestionText(product) {
  if (product.status === "error") {
    return "建议：排查后重试";
  }
  if (product.status === "low_confidence") {
    return "建议：暂不确定，请补充信息或人工核对";
  }
  if (product.status === "empty") {
    return "建议：暂不确定，可调整时间或补充词项";
  }
  if (product.judgment === "duplicate") {
    return "建议：优先核对是否关联为重复工单";
  }
  if (product.judgment === "similar") {
    return "建议：核对关键差异后再决定是否关联";
  }
  return "建议：证据不足，暂不确定";
}

function matchStrength(match) {
  if (match.evidence === "sufficient" && match.judgment === "duplicate") {
    return { key: "strong", label: "强线索 · 优先核对", badgeClass: "badge-ok" };
  }
  if (match.evidence === "sufficient") {
    return { key: "moderate", label: "相关线索 · 人工核对", badgeClass: "badge-accent" };
  }
  return { key: "weak", label: "弱线索 · 谨慎参考", badgeClass: "badge-warn" };
}

function createBadge(text, className) {
  const span = document.createElement("span");
  span.className = `badge ${className}`;
  span.textContent = text;
  return span;
}

function renderStaticQuery(caseDef) {
  if (!els.staticQuery) {
    return;
  }
  els.staticQuery.textContent = "";
  if (!caseDef) {
    return;
  }
  const displayRequest = caseDef.display_request || caseDef.request;
  const hint = document.createElement("p");
  hint.className = "hint";
  hint.textContent = "当前只读示例";
  const heading = document.createElement("h3");
  heading.textContent = caseDef.label;
  const description = document.createElement("p");
  description.textContent = caseDef.description;
  const list = document.createElement("dl");
  const rows = [
    ["标题", displayRequest.title],
    ["描述", displayRequest.body || "（无描述）"],
    ["参考截止时间", caseDef.request.cutoff],
  ];
  for (const [term, value] of rows) {
    const dt = document.createElement("dt");
    dt.textContent = term;
    const dd = document.createElement("dd");
    if (term === "参考截止时间") {
      const time = document.createElement("time");
      time.dateTime = String(value);
      time.textContent = String(value);
      dd.appendChild(time);
    } else {
      dd.textContent = String(value);
    }
    list.appendChild(dt);
    list.appendChild(dd);
  }
  els.staticQuery.appendChild(hint);
  els.staticQuery.appendChild(heading);
  els.staticQuery.appendChild(description);
  els.staticQuery.appendChild(list);
}

function renderCasePicker() {
  if (!els.casePicker) {
    return;
  }
  els.casePicker.textContent = "";
  state.caseButtons = new Map();
  const list = document.createElement("ul");
  for (const caseDef of state.cases) {
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = caseDef.label;
    button.setAttribute("aria-pressed", "false");
    button.addEventListener("click", () => {
      selectStaticCase(caseDef.id);
    });
    item.appendChild(button);
    list.appendChild(item);
    state.caseButtons.set(caseDef.id, button);
  }
  els.casePicker.appendChild(list);
}

function queryFromRequest(request) {
  return {
    title: request.title || "",
    description: request.body || "",
    cutoff: request.cutoff || "",
  };
}

function selectStaticCase(caseId) {
  if (state.integrityBlocked) {
    return;
  }
  const caseDef = state.cases.find((item) => item.id === caseId);
  if (!caseDef) {
    return;
  }
  state.currentCaseId = caseId;
  for (const [id, button] of state.caseButtons.entries()) {
    button.setAttribute("aria-pressed", id === caseId ? "true" : "false");
  }
  renderStaticQuery(caseDef);
  const displayRequest = caseDef.display_request || caseDef.request;
  const query = {
    title: displayRequest.title || "",
    description: displayRequest.body || "",
    cutoff: caseDef.request.cutoff || "",
  };
  let product;
  try {
    product = adaptSearchResponse(caseDef.response, { mode: "static", query });
  } catch (error) {
    product = adaptErrorResult(error, { mode: "static", query });
  }
  renderProduct(product);
}

function buildMatchCard(match, reviewable, cutoff) {
  const strength = matchStrength(match);
  const article = document.createElement("article");
  article.className = "match";
  article.dataset.strength = strength.key;
  const headingId = `match-heading-${match.key}`;
  article.setAttribute("aria-labelledby", headingId);

  const top = document.createElement("div");
  top.className = "match-top";
  const heading = document.createElement("h3");
  heading.id = headingId;
  heading.textContent = `候选 ${match.position}：${match.title}`;
  top.appendChild(heading);
  top.appendChild(createBadge(strength.label, strength.badgeClass));
  article.appendChild(top);

  const badges = document.createElement("div");
  badges.className = "badges match-badges";
  badges.appendChild(createBadge(
    EVIDENCE_LABELS[match.evidence] || "证据不足",
    match.evidence === "sufficient" ? "badge-ok" : "badge-warn",
  ));
  badges.appendChild(createBadge(
    `初步判断：${VERDICT_LABELS[match.judgment] || "未知"}`,
    "badge-neutral",
  ));
  article.appendChild(badges);

  const description = document.createElement("p");
  description.className = "match-description";
  description.textContent = match.description;
  article.appendChild(description);

  const evidenceBox = document.createElement("div");
  evidenceBox.className = "evidence-box";
  const clueHeading = document.createElement("h4");
  clueHeading.className = "clue-heading";
  clueHeading.textContent = "为何相似 · 可由标题/描述逐字核对的短证据";
  evidenceBox.appendChild(clueHeading);

  const codeClues = [];
  if (match.clues && match.clues.length > 0) {
    const clueList = document.createElement("ul");
    clueList.className = "clues";
    for (const clue of match.clues) {
      const item = document.createElement("li");
      const label = document.createElement("span");
      label.className = "clue-label";
      label.textContent = `${clue.label}：`;
      item.appendChild(label);
      if (clue.kind === "code") {
        codeClues.push(clue.text);
        const code = document.createElement("code");
        code.textContent = clue.text;
        item.appendChild(code);
      } else {
        const text = document.createElement("span");
        text.textContent = clue.text;
        item.appendChild(text);
      }
      clueList.appendChild(item);
    }
    evidenceBox.appendChild(clueList);
  } else {
    const none = document.createElement("p");
    none.className = "no-clues";
    none.textContent = "未发现可由标题/描述核对的明确匹配线索。";
    evidenceBox.appendChild(none);
  }

  const metaLine = document.createElement("p");
  metaLine.className = "clue-meta-line";
  const timePart = cutoff
    ? `时间线索：严格早于 ${cutoff}`
    : "时间线索：已按参考截止时间严格过滤";
  const idPart = codeClues.length > 0
    ? `标识/版本线索：命中 ${codeClues.join("、")}`
    : "标识/版本线索：可见文本未命中共同错误码或版本号";
  metaLine.textContent = `${timePart} · ${idPart}`;
  evidenceBox.appendChild(metaLine);
  article.appendChild(evidenceBox);

  const explanation = document.createElement("p");
  explanation.className = "match-explanation";
  explanation.textContent = match.explanation;
  article.appendChild(explanation);

  if (reviewable) {
    const fieldset = document.createElement("fieldset");
    const legend = document.createElement("legend");
    legend.textContent = "你的复核判定（仅此页面，可随时修改）";
    fieldset.appendChild(legend);
    const options = document.createElement("div");
    options.className = "verdict-options";
    for (const verdict of VERDICTS) {
      const optionLabel = document.createElement("label");
      optionLabel.className = "verdict-option";
      optionLabel.htmlFor = `verdict-${match.key}-${verdict}`;
      const input = document.createElement("input");
      input.type = "radio";
      input.id = `verdict-${match.key}-${verdict}`;
      input.name = `verdict-${match.key}`;
      input.value = verdict;
      input.checked = state.review.get(match.key) === verdict;
      input.addEventListener("change", () => {
        if (input.checked) {
          handleVerdictChange(match, verdict);
        }
      });
      const labelText = document.createElement("span");
      labelText.textContent = VERDICT_LABELS[verdict] || verdict;
      optionLabel.appendChild(input);
      optionLabel.appendChild(labelText);
      options.appendChild(optionLabel);
    }
    fieldset.appendChild(options);
    article.appendChild(fieldset);
  }
  return article;
}

function countVerdicts() {
  const counts = { duplicate: 0, similar: 0, irrelevant: 0, unknown: 0 };
  for (const verdict of state.review.values()) {
    if (Object.prototype.hasOwnProperty.call(counts, verdict)) {
      counts[verdict] += 1;
    }
  }
  return counts;
}

function syncReviewUi() {
  const matchCount = state.lastProduct ? state.lastProduct.matches.length : 0;
  const canReview = state.reviewable && matchCount > 0;
  const selected = state.review.size;
  const counts = countVerdicts();
  if (els.reviewProgressLabel) {
    els.reviewProgressLabel.textContent = canReview ? `${selected} / ${matchCount}` : "0 / 0";
  }
  if (els.reviewProgressBar) {
    const percent = canReview && matchCount > 0 ? Math.round((selected / matchCount) * 100) : 0;
    els.reviewProgressBar.style.width = `${percent}%`;
  }
  if (els.completeReview) {
    els.completeReview.disabled = !canReview || selected === 0;
  }
  if (els.reviewSummary) {
    if (!canReview) {
      els.reviewSummary.textContent = state.lastProduct
        ? "没有可复核的候选，本轮结论保持未知（仅此页面）。"
        : "尚未做出复核选择。";
    } else if (selected === 0) {
      els.reviewSummary.textContent = "尚未做出复核选择。";
    } else {
      els.reviewSummary.textContent = `当前已选：重复 ${counts.duplicate}、相似 ${counts.similar}、无关 ${counts.irrelevant}、未知 ${counts.unknown}（仅此页面，不保存、不导出）。`;
    }
  }
  if (els.reviewConfirmation) {
    // 确认摘要只由当前 state.review 与 reviewCompleted 推导；任何改判/清空/切换
    // 都会先重置 reviewCompleted，再原子刷新摘要与确认，避免保留旧计数。
    if (!canReview || !state.reviewCompleted || selected === 0) {
      els.reviewConfirmation.hidden = true;
      els.reviewConfirmation.textContent = "";
    } else {
      const unselected = matchCount - selected;
      const unselectedText = unselected > 0 ? `、未选 ${unselected}` : "";
      els.reviewConfirmation.textContent = `本轮复核完成：共 ${matchCount} 条候选，重复 ${counts.duplicate}、相似 ${counts.similar}、无关 ${counts.irrelevant}、未知 ${counts.unknown}${unselectedText}。结果仅保留在当前页面内存中，不保存、不导出；刷新或切换示例后清空。`;
      els.reviewConfirmation.hidden = false;
    }
  }
}

function handleVerdictChange(match, verdict) {
  if (!state.reviewable) {
    return;
  }
  const wasCompleted = state.reviewCompleted;
  state.review.set(match.key, verdict);
  state.reviewCompleted = false;
  syncReviewUi();
  const suffix = wasCompleted ? "；复核确认已重置，请重新完成本轮复核" : "";
  announce(`候选 ${match.position} 已标记为${VERDICT_LABELS[verdict] || verdict}${suffix}（仅此页面，不保存）`);
}

function completeReview() {
  const matchCount = state.lastProduct ? state.lastProduct.matches.length : 0;
  if (!els.reviewConfirmation || !state.reviewable || matchCount === 0 || state.review.size === 0) {
    return;
  }
  state.reviewCompleted = true;
  syncReviewUi();
  announce("本轮复核已完成，结果仅保留在当前页面，不保存、不导出。");
}

function renderNextSteps(product) {
  if (!els.nextSteps || !els.nextStepActions) {
    return;
  }
  els.nextStepActions.textContent = "";
  const steps = Array.isArray(product.nextSteps) ? product.nextSteps : [];
  if (steps.length === 0) {
    els.nextSteps.hidden = true;
    return;
  }
  els.nextSteps.hidden = false;
  for (const step of steps) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = step.label;
    button.dataset.action = step.kind;
    button.addEventListener("click", () => handleNextStep(step));
    els.nextStepActions.appendChild(button);
  }
}

function appendGroupDivider(container, text) {
  const label = document.createElement("p");
  label.className = "match-group-label";
  label.textContent = text;
  container.appendChild(label);
}

function renderProduct(product) {
  let safeProduct = product;
  if (!safeProduct || safeProduct.schema !== PRODUCT_SCHEMA) {
    safeProduct = adaptErrorResult(
      { code: "contract_error" },
      { mode: state.mode === "live" ? "live" : "static", query: safeProduct?.query || {} },
    );
  }
  state.lastProduct = safeProduct;
  state.review = new Map();
  state.reviewCompleted = false;
  const canReview = safeProduct.status === "ok" && safeProduct.matches.length > 0;
  state.reviewable = canReview;
  if (els.globalLoading) {
    els.globalLoading.hidden = true;
  }
  if (els.emptyPrompt) {
    els.emptyPrompt.hidden = true;
  }

  const cutoff = safeProduct.query && safeProduct.query.cutoff ? safeProduct.query.cutoff : "";

  if (els.resultSummary) {
    els.resultSummary.textContent = "";
    els.resultSummary.dataset.tone = summaryTone(safeProduct);
    els.resultSummary.hidden = false;
    const head = document.createElement("div");
    head.className = "badges";
    head.appendChild(createBadge(evidenceLabel(safeProduct), evidenceBadgeClass(safeProduct)));
    head.appendChild(createBadge(
      `初步判断：${VERDICT_LABELS[safeProduct.judgment] || "未知"}`,
      "badge-neutral",
    ));
    head.appendChild(createBadge(suggestionText(safeProduct), "badge-accent"));
    els.resultSummary.appendChild(head);
    const heading = document.createElement("h3");
    heading.textContent = safeProduct.headline;
    els.resultSummary.appendChild(heading);
    const message = document.createElement("p");
    message.textContent = safeProduct.message;
    els.resultSummary.appendChild(message);

    const meta = document.createElement("div");
    meta.className = "summary-meta";
    const countSpan = document.createElement("span");
    const countStrong = document.createElement("strong");
    countStrong.textContent = `${safeProduct.matches.length} 条`;
    countSpan.textContent = "返回候选：";
    countSpan.appendChild(countStrong);
    meta.appendChild(countSpan);

    if (cutoff) {
      const cutoffSpan = document.createElement("span");
      const cutoffStrong = document.createElement("strong");
      cutoffStrong.textContent = cutoff;
      cutoffSpan.textContent = "参考截止时间（严格早于）：";
      cutoffSpan.appendChild(cutoffStrong);
      meta.appendChild(cutoffSpan);
    }
    els.resultSummary.appendChild(meta);
  }

  if (els.matches) {
    els.matches.textContent = "";
    const strongMatches = safeProduct.matches.filter((item) => item.evidence === "sufficient");
    const weakMatches = safeProduct.matches.filter((item) => item.evidence !== "sufficient");
    if (strongMatches.length > 0) {
      appendGroupDivider(els.matches, `强/相关线索候选（${strongMatches.length} 条）· 建议优先核对`);
      for (const match of strongMatches) {
        els.matches.appendChild(buildMatchCard(match, canReview, cutoff));
      }
    }
    if (weakMatches.length > 0) {
      const dividerText = strongMatches.length > 0
        ? `弱线索候选（${weakMatches.length} 条）· 线索有限，请谨慎参考`
        : `待核对候选（${weakMatches.length} 条）· 证据不足，请人工核对`;
      appendGroupDivider(els.matches, dividerText);
      for (const match of weakMatches) {
        els.matches.appendChild(buildMatchCard(match, canReview, cutoff));
      }
    }
  }

  if (els.reviewPanel) {
    els.reviewPanel.hidden = !canReview;
  }
  syncReviewUi();
  renderNextSteps(safeProduct);

  // 完整性错误的全局 alert 负责播报时不再重复播报同一错误。
  const globalAlertVisible = Boolean(els.globalError && !els.globalError.hidden);
  if (!globalAlertVisible) {
    const countNote = safeProduct.matches.length > 0
      ? ` 共 ${safeProduct.matches.length} 条候选。`
      : "";
    announce(`${safeProduct.headline}。${safeProduct.message}${countNote}`);
  }
}

async function submitLiveRequest(request) {
  if (state.mode !== "live" || state.loading) {
    return;
  }
  const query = queryFromRequest(request);
  state.lastRequest = request;
  state.lastQuery = query;
  state.loading = true;
  clearFormError();
  clearAllFieldInvalid();
  // 检索开始即清空旧候选/复核/下一步，禁用旧操作并把加载状态滚入视野；
  // 失败时只呈现错误产品结果，不把旧内容冒充成本次结果。
  resetResults("正在查找相似工单…");
  if (els.resultsRegion) {
    els.resultsRegion.setAttribute("aria-busy", "true");
  }
  if (els.searchSubmit) {
    els.searchSubmit.disabled = true;
  }
  if (els.liveReset) {
    els.liveReset.disabled = true;
  }
  if (els.resultsHeading) {
    els.resultsHeading.focus({ preventScroll: true });
  }
  if (els.emptyPrompt) {
    els.emptyPrompt.scrollIntoView({ block: "nearest" });
  }
  announce("正在查找相似工单…");
  let product;
  try {
    const raw = await state.source.search(request);
    product = adaptSearchResponse(raw, { mode: "live", query });
  } catch (error) {
    // 关键：live 失败只显示错误状态，绝不回退到静态 bundle 或静默回放。
    product = adaptErrorResult(error, { mode: "live", query });
  } finally {
    state.loading = false;
    if (els.resultsRegion) {
      els.resultsRegion.setAttribute("aria-busy", "false");
    }
    if (els.searchSubmit) {
      els.searchSubmit.disabled = false;
    }
    if (els.liveReset) {
      els.liveReset.disabled = false;
    }
  }
  renderProduct(product);
}

function applyLivePreset(presetKey) {
  if (state.mode !== "live" || state.loading) {
    return;
  }
  const preset = LIVE_PRESETS[presetKey];
  if (!preset) {
    return;
  }
  clearFormError();
  clearAllFieldInvalid();
  if (els.queryTitle) {
    els.queryTitle.value = preset.title;
  }
  if (els.queryDescription) {
    els.queryDescription.value = preset.description;
  }
  if (els.queryCutoff) {
    els.queryCutoff.value = preset.cutoff;
  }
  if (els.timeDetails) {
    els.timeDetails.open = preset.cutoff !== LIVE_DEFAULT_CUTOFF;
  }
  announce(`已填入“${preset.label}”，点击“查找相似工单”即可开始检索。`);
  if (els.searchSubmit) {
    els.searchSubmit.focus();
  }
}

function resetLiveInputs() {
  if (els.queryTitle) {
    els.queryTitle.value = "";
  }
  if (els.queryDescription) {
    els.queryDescription.value = "";
  }
  if (els.queryCutoff) {
    els.queryCutoff.value = LIVE_DEFAULT_CUTOFF;
  }
  if (els.timeDetails) {
    els.timeDetails.open = false;
  }
  clearFormError();
  clearAllFieldInvalid();
}

function restartFlow() {
  if (state.mode === "static") {
    if (state.currentCaseId) {
      selectStaticCase(state.currentCaseId);
      announce("已清空本页复核选择，重新显示当前固定示例。");
    }
    return;
  }
  if (state.loading) {
    return;
  }
  resetLiveInputs();
  state.lastRequest = null;
  state.lastQuery = null;
  if (els.resultsRegion) {
    els.resultsRegion.setAttribute("aria-busy", "false");
  }
  if (els.searchSubmit) {
    els.searchSubmit.disabled = false;
  }
  if (els.liveReset) {
    els.liveReset.disabled = false;
  }
  resetResults("输入标题和描述后开始查找，或展开“时间范围”调整参考截止时间。");
  announce("已清空，可重新输入标题和描述。");
  if (els.queryTitle) {
    els.queryTitle.focus();
  }
}

function showFormValidationError(message, focusTarget) {
  // form-error 自身是 role="alert"，不再叠加 status-announcer 造成双重播报。
  showFormError(message);
  markFieldInvalid(focusTarget);
  if (focusTarget) {
    focusTarget.focus();
  }
}

function handleSearchSubmit(event) {
  event.preventDefault();
  if (state.mode !== "live" || state.loading) {
    return;
  }
  clearFormError();
  clearAllFieldInvalid();
  const titleValue = (els.queryTitle?.value || "").trim();
  const descriptionValue = els.queryDescription?.value || "";
  const cutoffValue = (els.queryCutoff?.value || "").trim();
  if (!titleValue) {
    showFormValidationError("请先填写标题。", els.queryTitle);
    return;
  }
  if (titleValue.length > 512) {
    showFormValidationError("标题不能超过 512 个字符，请精简后重试。", els.queryTitle);
    return;
  }
  if (descriptionValue.length > 8192) {
    showFormValidationError("描述不能超过 8192 个字符，请精简后重试。", els.queryDescription);
    return;
  }
  if (!cutoffValue) {
    if (els.timeDetails) {
      els.timeDetails.open = true;
    }
    showFormValidationError("请填写参考截止时间（UTC）。", els.queryCutoff);
    return;
  }
  const request = {
    title: titleValue,
    body: descriptionValue,
    cutoff: cutoffValue,
    top_k: LIVE_DEFAULT_TOP_K,
    include_evidence: true,
  };
  submitLiveRequest(request);
}

function handleNextStep(step) {
  const kind = step && step.kind;
  if (kind === "next-case") {
    if (state.cases.length === 0) {
      return;
    }
    const index = state.cases.findIndex((item) => item.id === state.currentCaseId);
    const nextCase = state.cases[(index + 1) % state.cases.length];
    selectStaticCase(nextCase.id);
    const nextButton = state.caseButtons.get(nextCase.id);
    if (nextButton) {
      nextButton.focus();
    }
    return;
  }
  if (kind === "restart") {
    restartFlow();
    return;
  }
  if (kind === "focus-title") {
    if (els.queryTitle) {
      els.queryTitle.focus();
    }
    return;
  }
  if (kind === "focus-description") {
    if (els.queryDescription) {
      els.queryDescription.focus();
    }
    return;
  }
  if (kind === "focus-cutoff") {
    if (els.timeDetails) {
      els.timeDetails.open = true;
    }
    if (els.queryCutoff) {
      els.queryCutoff.focus();
      els.queryCutoff.scrollIntoView({ block: "nearest" });
    }
    return;
  }
  if (kind === "retry") {
    if (state.mode === "live" && state.lastRequest) {
      submitLiveRequest(state.lastRequest);
    } else {
      window.location.reload();
    }
    return;
  }
  if (kind === "reload") {
    window.location.reload();
  }
}

function bindEvents() {
  if (els.searchForm) {
    els.searchForm.addEventListener("submit", handleSearchSubmit);
  }
  for (const field of [els.queryTitle, els.queryDescription, els.queryCutoff]) {
    if (field) {
      field.addEventListener("input", () => {
        clearFieldInvalid(field);
        clearFormError();
      });
    }
  }
  if (els.liveReset) {
    els.liveReset.addEventListener("click", restartFlow);
  }
  if (els.completeReview) {
    els.completeReview.addEventListener("click", completeReview);
  }
  if (els.viewUser) {
    els.viewUser.addEventListener("click", () => setViewMode("user"));
  }
  if (els.viewTech) {
    els.viewTech.addEventListener("click", () => setViewMode("tech", { scrollToPanel: true }));
  }
  if (els.techBack) {
    els.techBack.addEventListener("click", () => {
      setViewMode("user");
      if (els.viewUser) {
        els.viewUser.focus();
      }
    });
  }
  if (els.heroTechCta) {
    els.heroTechCta.addEventListener("click", () => setViewMode("tech", { scrollToPanel: true }));
  }
  if (els.heroCta) {
    els.heroCta.addEventListener("click", () => {
      if (state.mode === "static" && !state.integrityBlocked) {
        const activeBtn = state.caseButtons.get(state.currentCaseId);
        if (activeBtn) {
          activeBtn.scrollIntoView({ behavior: "smooth", block: "nearest" });
          activeBtn.focus();
        }
      } else if (els.queryTitle && !els.livePanel?.hidden) {
        els.queryTitle.scrollIntoView({ behavior: "smooth", block: "nearest" });
        els.queryTitle.focus();
      } else if (els.resultsHeading) {
        els.resultsHeading.focus();
      }
    });
  }
  const presetButtons = document.querySelectorAll(".preset-chip");
  for (const button of presetButtons) {
    button.addEventListener("click", () => {
      applyLivePreset(button.dataset.preset);
    });
  }
  const jumpButtons = document.querySelectorAll(".script-jump");
  for (const button of jumpButtons) {
    button.addEventListener("click", () => {
      const idx = Number(button.dataset.jumpCase);
      if (Number.isInteger(idx) && state.cases[idx]) {
        selectStaticCase(state.cases[idx].id);
        if (els.resultsHeading) {
          els.resultsHeading.scrollIntoView({ behavior: "smooth", block: "start" });
          els.resultsHeading.focus({ preventScroll: true });
        }
      }
    });
  }
}

async function boot() {
  bindEvents();
  try {
    state.mode = await detectMode();
  } catch (error) {
    state.mode = "static";
  }
  if (state.mode === "probe_timeout") {
    showProbeTimeout();
    return;
  }
  if (state.mode === "live") {
    if (els.livePanel) {
      els.livePanel.hidden = false;
    }
    if (els.staticPanel) {
      els.staticPanel.hidden = true;
    }
    if (els.globalError) {
      els.globalError.hidden = true;
      els.globalError.textContent = "";
    }
    if (els.queryCutoff) {
      els.queryCutoff.value = LIVE_DEFAULT_CUTOFF;
    }
    syncHeroCta();
    syncScriptJumpButtons();
    state.source = createLiveClient({ baseUrl: siteBase(), onSource: applyLiveSource });
    if (els.globalLoading) {
      els.globalLoading.hidden = true;
    }
    resetResults("输入标题和描述后开始查找，或点选左侧合成场景快速体验。");
    // 首次打开 live 工作台时焦点放在表单首个输入控件，保持自然键盘顺序。
    if (els.queryTitle) {
      els.queryTitle.focus();
    }
    if (probedHealth) {
      applyLiveSource(probedHealth);
    } else {
      setRuntimeBadge("本机实时检索（正在识别来源…）", "checking");
      setSourceDescription("正在识别本机检索服务的数据来源与展示边界…");
      // 来源识别不阻塞表单；失败或超时按未知来源 fail closed，绝不显示合成标识。
      state.source.health().catch(() => applyLiveSource(null));
    }
    return;
  }
  syncHeroCta();
  setRuntimeBadge("正在校验静态示例…", "checking");
  if (els.livePanel) {
    els.livePanel.hidden = true;
  }
  if (els.staticPanel) {
    els.staticPanel.hidden = false;
  }
  if (els.globalError) {
    els.globalError.hidden = true;
    els.globalError.textContent = "";
  }
  try {
    state.source = createStaticSource({ baseUrl: siteBase() });
    const loaded = await state.source.load();
    state.bundle = loaded.bundle;
    state.cases = loaded.bundle.cases;
    syncScriptJumpButtons();
    setRuntimeBadge("静态合成回放（只读）", "synthetic_fixture");
    setSourceDescription(STATIC_SOURCE_DESCRIPTION);
    renderCasePicker();
    if (els.globalLoading) {
      els.globalLoading.hidden = true;
    }
    selectStaticCase(state.cases[0].id);
  } catch (error) {
    // 完整性/加载失败必须持久显示全局 alert，并彻底阻止不可信的静态示例展示。
    state.integrityBlocked = true;
    state.bundle = null;
    state.cases = [];
    state.currentCaseId = null;
    syncScriptJumpButtons();
    if (els.casePicker) {
      els.casePicker.textContent = "";
    }
    if (els.staticQuery) {
      els.staticQuery.textContent = "";
    }
    if (els.staticPanel) {
      els.staticPanel.hidden = true;
    }
    setRuntimeBadge("静态回放不可用", "unknown");
    setSourceDescription("静态示例数据完整性校验失败或加载失败，未展示任何示例或回放结果。");
    if (els.globalLoading) {
      els.globalLoading.hidden = true;
    }
    if (els.globalError) {
      els.globalError.hidden = false;
      els.globalError.textContent = "固定示例数据完整性校验失败或加载失败，未展示任何示例或回放结果。请重新加载页面后重试。";
    }
    const code = error && typeof error.code === "string" ? error.code : "static_integrity";
    renderProduct(adaptErrorResult({ code }, { mode: "static", query: {} }));
  }
}

if (typeof document !== "undefined") {
  boot();
}
