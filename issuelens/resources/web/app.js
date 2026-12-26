import { createStaticSource } from "./lib/static-source.js";
import { createLiveClient } from "./lib/live-source.js";
import {
  PRODUCT_SCHEMA,
  VERDICTS,
  VERDICT_LABELS,
  LIVE_DEFAULT_CUTOFF,
  LIVE_DEFAULT_TOP_K,
  classifyDataSource,
  adaptSearchResponse,
  adaptErrorResult,
} from "./lib/contract.js";

const els = {
  runtimeBadge: document.getElementById("runtime-badge"),
  historyToggle: document.getElementById("history-toggle"),
  globalLoading: document.getElementById("global-loading"),
  globalError: document.getElementById("global-error"),
  livePanel: document.getElementById("live-panel"),
  datasetName: document.getElementById("dataset-name"),
  datasetMeta: document.getElementById("dataset-meta"),
  datasetToggle: document.getElementById("dataset-toggle"),
  datasetPanel: document.getElementById("dataset-panel"),
  datasetExample: document.getElementById("dataset-example"),
  copyDatasetExample: document.getElementById("copy-dataset-example"),
  datasetFile: document.getElementById("dataset-file"),
  datasetImportButton: document.getElementById("dataset-import-button"),
  datasetSelect: document.getElementById("dataset-select"),
  datasetSelectButton: document.getElementById("dataset-select-button"),
  datasetImportStatus: document.getElementById("dataset-import-status"),
  demoPresets: document.getElementById("demo-presets"),
  staticPanel: document.getElementById("static-panel"),
  searchForm: document.getElementById("search-form"),
  queryTitle: document.getElementById("query-title"),
  queryDescription: document.getElementById("query-description"),
  queryCutoff: document.getElementById("query-cutoff"),
  cutoffError: document.getElementById("cutoff-error"),
  timeDetails: document.getElementById("time-details"),
  importButton: document.getElementById("import-button"),
  importFile: document.getElementById("import-file"),
  importStatus: document.getElementById("import-status"),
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
  saveReview: document.getElementById("save-review"),
  reviewSaveStatus: document.getElementById("review-save-status"),
  reviewHistory: document.getElementById("review-history"),
  refreshReviewHistory: document.getElementById("refresh-review-history"),
  closeReviewHistory: document.getElementById("close-review-history"),
  reviewHistoryStatus: document.getElementById("review-history-status"),
  reviewHistoryList: document.getElementById("review-history-list"),
  nextSteps: document.getElementById("next-steps"),
  nextStepActions: document.getElementById("next-step-actions"),
  emptyPrompt: document.getElementById("empty-prompt"),
  sourceDescription: document.getElementById("source-description"),
};

const state = {
  mode: null,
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
  reviewId: null,
  reviewSave: "idle",
  localReviewsAvailable: false,
  historyOpen: false,
  loading: false,
  integrityBlocked: false,
  lastProduct: null,
  dataset: null,
  lastSourceOrigin: "unknown",
  datasetPanelOpen: false,
  datasetBusy: false,
};

let probedHealth = null;
let historyRequest = 0;
let datasetRequest = 0;

const MAX_IMPORT_BYTES = 16 * 1024;
const IMPORT_EXTENSIONS = Object.freeze([".txt", ".md", ".text"]);
const IMPORT_MIME_TYPES = Object.freeze(["text/plain", "text/markdown"]);
const DATASET_MAX_BYTES = 2 * 1024 * 1024;
const DATASET_EXTENSIONS = Object.freeze([".jsonl", ".ndjson", ".json", ".csv"]);

// 本机 live 模式的快捷预填示例（均来自真实可解释场景，不含机械虚词夹具原文）。
const LIVE_PRESETS = Object.freeze({
  code: {
    title: "Proxy failure with ERR_PROXY_114",
    description: "Requests fail with ERR_PROXY_114 when rule R-114 is enabled.",
    cutoff: "2021-03-01T00:00:00Z",
    label: "错误码",
  },
  paraphrase: {
    title: "Bookmarks pinned favorites gone after reopening browser",
    description: "The pinned tab bar is empty and favorites vanish after restart; session restore no longer keeps them.",
    cutoff: "2021-02-01T00:00:00Z",
    label: "同义改写",
  },
  cutoff: {
    title: "Pinned tabs lost after restart",
    description: "Pinned tabs are lost when the browser restarts.",
    cutoff: "2021-05-01T00:00:00Z",
    label: "时间截止",
  },
  vague: {
    title: "Please check issue",
    description: "Something happened earlier today.",
    cutoff: "2021-07-01T00:00:00Z",
    label: "线索不足",
  },
  empty: {
    title: "Check earlier history",
    description: "Testing a cutoff earlier than the first historical ticket.",
    cutoff: "2020-01-01T00:00:00Z",
    label: "无历史窗口",
  },
});

const SOURCE_UI = Object.freeze({
  synthetic_fixture: {
    badge: "本机实时 · 合成演示数据",
    description: "本机实时模式使用合成演示数据检索你填写的工单；静态演示只提供固定 5 个只读示例。",
  },
  custom_corpus: {
    badge: "本机实时 · 自定义语料",
    description: "本机实时模式使用你导入的本地工单数据集检索；静态演示只提供固定 5 个只读示例，不会读取这些工单。",
  },
  local_real: {
    badge: "本机实时 · 本地真实语料",
    description: "本机实时模式使用本地真实语料检索你填写的工单；静态演示只提供固定 5 个只读示例。",
  },
  unknown: {
    badge: "本机实时 · 来源未确认",
    description: "本机实时模式的语料来源尚未确认；静态演示只提供固定 5 个只读示例。",
  },
});

const DATASET_ORIGIN_LABELS = Object.freeze({
  synthetic_fixture: "合成演示数据",
  custom_corpus: "自定义本地工单",
  local_real: "本地真实语料",
  unknown: "来源未确认",
});

const STATIC_SOURCE_DESCRIPTION = "静态演示只提供固定 5 个只读示例，不支持自由输入、导入数据集或保存复核；本机实时模式才会检索你填写的工单。";
const STATIC_SOURCE_BADGE = "静态合成回放（只读）";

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
  // 不能在 fetch resolve 后提前清 timer，否则响应头到了而 body 挂住时会无限加载。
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
    // 非回环来源的 /health 已返回头但 body 挂住：不能继续无限加载，也不能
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

function normalizeDatasetInfo(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return null;
  }
  const origin = typeof raw.data_origin === "string"
    && Object.prototype.hasOwnProperty.call(DATASET_ORIGIN_LABELS, raw.data_origin)
    ? raw.data_origin
    : "unknown";
  const reports = Number.isInteger(raw.reports) && raw.reports >= 0 ? raw.reports : null;
  return {
    dataset_id: typeof raw.dataset_id === "string" ? raw.dataset_id : null,
    dataset_name: typeof raw.dataset_name === "string" && raw.dataset_name.trim()
      ? raw.dataset_name.trim()
      : null,
    data_origin: origin,
    reports,
    time_min: typeof raw.time_min === "string" ? raw.time_min : null,
    time_max: typeof raw.time_max === "string" ? raw.time_max : null,
  };
}

function renderDatasetInfo() {
  if (!els.datasetName || !els.datasetMeta) {
    return;
  }
  const dataset = state.dataset;
  const origin = dataset?.data_origin || state.lastSourceOrigin || "unknown";
  const originLabel = DATASET_ORIGIN_LABELS[origin] || DATASET_ORIGIN_LABELS.unknown;
  const name = dataset?.dataset_name
    || (origin === "synthetic_fixture" ? "合成演示数据" : "本机当前数据集");
  els.datasetName.textContent = name;
  const parts = [];
  if (dataset && typeof dataset.reports === "number") {
    parts.push(`${dataset.reports} 条历史工单`);
  }
  if (dataset?.time_min && dataset?.time_max) {
    parts.push(`时间边界 ${dataset.time_min} 至 ${dataset.time_max}（UTC）`);
  }
  parts.push(`来源：${originLabel}`);
  parts.push(state.localReviewsAvailable ? "复核与当前数据集绑定" : "本机复核未启用");
  els.datasetMeta.textContent = parts.join(" · ");

  const toolsEnabled = state.localReviewsAvailable && state.mode === "live";
  if (els.datasetToggle) {
    els.datasetToggle.hidden = !toolsEnabled;
    if (!toolsEnabled) {
      els.datasetToggle.setAttribute("aria-expanded", "false");
    }
  }
  if (!toolsEnabled && state.datasetPanelOpen) {
    state.datasetPanelOpen = false;
    datasetRequest += 1;
    if (els.datasetPanel) {
      els.datasetPanel.hidden = true;
    }
  }
}

function setDatasetStatus(text, tone = "") {
  if (!els.datasetImportStatus) {
    return;
  }
  els.datasetImportStatus.textContent = text;
  if (tone) {
    els.datasetImportStatus.dataset.tone = tone;
  } else {
    els.datasetImportStatus.removeAttribute("data-tone");
  }
}

function datasetErrorMessage(error, action = "操作") {
  const code = error && typeof error.code === "string" ? error.code : "";
  const detail = error && typeof error.detail === "string" ? error.detail.trim().slice(0, 300) : "";
  if (code === "invalid_dataset") {
    return detail ? `${action}失败：${detail}` : `${action}失败：本地工单数据集不符合要求，请按示例修正后重试。`;
  }
  if (code === "payload_too_large") {
    return `${action}失败：文件或请求过大，请确认工单文件不超过 2 MB。`;
  }
  if (code === "dataset_unavailable") {
    return `${action}失败：本机数据集存储暂不可用，请检查应用数据目录后重试。`;
  }
  if (code === "dataset_not_found") {
    return `${action}失败：未找到该本地数据集，请重新选择或导入。`;
  }
  if (code === "timeout" || code === "network") {
    return `${action}失败：未收到本机服务确认，请确认工作台仍在运行后重试。`;
  }
  return `${action}失败：本机数据集暂不可用，请稍后重试。`;
}

function syncDatasetControls() {
  const locked = state.datasetBusy || state.loading;
  const hasOptions = Boolean(els.datasetSelect && els.datasetSelect.options.length
    && !els.datasetSelect.options[0].disabled);
  for (const control of [els.datasetToggle, els.datasetImportButton, els.datasetFile]) {
    if (control) {
      control.disabled = locked;
    }
  }
  if (els.datasetSelect) {
    els.datasetSelect.disabled = locked || !hasOptions;
  }
  if (els.datasetSelectButton) {
    els.datasetSelectButton.disabled = locked || !hasOptions || !els.datasetSelect?.value;
  }
}

function setDatasetBusy(busy) {
  state.datasetBusy = Boolean(busy);
  for (const control of [els.searchSubmit, els.liveReset, els.importButton]) {
    if (control) {
      control.disabled = state.datasetBusy || state.loading;
    }
  }
  syncDatasetControls();
}

function setDatasetPanel(open) {
  const next = Boolean(open) && state.localReviewsAvailable && state.mode === "live";
  state.datasetPanelOpen = next;
  if (els.datasetPanel) {
    els.datasetPanel.hidden = !next;
  }
  if (els.datasetToggle) {
    els.datasetToggle.setAttribute("aria-expanded", next ? "true" : "false");
  }
  if (next) {
    setDatasetStatus("");
    // 打开面板时先清空旧选项，避免刷新完成前的旧列表覆盖新选择。
    if (els.datasetSelect) {
      els.datasetSelect.textContent = "";
    }
    syncDatasetControls();
    void refreshDatasetChoices();
  } else {
    datasetRequest += 1;
  }
  syncDatasetControls();
}

function datasetOption(dataset, prefix) {
  if (!dataset || typeof dataset.dataset_id !== "string" || !dataset.dataset_id) {
    return null;
  }
  const name = typeof dataset.dataset_name === "string" && dataset.dataset_name
    ? dataset.dataset_name
    : "未命名数据集";
  const reports = Number.isInteger(dataset.reports) ? `（${dataset.reports} 条）` : "";
  return {
    value: dataset.dataset_id,
    label: `${prefix}${name}${reports}`,
  };
}

async function refreshDatasetChoices() {
  if (!state.localReviewsAvailable || !state.source || state.mode !== "live") {
    return;
  }
  const request = ++datasetRequest;
  try {
    const payload = await state.source.listDatasets();
    if (request !== datasetRequest) {
      return;
    }
    const seen = new Set();
    const options = [];
    const add = (dataset, prefix) => {
      const option = datasetOption(dataset, prefix);
      if (!option || seen.has(option.value)) {
        return;
      }
      seen.add(option.value);
      options.push(option);
    };
    add(payload?.initial, "初始数据集：");
    for (const saved of Array.isArray(payload?.saved) ? payload.saved : []) {
      add(saved, "已保存：");
    }
    add(payload?.current, "当前：");
    if (els.datasetSelect) {
      els.datasetSelect.textContent = "";
      if (options.length === 0) {
        const empty = document.createElement("option");
        empty.value = "";
        empty.textContent = "没有可切换的数据集";
        empty.disabled = true;
        empty.selected = true;
        els.datasetSelect.appendChild(empty);
      } else {
        for (const option of options) {
          const node = document.createElement("option");
          node.value = option.value;
          node.textContent = option.label;
          els.datasetSelect.appendChild(node);
        }
        const currentId = payload?.current?.dataset_id || state.dataset?.dataset_id || "";
        if (currentId && seen.has(currentId)) {
          els.datasetSelect.value = currentId;
        } else {
          els.datasetSelect.value = options[0].value;
        }
      }
    }
    if (payload?.current) {
      state.dataset = normalizeDatasetInfo(payload.current);
      if (state.dataset?.data_origin) {
        state.lastSourceOrigin = state.dataset.data_origin;
      }
      renderDatasetInfo();
    }
  } catch (error) {
    if (request === datasetRequest) {
      setDatasetStatus("无法读取已保存的数据集，请稍后重试。", "error");
    }
  } finally {
    if (request === datasetRequest) {
      syncDatasetControls();
    }
  }
}

async function activateDataset(payload, successMessage) {
  if (payload?.dataset) {
    state.dataset = normalizeDatasetInfo(payload.dataset);
    if (state.dataset?.data_origin) {
      state.lastSourceOrigin = state.dataset.data_origin;
    }
  }
  if (payload?.local_reviews === true) {
    state.localReviewsAvailable = true;
    if (els.historyToggle) {
      els.historyToggle.hidden = false;
    }
  }
  renderDatasetInfo();
  try {
    await state.source.health();
  } catch (error) {
    // health 刷新失败时，按本次导入/切换响应更新来源展示，避免保留旧来源标签。
    const origin = state.dataset?.data_origin || "unknown";
    if (origin === "synthetic_fixture") {
      applyLiveSource({
        service: "issuelens-query",
        data_origin: origin,
        synthetic: true,
        public_demo_eligible: true,
        local_reviews: payload?.local_reviews === true,
        dataset: state.dataset,
      });
    } else if (origin === "custom_corpus" || origin === "local_real") {
      applyLiveSource({
        service: "issuelens-query",
        data_origin: origin,
        synthetic: false,
        public_demo_eligible: false,
        local_reviews: payload?.local_reviews === true,
        dataset: state.dataset,
      });
    } else {
      applyLiveSource(null);
    }
  }
  setDatasetPanel(false);
  if (state.historyOpen) {
    setHistoryOpen(false);
  }
  state.lastRequest = null;
  state.lastQuery = null;
  if (els.resultsRegion) {
    els.resultsRegion.setAttribute("aria-busy", "false");
  }
  resetResults(successMessage);
  setDatasetStatus(successMessage, "ok");
  announce(successMessage);
  if (els.queryTitle) {
    els.queryTitle.focus();
  }
}

function datasetAllowedFile(file) {
  const name = String(file?.name || "").toLowerCase();
  return DATASET_EXTENSIONS.some((extension) => name.endsWith(extension));
}

async function handleDatasetImportFile() {
  const file = els.datasetFile?.files && els.datasetFile.files[0];
  if (!file) {
    return;
  }
  if (state.mode !== "live" || state.loading || state.datasetBusy) {
    els.datasetFile.value = "";
    return;
  }
  if (!datasetAllowedFile(file)) {
    setDatasetStatus("仅支持 .jsonl / .json / .csv 工单文件。", "error");
    els.datasetFile.value = "";
    return;
  }
  if (typeof file.size === "number" && file.size > DATASET_MAX_BYTES) {
    setDatasetStatus("文件超过 2 MB 上限，请拆分或精简后再导入。", "error");
    els.datasetFile.value = "";
    return;
  }
  setDatasetBusy(true);
  setDatasetStatus("正在读取并导入本地数据集…");
  try {
    const content = await file.text();
    setDatasetStatus("正在校验并建立检索索引…");
    const payload = await state.source.importDataset(file.name, content);
    const name = payload?.dataset?.dataset_name || file.name || "本地数据集";
    await activateDataset(payload, `已导入并切换到数据集“${name}”，复核记录将与该数据集绑定。`);
  } catch (error) {
    setDatasetStatus(datasetErrorMessage(error, "导入"), "error");
  } finally {
    els.datasetFile.value = "";
    setDatasetBusy(false);
  }
}

async function handleDatasetSelect() {
  if (state.mode !== "live" || state.loading || state.datasetBusy) {
    return;
  }
  const datasetId = els.datasetSelect?.value || "";
  if (!datasetId) {
    setDatasetStatus("请先选择要切换的数据集。", "error");
    return;
  }
  setDatasetBusy(true);
  setDatasetStatus("正在切换数据集…");
  try {
    const payload = await state.source.selectDataset(datasetId);
    const name = payload?.dataset?.dataset_name || "本地数据集";
    await activateDataset(payload, `已切换到数据集“${name}”，复核历史仅显示该数据集保存的记录。`);
  } catch (error) {
    setDatasetStatus(datasetErrorMessage(error, "切换"), "error");
  } finally {
    setDatasetBusy(false);
  }
}

async function copyDatasetExample() {
  const text = els.datasetExample?.textContent || "";
  if (!text) {
    return;
  }
  const clip = typeof navigator !== "undefined" && navigator.clipboard
    && typeof navigator.clipboard.writeText === "function"
    ? navigator.clipboard : null;
  if (clip) {
    try {
      await clip.writeText(text);
      setDatasetStatus("示例已复制，可保存为 .jsonl 文件后导入。", "ok");
      return;
    } catch (error) {
      // 剪贴板权限不可用时退回选中文本，由用户手动复制。
    }
  }
  try {
    const selection = window.getSelection?.();
    if (selection && document.createRange && els.datasetExample) {
      const range = document.createRange();
      range.selectNodeContents(els.datasetExample);
      selection.removeAllRanges();
      selection.addRange(range);
      setDatasetStatus("已选中示例文本，请按 Ctrl+C 复制。", "ok");
      return;
    }
  } catch (error) {
    // 选择文本失败时仍提供手动复制提示。
  }
  setDatasetStatus("请手动选择上方示例文本复制。", "");
}

function applyLiveSource(payload) {
  const origin = classifyDataSource(payload);
  const resolvedOrigin = Object.prototype.hasOwnProperty.call(SOURCE_UI, origin) ? origin : "unknown";
  state.lastSourceOrigin = resolvedOrigin;
  state.dataset = normalizeDatasetInfo(payload?.dataset);
  const copy = SOURCE_UI[resolvedOrigin];
  setRuntimeBadge(copy.badge, resolvedOrigin);
  setSourceDescription(copy.description);
  els.demoPresets.hidden = resolvedOrigin !== "synthetic_fixture";
  const historyEnabled = payload?.local_reviews === true
    && isLoopbackHost(window.location.hostname);
  state.localReviewsAvailable = historyEnabled;
  if (els.historyToggle) {
    els.historyToggle.hidden = !historyEnabled;
  }
  if (!historyEnabled) {
    state.historyOpen = false;
    historyRequest += 1;
    if (els.reviewHistory) {
      els.reviewHistory.hidden = true;
    }
    if (els.historyToggle) {
      els.historyToggle.setAttribute("aria-expanded", "false");
      els.historyToggle.textContent = "复核历史";
    }
    if (els.reviewHistoryList) {
      els.reviewHistoryList.textContent = "";
    }
    if (els.reviewHistoryStatus) {
      els.reviewHistoryStatus.textContent = "";
    }
  }
  renderDatasetInfo();
  syncReviewUi();
}

function showProbeTimeout() {
  state.mode = "live";
  state.loading = false;
  state.lastRequest = null;
  state.lastQuery = null;
  state.localReviewsAvailable = false;
  state.historyOpen = false;
  historyRequest += 1;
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
  if (els.historyToggle) {
    els.historyToggle.hidden = true;
  }
  if (els.reviewHistory) {
    els.reviewHistory.hidden = true;
  }
  setRuntimeBadge("检索来源未确认", "unknown");
  setSourceDescription("本机检索服务超时，尚未确认语料来源。");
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
  clearCutoffError();
}

function markFieldInvalid(field) {
  if (field) {
    field.setAttribute("aria-invalid", "true");
  }
}

const CUTOFF_INPUT_RE = /^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?(?:Z|z|\+00:00)$/;

function daysInMonth(year, month) {
  if (month === 2) {
    return year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0) ? 29 : 28;
  }
  return [4, 6, 9, 11].includes(month) ? 30 : 31;
}

// 与后端 _parse_cutoff 保持相同的主要边界：必填、UTC 时区、合法日期与最多 6 位小数秒。
function validateCutoffInput(value) {
  const text = (value || "").trim();
  if (!text) {
    return "请填写参考截止时间（UTC）。";
  }
  const match = CUTOFF_INPUT_RE.exec(text);
  if (!match) {
    return "参考截止时间需为带 UTC 时区的 ISO 时间，例如 2021-07-01T00:00:00Z。";
  }
  const [year, month, day, hour, minute, second] = [
    Number(match[1]),
    Number(match[2]),
    Number(match[3]),
    Number(match[4]),
    Number(match[5]),
    match[6] === undefined ? 0 : Number(match[6]),
  ];
  const validDate = year >= 1
    && month >= 1 && month <= 12
    && day >= 1 && day <= daysInMonth(year, month);
  const validTime = hour <= 23 && minute <= 59 && second <= 59;
  if (!validDate || !validTime) {
    return "参考截止时间不是有效的 UTC 时间，请检查日期与时分秒（例如 2021-07-01T00:00:00Z）。";
  }
  return "";
}

function clearCutoffError() {
  if (els.cutoffError) {
    els.cutoffError.textContent = "";
    els.cutoffError.hidden = true;
  }
  if (els.queryCutoff) {
    els.queryCutoff.removeAttribute("aria-invalid");
  }
}

function showCutoffError(message) {
  if (els.cutoffError) {
    els.cutoffError.textContent = message;
    els.cutoffError.hidden = false;
  }
  if (els.timeDetails) {
    els.timeDetails.open = true;
  }
  markFieldInvalid(els.queryCutoff);
  if (els.queryCutoff) {
    els.queryCutoff.focus();
  }
}

function setImportStatus(text, tone = "") {
  if (!els.importStatus) {
    return;
  }
  els.importStatus.textContent = text;
  if (tone) {
    els.importStatus.dataset.tone = tone;
  } else {
    els.importStatus.removeAttribute("data-tone");
  }
}

function resetResults(promptText) {
  state.review = new Map();
  state.reviewCompleted = false;
  state.reviewId = null;
  state.reviewSave = "idle";
  els.reviewSaveStatus.textContent = "";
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
  hint.textContent = "固定示例";
  const heading = document.createElement("h3");
  heading.textContent = caseDef.label;
  const description = document.createElement("p");
  description.textContent = caseDef.description;
  const list = document.createElement("dl");
  const rows = [
    ["标题", displayRequest.title],
    ["描述", displayRequest.body || "（无描述）"],
    ["参考时间", `早于 ${caseDef.request.cutoff}`],
  ];
  for (const [term, value] of rows) {
    const dt = document.createElement("dt");
    dt.textContent = term;
    const dd = document.createElement("dd");
    if (term === "参考时间") {
      const time = document.createElement("time");
      time.dateTime = String(caseDef.request.cutoff);
      time.textContent = String(caseDef.request.cutoff);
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

function appendMatchMeta(meta, label, value) {
  const pair = document.createElement("div");
  pair.className = "match-meta-item";
  const term = document.createElement("dt");
  term.textContent = label;
  const detail = document.createElement("dd");
  if (typeof value === "string") {
    detail.textContent = value;
  } else {
    detail.appendChild(value);
  }
  pair.appendChild(term);
  pair.appendChild(detail);
  meta.appendChild(pair);
}

function buildMatchCard(match, reviewable, cutoff) {
  const article = document.createElement("article");
  article.className = "match";
  const headingId = `match-heading-${match.key}`;
  article.setAttribute("aria-labelledby", headingId);

  const top = document.createElement("div");
  top.className = "match-top";
  const heading = document.createElement("h3");
  heading.id = headingId;
  heading.textContent = `候选 ${match.position}：${match.title}`;
  top.appendChild(heading);
  article.appendChild(top);

  const meta = document.createElement("dl");
  meta.className = "match-meta";
  appendMatchMeta(meta, "工单编号", match.ticketId);
  appendMatchMeta(meta, "来源", match.source);
  const created = document.createElement("time");
  created.dateTime = match.createdUtc;
  created.textContent = match.createdUtc;
  appendMatchMeta(meta, "创建时间（UTC）", created);
  article.appendChild(meta);

  const cutoffCheck = document.createElement("p");
  cutoffCheck.className = "match-cutoff";
  const createdMs = Date.parse(match.createdUtc);
  const cutoffMs = cutoff ? Date.parse(cutoff) : NaN;
  if (Number.isFinite(createdMs) && Number.isFinite(cutoffMs) && createdMs < cutoffMs) {
    cutoffCheck.textContent = `创建时间早于参考截止时间 ${cutoff}。`;
  } else if (Number.isFinite(cutoffMs)) {
    cutoffCheck.dataset.tone = "warn";
    cutoffCheck.textContent = `注意：创建时间不早于参考截止时间 ${cutoff}，请人工核对。`;
  } else {
    cutoffCheck.dataset.tone = "warn";
    cutoffCheck.textContent = "请人工核对创建时间与参考截止时间。";
  }
  article.appendChild(cutoffCheck);

  const description = document.createElement("p");
  description.className = "match-description";
  description.textContent = match.description;
  article.appendChild(description);

  const evidenceBox = document.createElement("div");
  evidenceBox.className = "evidence-box";
  const clueHeading = document.createElement("h4");
  clueHeading.className = "clue-heading";
  clueHeading.textContent = "匹配线索";
  evidenceBox.appendChild(clueHeading);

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
    none.textContent = "未发现可直接核对的共同关键词或错误码。";
    evidenceBox.appendChild(none);
  }
  article.appendChild(evidenceBox);

  if (reviewable) {
    const fieldset = document.createElement("fieldset");
    const legend = document.createElement("legend");
    legend.textContent = "复核判定";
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
  const locking = state.reviewSave === "saving" || state.reviewSave === "saved";
  const saveState = state.reviewSave;
  els.saveReview.hidden = !canReview || !state.reviewId || !state.localReviewsAvailable || saveState === "blocked";
  els.saveReview.disabled = !state.reviewCompleted || saveState !== "idle";
  els.saveReview.textContent = saveState === "saved"
    ? "已保存到本机"
    : saveState === "saving" ? "正在保存…" : "保存到本机";
  for (const radio of els.matches.querySelectorAll('input[type="radio"]')) {
    radio.disabled = locking;
  }
  if (els.reviewProgressLabel) {
    els.reviewProgressLabel.textContent = canReview ? `${selected} / ${matchCount}` : "0 / 0";
  }
  if (els.reviewProgressBar) {
    const percent = canReview && matchCount > 0 ? Math.round((selected / matchCount) * 100) : 0;
    els.reviewProgressBar.style.width = `${percent}%`;
  }
  if (els.completeReview) {
    els.completeReview.disabled = !canReview || selected === 0 || locking;
  }
  if (els.reviewSummary) {
    if (!canReview) {
      els.reviewSummary.textContent = state.lastProduct ? "没有可复核的候选。" : "尚未做出复核选择。";
    } else if (selected === 0) {
      els.reviewSummary.textContent = "尚未做出复核选择。";
    } else {
      let pageNote = "复核选择仅保留在当前页面。";
      if (state.localReviewsAvailable) {
        if (saveState === "saved") {
          pageNote = "本轮复核已保存到本机，可在顶部“复核历史”查看同一回执。";
        } else if (saveState === "saving") {
          pageNote = "正在保存本轮复核到本机…";
        } else if (saveState === "blocked") {
          pageNote = "本轮复核未保存，请重新查找或查看顶部“复核历史”。";
        } else {
          pageNote = "完成本轮复核后可保存到本机。";
        }
      }
      els.reviewSummary.textContent = `当前已选：重复 ${counts.duplicate}、相似 ${counts.similar}、无关 ${counts.irrelevant}、未知 ${counts.unknown}。${pageNote}`;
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
      let saveNote = "本轮判定仅在当前页面保留。";
      if (state.localReviewsAvailable) {
        if (saveState === "saved") {
          saveNote = "本轮判定已保存到本机；可在顶部“复核历史”查看同一回执，如需改判请重新查找。";
        } else if (saveState === "saving") {
          saveNote = "正在保存到本机…";
        } else if (saveState === "blocked") {
          saveNote = "本轮判定未保存；请在顶部“复核历史”查看已有记录，或重新查找后再复核。";
        } else {
          saveNote = "可点击“保存到本机”保存本轮判定。";
        }
      }
      els.reviewConfirmation.textContent = `本轮复核完成：共 ${matchCount} 条候选，重复 ${counts.duplicate}、相似 ${counts.similar}、无关 ${counts.irrelevant}、未知 ${counts.unknown}${unselectedText}。${saveNote}`;
      els.reviewConfirmation.hidden = false;
    }
  }
}

function handleVerdictChange(match, verdict) {
  if (!state.reviewable || state.reviewSave === "saving" || state.reviewSave === "saved") {
    return;
  }
  const wasCompleted = state.reviewCompleted;
  state.review.set(match.key, verdict);
  state.reviewCompleted = false;
  syncReviewUi();
  const suffix = wasCompleted ? "；复核确认已重置，请重新完成本轮复核" : "";
  announce(`候选 ${match.position} 已标记为${VERDICT_LABELS[verdict] || verdict}${suffix}`);
}

function completeReview() {
  const matchCount = state.lastProduct ? state.lastProduct.matches.length : 0;
  if (!els.reviewConfirmation || !state.reviewable || matchCount === 0 || state.review.size === 0) {
    return;
  }
  state.reviewCompleted = true;
  syncReviewUi();
  const canSave = state.localReviewsAvailable && Boolean(state.reviewId);
  announce(canSave ? "本轮复核已完成，可保存到本机。" : "本轮复核已完成。");
}

function formatLocalTime(value) {
  if (typeof value !== "string" || !value) {
    return "";
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  try {
    return date.toLocaleString("zh-CN", { hour12: false });
  } catch (error) {
    return value;
  }
}

function buildHistoryItem(review) {
  const item = document.createElement("li");
  item.className = "history-item";

  const meta = document.createElement("div");
  meta.className = "history-meta";
  const time = document.createElement("time");
  time.dateTime = typeof review.reviewed_at === "string" ? review.reviewed_at : "";
  time.textContent = formatLocalTime(review.reviewed_at) || "时间未知";
  meta.appendChild(time);
  const receipt = document.createElement("span");
  receipt.textContent = `复核 ${String(review.review_id || "").slice(0, 8)}`;
  meta.appendChild(receipt);
  const datasetLabel = typeof review.dataset_name === "string" && review.dataset_name
    ? review.dataset_name
    : review.data_origin === "synthetic_fixture" ? "合成演示夹具" : "";
  if (datasetLabel) {
    const dataset = document.createElement("span");
    dataset.textContent = `数据集 ${datasetLabel}`;
    meta.appendChild(dataset);
  }
  if (review.cutoff_utc) {
    const cutoff = document.createElement("span");
    cutoff.textContent = `参考截止时间 ${review.cutoff_utc}`;
    meta.appendChild(cutoff);
  }
  item.appendChild(meta);

  const decisions = document.createElement("ul");
  decisions.className = "history-decisions";
  for (const decision of Array.isArray(review.decisions) ? review.decisions : []) {
    const row = document.createElement("li");
    row.className = "history-decision";
    const candidate = document.createElement("span");
    candidate.className = "history-candidate";
    const candidateId = typeof decision.candidate_id === "string" && decision.candidate_id
      ? decision.candidate_id
      : "";
    const createdUtc = typeof decision.candidate_created_utc === "string" && decision.candidate_created_utc
      ? decision.candidate_created_utc
      : "";
    const title = typeof decision.candidate_title === "string" && decision.candidate_title
      ? decision.candidate_title
      : candidateId ? "标题不可用" : "未知";
    const identity = [`候选 ${decision.rank}`];
    if (candidateId) identity.push(`工单 ${candidateId}`);
    if (createdUtc) identity.push(`创建于 ${createdUtc}`);
    candidate.textContent = `${identity.join(" · ")}：${title}`;
    const verdict = document.createElement("span");
    verdict.className = "history-verdict";
    verdict.textContent = VERDICT_LABELS[decision.verdict] || String(decision.verdict || "未知");
    row.appendChild(candidate);
    row.appendChild(verdict);
    decisions.appendChild(row);
  }
  item.appendChild(decisions);
  return item;
}

function setHistoryOpen(open) {
  const next = Boolean(open);
  if (next && !state.localReviewsAvailable) {
    return;
  }
  state.historyOpen = next;
  if (els.reviewHistory) {
    els.reviewHistory.hidden = !next;
  }
  if (els.historyToggle) {
    els.historyToggle.setAttribute("aria-expanded", next ? "true" : "false");
    els.historyToggle.textContent = next ? "收起复核历史" : "复核历史";
  }
  if (next) {
    void loadReviewHistory();
    if (els.reviewHistory && typeof els.reviewHistory.scrollIntoView === "function") {
      els.reviewHistory.scrollIntoView({ block: "nearest" });
    }
  } else {
    historyRequest += 1;
    if (els.refreshReviewHistory) {
      els.refreshReviewHistory.disabled = false;
    }
  }
}

async function loadReviewHistory() {
  if (!state.localReviewsAvailable || !state.historyOpen || !els.reviewHistory) {
    return;
  }
  const request = ++historyRequest;
  els.refreshReviewHistory.disabled = true;
  els.reviewHistoryStatus.textContent = "正在读取历史…";
  els.reviewHistoryList.textContent = "";
  try {
    const { reviews } = await state.source.reviewHistory();
    if (request !== historyRequest || !state.historyOpen) {
      return;
    }
    const items = (Array.isArray(reviews) ? reviews : []).map((review) => buildHistoryItem(review));
    els.reviewHistoryList.replaceChildren(...items);
    els.reviewHistoryStatus.textContent = items.length > 0 ? "" : "还没有保存的复核。";
    // 打开历史时面板先以空列表进入视口，条目渲染后再把首条详情带入视口。
    const firstItem = items.length > 0 ? els.reviewHistoryList.firstElementChild : null;
    if (firstItem && typeof firstItem.scrollIntoView === "function") {
      firstItem.scrollIntoView({ block: "nearest" });
    }
  } catch (error) {
    if (request === historyRequest && state.historyOpen) {
      els.reviewHistoryStatus.textContent = error?.code === "review_unavailable"
        ? "本机复核历史暂不可读，请稍后重试。"
        : "无法读取本机复核历史，请稍后重试。";
    }
  } finally {
    if (request === historyRequest) {
      els.refreshReviewHistory.disabled = false;
    }
  }
}

async function saveLocalReview() {
  const reviewId = state.reviewId;
  if (!reviewId || els.saveReview.hidden || els.saveReview.disabled) {
    return;
  }
  const decisions = state.lastProduct.matches
    .filter((match) => state.review.has(match.key))
    .map((match) => ({ rank: match.position, verdict: state.review.get(match.key) }));
  state.reviewSave = "saving";
  els.reviewSaveStatus.textContent = "正在保存到本机…";
  announce("正在保存本轮复核到本机…");
  syncReviewUi();
  try {
    const { review } = await state.source.saveReview({ review_id: reviewId, decisions });
    if (review?.review_id !== reviewId) {
      throw new Error("invalid receipt");
    }
    if (state.reviewId === reviewId) {
      const shortId = reviewId.slice(0, 8);
      state.reviewSave = "saved";
      els.reviewSaveStatus.textContent = `已保存复核 ${shortId}，可在顶部“复核历史”中查看。`;
      announce(`复核已保存到本机，回执 ${shortId}；可在顶部“复核历史”查看同一回执。`);
    }
    if (state.historyOpen) {
      void loadReviewHistory();
    }
  } catch (error) {
    if (state.reviewId !== reviewId) {
      return;
    }
    const expired = error?.code === "review_expired";
    const conflict = error?.code === "review_conflict";
    state.reviewSave = expired || conflict ? "blocked" : "idle";
    const message = expired ? "本轮候选已失效，请重新查找。"
      : conflict ? "已有不同的判定，请在“复核历史”中查看。"
      : error?.code === "review_unavailable" ? "本机历史暂不可写，请稍后重试。"
      : "未收到保存确认，请重试。重复提交同一判定只保存一次。";
    els.reviewSaveStatus.textContent = message;
    announce(message);
  } finally {
    syncReviewUi();
  }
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
    const ok = safeProduct.status === "ok";
    els.resultSummary.dataset.tone = safeProduct.status === "error"
      ? "error"
      : ok
        ? "ok"
        : safeProduct.status === "low_confidence"
          ? "warn"
          : "neutral";
    els.resultSummary.hidden = false;
    if (ok) {
      const lead = document.createElement("p");
      lead.className = "summary-lead";
      const countSpan = document.createElement("span");
      const countStrong = document.createElement("strong");
      countStrong.textContent = String(safeProduct.matches.length);
      countSpan.appendChild(document.createTextNode("找到 "));
      countSpan.appendChild(countStrong);
      countSpan.appendChild(document.createTextNode(" 条候选"));
      lead.appendChild(countSpan);
      if (cutoff) {
        const cutoffSpan = document.createElement("span");
        const cutoffStrong = document.createElement("strong");
        cutoffStrong.textContent = cutoff;
        cutoffSpan.appendChild(document.createTextNode("以下候选均创建于参考截止时间 "));
        cutoffSpan.appendChild(cutoffStrong);
        cutoffSpan.appendChild(document.createTextNode(" 之前"));
        lead.appendChild(cutoffSpan);
      }
      els.resultSummary.appendChild(lead);
    } else {
      const heading = document.createElement("h3");
      heading.textContent = safeProduct.headline;
      els.resultSummary.appendChild(heading);
      const message = document.createElement("p");
      message.textContent = safeProduct.message;
      els.resultSummary.appendChild(message);
    }
  }

  if (els.matches) {
    els.matches.textContent = "";
    for (const match of safeProduct.matches) {
      els.matches.appendChild(buildMatchCard(match, canReview, cutoff));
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
    if (safeProduct.status === "ok") {
      announce(`找到 ${safeProduct.matches.length} 条候选。`);
    } else {
      announce(`${safeProduct.headline}。${safeProduct.message}`);
    }
  }
}

async function submitLiveRequest(request) {
  if (state.mode !== "live" || state.loading || state.datasetBusy) {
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
  if (els.importButton) {
    els.importButton.disabled = true;
  }
  syncDatasetControls();
  if (els.resultsHeading) {
    els.resultsHeading.focus({ preventScroll: true });
  }
  if (els.emptyPrompt) {
    els.emptyPrompt.scrollIntoView({ block: "nearest" });
  }
  announce("正在查找相似工单…");
  let product;
  let serverCutoffError = "";
  try {
    const raw = await state.source.search(request);
    product = adaptSearchResponse(raw, { mode: "live", query });
    if (product.status === "ok" && typeof raw.review_id === "string" && /^[a-f0-9]{32}$/.test(raw.review_id)) {
      state.reviewId = raw.review_id;
    }
  } catch (error) {
    // 关键：live 失败只显示错误状态，绝不回退到静态 bundle 或静默回放。
    product = adaptErrorResult(error, { mode: "live", query });
    if (error?.code === "invalid_request" && typeof error.detail === "string" && /cutoff/i.test(error.detail)) {
      serverCutoffError = "参考截止时间无效，请检查是否为带 UTC 时区的 ISO 时间（例如 2021-07-01T00:00:00Z）。";
    }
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
    if (els.importButton) {
      els.importButton.disabled = false;
    }
    syncDatasetControls();
  }
  renderProduct(product);
  if (serverCutoffError) {
    showCutoffError(serverCutoffError);
  }
}

function applyLivePreset(presetKey) {
  if (state.mode !== "live" || state.loading || els.demoPresets.hidden) {
    return;
  }
  const preset = LIVE_PRESETS[presetKey];
  if (!preset) {
    return;
  }
  clearFormError();
  clearAllFieldInvalid();
  setImportStatus("");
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
  state.lastRequest = null;
  state.lastQuery = null;
  resetResults("示例已填入，点击“查找相似工单”开始查找。");
  announce(`已填入“${preset.label}”，点击“查找相似工单”开始检索。`);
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
  if (els.importFile) {
    els.importFile.value = "";
  }
  setImportStatus("");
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
  if (els.importButton) {
    els.importButton.disabled = false;
  }
  resetResults("输入标题和描述后开始查找。");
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
  if (state.mode !== "live" || state.loading || state.datasetBusy) {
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
  const cutoffProblem = validateCutoffInput(cutoffValue);
  if (cutoffProblem) {
    clearFormError();
    showCutoffError(cutoffProblem);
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

function importAllowedFile(file) {
  const name = String(file?.name || "").toLowerCase();
  const type = String(file?.type || "").toLowerCase();
  if (IMPORT_EXTENSIONS.some((extension) => name.endsWith(extension))) {
    return true;
  }
  return IMPORT_MIME_TYPES.includes(type);
}

async function handleImportFile() {
  const file = els.importFile?.files && els.importFile.files[0];
  if (!file) {
    return;
  }
  if (state.mode !== "live" || state.loading || state.datasetBusy) {
    els.importFile.value = "";
    return;
  }
  if (!importAllowedFile(file)) {
    setImportStatus("仅支持 .txt / .md / .text 纯文本文件。", "error");
    els.importFile.value = "";
    return;
  }
  if (typeof file.size === "number" && file.size > MAX_IMPORT_BYTES) {
    setImportStatus("文件超过 16 KB，请精简后再导入。", "error");
    els.importFile.value = "";
    return;
  }
  let raw;
  try {
    raw = await file.text();
  } catch (error) {
    setImportStatus("无法读取该文件，请确认它是纯文本。", "error");
    els.importFile.value = "";
    return;
  } finally {
    els.importFile.value = "";
  }
  if (typeof raw !== "string" || raw.includes("\u0000")) {
    setImportStatus("无法读取该文件，请确认它是纯文本。", "error");
    return;
  }
  const text = raw.replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
  const lines = text.split("\n");
  const firstIndex = lines.findIndex((line) => line.trim());
  if (firstIndex === -1) {
    setImportStatus("文件中没有可用文本。", "error");
    return;
  }
  const titleSource = lines[firstIndex].trim();
  const descriptionSource = lines.slice(firstIndex + 1).join("\n").trim();
  const title = titleSource.slice(0, 512);
  const description = descriptionSource.slice(0, 8192);
  const truncated = titleSource.length > 512 || descriptionSource.length > 8192;
  clearFormError();
  clearAllFieldInvalid();
  if (els.queryTitle) {
    els.queryTitle.value = title;
  }
  if (els.queryDescription) {
    els.queryDescription.value = description;
  }
  state.lastRequest = null;
  state.lastQuery = null;
  resetResults("已从本地文件填入标题和描述，点击“查找相似工单”开始查找。");
  const truncatedNote = truncated ? "内容超出上限的部分已截断；" : "";
  setImportStatus(`已填入标题和描述（${truncatedNote}文件仅在浏览器内读取，未上传）。`, "ok");
  announce("已从本地文件填入标题和描述，文件仅在浏览器内读取，尚未发送。");
  if (els.searchSubmit) {
    els.searchSubmit.focus();
  }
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
        if (field === els.queryCutoff) {
          clearCutoffError();
        }
      });
    }
  }
  if (els.liveReset) {
    els.liveReset.addEventListener("click", restartFlow);
  }
  if (els.importButton) {
    els.importButton.addEventListener("click", () => {
      if (state.mode !== "live" || state.loading || !els.importFile) {
        return;
      }
      els.importFile.value = "";
      els.importFile.click();
    });
  }
  if (els.importFile) {
    els.importFile.addEventListener("change", () => {
      void handleImportFile();
    });
  }
  if (els.completeReview) {
    els.completeReview.addEventListener("click", completeReview);
  }
  if (els.saveReview) {
    els.saveReview.addEventListener("click", saveLocalReview);
  }
  if (els.refreshReviewHistory) {
    els.refreshReviewHistory.addEventListener("click", loadReviewHistory);
  }
  if (els.closeReviewHistory) {
    els.closeReviewHistory.addEventListener("click", () => {
      setHistoryOpen(false);
      if (els.historyToggle && !els.historyToggle.hidden) {
        els.historyToggle.focus();
      }
    });
  }
  if (els.historyToggle) {
    els.historyToggle.addEventListener("click", () => {
      setHistoryOpen(!state.historyOpen);
    });
  }
  if (els.datasetToggle) {
    els.datasetToggle.addEventListener("click", () => {
      setDatasetPanel(!state.datasetPanelOpen);
    });
  }
  if (els.copyDatasetExample) {
    els.copyDatasetExample.addEventListener("click", () => {
      void copyDatasetExample();
    });
  }
  if (els.datasetImportButton) {
    els.datasetImportButton.addEventListener("click", () => {
      if (state.mode !== "live" || state.loading || state.datasetBusy || !els.datasetFile) {
        return;
      }
      els.datasetFile.value = "";
      els.datasetFile.click();
    });
  }
  if (els.datasetFile) {
    els.datasetFile.addEventListener("change", () => {
      void handleDatasetImportFile();
    });
  }
  if (els.datasetSelect) {
    els.datasetSelect.addEventListener("change", syncDatasetControls);
  }
  if (els.datasetSelectButton) {
    els.datasetSelectButton.addEventListener("click", () => {
      void handleDatasetSelect();
    });
  }
  if (els.demoPresets) {
    const presetButtons = els.demoPresets.querySelectorAll(".preset-chip");
    for (const button of presetButtons) {
      button.addEventListener("click", () => {
        applyLivePreset(button.dataset.preset);
      });
    }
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
    state.source = createLiveClient({ baseUrl: siteBase(), onSource: applyLiveSource });
    if (els.globalLoading) {
      els.globalLoading.hidden = true;
    }
    resetResults("输入标题和描述后开始查找。");
    // 首次打开 live 工作台时焦点放在表单首个输入控件，保持自然键盘顺序。
    if (els.queryTitle) {
      els.queryTitle.focus();
    }
    if (probedHealth) {
      applyLiveSource(probedHealth);
    } else {
      setRuntimeBadge("本机实时 · 正在识别来源…", "checking");
      setSourceDescription("正在识别本机检索来源…");
      // 来源识别不阻塞表单；失败或超时按未知来源 fail closed，绝不显示合成标识。
      state.source.health().catch(() => applyLiveSource(null));
    }
    return;
  }
  setRuntimeBadge("正在加载固定示例…", "checking");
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
    setRuntimeBadge(STATIC_SOURCE_BADGE, "synthetic_fixture");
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
    setSourceDescription("固定示例数据完整性校验失败，未展示任何示例或结果。");
    if (els.globalLoading) {
      els.globalLoading.hidden = true;
    }
    if (els.globalError) {
      els.globalError.hidden = false;
      els.globalError.textContent = "固定示例数据完整性校验失败，未展示任何示例或结果。请重新加载页面后重试。";
    }
    const code = error && typeof error.code === "string" ? error.code : "static_integrity";
    renderProduct(adaptErrorResult({ code }, { mode: "static", query: {} }));
  }
}

if (typeof document !== "undefined") {
  boot();
}
