"""可复跑的检索基准。

默认在仓库内固定的小型合成语料与用例上评测，无需原始数据或联网：
覆盖规则编号、同义改写、多证据、访问边界，以及一个用于门禁回退探针的
候选池缩小用例。``evaluate_real_snapshot`` 在本地快照已构建时可另外测量
真实 Firefox 分区的基线指标（只输出聚合结果）。

检索函数只拿到 ``ReplayRecord`` 与索引；标签仅由本评测模块在计算指标时读取。
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import config
from .pipeline import id_sort_key
from .replay import ReplayCorpus
from .retrieval import TimeAwareBM25Index

PROJECT_ROOT = config.PROJECT_ROOT
BENCHMARK_DIR = config.resolve_fixtures_dir()
DEFAULT_CORPUS = BENCHMARK_DIR / "corpus.jsonl"
DEFAULT_SUITE = BENCHMARK_DIR / "suite.jsonl"
DEFAULT_POLICY = BENCHMARK_DIR / "gate_policy.json"
SNAPSHOT_CORPUS = config.resolve_data_dir() / "processed" / "reports.jsonl"
SNAPSHOT_QRELS = config.resolve_data_dir() / "private" / "qrels"

SUITE_CATEGORIES = (
    "rule_id",
    "paraphrase",
    "multi_evidence",
    "access_boundary",
    "pool_regression",
)
EVAL_K = 5
VARIANTS: Dict[str, Optional[int]] = {
    "reference": None,
    # 回退探针：只保留最旧的 3 条可见历史记录作为候选池，模拟候选池被缩小的故障版本。
    "shrunk_pool": 3,
}
REAL_SPLITS = ("train", "validation")
REAL_TOP_K = 20
REAL_METRIC_SCOPE = "direct_target_ids only; per-query recall then macro average"
_REAL_CACHE: Dict[tuple, dict] = {}


class BenchmarkFixtureError(ValueError):
    """固定基准语料或用例不符合契约。"""


@dataclasses.dataclass(frozen=True)
class BenchmarkCase:
    case_id: str
    category: str
    query_id: str
    expected_ids: Tuple[str, ...]
    forbidden_ids: Tuple[str, ...]
    top_k: int
    description: str
    expect_empty: bool


_CASE_KEYS = {
    "case_id",
    "category",
    "query_id",
    "expected_ids",
    "forbidden_ids",
    "top_k",
    "description",
    "expect_empty",
}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _string_list(value: object, where: str) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise BenchmarkFixtureError(f"{where}: 必须是字符串列表")
    return list(value)


def load_cases(path: Path, corpus: ReplayCorpus) -> List[BenchmarkCase]:
    """读取并校验固定用例；预期目标必须严格可见，禁止目标必须不可见。"""
    cases: List[BenchmarkCase] = []
    seen_ids: set[str] = set()
    with Path(path).open("r", encoding="utf-8", newline="") as stream:
        for line_no, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise BenchmarkFixtureError(f"suite.jsonl 第 {line_no} 行不是合法 JSON") from exc
            if not isinstance(obj, dict):
                raise BenchmarkFixtureError(f"suite.jsonl 第 {line_no} 行不是对象")
            unknown = set(obj) - _CASE_KEYS
            if unknown:
                raise BenchmarkFixtureError(f"suite.jsonl 第 {line_no} 行含未知字段：{sorted(unknown)}")
            missing = {"case_id", "category", "query_id", "expected_ids", "top_k"} - set(obj)
            if missing:
                raise BenchmarkFixtureError(f"suite.jsonl 第 {line_no} 行缺少字段：{sorted(missing)}")
            case_id = obj["case_id"]
            if not isinstance(case_id, str) or not case_id.strip():
                raise BenchmarkFixtureError(f"suite.jsonl 第 {line_no} 行 case_id 不合法")
            if case_id in seen_ids:
                raise BenchmarkFixtureError(f"suite.jsonl 第 {line_no} 行 case_id 重复：{case_id}")
            seen_ids.add(case_id)
            category = obj["category"]
            if category not in SUITE_CATEGORIES:
                raise BenchmarkFixtureError(f"{case_id}: 未知类别 {category!r}")
            query_id = obj["query_id"]
            if not isinstance(query_id, str):
                raise BenchmarkFixtureError(f"{case_id}: query_id 必须是字符串")
            try:
                corpus.query(query_id)
            except KeyError as exc:
                raise BenchmarkFixtureError(f"{case_id}: query_id 不在语料中：{query_id}") from exc
            top_k = obj["top_k"]
            if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k != EVAL_K:
                raise BenchmarkFixtureError(f"{case_id}: top_k 固定为 {EVAL_K}")
            expected = _string_list(obj["expected_ids"], f"{case_id}.expected_ids")
            if len(set(expected)) != len(expected):
                raise BenchmarkFixtureError(f"{case_id}: expected_ids 含重复")
            for target in expected:
                try:
                    corpus.query(target)
                except KeyError as exc:
                    raise BenchmarkFixtureError(f"{case_id}: 预期目标不在语料中：{target}") from exc
                if not corpus.is_visible(query_id, target):
                    raise BenchmarkFixtureError(f"{case_id}: 预期目标 {target} 对查询不可见")
            forbidden = _string_list(obj.get("forbidden_ids"), f"{case_id}.forbidden_ids")
            if len(set(forbidden)) != len(forbidden):
                raise BenchmarkFixtureError(f"{case_id}: forbidden_ids 含重复")
            for target in forbidden:
                try:
                    corpus.query(target)
                except KeyError as exc:
                    raise BenchmarkFixtureError(f"{case_id}: 禁止目标不在语料中：{target}") from exc
                if corpus.is_visible(query_id, target):
                    raise BenchmarkFixtureError(f"{case_id}: 禁止目标 {target} 实际可见，不能作为边界反例")
            expect_empty = obj.get("expect_empty", False)
            if not isinstance(expect_empty, bool):
                raise BenchmarkFixtureError(f"{case_id}: expect_empty 必须是布尔值")
            if expect_empty and expected:
                raise BenchmarkFixtureError(f"{case_id}: expect_empty 与 expected_ids 不能同时成立")
            description = obj.get("description", "")
            if not isinstance(description, str):
                raise BenchmarkFixtureError(f"{case_id}: description 必须是字符串")
            cases.append(
                BenchmarkCase(
                    case_id=case_id,
                    category=category,
                    query_id=query_id,
                    expected_ids=tuple(sorted(expected, key=id_sort_key)),
                    forbidden_ids=tuple(sorted(forbidden, key=id_sort_key)),
                    top_k=top_k,
                    description=description,
                    expect_empty=expect_empty,
                )
            )
    if not cases:
        raise BenchmarkFixtureError("suite.jsonl 不含任何用例")
    return cases


def _mean(values: Sequence[Optional[float]]) -> Optional[float]:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return round(sum(present) / len(present), 6)


def _ratio(numerator: float, denominator: int) -> Optional[float]:
    if denominator == 0:
        return None
    return round(numerator / denominator, 6)


def aggregate_cases(results: Sequence[dict]) -> dict:
    """把逐用例结果汇总为类别指标；空预期用例不进入召回/命中/MRR 分母。"""
    total_expected = sum(len(item["expected_ids"]) for item in results)
    matched = sum(len(item["matched_ids"]) for item in results)
    non_empty = [item for item in results if item["expected_ids"]]
    return {
        "cases": len(results),
        "expected_targets": total_expected,
        "matched_targets": matched,
        "recall_at_5": _ratio(matched, total_expected),
        "hit_at_5": _mean([item["hit_at_5"] for item in non_empty]),
        "mrr_at_5": _mean([item["mrr_at_5"] for item in non_empty]),
        "access_leaks": sum(len(item["leaks"]) for item in results),
        "forbidden_hits": sum(len(item["forbidden_hits"]) for item in results),
        "empty_result_violations": sum(1 for item in results if item["empty_ok"] is False),
    }


def result_digest(case_results: Sequence[dict]) -> str:
    """对逐用例返回的 ID、名次和分数做规范化哈希，用于门禁校验报告未被篡改。"""
    payload = [
        {
            "case_id": item["case_id"],
            "query_id": item["query_id"],
            "returned": item["returned"],
        }
        for item in case_results
    ]
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _run_case(
    index: TimeAwareBM25Index,
    corpus: ReplayCorpus,
    case: BenchmarkCase,
    pool_limit: Optional[int],
) -> dict:
    hits = index.search(case.query_id, top_k=case.top_k, pool_limit=pool_limit)
    returned = [
        {"rank": rank, "id": hit.id, "score": round(hit.score, 6)}
        for rank, hit in enumerate(hits, start=1)
    ]
    returned_ids = [hit["id"] for hit in returned]
    top_ids = returned_ids[:EVAL_K]
    expected = set(case.expected_ids)
    matched_ids = [target for target in case.expected_ids if target in top_ids]
    hit_at_5: Optional[float] = None
    mrr_at_5: Optional[float] = None
    recall_at_5: Optional[float] = None
    if expected:
        recall_at_5 = round(len(matched_ids) / len(expected), 6)
        hit_at_5 = 1.0 if matched_ids else 0.0
        first_rank = next(
            (pos for pos, target in enumerate(top_ids, start=1) if target in expected),
            None,
        )
        mrr_at_5 = round(1.0 / first_rank, 6) if first_rank else 0.0
    forbidden = set(case.forbidden_ids)
    leaks = [target for target in returned_ids if not corpus.is_visible(case.query_id, target)]
    forbidden_hits = [target for target in returned_ids if target in forbidden]
    empty_ok: Optional[bool] = None
    if case.expect_empty:
        empty_ok = len(returned_ids) == 0
    return {
        "case_id": case.case_id,
        "category": case.category,
        "query_id": case.query_id,
        "description": case.description,
        "candidate_count": corpus.candidate_count(case.query_id),
        "expected_ids": list(case.expected_ids),
        "returned": returned,
        "matched_ids": matched_ids,
        "recall_at_5": recall_at_5,
        "hit_at_5": hit_at_5,
        "mrr_at_5": mrr_at_5,
        "leaks": leaks,
        "forbidden_hits": forbidden_hits,
        "empty_ok": empty_ok,
    }


def run_benchmark(
    *,
    fixtures_dir: Optional[Path] = None,
    variant: str = "reference",
    real: bool = False,
    real_split: str = "validation",
    snapshot_corpus: Optional[Path] = None,
    snapshot_qrels: Optional[Path] = None,
) -> dict:
    """运行固定基准；``real=True`` 时附加本地快照分区的基线指标。"""
    if variant not in VARIANTS:
        raise ValueError(f"未知检索变体：{variant}（可选：{', '.join(VARIANTS)}）")
    directory = Path(fixtures_dir) if fixtures_dir is not None else BENCHMARK_DIR
    corpus_path = directory / "corpus.jsonl"
    suite_path = directory / "suite.jsonl"
    corpus = ReplayCorpus.from_reports_jsonl(corpus_path)
    cases = load_cases(suite_path, corpus)
    index = TimeAwareBM25Index(corpus)
    pool_limit = VARIANTS[variant]
    case_results = [_run_case(index, corpus, case, pool_limit) for case in cases]

    categories = {
        category: aggregate_cases([item for item in case_results if item["category"] == category])
        for category in SUITE_CATEGORIES
        if any(item["category"] == category for item in case_results)
    }
    overall = aggregate_cases(case_results)
    digest = result_digest(case_results)
    report = {
        "schema": config.BENCHMARK_REPORT_SCHEMA,
        "version": config.BENCHMARK_VERSION,
        "variant": variant,
        "pool_limit": pool_limit,
        "fixtures": {
            "corpus_sha256": file_sha256(corpus_path),
            "suite_sha256": file_sha256(suite_path),
            "corpus_records": len(corpus),
            "cases": len(cases),
        },
        "summary": overall,
        "categories": categories,
        "cases": case_results,
        "invariants": {
            "suite_valid": True,
            "categories_present": sorted(categories),
            "access_leaks": overall["access_leaks"],
            "forbidden_hits": overall["forbidden_hits"],
            "empty_result_violations": overall["empty_result_violations"],
        },
        "result_digest": digest,
    }
    if real:
        report["real"] = evaluate_real_snapshot(
            snapshot_corpus if snapshot_corpus is not None else SNAPSHOT_CORPUS,
            snapshot_qrels if snapshot_qrels is not None else SNAPSHOT_QRELS,
            split=real_split,
        )
    return report


def _display_path(path: Path) -> str:
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return str(resolved)


def query_recall(expected: set[str], ranked: Sequence[str]) -> float:
    return len(expected.intersection(ranked)) / len(expected)


def evaluate_real_snapshot(
    corpus_path: Path,
    qrels_dir: Path,
    split: str = "validation",
    top_k: int = REAL_TOP_K,
) -> dict:
    """在已构建的本地快照上测量时间感知 BM25 基线（只输出聚合指标）。

    结果包含 corpus 与各分区 qrels 的 SHA-256 身份绑定；同一进程内按内容哈希
    缓存重跑结果，供门禁核验 report.real 时复用。
    """
    from . import labels  # 评测阶段按分区读取隔离标签；检索索引本身不接触标签。

    splits = REAL_SPLITS if split == "all" else (split,)
    unknown = [name for name in splits if name not in REAL_SPLITS]
    if unknown:
        raise ValueError(f"未知分区: {unknown[0]}")
    corpus_path = Path(corpus_path)
    qrels_dir = Path(qrels_dir)
    corpus_sha256 = file_sha256(corpus_path)
    qrels_sha256 = {
        name: file_sha256(qrels_dir / f"{name}.jsonl") for name in splits
    }
    if (corpus_path.resolve(), qrels_dir.resolve()) == (
        SNAPSHOT_CORPUS.resolve(), SNAPSHOT_QRELS.resolve()
    ):
        from .comparison import load_protocol, verify_frozen_inputs

        protocol = load_protocol()
        for name in splits:
            verify_frozen_inputs(protocol, name, corpus_sha256, qrels_sha256[name])
    cache_key = (
        str(corpus_path.resolve()),
        tuple(splits),
        top_k,
        corpus_sha256,
        tuple(sorted(qrels_sha256.items())),
    )
    cached = _REAL_CACHE.get(cache_key)
    if cached is not None:
        return copy.deepcopy(cached)
    corpus = ReplayCorpus.from_reports_jsonl(corpus_path)
    index = TimeAwareBM25Index(corpus)
    out_splits: Dict[str, dict] = {}
    for name in splits:
        qrels = labels.load_split_qrels(Path(qrels_dir), name)
        query_ids = sorted(qrels.keys(), key=id_sort_key)
        targets = sum(len(entry["direct_target_ids"]) for entry in qrels.values())
        multi = sum(1 for entry in qrels.values() if len(entry["direct_target_ids"]) > 1)
        recall_5 = recall_k = 0.0
        hit_5 = 0
        rr_sum = 0.0
        violations = 0
        candidate_positions = 0
        for query_id in query_ids:
            expected = set(qrels[query_id]["direct_target_ids"])
            if not expected:
                raise ValueError(f"{name}: query {query_id} has no direct targets")
            candidate_positions += corpus.candidate_count(query_id)
            hits = index.search(query_id, top_k=top_k)
            top = [hit.id for hit in hits]
            top5 = top[:5]
            recall_5 += query_recall(expected, top5)
            recall_k += query_recall(expected, top)
            if expected & set(top5):
                hit_5 += 1
            first_rank = next((pos for pos, target in enumerate(top5, start=1) if target in expected), None)
            if first_rank:
                rr_sum += 1.0 / first_rank
            violations += sum(1 for hit in hits if not corpus.is_visible(query_id, hit.id))
        queries = len(query_ids)
        out_splits[name] = {
            "queries": queries,
            "targets": targets,
            "multi_target_queries": multi,
            "candidate_positions": candidate_positions,
            "recall_at_5": _ratio(recall_5, queries),
            "recall_at_20": _ratio(recall_k, queries),
            "hit_at_5": _ratio(hit_5, queries),
            "mrr_at_5": round(rr_sum / queries, 6) if queries else None,
            "visibility_violations": violations,
        }
    result = {
        "corpus": _display_path(corpus_path),
        "corpus_sha256": corpus_sha256,
        "qrels_sha256": qrels_sha256,
        "top_k": top_k,
        "metric_scope": REAL_METRIC_SCOPE,
        "splits": out_splits,
    }
    _REAL_CACHE[cache_key] = copy.deepcopy(result)
    return result
