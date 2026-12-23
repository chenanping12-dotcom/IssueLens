"""标准库离线错误分析模块（只读，严禁读取 holdout）。

基于 validation / train 可用 qrels 与严格时间可见的检索结果，按标题完全匹配、
短文本、错误码/版本、多目标、无结果/低置信等 slice 输出聚合指标（query 数、
Recall@20、Hit@5、MRR@5、失败类型分布、候选排名桶、分数带分布）以及人工
review 状态（无真实人工数据时明确标注 ``unavailable``）。

安全与可复现契约：
- 只允许 ``validation`` 与 ``train``，硬拒绝 ``holdout`` 与任何未知分区。
- 语料加载前复用 ``config.reject_private_path`` 拒绝任何 ``private`` 目录。
- 所有返回候选均通过 ``ReplayCorpus.is_visible`` 校验，确保 0 self/future/same-time 泄漏。
- JSON 与 Markdown 报告不包含工单标题、正文、原始目标/关联标签列表或敏感本地路径。
- 报告不含墙钟时间戳与波动性性能数字，同一输入重复运行 ``result_sha256`` 逐字节稳定。
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import api, benchmark, comparison, config, review
from .pipeline import TimeParseError, id_sort_key, normalize_id, parse_time
from .replay import ReplayCorpus, _ALLOWED_REPORT_KEYS, _CorpusEntry

ERROR_ANALYSIS_SCHEMA = "issuelens-error-analysis/v1"
ALLOWED_SPLITS = ("validation", "train")
PRIMARY_TOP_K = 20
HIT_TOP_K = 5
DEFAULT_DIAGNOSTIC_DEPTH = 100

SLICE_ORDER = (
    "exact_title",
    "no_exact_title",
    "short_text",
    "longer_text",
    "error_code_or_version",
    "no_error_code_or_version",
    "multi_target",
    "single_target",
    "status_ok",
    "status_low_confidence",
    "status_empty",
    "score_below_single_leg_ceiling",
    "score_between_single_leg_and_threshold",
    "score_at_or_above_threshold",
)

FAILURE_TYPE_ORDER = (
    "no_candidates_before_cutoff",
    "no_results",
    "low_confidence_hit",
    "low_confidence_miss",
    "hit_rank_1_5",
    "partial_multi_target_hit",
    "ranked_6_20",
    "missed_top_20",
)

RANK_BUCKET_ORDER = (
    "rank_1",
    "rank_2_5",
    "rank_6_20",
    "rank_21_plus",
    "not_found",
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_BASE_RANKINGS_KEYS = frozenset(
    {"schema", "split", "top_k", "corpus_sha256", "candidate_sha256", "rankings"}
)
_OPTIONAL_RANKINGS_KEYS = frozenset(
    {"retriever", "retrieval_version", "retrieval_sha256", "config"}
)
_ALLOWED_RANKINGS_KEYS = _BASE_RANKINGS_KEYS | _OPTIONAL_RANKINGS_KEYS


class _DuplicateKeyError(ValueError):
    pass


def _reject_duplicate_keys(pairs: list) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(str(key))
        result[key] = value
    return result


def digest_json(value: object) -> str:
    blob = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def verify_report_digest(report: object) -> bool:
    if not isinstance(report, dict):
        return False
    body = {key: value for key, value in report.items() if key != "result_sha256"}
    return report.get("result_sha256") == digest_json(body)


def _validate_splits(splits: Sequence[str]) -> Tuple[str, ...]:
    if not splits:
        raise ValueError("至少需要指定一个分析分区（validation 或 train）")
    ordered: List[str] = []
    for split in splits:
        if split == "holdout":
            raise ValueError("错误分析禁止读取 holdout 分区（存在历史污染风险）")
        if split not in ALLOWED_SPLITS:
            raise ValueError(f"不支持的分析分区：{split!r}；可选 {list(ALLOWED_SPLITS)}")
        if split not in ordered:
            ordered.append(split)
    return tuple(ordered)


def _round_or_none(value: Optional[float], digits: int = 6) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), digits)


def _detect_corpus_scope(corpus_sha256: str) -> str:
    for candidate in (
        config.PACKAGE_DIR / "resources" / "benchmarks" / "corpus.jsonl",
        config.PROJECT_ROOT / "benchmarks" / "corpus.jsonl",
    ):
        try:
            if candidate.is_file() and benchmark.file_sha256(candidate) == corpus_sha256:
                return "synthetic_fixture"
        except OSError:
            continue
    return "local_snapshot"


def _is_reparse_or_link(path: Path) -> bool:
    return config.is_reparse_or_link(path)


def _reject_reparse_ancestors(path: Path, *, label: str) -> Path:
    return config.reject_reparse_ancestors(path, label=label)


def _read_regular_file_bytes(path: Path, *, label: str, reject_reparse: bool = True) -> bytes:
    return config.read_regular_file_bytes(path, label=label, reject_reparse=reject_reparse)


def _strict_json_equal(actual: object, expected: object) -> bool:
    """类型严格的 JSON 深度相等比较，阻止 bool 伪装 int/float。"""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return type(actual) is type(expected) and actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            _strict_json_equal(actual[key], expected[key]) for key in actual
        )
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(
            _strict_json_equal(a, b) for a, b in zip(actual, expected)
        )
    return actual == expected


def _load_protocol_safe(
    protocol_path: Optional[Path],
    *,
    expected_protocol_sha256: Optional[str],
) -> Tuple[dict, str]:
    """单次读取并校验冻结比较协议；不向错误输出回显绝对路径。"""
    protocol_file = Path(protocol_path) if protocol_path is not None else comparison.DEFAULT_PROTOCOL
    raw_bytes = _read_regular_file_bytes(protocol_file, label="冻结协议")
    try:
        protocol = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except _DuplicateKeyError as exc:
        raise ValueError(f"冻结协议包含重复键：{exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("冻结协议不是合法 UTF-8 JSON") from exc
    expected = comparison.EXPECTED_PROTOCOL_SHA256 if expected_protocol_sha256 is None else expected_protocol_sha256
    comparison.verify_protocol_digest(protocol, expected)
    if (
        protocol.get("schema") != "issuelens-comparison-protocol/v1"
        or protocol.get("primary_metric") != comparison.PRIMARY_METRIC
        or protocol.get("top_k") != benchmark.REAL_TOP_K
    ):
        raise ValueError("冻结协议参数不合法")
    baseline = protocol["baseline"]
    if digest_json(config.RETRIEVAL_RULES) != digest_json(baseline["retrieval_rules"]):
        raise ValueError("BM25 规则与冻结基线不符")
    for name in comparison._SOURCE_FILES:
        source_bytes = _read_regular_file_bytes(config.PROJECT_ROOT / name, label=f"源码 {name}")
        if hashlib.sha256(source_bytes.decode("utf-8").encode("utf-8")).hexdigest() != baseline["source_sha256"][name]:
            raise ValueError(f"{name} 与冻结 BM25 源码不符")
    return protocol, comparison.digest_json(protocol)


def _parse_corpus_from_bytes(raw_bytes: bytes) -> ReplayCorpus:
    """直接从已校验哈希的同一份字节缓冲解析 ReplayCorpus（不声称防并发祖先替换）。"""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("语料不是合法 UTF-8 编码") from exc
    entries: List[_CorpusEntry] = []
    for line_no, line in enumerate(io.StringIO(text, newline=""), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
        except _DuplicateKeyError as exc:
            raise ValueError(f"语料第 {line_no} 行包含重复键：{exc}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"语料第 {line_no} 行不是合法 JSON") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"语料第 {line_no} 行不是 JSON 对象")
        keys = set(obj.keys())
        if keys != _ALLOWED_REPORT_KEYS:
            extra = sorted(keys - _ALLOWED_REPORT_KEYS)
            missing = sorted(_ALLOWED_REPORT_KEYS - keys)
            raise ValueError(
                f"语料第 {line_no} 行字段不符：extra={extra} missing={missing}"
            )
        rid = normalize_id(obj["id"])
        if rid is None or any(not isinstance(obj[key], str) for key in _ALLOWED_REPORT_KEYS):
            raise ValueError(f"语料第 {line_no} 行 ID 或字段类型不合法")
        created_utc = str(obj["created_utc"])
        try:
            created = parse_time(created_utc)
        except TimeParseError as exc:
            raise ValueError(f"语料第 {line_no} 行时间非法") from exc
        entries.append(
            _CorpusEntry(
                id=rid,
                created=created,
                created_utc=created_utc,
                title=str(obj["title"]),
                body=str(obj["body"]),
            )
        )
    return ReplayCorpus(entries)


def _parse_qrels_from_bytes(raw_bytes: bytes, *, split: str) -> Dict[str, dict]:
    """直接从已校验哈希的同一份字节缓冲解析 qrels（不声称防并发祖先替换）。"""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{split} qrels 不是合法 UTF-8 编码") from exc
    parsed: Dict[str, dict] = {}
    for line_no, line in enumerate(io.StringIO(text, newline=""), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
        except _DuplicateKeyError as exc:
            raise ValueError(f"{split} qrels 第 {line_no} 行包含重复键：{exc}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"{split} qrels 第 {line_no} 行不是合法 JSON") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"{split} qrels 第 {line_no} 行不是 JSON 对象")
        qid = normalize_id(obj.get("query_id"))
        if qid is None or str(obj.get("query_id")) != qid:
            raise ValueError(f"{split} qrels 第 {line_no} 行 query_id 非法")
        if qid in parsed:
            raise ValueError(f"{split} qrels 第 {line_no} 行 query_id 重复：{qid}")
        direct_raw = obj.get("direct_target_ids")
        related_raw = obj.get("related_ids")
        if not isinstance(direct_raw, list) or not isinstance(related_raw, list):
            raise ValueError(f"{split} qrels 第 {line_no} 行目标字段必须是列表")
        direct = tuple(sorted(set(str(x) for x in direct_raw), key=id_sort_key))
        related = tuple(sorted(set(str(x) for x in related_raw), key=id_sort_key))
        if not set(direct).issubset(related):
            raise ValueError(f"{split} qrels 第 {line_no} 行关联集未包含全部直接目标")
        parsed[qid] = {"direct_target_ids": direct, "related_ids": related}
    return parsed


def _allowed_qrels_dirs(*, data_dir: Optional[Path] = None) -> Tuple[str, ...]:
    roots = [config.PROJECT_ROOT / "data"]
    if data_dir is not None:
        raw_override = Path(str(data_dir)).expanduser()
        checked_root = _reject_reparse_ancestors(raw_override, label="--data-dir ")
        roots.append(checked_root)
    else:
        env_value = os.environ.get(config.ENV_DATA_DIR)
        if env_value:
            roots.append(_reject_reparse_ancestors(Path(env_value).expanduser(), label=config.ENV_DATA_DIR))
        else:
            roots.append(config.resolve_data_dir(None))
    return tuple(
        dict.fromkeys(
            os.path.normcase(os.fspath((root / "private" / "qrels").resolve()))
            for root in roots
        )
    )


def _validate_controlled_qrels_path(
    qrels_dir: Path,
    split: str,
    *,
    data_dir: Optional[Path] = None,
) -> Path:
    """确保 qrels 目录、文件及全部祖先无 symlink/junction/reparse point 且位于受控路径。"""
    raw_dir = Path(qrels_dir)
    if any(part.casefold() == "holdout" for part in str(raw_dir).replace("\\", "/").split("/")):
        raise ValueError(f"{split} qrels 目录不允许引用 holdout")
    checked_dir = _reject_reparse_ancestors(raw_dir, label=f"{split} qrels 目录")
    allowed_dirs = _allowed_qrels_dirs(data_dir=data_dir)
    if os.path.normcase(os.fspath(checked_dir)) not in allowed_dirs:
        raise ValueError(f"{split} qrels 目录不在受控 private/qrels 路径内")
    raw_path = raw_dir / f"{split}.jsonl"
    if raw_path.name.casefold() == "holdout.jsonl":
        raise ValueError("禁止读取 holdout.jsonl")
    checked_path = _reject_reparse_ancestors(raw_path, label=f"{split} qrels ")
    if checked_path.parent != checked_dir or checked_path.name.casefold() != f"{split}.jsonl":
        raise ValueError(f"{split} qrels 文件必须直接解析为 {split}.jsonl")
    return checked_path


def _load_and_verify_frozen_qrels(
    qrels_dir: Path,
    split: str,
    *,
    protocol: dict,
    corpus_sha256: str,
    data_dir: Optional[Path] = None,
) -> Tuple[Dict[str, dict], str]:
    """受控路径检查 + 安全单句柄读取 bytes + holdout 哈希拦截 + 冻结 SHA-256 校验 + 同字节解析。"""
    checked_path = _validate_controlled_qrels_path(qrels_dir, split, data_dir=data_dir)
    qrels_bytes = _read_regular_file_bytes(checked_path, label=f"{split} qrels ", reject_reparse=True)
    qrels_sha256 = hashlib.sha256(qrels_bytes).hexdigest()
    frozen_hashes = protocol.get("qrels_sha256")
    if not isinstance(frozen_hashes, dict) or split not in frozen_hashes:
        raise ValueError(f"冻结协议缺少 {split} qrels SHA-256")
    holdout_sha256 = frozen_hashes.get("holdout")
    if (
        isinstance(holdout_sha256, str)
        and _SHA256_RE.fullmatch(holdout_sha256)
        and hmac.compare_digest(qrels_sha256, holdout_sha256)
    ):
        raise ValueError(
            f"检测到伪装的 holdout qrels 文件（{split}.jsonl 与冻结 holdout SHA-256 一致），禁止读取"
        )
    comparison.verify_frozen_inputs(protocol, split, corpus_sha256, qrels_sha256)
    qrels = _parse_qrels_from_bytes(qrels_bytes, split=split)
    if not qrels:
        raise ValueError(f"{split} qrels 为空")
    return qrels, qrels_sha256


def _allowed_candidate_sha256s(retriever: str, identity: dict, protocol: dict) -> set[str]:
    """统一每个检索器只接受单一可信 candidate_sha256。"""
    return {identity["candidate_sha256"]}


def _load_and_validate_rankings_artifact(
    rankings_path: Path,
    *,
    split: str,
    retriever: str,
    data_dir: Optional[Path],
    identity: dict,
    expected_metadata: dict,
    protocol: dict,
    corpus_sha256: str,
) -> Tuple[dict, str]:
    raw_path = Path(rankings_path)
    config.reject_reparse_ancestors(raw_path, label="rankings ")
    config.reject_private_path(raw_path, data_dir=data_dir)
    raw_bytes = _read_regular_file_bytes(raw_path, label="rankings ")
    try:
        artifact = json.loads(
            raw_bytes.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys
        )
    except _DuplicateKeyError as exc:
        raise ValueError(f"rankings 文件包含重复键：{exc}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("rankings 文件不是合法 UTF-8 JSON") from exc
    if not isinstance(artifact, dict):
        raise ValueError("rankings 文件必须是 JSON 对象")
    unknown = sorted(set(artifact) - _ALLOWED_RANKINGS_KEYS)
    if unknown:
        raise ValueError(f"rankings 文件包含未知字段：{unknown}")
    missing = sorted(_BASE_RANKINGS_KEYS - set(artifact))
    if missing:
        raise ValueError(f"rankings 文件缺少必要字段：{missing}")
    if artifact["schema"] != comparison.RANKINGS_SCHEMA:
        raise ValueError("rankings 文件 schema 不匹配")
    if artifact["split"] != split:
        raise ValueError(
            f"rankings split={artifact['split']!r} 与目标 split={split!r} 不一致"
        )
    if artifact["corpus_sha256"] != corpus_sha256:
        raise ValueError("rankings corpus_sha256 与当前冻结语料不匹配")

    expected_top_k = int(protocol["top_k"])
    top_k = artifact["top_k"]
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k != expected_top_k:
        raise ValueError(f"rankings top_k={top_k!r} 必须等于冻结协议 top_k={expected_top_k}")

    candidate_sha = artifact["candidate_sha256"]
    if not isinstance(candidate_sha, str) or not _SHA256_RE.fullmatch(candidate_sha):
        raise ValueError("rankings candidate_sha256 必须是 64 位小写十六进制 SHA-256")
    allowed_candidates = _allowed_candidate_sha256s(retriever, identity, protocol)
    if candidate_sha not in allowed_candidates:
        raise ValueError(
            f"rankings candidate_sha256={candidate_sha} 与所选检索器 {identity['retriever']} 不匹配"
        )

    if "retriever" in artifact and artifact["retriever"] != identity["retriever"]:
        raise ValueError(
            f"rankings retriever={artifact['retriever']!r} 与所选检索器 {identity['retriever']!r} 不匹配"
        )
    if "retrieval_version" in artifact and artifact["retrieval_version"] != identity["version"]:
        raise ValueError("rankings retrieval_version 与当前检索器版本不匹配")
    if "retrieval_sha256" in artifact and artifact["retrieval_sha256"] != identity["retrieval_sha256"]:
        raise ValueError("rankings retrieval_sha256 与当前检索器运行时身份不匹配")
    if "config" in artifact:
        art_cfg = artifact["config"]
        if not isinstance(art_cfg, dict):
            raise ValueError("rankings config 必须是 JSON 对象")
        missing_cfg = sorted(set(expected_metadata) - set(art_cfg))
        if missing_cfg:
            raise ValueError(f"rankings config 缺少必要字段：{missing_cfg}")
        unknown_cfg = sorted(set(art_cfg) - set(expected_metadata))
        if unknown_cfg:
            raise ValueError(f"rankings config 包含未知字段：{unknown_cfg}")
        for key, value in art_cfg.items():
            if not _strict_json_equal(value, expected_metadata[key]):
                raise ValueError(f"rankings config.{key} 与所选检索器元数据不匹配")

    if not isinstance(artifact["rankings"], dict):
        raise ValueError("rankings.rankings 必须是 JSON 对象")
    return artifact, hashlib.sha256(raw_bytes).hexdigest()


def _verify_rankings_entries(
    corpus: ReplayCorpus,
    qrels: Dict[str, dict],
    rankings: dict,
    *,
    top_k: int,
    service: api.RetrievalService,
) -> None:
    if rankings.keys() != qrels.keys():
        raise ValueError("rankings 查询集合与 qrels 不一致")
    for query_id in sorted(qrels, key=id_sort_key):
        ranked = rankings[query_id]
        if (
            not isinstance(ranked, list)
            or len(ranked) > top_k
            or any(not isinstance(target, str) or normalize_id(target) != target for target in ranked)
            or len(set(ranked)) != len(ranked)
        ):
            raise ValueError(f"rankings 查询 {query_id} 的候选列表格式非法或超出 top_k={top_k}")
        q_created = corpus._query_entry(query_id).created
        for cand_id in ranked:
            if cand_id == query_id:
                raise ValueError(f"检测到时间/自身可见性泄漏：query={query_id} self")
            try:
                cand_created = corpus._query_entry(cand_id).created
            except KeyError as exc:
                raise ValueError(f"检测到时间/自身可见性泄漏：query={query_id} unknown") from exc
            if cand_created > q_created:
                raise ValueError(f"检测到时间/自身可见性泄漏：query={query_id} future")
            if cand_created == q_created:
                raise ValueError(f"检测到时间/自身可见性泄漏：query={query_id} same_time")
        expected_hits = service._index.search(query_id, top_k=top_k)  # type: ignore[attr-defined]
        expected_ids = [hit.id for hit in expected_hits]
        if ranked != expected_ids:
            raise ValueError(
                f"rankings 候选列表与所选检索器 {service.retriever} 重跑结果不一致（query={query_id}）"
            )


def _hit_at_k(expected: set[str], ranked_ids: Sequence[str], k: int) -> float:
    return 1.0 if any(item in expected for item in ranked_ids[:k]) else 0.0


def _mrr_at_k(expected: set[str], ranked_ids: Sequence[str], k: int) -> float:
    for rank, item in enumerate(ranked_ids[:k], start=1):
        if item in expected:
            return 1.0 / rank
    return 0.0


def _classify_failure(
    *,
    candidate_count: int,
    returned_count: int,
    response_status: str,
    recall_at_20: float,
    hit_at_5: float,
) -> str:
    if candidate_count <= 0:
        return "no_candidates_before_cutoff"
    if returned_count == 0:
        return "no_results"
    if response_status == "low_confidence":
        return "low_confidence_hit" if recall_at_20 > 0.0 else "low_confidence_miss"
    if recall_at_20 == 1.0:
        return "hit_rank_1_5" if hit_at_5 == 1.0 else "ranked_6_20"
    if recall_at_20 > 0.0:
        return "partial_multi_target_hit"
    return "missed_top_20"


def _rank_bucket(best_rank: Optional[int]) -> str:
    if best_rank is None:
        return "not_found"
    if best_rank == 1:
        return "rank_1"
    if best_rank <= 5:
        return "rank_2_5"
    if best_rank <= 20:
        return "rank_6_20"
    return "rank_21_plus"


def _query_slices(
    corpus: ReplayCorpus,
    query_id: str,
    expected: set[str],
    short_text_max_tokens: int,
    *,
    response_status: str,
    top1_score: Optional[float],
    threshold: float,
    single_leg_ceiling: Optional[float],
) -> List[str]:
    base = list(comparison._assign_strata(corpus, query_id, expected, short_text_max_tokens))
    if response_status == "ok":
        base.append("status_ok")
    elif response_status == "low_confidence":
        base.append("status_low_confidence")
    elif response_status == "empty":
        base.append("status_empty")
    if top1_score is not None and single_leg_ceiling is not None:
        if top1_score < single_leg_ceiling:
            base.append("score_below_single_leg_ceiling")
        elif top1_score < threshold:
            base.append("score_between_single_leg_and_threshold")
        else:
            base.append("score_at_or_above_threshold")
    return base


def _score_summary(scores: Sequence[float], threshold: float) -> Optional[dict]:
    if not scores:
        return None
    ordered = sorted(scores)
    return {
        "scored_queries": len(ordered),
        "top1_min": round(ordered[0], 6),
        "top1_p50": round(api._percentile(ordered, 50), 6),
        "top1_p95": round(api._percentile(ordered, 95), 6),
        "top1_max": round(ordered[-1], 6),
        "below_threshold_count": sum(1 for value in ordered if value < threshold),
    }


def _aggregate_rows(
    rows: Sequence[dict],
    *,
    score_available: bool,
    threshold: float,
    human_review_status: str,
    human_review_reason: Optional[str],
) -> dict:
    n = len(rows)
    failure_counts = Counter(row["failure_type"] for row in rows)
    bucket_counts = Counter(row["rank_bucket"] for row in rows)
    status_counts = Counter(row["response_status"] for row in rows)
    miss_depth = Counter(row["miss_depth"] for row in rows if row["failure_type"] in ("missed_top_20", "low_confidence_miss"))
    scored = [row["top1_score"] for row in rows if row["top1_score"] is not None]
    if n == 0:
        return {
            "queries": 0,
            "recall_at_20": None,
            "hit_at_5": None,
            "mrr_at_5": None,
            "failure_types": {key: 0 for key in FAILURE_TYPE_ORDER},
            "rank_buckets": {key: 0 for key in RANK_BUCKET_ORDER},
            "response_statuses": {"ok": 0, "low_confidence": 0, "empty": 0, "unavailable": 0},
            "miss_depth_breakdown": {},
            "score_summary": None,
            "human_review": {
                "status": human_review_status,
                "reason": human_review_reason,
                "reviewed_queries": 0,
            },
        }
    return {
        "queries": n,
        "recall_at_20": round(sum(row["recall_at_20"] for row in rows) / n, 6),
        "hit_at_5": round(sum(row["hit_at_5"] for row in rows) / n, 6),
        "mrr_at_5": round(sum(row["mrr_at_5"] for row in rows) / n, 6),
        "failure_types": {key: failure_counts.get(key, 0) for key in FAILURE_TYPE_ORDER},
        "rank_buckets": {key: bucket_counts.get(key, 0) for key in RANK_BUCKET_ORDER},
        "response_statuses": {
            key: status_counts.get(key, 0)
            for key in ("ok", "low_confidence", "empty", "unavailable")
        },
        "miss_depth_breakdown": {key: miss_depth[key] for key in sorted(miss_depth)},
        "score_summary": _score_summary(scored, threshold) if score_available else None,
        "human_review": {
            "status": human_review_status,
            "reason": human_review_reason,
            "reviewed_queries": sum(1 for row in rows if row["human_review_status"] == "reviewed"),
        },
    }


def _load_review_records_from_bytes(raw_bytes: bytes) -> List[review.ReviewRecord]:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise review.ReviewValidationError("人工复核文件不是合法 UTF-8 编码") from exc
    records: List[review.ReviewRecord] = []
    seen_keys: Dict[Tuple[str, str, Optional[str]], int] = {}
    group_status: Dict[Tuple[str, str], Tuple[str, int]] = {}
    for line_no, line in enumerate(io.StringIO(text, newline=""), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
        except _DuplicateKeyError as exc:
            raise review.ReviewValidationError(f"第 {line_no} 行 JSON 对象包含重复键：{exc}") from exc
        except json.JSONDecodeError as exc:
            raise review.ReviewValidationError(f"第 {line_no} 行不是合法 JSON") from exc
        if not isinstance(obj, dict):
            raise review.ReviewValidationError(f"第 {line_no} 行不是 JSON 对象")
        record = review._parse_record(obj, line_no)
        previous_line = seen_keys.get(record.record_key)
        if previous_line is not None:
            raise review.ReviewValidationError(
                f"第 {line_no} 行与第 {previous_line} 行重复键："
                f"reviewer_id={record.reviewer_id} query_id={record.query_id} "
                f"candidate_id={record.candidate_id}"
            )
        seen_keys[record.record_key] = line_no
        prior_status = group_status.get(record.response_group)
        if prior_status is not None and prior_status[0] != record.response_status:
            raise review.ReviewValidationError(
                f"第 {line_no} 行与第 {prior_status[1]} 行同一查询响应 "
                f"{record.query_id}@{record.cutoff_utc} 的 response_status 不一致"
            )
        group_status[record.response_group] = (record.response_status, line_no)
        records.append(record)
    if not records:
        raise review.ReviewValidationError("人工复核 JSONL 不含任何记录")
    return records


def _validate_review_records_against_loaded_corpus(
    records: Sequence[review.ReviewRecord],
    *,
    corpus: ReplayCorpus,
    corpus_sha256: str,
    identity: dict,
    input_sha256: str,
) -> dict:
    for record in records:
        prefix = f"第 {record.line_no} 行"
        if record.corpus_sha256 != corpus_sha256:
            raise review.ReviewValidationError(f"{prefix}数据版本哈希与当前语料不匹配")
        if record.retrieval_sha256 != identity["retrieval_sha256"]:
            raise review.ReviewValidationError(f"{prefix}检索版本哈希与当前检索器不匹配")
        try:
            query_meta = corpus.query_meta(record.query_id)
        except KeyError as exc:
            raise review.ReviewValidationError(
                f"{prefix} query_id 不在语料中：{record.query_id}"
            ) from exc
        if record.cutoff < parse_time(query_meta["created_utc"]):
            raise review.ReviewValidationError(
                f"{prefix} cutoff_utc={record.cutoff_utc} 早于查询创建时间"
            )
        if record.candidate_id is None:
            continue
        if record.candidate_id == record.query_id:
            raise review.ReviewValidationError(
                f"{prefix}自引用候选：query_id 与 candidate_id 相同（{record.query_id}）"
            )
        try:
            candidate_meta = corpus.query_meta(record.candidate_id)
        except KeyError as exc:
            raise review.ReviewValidationError(
                f"{prefix} candidate_id 不在语料中：{record.candidate_id}"
            ) from exc
        if not parse_time(candidate_meta["created_utc"]) < record.cutoff:
            raise review.ReviewValidationError(
                f"{prefix}未来或同刻候选：candidate {record.candidate_id} 不早于 cutoff"
            )
        if not corpus.is_visible(record.query_id, record.candidate_id):
            raise review.ReviewValidationError(
                f"{prefix}候选 {record.candidate_id} 不满足严格早于查询的可见性约束"
            )
    scenarios = [name for name in review.SCENARIOS if any(r.scenario == name for r in records)]
    return {
        "valid": True,
        "record_schema": review.REVIEW_SCHEMA,
        "records": len(records),
        "queries": len({r.query_id for r in records}),
        "response_groups": len({r.response_group for r in records}),
        "reviewers": len({r.reviewer_id for r in records}),
        "reviewer_ids": sorted({r.reviewer_id for r in records}),
        "scenarios": scenarios,
        "corpus_sha256": corpus_sha256,
        "retrieval_sha256": identity["retrieval_sha256"],
        "candidate_sha256": identity["candidate_sha256"],
        "retriever": identity["retriever"],
        "retrieval_version": identity["version"],
        "input_sha256": input_sha256,
    }


def _evaluate_review_overlay(
    review_input: Optional[Path],
    *,
    corpus: ReplayCorpus,
    corpus_sha256: str,
    data_dir: Optional[Path],
    identity: dict,
) -> dict:
    if review_input is None:
        return {
            "status": "unavailable",
            "reason": "no_real_human_review_data",
            "input_sha256": None,
            "report_sha256": None,
            "synthetic_fixture_used": False,
            "real_review_queries": {},
            "synthetic_fixture_summary": None,
            "real_review_summary": None,
        }
    raw_review = Path(review_input)
    config.reject_reparse_ancestors(raw_review, label="人工复核")
    config.reject_private_path(raw_review, data_dir=data_dir)
    raw_bytes = _read_regular_file_bytes(raw_review, label="人工复核")
    input_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    records = _load_review_records_from_bytes(raw_bytes)
    validation = _validate_review_records_against_loaded_corpus(
        records,
        corpus=corpus,
        corpus_sha256=corpus_sha256,
        identity=identity,
        input_sha256=input_sha256,
    )
    report = review._build_report(records, validation, input_sha256)
    summary = {
        "input_sha256": input_sha256,
        "record_schema": report["record_schema"],
        "records": report["input"]["records"],
        "queries": report["input"]["queries"],
        "agreement_status": report["agreement"]["status"],
        "result_sha256": report["result_sha256"],
        "quality_evidence": report["evidence_scope"]["quality_evidence"],
    }
    if report["evidence_scope"]["synthetic_fixture"]:
        return {
            "status": "unavailable",
            "reason": "only_synthetic_contract_fixture_available",
            "input_sha256": input_sha256,
            "report_sha256": report["result_sha256"],
            "synthetic_fixture_used": True,
            "real_review_queries": {},
            "synthetic_fixture_summary": summary,
            "real_review_summary": None,
        }
    by_query: Dict[str, List[str]] = {}
    for item in records:
        by_query.setdefault(item.query_id, []).append(item.verdict)
    return {
        "status": "available",
        "reason": None,
        "input_sha256": input_sha256,
        "report_sha256": report["result_sha256"],
        "synthetic_fixture_used": False,
        "real_review_queries": {
            qid: sorted(set(verdicts)) for qid, verdicts in by_query.items()
        },
        "synthetic_fixture_summary": None,
        "real_review_summary": summary,
    }


def _analyze_split(
    *,
    split: str,
    corpus: ReplayCorpus,
    corpus_sha256: str,
    qrels_dir: Path,
    data_dir: Optional[Path],
    protocol: dict,
    service: api.RetrievalService,
    rankings_artifact: Optional[dict],
    retriever: str,
    threshold: float,
    single_leg_ceiling: Optional[float],
    short_text_max_tokens: int,
    depth: int,
    review_overlay: dict,
) -> dict:
    qrels, qrels_sha256 = _load_and_verify_frozen_qrels(
        qrels_dir,
        split,
        protocol=protocol,
        corpus_sha256=corpus_sha256,
        data_dir=data_dir,
    )

    score_available = rankings_artifact is None
    rankings_reproduced = False
    if rankings_artifact is not None:
        artifact_top_k = int(rankings_artifact["top_k"])
        rankings = rankings_artifact["rankings"]
        _verify_rankings_entries(
            corpus, qrels, rankings, top_k=artifact_top_k, service=service
        )
        rankings_reproduced = True
        diagnostic_depth = artifact_top_k
    else:
        rankings = None
        diagnostic_depth = depth

    rows: List[dict] = []
    leak_counts = {"self": 0, "future": 0, "same_time": 0, "unknown": 0}
    target_counts: Counter[str] = Counter()
    real_review_queries: Dict[str, List[str]] = review_overlay["real_review_queries"]
    hr_status = review_overlay["status"]
    hr_reason = review_overlay["reason"]

    for query_id in sorted(qrels, key=id_sort_key):
        expected = set(qrels[query_id]["direct_target_ids"])
        if not expected:
            raise ValueError(f"查询 {query_id} 缺少 direct_target_ids")
        for target_id in expected:
            if not corpus.is_visible(query_id, target_id):
                raise ValueError(f"查询 {query_id} 的直接目标不可见")
        target_counts.update(expected)

        meta = corpus.query_meta(query_id)
        candidate_count = int(meta["candidate_count"])

        if rankings is not None:
            ranked_ids = list(rankings[query_id])
            top1_score: Optional[float] = None
            response_status = "empty" if not ranked_ids else "unavailable"
            empty_reason = (
                "no_candidates_before_cutoff"
                if candidate_count == 0
                else ("no_matching_terms" if not ranked_ids else None)
            )
        else:
            assert service is not None
            hits = service._index.search(query_id, top_k=diagnostic_depth)  # type: ignore[attr-defined]
            ranked_ids = [hit.id for hit in hits]
            top1_score = round(float(hits[0].score), 6) if hits else None
            if not hits:
                response_status = "empty"
                empty_reason = (
                    "no_candidates_before_cutoff"
                    if candidate_count == 0
                    else "no_matching_terms"
                )
            elif hits[0].score < threshold:
                response_status = "low_confidence"
                empty_reason = None
            else:
                response_status = "ok"
                empty_reason = None

        if len(set(ranked_ids)) != len(ranked_ids):
            raise ValueError(f"查询 {query_id} 的候选排名存在重复 ID")
        q_created = corpus._query_entry(query_id).created
        for cand_id in ranked_ids:
            if cand_id == query_id:
                leak_counts["self"] += 1
            else:
                try:
                    cand_created = corpus._query_entry(cand_id).created
                except KeyError:
                    leak_counts["unknown"] += 1
                else:
                    if cand_created > q_created:
                        leak_counts["future"] += 1
                    elif cand_created == q_created:
                        leak_counts["same_time"] += 1
        if any(leak_counts.values()):
            raise ValueError(f"检测到时间/自身可见性泄漏：{leak_counts}")

        top20 = ranked_ids[:PRIMARY_TOP_K]
        rank_map = {item: rank for rank, item in enumerate(ranked_ids, start=1)}
        target_ranks = sorted(
            (rank_map.get(target_id) for target_id in expected),
            key=lambda r: (r is None, r or 0),
        )
        found_ranks = [r for r in target_ranks if r is not None]
        best_rank = min(found_ranks) if found_ranks else None

        recall20 = benchmark.query_recall(expected, top20)
        hit5 = _hit_at_k(expected, top20, HIT_TOP_K)
        mrr5 = _mrr_at_k(expected, top20, HIT_TOP_K)
        failure_type = _classify_failure(
            candidate_count=candidate_count,
            returned_count=len(ranked_ids),
            response_status=response_status,
            recall_at_20=recall20,
            hit_at_5=hit5,
        )
        if best_rank is not None and best_rank <= 20:
            miss_depth = "in_top_20"
        elif best_rank is not None:
            miss_depth = f"rank_21_{diagnostic_depth}"
        else:
            miss_depth = (
                f"not_in_top_{diagnostic_depth}"
                if diagnostic_depth > PRIMARY_TOP_K
                else "not_in_top_20"
            )

        slices = _query_slices(
            corpus,
            query_id,
            expected,
            short_text_max_tokens,
            response_status=response_status,
            top1_score=top1_score,
            threshold=threshold,
            single_leg_ceiling=single_leg_ceiling,
        )
        q_review_status = "reviewed" if query_id in real_review_queries else hr_status
        rows.append(
            {
                "query_id": query_id,
                "candidate_count": candidate_count,
                "target_count": len(expected),
                "recall_at_20": round(recall20, 6),
                "hit_at_5": round(hit5, 6),
                "mrr_at_5": round(mrr5, 6),
                "best_target_rank": best_rank,
                "target_ranks": target_ranks,
                "rank_bucket": _rank_bucket(best_rank),
                "miss_depth": miss_depth,
                "top1_score": top1_score,
                "response_status": response_status,
                "empty_reason": empty_reason,
                "failure_type": failure_type,
                "slices": slices,
                "human_review_status": q_review_status,
            }
        )

    slices_out: Dict[str, dict] = {}
    for slice_name in SLICE_ORDER:
        subset = [row for row in rows if slice_name in row["slices"]]
        slices_out[slice_name] = _aggregate_rows(
            subset,
            score_available=score_available,
            threshold=threshold,
            human_review_status=hr_status,
            human_review_reason=hr_reason,
        )

    # 非成功查询的脱敏案例摘要（仅 ID/切片/分数/排名/失败类型，不含标题/正文/目标 ID）。
    failure_cases = [
        {
            "query_id": row["query_id"],
            "failure_type": row["failure_type"],
            "response_status": row["response_status"],
            "empty_reason": row["empty_reason"],
            "top1_score": row["top1_score"],
            "best_target_rank": row["best_target_rank"],
            "target_ranks": row["target_ranks"],
            "target_count": row["target_count"],
            "candidate_count": row["candidate_count"],
            "recall_at_20": row["recall_at_20"],
            "hit_at_5": row["hit_at_5"],
            "mrr_at_5": row["mrr_at_5"],
            "slices": row["slices"],
            "human_review_status": row["human_review_status"],
        }
        for row in rows
        if row["failure_type"] != "hit_rank_1_5"
    ]

    overall = _aggregate_rows(
        rows,
        score_available=score_available,
        threshold=threshold,
        human_review_status=hr_status,
        human_review_reason=hr_reason,
    )
    overall["distinct_direct_targets"] = len(target_counts)
    overall["direct_target_edges"] = target_counts.total()
    overall["most_frequent_target_query_count"] = max(target_counts.values())

    return {
        "split": split,
        "qrels_sha256": qrels_sha256,
        "score_source": "live_index" if score_available else "unavailable_from_rankings_artifact",
        "rankings_reproduced": rankings_reproduced if rankings_artifact is not None else None,
        "diagnostic_depth": diagnostic_depth,
        "leaks": leak_counts,
        "overall": overall,
        "slices": slices_out,
        "failure_case_count": len(failure_cases),
        "failure_cases": failure_cases,
    }


def run_error_analysis(
    *,
    corpus_path: Path,
    qrels_dir: Path,
    splits: Sequence[str] = ("validation",),
    retriever: str = api.DEFAULT_RETRIEVER,
    data_dir: Optional[Path] = None,
    protocol_path: Optional[Path] = None,
    expected_protocol_sha256: Optional[str] = None,
    rankings_path: Optional[Path] = None,
    review_input: Optional[Path] = None,
    depth: int = DEFAULT_DIAGNOSTIC_DEPTH,
) -> dict:
    """运行确定性只读离线错误分析，输出可复跑 JSON 报告（含 ``result_sha256``）。"""
    validated_splits = _validate_splits(splits)
    if rankings_path is not None and len(validated_splits) != 1:
        raise ValueError("使用 --rankings 时一次只能分析单个分区")
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < PRIMARY_TOP_K:
        raise ValueError(f"depth 必须是大于等于 {PRIMARY_TOP_K} 的整数")
    if retriever not in api.RETRIEVER_CHOICES:
        raise ValueError(f"未知检索器：{retriever}；可选 {list(api.RETRIEVER_CHOICES)}")

    protocol, protocol_sha256 = _load_protocol_safe(
        protocol_path, expected_protocol_sha256=expected_protocol_sha256
    )
    short_text_max_tokens = int(protocol["short_text_max_tokens"])

    corpus_path = Path(corpus_path)
    config.reject_reparse_ancestors(corpus_path, label="语料")
    config.reject_private_path(corpus_path, data_dir=data_dir)
    corpus_bytes = _read_regular_file_bytes(corpus_path, label="语料")
    corpus_sha256 = hashlib.sha256(corpus_bytes).hexdigest()
    if corpus_sha256 != protocol["corpus_sha256"]:
        raise ValueError("语料 SHA-256 与冻结协议不符")
    corpus = _parse_corpus_from_bytes(corpus_bytes)

    identity = api.retrieval_identity(retriever)
    threshold = float(identity["low_confidence_threshold"])
    threshold_spec = identity["low_confidence_threshold_spec"]
    single_leg_ceiling = threshold_spec.get("single_leg_rank1_ceiling")

    service = api.RetrievalService(corpus, retriever=retriever)
    expected_metadata = service.retrieval_metadata()

    rankings_artifact: Optional[dict] = None
    rankings_sha256: Optional[str] = None
    if rankings_path is not None:
        rankings_artifact, rankings_sha256 = _load_and_validate_rankings_artifact(
            Path(rankings_path),
            split=validated_splits[0],
            retriever=retriever,
            data_dir=data_dir,
            identity=identity,
            expected_metadata=expected_metadata,
            protocol=protocol,
            corpus_sha256=corpus_sha256,
        )

    review_overlay = _evaluate_review_overlay(
        review_input,
        corpus=corpus,
        corpus_sha256=corpus_sha256,
        data_dir=data_dir,
        identity=identity,
    )

    split_reports = {}
    for split in validated_splits:
        split_reports[split] = _analyze_split(
            split=split,
            corpus=corpus,
            corpus_sha256=corpus_sha256,
            qrels_dir=Path(qrels_dir),
            data_dir=data_dir,
            protocol=protocol,
            service=service,
            rankings_artifact=rankings_artifact,
            retriever=retriever,
            threshold=threshold,
            single_leg_ceiling=single_leg_ceiling,
            short_text_max_tokens=short_text_max_tokens,
            depth=depth,
            review_overlay=review_overlay,
        )

    data_scope = _detect_corpus_scope(corpus_sha256)
    report = {
        "schema": ERROR_ANALYSIS_SCHEMA,
        "identity": {
            "retriever": identity["retriever"],
            "retrieval_version": identity["version"],
            "runtime_hash_schema": identity["runtime_hash_schema"],
            "candidate_sha256": identity["candidate_sha256"],
            "retrieval_sha256": identity["retrieval_sha256"],
            "dependencies": identity["dependencies"],
            "corpus_sha256": corpus_sha256,
            "corpus_reports": len(corpus),
            "protocol_sha256": protocol_sha256,
            "qrels_sha256": {split: split_reports[split]["qrels_sha256"] for split in validated_splits},
            "rankings_artifact_sha256": rankings_sha256,
            "review_input_sha256": review_overlay["input_sha256"],
            "review_report_sha256": review_overlay["report_sha256"],
        },
        "config": {
            "short_text_max_tokens": short_text_max_tokens,
            "primary_top_k": PRIMARY_TOP_K,
            "hit_top_k": HIT_TOP_K,
            "diagnostic_depth": depth if rankings_artifact is None else int(rankings_artifact["top_k"]),
            "low_confidence_threshold": threshold,
            "low_confidence_threshold_spec": threshold_spec,
        },
        "evidence_scope": {
            "data_source": data_scope,
            "splits_analyzed": list(validated_splits),
            "holdout_accessed": False,
            "holdout_note": "holdout 曾参与旧门禁阈值标定，存在历史污染，本报告未读取或访问 holdout。",
            "human_review_status": review_overlay["status"],
            "human_review_reason": review_overlay["reason"],
            "human_review_input_sha256": review_overlay["input_sha256"],
            "human_review_report_sha256": review_overlay["report_sha256"],
            "synthetic_fixture_used": review_overlay["synthetic_fixture_used"],
            "synthetic_fixture_summary": review_overlay["synthetic_fixture_summary"],
            "real_review_summary": review_overlay["real_review_summary"],
            "no_ticket_text_or_labels_exported": True,
            "limitations": [
                "直接目标关联是弱标签，未标注候选保持 unknown，不作为负例。",
                "快照文本可能经后续编辑，无法恢复提交时全文。",
                "低置信阈值是启发式配置（非校准概率）；0.02 严格高于 RRF 单路第 1 名上限 0.016393（约 0.0164）。",
                "short_text 与 multi_target 分层样本可能很小，仅作描述性观察。",
                "无真实人工复核数据时 human_review 状态明确标注 unavailable，合成契约夹具不构成质量证据。",
            ],
        },
        "splits": split_reports,
    }
    report["result_sha256"] = digest_json(report)
    return report


def _fmt_num(value: Optional[float]) -> str:
    if value is None:
        return "unavailable"
    return f"{value:.4f}"


def render_markdown(report: dict) -> str:
    """将错误分析报告渲染为脱敏、可复跑的 Markdown 文档。"""
    identity = report["identity"]
    cfg = report["config"]
    scope = report["evidence_scope"]
    lines: List[str] = [
        "# IssueLens 离线错误分析报告",
        "",
        "本报告由 `py -m issuelens error-analysis` 确定性生成（纯标准库，只读）。"
        "不含工单标题、正文、原始目标/关联标签列表或敏感本地路径。",
        "",
        "## 1. 版本、数据与证据边界",
        "",
        "| 项目 | 值 |",
        "| --- | --- |",
        f"| Schema | `{report['schema']}` |",
        f"| 检索器 | `{identity['retriever']}` (`{identity['retrieval_version']}`) |",
        f"| Candidate SHA-256 | `{identity['candidate_sha256']}` |",
        f"| Runtime `retrieval_sha256` | `{identity['retrieval_sha256']}` |",
        f"| Corpus SHA-256 | `{identity['corpus_sha256']}` ({identity['corpus_reports']} 条) |",
        f"| Protocol SHA-256 | `{identity['protocol_sha256'] or 'unavailable'}` |",
        f"| 数据来源 | `{scope['data_source']}` |",
        f"| 分析分区 | `{', '.join(scope['splits_analyzed'])}` |",
        f"| holdout 访问 | `false`（{scope['holdout_note']}） |",
        f"| 低置信阈值 | `{cfg['low_confidence_threshold']}`（`{cfg['low_confidence_threshold_spec']['formula']}`） |",
        f"| 真实人工 review | `{scope['human_review_status']}`（{scope['human_review_reason'] or 'verified'}） |",
        f"| Review 输入 / 报告 SHA-256 | `{identity['review_input_sha256'] or 'none'}` / `{identity['review_report_sha256'] or 'none'}` |",
        f"| `result_sha256` | `{report['result_sha256']}` |",
        "",
    ]

    if scope["synthetic_fixture_used"] and scope["synthetic_fixture_summary"]:
        syn = scope["synthetic_fixture_summary"]
        lines.extend([
            "> **合成夹具披露**：本次传入的是合成人工复核契约夹具"
            f"（{syn['records']} 条 / {syn['queries']} 查询，agreement=`{syn['agreement_status']}`），"
            "不是真实人工标注，真实人工 review 状态仍标注为 `unavailable`。",
            "",
        ])

    for split in scope["splits_analyzed"]:
        sp = report["splits"][split]
        ov = sp["overall"]
        lines.extend([
            f"## 2. 分区 `{split}` 总览（真实本地快照聚合）" if scope["data_source"] == "local_snapshot" else f"## 2. 分区 `{split}` 总览（合成夹具）",
            "",
            f"- qrels SHA-256：`{sp['qrels_sha256']}`",
            f"- 分数来源：`{sp['score_source']}`，诊断深度：`top-{sp['diagnostic_depth']}`"
        + (
            f"，排序复跑校验：`{sp['rankings_reproduced']}`"
            if sp.get("rankings_reproduced") is not None
            else ""
        ),
            f"- 泄漏检查：`self={sp['leaks']['self']}`、`future={sp['leaks']['future']}`、`same_time={sp['leaks']['same_time']}`、`unknown={sp['leaks']['unknown']}`",
            f"- 查询数：`{ov['queries']}`，直接边：`{ov['direct_target_edges']}`，不同直接目标：`{ov['distinct_direct_targets']}`，最集中目标对应查询数：`{ov['most_frequent_target_query_count']}`",
            f"- **Recall@20**：`{_fmt_num(ov['recall_at_20'])}` | **Hit@5**：`{_fmt_num(ov['hit_at_5'])}` | **MRR@5**：`{_fmt_num(ov['mrr_at_5'])}`",
            f"- **人工 review**：`{ov['human_review']['status']}`（{ov['human_review']['reason'] or 'ok'}）",
            "",
            "### 2.1 分层指标（Slices）",
            "",
            "| Slice | Queries | Recall@20 | Hit@5 | MRR@5 | ok / low_conf / empty | review |",
            "| --- | ---: | ---: | ---: | ---: | --- | --- |",
        ])
        for slice_name in SLICE_ORDER:
            s = sp["slices"][slice_name]
            if s["queries"] == 0 and slice_name.startswith("score_"):
                continue
            st = s["response_statuses"]
            lines.append(
                f"| `{slice_name}` | {s['queries']} | {_fmt_num(s['recall_at_20'])} | "
                f"{_fmt_num(s['hit_at_5'])} | {_fmt_num(s['mrr_at_5'])} | "
                f"{st['ok']} / {st['low_confidence']} / {st['empty']} | `{s['human_review']['status']}` |"
            )

        lines.extend([
            "",
            "### 2.2 失败类型与候选排名分布",
            "",
            "| 失败类型 | 查询数 | 占比 |",
            "| --- | ---: | ---: |",
        ])
        total_q = max(1, ov["queries"])
        for ftype in FAILURE_TYPE_ORDER:
            cnt = ov["failure_types"][ftype]
            lines.append(f"| `{ftype}` | {cnt} | {cnt / total_q:.1%} |")

        lines.extend([
            "",
            "| 最佳目标排名桶 | 查询数 | 占比 |",
            "| --- | ---: | ---: |",
        ])
        for bucket in RANK_BUCKET_ORDER:
            cnt = ov["rank_buckets"][bucket]
            lines.append(f"| `{bucket}` | {cnt} | {cnt / total_q:.1%} |")

        if ov["miss_depth_breakdown"]:
            lines.extend(["", "未命中 top-20 查询的深度分布："])
            for key, cnt in ov["miss_depth_breakdown"].items():
                lines.append(f"- `{key}`：{cnt}")

        if ov["score_summary"] is not None:
            ss = ov["score_summary"]
            lines.extend([
                "",
                "### 2.3 Top-1 原始分分布与低置信阈值核对",
                "",
                f"- min=`{ss['top1_min']}` | P50=`{ss['top1_p50']}` | P95=`{ss['top1_p95']}` | max=`{ss['top1_max']}`",
                f"- 低于阈值 `{cfg['low_confidence_threshold']}` 查询数：`{ss['below_threshold_count']}` / `{ss['scored_queries']}`",
            ])

        lines.append("")

    lines.extend(["## 3. 限制与不可用项", ""])
    for item in scope["limitations"]:
        lines.append(f"- {item}")
    lines.append("")
    return "\n".join(lines)
