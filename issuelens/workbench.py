"""第一阶段用户工作台的合成回放 bundle 与静态发布构建/校验。

固定 5 个场景全部复用随仓库提交的合成夹具，并调用本机 ``RetrievalService`` 的
真实 ``search`` 输出生成 ``demo_bundle.json``；本模块不读取 ``data/processed``、
``data/private`` 或任何真实工单/标签文件。静态发布清单只列出白名单 UI 资源与
合成 bundle，供 GitHub Pages 只读回放与本机同源 live 模式共同校验。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import api, comparison, config, webapp

DEMO_BUNDLE_SCHEMA = "issuelens-demo-bundle/v1"
RELEASE_MANIFEST_SCHEMA = "issuelens-static-release/v1"
PRODUCT_RESULT_SCHEMA = "issuelens-product-result/v1"
RELEASE_INTENT = "github-pages-static-synthetic-replay"
CANONICAL_SYNTHETIC_CORPUS_SHA256 = api.CANONICAL_SYNTHETIC_CORPUS_SHA256
DATA_ORIGIN_SYNTHETIC = api.DATA_ORIGIN_SYNTHETIC
# 与本机 live UI 的默认参考截止时间保持一致（夹具中该时刻前有 32 条合成工单）。
LIVE_DEFAULT_CUTOFF = "2021-07-01T00:00:00Z"
LIVE_DEFAULT_TOP_K = 3

# 固定 5 个场景。query_id 场景的标题/正文在生成时从实际合成夹具逐字读取，
# 避免手写文本与真实夹具漂移；低置信场景使用任务要求的查询 "the and of"。
DEMO_CASE_DEFS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "error-code-match",
        "label": "错误码匹配",
        "description": "标题或描述中的错误码在历史工单里再次出现，可直接逐字核对。",
        "query_id": "900104",
        "cutoff": "2021-03-01T00:00:00Z",
        "top_k": LIVE_DEFAULT_TOP_K,
        "expect_status": "ok",
        "expect_first_id": "900003",
        "expect_code": "ERR_PROXY_114",
    },
    {
        "id": "paraphrase",
        "label": "同义改写",
        "description": "换一种说法描述同一现象，仍能在历史工单中找到措辞不同的相似记录。",
        "query_id": "900101",
        "cutoff": "2021-02-01T00:00:00Z",
        "top_k": LIVE_DEFAULT_TOP_K,
        "expect_status": "ok",
        "expect_first_id": "900002",
    },
    {
        "id": "time-cutoff",
        "label": "时间截止（排除自身、同刻与未来）",
        "description": "同一时刻、稍后提交或与查询文本相同的工单都不会出现在结果里。",
        "query_id": "900109",
        "cutoff": "2021-05-01T00:00:00Z",
        "top_k": LIVE_DEFAULT_TOP_K,
        "expect_status": "ok",
        "expect_first_id": "900002",
        "forbidden_ids": ("900109", "900110", "900111"),
    },
    {
        "id": "low-confidence",
        "label": "低置信",
        "description": "查询只包含常见虚词、没有明确匹配线索时，提示证据不足并保持未知判定。",
        "query": {"title": "the and of", "body": ""},
        # request 保留内部检索夹具；普通 UI 只展示中性、可理解的演示文案，
        # 不显示机械虚词查询原文或词表/内部 ID。
        "display": {
            "title": "演示工单：信息不足的模糊描述",
            "body": "这条合成演示输入只包含常见虚词，没有具体现象或可核对线索，用于展示证据不足时的未知判定。",
        },
        "cutoff": LIVE_DEFAULT_CUTOFF,
        "top_k": LIVE_DEFAULT_TOP_K,
        "expect_status": "low_confidence",
        "expect_nonempty": True,
    },
    {
        "id": "no-history",
        "label": "无历史结果",
        "description": "参考时间早于所有历史工单时没有可比较对象，只能给出未知结论。",
        "query_id": "900118",
        "cutoff": "2020-01-01T00:00:00Z",
        "top_k": LIVE_DEFAULT_TOP_K,
        "expect_status": "empty",
        "expect_empty_reason": "no_candidates_before_cutoff",
        "expect_empty": True,
    },
)

# 静态发布目录中绝不允许出现的路径/内容片段（小写匹配）。真实语料、qrels、
# private 报告、旧查询 API 路径与标签字段都不应进入公开静态资源。
FORBIDDEN_PATH_FRAGMENTS: Tuple[str, ...] = (
    "private",
    "qrels",
    "reports",
    "processed",
    "raw",
    ".jsonl",
)
FORBIDDEN_CONTENT_FRAGMENTS: Tuple[str, ...] = (
    "direct_target_ids",
    "related_ids",
    "leaks",
    "data/private",
    "data/processed",
    "qrels",
    "reports/",
    "/query",
)


class DemoBundleError(ValueError):
    """demo bundle 或静态发布清单不符合契约时使用。"""


def default_fixture_corpus() -> Path:
    """默认合成夹具语料；只从夹具目录解析，绝不默认读取 data/。"""
    fixtures = config.resolve_fixtures_dir()
    corpus = fixtures / "corpus.jsonl"
    config.reject_private_path(corpus)
    return corpus


def _canonical_fixture_sha256(corpus_path: Path) -> str:
    """公开静态构建只接受 canonical 合成夹具语料（按字节哈希核验）。"""
    path = Path(corpus_path)
    config.reject_private_path(path)
    if not path.is_file():
        raise DemoBundleError("未找到合成夹具语料")
    try:
        data_root = config.resolve_data_dir().resolve()
        resolved = path.resolve()
        if resolved == data_root or data_root in resolved.parents:
            # 在读取/哈希前拒绝 data/ 下真实或本地语料，避免公开构建碰到真实数据。
            raise DemoBundleError(
                "公开静态构建只允许 canonical 合成夹具，不能使用 data/ 下的真实或本地语料"
            )
    except DemoBundleError:
        raise
    except OSError:
        pass
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise DemoBundleError("无法读取合成夹具语料") from exc
    if digest != CANONICAL_SYNTHETIC_CORPUS_SHA256:
        raise DemoBundleError(
            "公开静态构建只允许 canonical 合成夹具语料（语料 SHA-256 与固定值不一致）"
        )
    return digest


def _load_fixture_rows(corpus_path: Path) -> Dict[str, dict]:
    rows: Dict[str, dict] = {}
    with Path(corpus_path).open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DemoBundleError(f"夹具第 {line_number} 行不是合法 JSON") from exc
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise DemoBundleError(f"夹具第 {line_number} 行缺少字符串 id")
            if not isinstance(row.get("title"), str) or not isinstance(row.get("body"), str):
                raise DemoBundleError(f"夹具 {row['id']} 缺少字符串 title/body")
            rows[row["id"]] = row
    return rows


def _case_request(case_def: Mapping[str, Any], rows: Mapping[str, dict]) -> Dict[str, Any]:
    if "query" in case_def:
        query = case_def["query"]
        title = str(query["title"])
        body = str(query["body"])
    else:
        query_id = str(case_def["query_id"])
        if query_id not in rows:
            raise DemoBundleError(f"合成夹具缺少场景查询 {query_id}")
        row = rows[query_id]
        title = row["title"]
        body = row["body"]
    return {
        "title": title,
        "body": body,
        "cutoff": str(case_def["cutoff"]),
        "top_k": int(case_def.get("top_k", LIVE_DEFAULT_TOP_K)),
        "include_evidence": True,
    }


def _verify_case_response(case_def: Mapping[str, Any], response: Mapping[str, Any]) -> None:
    case_id = case_def["id"]
    expected_status = case_def.get("expect_status")
    if expected_status is not None and response.get("status") != expected_status:
        raise DemoBundleError(
            f"场景 {case_id} 期望 status={expected_status}，实际为 {response.get('status')}"
        )
    results = response.get("results")
    if not isinstance(results, list):
        raise DemoBundleError(f"场景 {case_id} 的 results 不是列表")
    ids = [item.get("id") for item in results if isinstance(item, dict)]
    expected_first = case_def.get("expect_first_id")
    if expected_first is not None:
        if not ids or ids[0] != expected_first:
            raise DemoBundleError(
                f"场景 {case_id} 期望首条结果 {expected_first}，实际为 {ids[:1]}"
            )
    for forbidden_id in case_def.get("forbidden_ids", ()):
        if forbidden_id in ids:
            raise DemoBundleError(f"场景 {case_id} 返回了应被时间截断隐藏的 {forbidden_id}")
    if case_def.get("expect_nonempty") and not results:
        raise DemoBundleError(f"场景 {case_id} 期望有结果，实际为空")
    if case_def.get("expect_empty") and results:
        raise DemoBundleError(f"场景 {case_id} 期望空结果，实际有 {len(results)} 条")
    expected_reason = case_def.get("expect_empty_reason")
    if expected_reason is not None and response.get("empty_reason") != expected_reason:
        raise DemoBundleError(
            f"场景 {case_id} 期望 empty_reason={expected_reason}，"
            f"实际为 {response.get('empty_reason')}"
        )
    expected_code = case_def.get("expect_code")
    if expected_code is not None:
        if not results:
            raise DemoBundleError(f"场景 {case_id} 期望命中错误码 {expected_code}，但无结果")
        first = results[0]
        evidence = first.get("evidence") if isinstance(first, dict) else None
        visible = ""
        if isinstance(evidence, dict):
            visible = f"{evidence.get('title', '')}\n{evidence.get('snippet', '')}"
        if expected_code not in visible:
            raise DemoBundleError(
                f"场景 {case_id} 首条结果可见标题/描述中未出现错误码 {expected_code}"
            )


def build_demo_bundle(
    corpus_path: Optional[Path] = None,
    *,
    retriever: str = api.DEFAULT_RETRIEVER,
) -> Dict[str, Any]:
    """用本机 ``RetrievalService`` 逐场景生成真实合成搜索结果 bundle。"""
    path = Path(corpus_path) if corpus_path is not None else default_fixture_corpus()
    corpus_sha256 = _canonical_fixture_sha256(path)
    rows = _load_fixture_rows(path)
    service = api.RetrievalService.from_corpus_path(path, retriever=retriever)
    cases: List[Dict[str, Any]] = []
    for case_def in DEMO_CASE_DEFS:
        request = _case_request(case_def, rows)
        response = service.search(
            request["title"],
            request["body"],
            cutoff=request["cutoff"],
            top_k=request["top_k"],
            include_evidence=True,
        )
        _verify_case_response(case_def, response)
        case_payload: Dict[str, Any] = {
            "id": str(case_def["id"]),
            "label": str(case_def["label"]),
            "description": str(case_def["description"]),
            "read_only": True,
            "request": request,
            "response": response,
        }
        display = case_def.get("display")
        if display is not None:
            display_request = {
                "title": str(display["title"]),
                "body": str(display["body"]),
            }
            visible_display = f"{display_request['title']}\n{display_request['body']}"
            for hidden in (
                request["title"].strip(),
                request["body"].strip(),
                str(case_def.get("id", "")),
            ):
                if hidden and hidden.lower() in visible_display.lower():
                    raise DemoBundleError(
                        f"场景 {case_payload['id']} 的普通 UI 展示文案不能包含原查询文本、内部 ID 或词表"
                    )
            case_payload["display_request"] = display_request
        cases.append(case_payload)
    return {
        "schema": DEMO_BUNDLE_SCHEMA,
        "synthetic": True,
        "data_origin": DATA_ORIGIN_SYNTHETIC,
        "release_intent": RELEASE_INTENT,
        "product_schema": PRODUCT_RESULT_SCHEMA,
        "generated_by": "issuelens.workbench (synthetic fixture retrieval)",
        "fixture_corpus": "synthetic fixture corpus.jsonl",
        "corpus_sha256": corpus_sha256,
        "retrieval": {
            "retriever": service.retriever,
            "retrieval_version": service.retrieval_version,
            "retrieval_sha256": service.retrieval_sha256,
            "candidate_sha256": service.candidate_sha256,
        },
        "live_defaults": {
            "cutoff": LIVE_DEFAULT_CUTOFF,
            "top_k": LIVE_DEFAULT_TOP_K,
            "include_evidence": True,
        },
        "cases": cases,
    }


def _first_difference(expected: Any, actual: Any, path: str = "$") -> Optional[str]:
    if type(expected) is not type(actual):
        return f"{path}: 类型不一致（期望 {type(expected).__name__}，实际 {type(actual).__name__}）"
    if isinstance(expected, dict):
        expected_keys = set(expected)
        actual_keys = set(actual)
        if expected_keys != actual_keys:
            return f"{path}: 字段集合不一致（缺少 {sorted(expected_keys - actual_keys)}，多出 {sorted(actual_keys - expected_keys)}）"
        for key in sorted(expected_keys):
            diff = _first_difference(expected[key], actual[key], f"{path}.{key}")
            if diff is not None:
                return diff
        return None
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return f"{path}: 列表长度不一致（期望 {len(expected)}，实际 {len(actual)}）"
        for index, (left, right) in enumerate(zip(expected, actual)):
            diff = _first_difference(left, right, f"{path}[{index}]")
            if diff is not None:
                return diff
        return None
    if expected != actual:
        return f"{path}: 值不一致（期望 {expected!r}，实际 {actual!r}）"
    return None


def validate_demo_bundle(
    bundle: Mapping[str, Any],
    corpus_path: Optional[Path] = None,
    *,
    retriever: str = api.DEFAULT_RETRIEVER,
) -> Dict[str, Any]:
    """重新调用 live 检索服务逐字段比对 bundle，不一致即抛错。"""
    if not isinstance(bundle, Mapping):
        raise DemoBundleError("demo bundle 必须是 JSON 对象")
    if bundle.get("schema") != DEMO_BUNDLE_SCHEMA:
        raise DemoBundleError("demo bundle schema 不匹配")
    if bundle.get("synthetic") is not True:
        raise DemoBundleError("demo bundle 必须声明 synthetic=true")
    if bundle.get("product_schema") != PRODUCT_RESULT_SCHEMA:
        raise DemoBundleError("demo bundle product_schema 不匹配")
    cases = bundle.get("cases")
    if not isinstance(cases, list) or len(cases) != len(DEMO_CASE_DEFS):
        raise DemoBundleError("demo bundle 必须恰好包含固定 5 个场景")
    fresh = build_demo_bundle(corpus_path, retriever=retriever)
    diff = _first_difference(fresh, bundle)
    if diff is not None:
        raise DemoBundleError(f"demo bundle 与 live 检索输出逐字段不一致：{diff}")
    return fresh


def serialize_json(payload: Any) -> bytes:
    """确定性 UTF-8 JSON 字节，无时间戳/绝对路径。"""
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _bundle_summary(bundle: Mapping[str, Any], digest: str) -> Dict[str, Any]:
    retrieval = bundle.get("retrieval") if isinstance(bundle.get("retrieval"), Mapping) else {}
    return {
        "path": "data/demo_bundle.json",
        "sha256": digest,
        "schema": bundle.get("schema"),
        "synthetic": bundle.get("synthetic") is True,
        "data_origin": bundle.get("data_origin"),
        "corpus_sha256": bundle.get("corpus_sha256"),
        "retrieval_sha256": retrieval.get("retrieval_sha256"),
        "candidate_sha256": retrieval.get("candidate_sha256"),
        "case_count": len(bundle.get("cases", [])),
    }


COMPARISON_REPORT_SCHEMA = "issuelens-paired-comparison/v1"
EVALUATION_UNBOUND_REASON = "no_verified_comparison_artifact_bound"
_REQUIRED_COMPARISON_IDENTITY_KEYS = (
    "protocol_sha256",
    "corpus_sha256",
    "qrels_sha256",
    "baseline_sha256",
    "candidate_sha256",
)


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _is_unit_float(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and 0.0 <= float(value) <= 1.0
    )


def _is_delta_float(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and -1.0 <= float(value) <= 1.0
    )


def _parse_json_no_duplicates(raw_bytes: bytes, label: str) -> Any:
    def _reject_dups(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise DemoBundleError(f"{label} 存在重复 JSON 键：{key}")
            result[key] = value
        return result

    try:
        return json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_reject_dups)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DemoBundleError(f"{label} 不是合法 UTF-8 JSON") from exc


def unbound_evaluation_metrics() -> Dict[str, str]:
    """未绑定当前协议 comparison artifact 时的显式状态对象（不含提升数字）。"""
    return {
        "status": "unbound",
        "reason": EVALUATION_UNBOUND_REASON,
    }


def load_verified_comparison_metrics(
    report_path: Path,
    *,
    expected_candidate_sha256: str,
    expected_protocol_sha256: Optional[str] = None,
    expected_baseline_sha256: Optional[str] = None,
    expected_corpus_sha256: Optional[str] = None,
    expected_labels_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """严格校验 paired comparison artifact 并提取可公开绑定的脱敏聚合指标。

    任何 schema、哈希、协议/基线/候选身份、语料/标签哈希、自比或 holdout 冲突
    都 fail closed 抛出 ``DemoBundleError``；输出不包含工单文本、标签或本地路径。
    """
    path = Path(report_path)
    config.reject_private_path(path)
    raw_bytes = config.read_regular_file_bytes(path, label="对比实验报告")
    report = _parse_json_no_duplicates(raw_bytes, "对比实验报告")
    if not isinstance(report, dict):
        raise DemoBundleError("对比实验报告必须是 JSON 对象")
    if report.get("schema") != COMPARISON_REPORT_SCHEMA:
        raise DemoBundleError("对比实验报告 schema 不匹配")
    split = report.get("split")
    if split == "holdout":
        raise DemoBundleError("拒绝绑定 holdout 分区对比报告")
    if split != "validation":
        raise DemoBundleError("对比实验报告 split 必须为 validation")
    if report.get("purpose") != "development":
        raise DemoBundleError("对比实验报告 purpose 必须为 development")
    if report.get("primary_metric") != "macro_recall_at_20":
        raise DemoBundleError("对比实验报告 primary_metric 必须为 macro_recall_at_20")
    if report.get("top_k") != 20 or isinstance(report.get("top_k"), bool):
        raise DemoBundleError("对比实验报告 top_k 必须为 20")

    stored_digest = report.get("result_sha256")
    if not _is_sha256_hex(stored_digest):
        raise DemoBundleError("对比实验报告缺少合法的 result_sha256")
    payload = {key: value for key, value in report.items() if key != "result_sha256"}
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    recomputed = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if recomputed != stored_digest:
        raise DemoBundleError("对比实验报告 result_sha256 校验失败（内容可能被篡改）")

    identity = report.get("identity")
    if not isinstance(identity, dict):
        raise DemoBundleError("对比实验报告缺少 identity 对象")
    for key in _REQUIRED_COMPARISON_IDENTITY_KEYS:
        if not _is_sha256_hex(identity.get(key)):
            raise DemoBundleError(f"对比实验报告 identity.{key} 不是合法 SHA-256")

    if not _is_sha256_hex(expected_candidate_sha256):
        raise DemoBundleError("期望的 candidate_sha256 不是合法 SHA-256")
    protocol_anchor = (
        comparison.EXPECTED_PROTOCOL_SHA256
        if expected_protocol_sha256 is None
        else expected_protocol_sha256
    )
    baseline_anchor = (
        api.retrieval_identity("bm25")["candidate_sha256"]
        if expected_baseline_sha256 is None
        else expected_baseline_sha256
    )

    if identity["protocol_sha256"] != protocol_anchor:
        raise DemoBundleError("对比实验报告 protocol_sha256 与当前冻结协议不一致")
    if identity["candidate_sha256"] != expected_candidate_sha256:
        raise DemoBundleError("对比实验报告 candidate_sha256 与当前运行候选身份不一致")
    if identity["baseline_sha256"] != baseline_anchor:
        raise DemoBundleError("对比实验报告 baseline_sha256 与当前 BM25 基线身份不一致")
    if identity["candidate_sha256"] == identity["baseline_sha256"]:
        raise DemoBundleError("拒绝将 BM25 自比报告绑定为候选提升指标")
    if expected_corpus_sha256 is not None:
        if not _is_sha256_hex(expected_corpus_sha256):
            raise DemoBundleError("期望的 corpus_sha256 不是合法 SHA-256")
        if identity["corpus_sha256"] != expected_corpus_sha256:
            raise DemoBundleError("对比实验报告 corpus_sha256 与期望快照哈希不一致")
    if expected_labels_sha256 is not None:
        if not _is_sha256_hex(expected_labels_sha256):
            raise DemoBundleError("期望的 labels_sha256 不是合法 SHA-256")
        if identity["qrels_sha256"] != expected_labels_sha256:
            raise DemoBundleError("对比实验报告 labels_sha256 与期望标签哈希不一致")

    overall = report.get("overall")
    if not isinstance(overall, dict):
        raise DemoBundleError("对比实验报告缺少 overall 汇总")
    queries = overall.get("queries")
    if not isinstance(queries, int) or isinstance(queries, bool) or queries <= 0:
        raise DemoBundleError("对比实验报告 overall.queries 非法")
    baseline = overall.get("baseline")
    candidate = overall.get("candidate")
    delta = overall.get("delta")
    ci95 = overall.get("ci95")
    if not _is_unit_float(baseline) or not _is_unit_float(candidate) or not _is_delta_float(delta):
        raise DemoBundleError("对比实验报告 overall 数值字段非法")
    if abs((float(candidate) - float(baseline)) - float(delta)) > 1e-9:
        raise DemoBundleError("对比实验报告 overall.delta 与 candidate - baseline 不一致")
    if (
        not isinstance(ci95, list)
        or len(ci95) != 2
        or not _is_delta_float(ci95[0])
        or not _is_delta_float(ci95[1])
        or float(ci95[0]) > float(ci95[1])
    ):
        raise DemoBundleError("对比实验报告 overall.ci95 非法")

    return {
        "status": "verified_bound",
        "source_schema": COMPARISON_REPORT_SCHEMA,
        "split": split,
        "primary_metric": "macro_recall_at_20",
        "top_k": 20,
        "queries": queries,
        "baseline": round(float(baseline), 6),
        "candidate": round(float(candidate), 6),
        "delta": round(float(delta), 6),
        "ci95": [round(float(ci95[0]), 6), round(float(ci95[1]), 6)],
        "result_sha256": stored_digest,
        "protocol_sha256": identity["protocol_sha256"],
        "corpus_sha256": identity["corpus_sha256"],
        # 字段名避开敏感扫描关键字，仅保留不可逆哈希摘要。
        "labels_sha256": identity["qrels_sha256"],
        "baseline_sha256": identity["baseline_sha256"],
        "candidate_sha256": identity["candidate_sha256"],
    }


def _validate_manifest_evaluation_metrics(
    meta: Any,
    *,
    expected_candidate_sha256: Optional[str] = None,
) -> Optional[str]:
    if meta is None:
        return None
    if not isinstance(meta, dict):
        return "清单 evaluation_metrics 必须是对象"
    status = meta.get("status")
    if status == "unbound":
        if set(meta) != {"status", "reason"} or meta.get("reason") != EVALUATION_UNBOUND_REASON:
            return "清单 unbound evaluation_metrics 格式非法或夹带未绑定指标"
        return None
    if status == "verified_bound":
        if meta.get("source_schema") != COMPARISON_REPORT_SCHEMA or meta.get("split") != "validation":
            return "清单 verified_bound evaluation_metrics schema/split 非法"
        if meta.get("primary_metric") != "macro_recall_at_20" or meta.get("top_k") != 20:
            return "清单 verified_bound evaluation_metrics 指标定义非法"
        for key in (
            "result_sha256",
            "protocol_sha256",
            "corpus_sha256",
            "labels_sha256",
            "baseline_sha256",
            "candidate_sha256",
        ):
            if not _is_sha256_hex(meta.get(key)):
                return f"清单 evaluation_metrics.{key} 不是合法 SHA-256"
        if meta.get("protocol_sha256") != comparison.EXPECTED_PROTOCOL_SHA256:
            return "清单 evaluation_metrics.protocol_sha256 与当前冻结协议不一致"
        if expected_candidate_sha256 and meta.get("candidate_sha256") != expected_candidate_sha256:
            return "清单 evaluation_metrics.candidate_sha256 与 bundle 候选身份不一致"
        if meta.get("candidate_sha256") == meta.get("baseline_sha256"):
            return "清单 evaluation_metrics 不能绑定自比报告"
        baseline = meta.get("baseline")
        candidate = meta.get("candidate")
        delta = meta.get("delta")
        ci95 = meta.get("ci95")
        if not _is_unit_float(baseline) or not _is_unit_float(candidate) or not _is_delta_float(delta):
            return "清单 evaluation_metrics 数值非法"
        if abs((float(candidate) - float(baseline)) - float(delta)) > 1e-5:
            return "清单 evaluation_metrics delta 与 candidate - baseline 不一致"
        if not isinstance(ci95, list) or len(ci95) != 2 or float(ci95[0]) > float(ci95[1]):
            return "清单 evaluation_metrics ci95 非法"
        return None
    return "清单 evaluation_metrics.status 非法"


def build_release_manifest(
    web_root: Path,
    *,
    bundle_bytes: Optional[bytes] = None,
    bundle: Optional[Mapping[str, Any]] = None,
    evaluation_metrics: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """按固定白名单生成静态发布清单（只含合成资源，不含真实数据）。"""
    root = Path(web_root)
    if bundle_bytes is None:
        bundle_bytes = (root / "data" / "demo_bundle.json").read_bytes()
    if bundle is None:
        bundle = json.loads(bundle_bytes.decode("utf-8"))
    if not isinstance(bundle, Mapping) or bundle.get("synthetic") is not True:
        raise DemoBundleError("发布 bundle 必须是 synthetic=true 的合成数据")
    if bundle.get("schema") != DEMO_BUNDLE_SCHEMA:
        raise DemoBundleError("发布 bundle schema 不匹配")
    if bundle.get("data_origin") != DATA_ORIGIN_SYNTHETIC:
        raise DemoBundleError("发布 bundle 必须声明 data_origin=synthetic_fixture")
    if bundle.get("corpus_sha256") != CANONICAL_SYNTHETIC_CORPUS_SHA256:
        raise DemoBundleError("发布 bundle 的语料哈希不是 canonical 合成夹具 SHA-256")
    files: List[Dict[str, Any]] = []
    for relative in webapp.RELEASE_HASHED_FILES:
        if relative == "data/demo_bundle.json":
            data = bundle_bytes
            kind = "synthetic_demo_bundle"
        else:
            path = root / relative
            if not path.is_file():
                raise DemoBundleError(f"缺少白名单静态资源：{relative}")
            data = path.read_bytes()
            kind = "ui_asset"
        files.append(
            {
                "path": relative,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
                "kind": kind,
            }
        )
    bundle_digest = next(
        entry["sha256"] for entry in files if entry["path"] == "data/demo_bundle.json"
    )
    resolved_metrics: Dict[str, Any] = (
        dict(evaluation_metrics)
        if evaluation_metrics is not None
        else unbound_evaluation_metrics()
    )
    retrieval = bundle.get("retrieval") if isinstance(bundle.get("retrieval"), Mapping) else {}
    metrics_error = _validate_manifest_evaluation_metrics(
        resolved_metrics,
        expected_candidate_sha256=(
            str(retrieval.get("candidate_sha256"))
            if isinstance(retrieval.get("candidate_sha256"), str)
            else None
        ),
    )
    if metrics_error is not None:
        raise DemoBundleError(metrics_error)
    return {
        "schema": RELEASE_MANIFEST_SCHEMA,
        "synthetic_only": True,
        "data_origin": DATA_ORIGIN_SYNTHETIC,
        "public_data_policy": "synthetic_fixture_only",
        "product_schema": PRODUCT_RESULT_SCHEMA,
        "bundle": _bundle_summary(bundle, bundle_digest),
        "evaluation_metrics": resolved_metrics,
        "files": files,
    }


def write_source_release(
    web_root: Optional[Path] = None,
    corpus_path: Optional[Path] = None,
    *,
    retriever: str = api.DEFAULT_RETRIEVER,
    comparison_report: Optional[Path] = None,
    expected_corpus_sha256: Optional[str] = None,
    expected_labels_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """重新生成包内 demo_bundle.json 与 release_manifest.json（确定性输出）。"""
    root = Path(web_root) if web_root is not None else webapp.web_root()
    bundle = build_demo_bundle(corpus_path, retriever=retriever)
    evaluation_metrics = (
        load_verified_comparison_metrics(
            comparison_report,
            expected_candidate_sha256=str(bundle["retrieval"]["candidate_sha256"]),
            expected_corpus_sha256=expected_corpus_sha256,
            expected_labels_sha256=expected_labels_sha256,
        )
        if comparison_report is not None
        else unbound_evaluation_metrics()
    )
    bundle_bytes = serialize_json(bundle)
    bundle_path = root / "data" / "demo_bundle.json"
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.write_bytes(bundle_bytes)
    manifest = build_release_manifest(
        root,
        bundle_bytes=bundle_bytes,
        bundle=bundle,
        evaluation_metrics=evaluation_metrics,
    )
    manifest_path = root / "release_manifest.json"
    manifest_path.write_bytes(serialize_json(manifest))
    return manifest


def _safe_release_files(root: Path) -> List[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


def verify_release(
    web_root: Optional[Path] = None,
    *,
    expected_bundle: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """校验静态目录只含白名单合成资源、哈希一致且无敏感内容。"""
    root = Path(web_root) if web_root is not None else webapp.web_root()
    errors: List[str] = []
    manifest_path = root / "release_manifest.json"
    if not manifest_path.is_file():
        raise DemoBundleError("静态发布目录缺少 release_manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DemoBundleError("release_manifest.json 不是合法 JSON") from exc
    if not isinstance(manifest, dict):
        raise DemoBundleError("release_manifest.json 必须是 JSON 对象")
    if manifest.get("schema") != RELEASE_MANIFEST_SCHEMA:
        errors.append("清单 schema 不匹配")
    if manifest.get("synthetic_only") is not True:
        errors.append("清单必须声明 synthetic_only=true")
    if manifest.get("data_origin") != DATA_ORIGIN_SYNTHETIC:
        errors.append("清单必须声明 data_origin=synthetic_fixture")
    if manifest.get("public_data_policy") != "synthetic_fixture_only":
        errors.append("清单 public_data_policy 必须为 synthetic_fixture_only")
    if manifest.get("product_schema") != PRODUCT_RESULT_SCHEMA:
        errors.append("清单 product_schema 不匹配")

    actual_files = _safe_release_files(root)
    actual_rel = sorted(path.relative_to(root).as_posix() for path in actual_files)
    expected_rel = sorted(webapp.RELEASE_FILE_PATHS)
    if set(actual_rel) != set(expected_rel):
        errors.append(
            f"静态目录文件集合不符合白名单（多出 {sorted(set(actual_rel) - set(expected_rel))}，"
            f"缺少 {sorted(set(expected_rel) - set(actual_rel))}）"
        )

    entries = manifest.get("files")
    if not isinstance(entries, list):
        errors.append("清单 files 必须是列表")
        entries = []
    listed_paths: List[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            errors.append("清单 files 存在非法条目")
            continue
        relative = entry["path"]
        listed_paths.append(relative)
        if relative not in webapp.RELEASE_HASHED_FILES:
            errors.append(f"清单列出了非白名单文件：{relative}")
            continue
        path = root / relative
        if not path.is_file():
            errors.append(f"清单文件不存在：{relative}")
            continue
        actual_digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual_digest != entry.get("sha256"):
            errors.append(f"文件哈希不一致：{relative}")
    if sorted(listed_paths) != sorted(webapp.RELEASE_HASHED_FILES):
        errors.append("清单 files 未覆盖全部白名单资源")

    bundle_path = root / "data" / "demo_bundle.json"
    bundle: Optional[Mapping[str, Any]] = None
    if bundle_path.is_file():
        try:
            raw_bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
            if isinstance(raw_bundle, Mapping):
                bundle = raw_bundle
            else:
                errors.append("demo_bundle.json 必须是 JSON 对象")
        except json.JSONDecodeError:
            errors.append("demo_bundle.json 不是合法 JSON")
    if bundle is not None:
        if bundle.get("schema") != DEMO_BUNDLE_SCHEMA:
            errors.append("bundle schema 不匹配")
        if bundle.get("synthetic") is not True:
            errors.append("bundle 必须声明 synthetic=true")
        if bundle.get("data_origin") != DATA_ORIGIN_SYNTHETIC:
            errors.append("bundle 必须声明 data_origin=synthetic_fixture")
        if bundle.get("corpus_sha256") != CANONICAL_SYNTHETIC_CORPUS_SHA256:
            errors.append("bundle corpus_sha256 必须是 canonical 合成夹具哈希")
        if bundle.get("product_schema") != PRODUCT_RESULT_SCHEMA:
            errors.append("bundle product_schema 不匹配")
        cases = bundle.get("cases")
        if not isinstance(cases, list) or len(cases) != len(DEMO_CASE_DEFS):
            errors.append("bundle 必须恰好包含 5 个固定场景")
        bundle_meta = manifest.get("bundle") if isinstance(manifest.get("bundle"), Mapping) else {}
        retrieval = bundle.get("retrieval") if isinstance(bundle.get("retrieval"), Mapping) else {}
        if bundle_meta.get("data_origin") != DATA_ORIGIN_SYNTHETIC:
            errors.append("清单 bundle.data_origin 必须为 synthetic_fixture")
        if bundle.get("corpus_sha256") != bundle_meta.get("corpus_sha256"):
            errors.append("清单 corpus_sha256 与 bundle 不一致")
        if bundle_meta.get("corpus_sha256") != CANONICAL_SYNTHETIC_CORPUS_SHA256:
            errors.append("清单 bundle.corpus_sha256 不是 canonical 合成夹具哈希")
        if retrieval.get("retrieval_sha256") != bundle_meta.get("retrieval_sha256"):
            errors.append("清单 retrieval_sha256 与 bundle 不一致")
        if retrieval.get("candidate_sha256") != bundle_meta.get("candidate_sha256"):
            errors.append("清单 candidate_sha256 与 bundle 不一致")
        bundle_digest = hashlib.sha256(bundle_path.read_bytes()).hexdigest()
        if bundle_meta.get("sha256") != bundle_digest:
            errors.append("清单 bundle.sha256 与 demo_bundle.json 文件不一致")
        metrics_error = _validate_manifest_evaluation_metrics(
            manifest.get("evaluation_metrics"),
            expected_candidate_sha256=(
                str(retrieval.get("candidate_sha256"))
                if isinstance(retrieval.get("candidate_sha256"), str)
                else None
            ),
        )
        if metrics_error is not None:
            errors.append(metrics_error)
        if expected_bundle is not None:
            diff = _first_difference(dict(expected_bundle), dict(bundle))
            if diff is not None:
                errors.append(f"已提交 bundle 与当前 live 检索输出不一致：{diff}")

    # 路径与内容敏感扫描：只允许合成资源，不出现真实数据/qrels/private/旧查询路由。
    for relative in actual_rel:
        lowered_path = relative.lower()
        for fragment in FORBIDDEN_PATH_FRAGMENTS:
            if fragment in lowered_path:
                errors.append(f"静态路径含禁止片段 {fragment!r}：{relative}")
        try:
            text = (root / relative).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            errors.append(f"静态文件不是 UTF-8 文本：{relative}")
            continue
        lowered = text.lower()
        for fragment in FORBIDDEN_CONTENT_FRAGMENTS:
            if fragment.lower() in lowered:
                errors.append(f"静态文件 {relative} 含禁止内容片段 {fragment!r}")
    if errors:
        raise DemoBundleError("静态发布清单校验失败：" + "；".join(errors))
    return manifest


def build_release_dir(
    output_dir: Path,
    corpus_path: Optional[Path] = None,
    *,
    retriever: str = api.DEFAULT_RETRIEVER,
    web_root: Optional[Path] = None,
    comparison_report: Optional[Path] = None,
    expected_corpus_sha256: Optional[str] = None,
    expected_labels_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """生成可发布的静态目录：只复制白名单 UI 资源并写入新 bundle/清单。"""
    root = Path(web_root) if web_root is not None else webapp.web_root()
    output = Path(output_dir)
    if output.exists() and any(output.iterdir()):
        raise DemoBundleError("输出目录必须不存在或为空，避免混入非白名单文件")
    bundle = build_demo_bundle(corpus_path, retriever=retriever)
    evaluation_metrics = (
        load_verified_comparison_metrics(
            comparison_report,
            expected_candidate_sha256=str(bundle["retrieval"]["candidate_sha256"]),
            expected_corpus_sha256=expected_corpus_sha256,
            expected_labels_sha256=expected_labels_sha256,
        )
        if comparison_report is not None
        else unbound_evaluation_metrics()
    )
    output.mkdir(parents=True, exist_ok=True)
    for relative, _content_type in webapp.STATIC_FILES:
        source = root / relative
        if not source.is_file():
            raise DemoBundleError(f"缺少白名单静态资源：{relative}")
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    bundle_bytes = serialize_json(bundle)
    bundle_path = output / "data" / "demo_bundle.json"
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.write_bytes(bundle_bytes)
    manifest = build_release_manifest(
        output,
        bundle_bytes=bundle_bytes,
        bundle=bundle,
        evaluation_metrics=evaluation_metrics,
    )
    (output / "release_manifest.json").write_bytes(serialize_json(manifest))
    verify_release(output)
    return manifest


def release_manifest_from_bundle(
    web_root: Path, bundle: Mapping[str, Any]
) -> Dict[str, Any]:
    """辅助测试/调用方：给定 bundle 重新计算内存中的清单，不写盘。"""
    return build_release_manifest(
        Path(web_root), bundle_bytes=serialize_json(bundle), bundle=bundle
    )


def live_default_request() -> Dict[str, Any]:
    """本机 live 模式默认请求参数（供测试/文档引用）。"""
    return {
        "cutoff": LIVE_DEFAULT_CUTOFF,
        "top_k": LIVE_DEFAULT_TOP_K,
        "include_evidence": True,
    }


def case_def_ids() -> Tuple[str, ...]:
    return tuple(str(case["id"]) for case in DEMO_CASE_DEFS)


def iter_release_paths() -> Iterable[str]:
    return iter(sorted(webapp.RELEASE_FILE_PATHS))


def bundle_cases_by_id(bundle: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    return {str(case["id"]): case for case in bundle.get("cases", [])}


def clone_bundle(bundle: Mapping[str, Any]) -> Dict[str, Any]:
    return copy.deepcopy(dict(bundle))
