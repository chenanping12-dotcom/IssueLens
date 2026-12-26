// 本机同源 live 数据源，含可选的本机复核历史。
// 请求失败/超时/未就绪/HTTP 错误都抛出固定错误码，由上层展示错误状态；
// 这里绝不会回退到静态 demo bundle，避免 API 中断被静默回放为成功。

export class LiveRequestError extends Error {
  constructor(code, status = null, detail = "") {
    super(code);
    this.name = "LiveRequestError";
    this.code = code;
    this.status = status;
    this.detail = typeof detail === "string" ? detail : "";
  }
}

const DEFAULT_TIMEOUT_MS = 12000;

function normalizeBase(baseUrl) {
  let base = baseUrl instanceof URL
    ? new URL(baseUrl.href)
    : new URL(baseUrl || "./", globalThis.location?.href || "http://127.0.0.1/");
  if (!base.pathname.endsWith("/")) {
    base.pathname += "/";
  }
  return base;
}

export function createLiveClient(options = {}) {
  const base = normalizeBase(options.baseUrl);
  const fetchImpl = options.fetchImpl || globalThis.fetch?.bind(globalThis);
  const timeoutMs = Number.isFinite(options.timeoutMs) && options.timeoutMs > 0
    ? options.timeoutMs
    : DEFAULT_TIMEOUT_MS;
  const onSource = typeof options.onSource === "function" ? options.onSource : null;
  if (typeof fetchImpl !== "function") {
    throw new LiveRequestError("network");
  }

  function reportSource(payload) {
    if (!onSource) {
      return;
    }
    try {
      onSource(payload);
    } catch (error) {
      // 来源展示回调失败不应阻断检索请求；调用方会按未知来源 fail closed。
    }
  }

  async function request(relative, init = {}, timeoutOverride = null) {
    const effectiveTimeout = Number.isFinite(timeoutOverride) && timeoutOverride > 0
      ? timeoutOverride
      : timeoutMs;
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
            // abort 本身不应阻止超时拒绝；忽略监听器抛出的异常。
          }
        }
        reject(new LiveRequestError("timeout"));
      }, effectiveTimeout);
    });
    // 单个超时覆盖 fetch 以及响应体读取（包括错误响应体）；只有整个操作结束或失败
    // 才在下面的 finally 清除 timer，避免响应头先到、body 永远 pending 时无限 loading。
    const operation = (async () => {
      let response;
      try {
        response = await fetchImpl(
          new URL(relative, base).toString(),
          { ...init, signal: controller ? controller.signal : undefined },
        );
      } catch (error) {
        if (timedOut) {
          throw new LiveRequestError("timeout");
        }
        if (error && (error.name === "AbortError" || error.code === "ABORT_ERR")) {
          throw new LiveRequestError("timeout");
        }
        throw new LiveRequestError("network");
      }
      if (!response || typeof response !== "object") {
        throw new LiveRequestError("network");
      }
      const status = Number(response.status);
      if (!response.ok) {
        let payload = null;
        try {
          payload = await response.json();
        } catch (error) {
          if (timedOut) {
            throw new LiveRequestError("timeout", status);
          }
          payload = null;
        }
        const errorCode = payload && typeof payload.error === "string" ? payload.error : "";
        const detail = payload && typeof payload.detail === "string" ? payload.detail : "";
        if (status === 413 || errorCode === "payload_too_large") {
          throw new LiveRequestError("payload_too_large", status, detail);
        }
        if (status === 503 && errorCode === "review_unavailable") {
          throw new LiveRequestError(errorCode, status, detail);
        }
        if (status === 503 && errorCode === "dataset_unavailable") {
          throw new LiveRequestError(errorCode, status, detail);
        }
        if (status === 503 || errorCode === "not_ready") {
          throw new LiveRequestError("not_ready", status, detail);
        }
        if (status === 400 && errorCode === "invalid_dataset") {
          throw new LiveRequestError(errorCode, status, detail);
        }
        if (status === 404 && errorCode === "dataset_not_found") {
          throw new LiveRequestError(errorCode, status, detail);
        }
        if (status === 400) {
          throw new LiveRequestError("invalid_request", status, detail);
        }
        if (status === 409 && ["review_expired", "review_conflict"].includes(errorCode)) {
          throw new LiveRequestError(errorCode, status, detail);
        }
        throw new LiveRequestError("http_error", status, detail);
      }
      let data;
      try {
        data = await response.json();
      } catch (error) {
        if (timedOut) {
          throw new LiveRequestError("timeout", status);
        }
        throw new LiveRequestError("bad_response", status);
      }
      if (!data || typeof data !== "object" || Array.isArray(data)) {
        throw new LiveRequestError("bad_response", status);
      }
      return data;
    })();
    // 超时后 operation 仍可能稍后才 reject；预先挂空 catch，避免未处理拒绝。
    operation.catch(() => {});
    try {
      return await Promise.race([operation, timeoutPromise]);
    } catch (error) {
      if (error instanceof LiveRequestError) {
        throw error;
      }
      if (timedOut) {
        throw new LiveRequestError("timeout");
      }
      if (error && (error.name === "AbortError" || error.code === "ABORT_ERR")) {
        throw new LiveRequestError("timeout");
      }
      throw new LiveRequestError("network");
    } finally {
      clearTimeout(timer);
    }
  }

  async function checkReady() {
    const payload = await request("ready", {
      method: "GET",
      headers: { Accept: "application/json" },
    });
    reportSource(payload);
    if (payload.ready !== true || payload.status !== "ready") {
      throw new LiveRequestError("not_ready");
    }
    return payload;
  }

  async function health() {
    const payload = await request("health", {
      method: "GET",
      headers: { Accept: "application/json" },
    });
    reportSource(payload);
    return payload;
  }

  async function search(requestPayload) {
    await checkReady();
    return request("search", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify(requestPayload),
    });
  }

  function reviewHistory() {
    return request("workbench/reviews", { cache: "no-store" });
  }

  function saveReview(payload) {
    return request("workbench/reviews", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  function listDatasets() {
    return request("workbench/datasets", { cache: "no-store" });
  }

  function importDataset(filename, content) {
    return request("workbench/dataset", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ filename, content }),
    }, 30000);
  }

  function selectDataset(datasetId) {
    return request("workbench/dataset/select", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ dataset_id: datasetId }),
    }, 30000);
  }

  return {
    mode: "live",
    checkReady,
    search,
    health,
    reviewHistory,
    saveReview,
    listDatasets,
    importDataset,
    selectDataset,
  };
}
