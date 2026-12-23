"""发布门禁：按固定策略检查检索基准报告，并内置失败版本拦截自检。

门禁读取基准报告、策略文件与仓库内固定合成夹具（benchmarks/），按实际
corpus/suite 重算逐例可见性、leaks 与基准结果；若报告含 real 字段，则用
本地处理后的快照 corpus 与开发分区 qrels 确定性重跑核验。
默认自检会：
1) 运行参考检索器并通过门禁；
2) 运行一个故意把候选池缩小到最旧 3 条的故障版本；
3) 要求门禁拦截该版本，且失败原因包含 pool_regression 指标下降。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

from . import benchmark, config
from .replay import ReplayCorpus


class GatePolicyError(ValueError):
    """门禁策略文件格式不合法。"""


def _policy_path(path: Optional[Path]) -> Path:
    return Path(path) if path is not None else benchmark.DEFAULT_POLICY


def load_policy(path: Optional[Path] = None) -> dict:
    policy_path = _policy_path(path)
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise GatePolicyError(f"门禁策略不是合法 JSON：{policy_path}") from exc
    if not isinstance(policy, dict):
        raise GatePolicyError("门禁策略必须是 JSON 对象")
    if policy.get("schema") != config.GATE_POLICY_SCHEMA:
        raise GatePolicyError(
            f"门禁策略 schema 不符：期望 {config.GATE_POLICY_SCHEMA}，实际 {policy.get('schema')!r}"
        )
    for key in ("require_categories", "min_cases", "overall", "categories", "invariants"):
        if key not in policy:
            raise GatePolicyError(f"门禁策略缺少字段：{key}")
    categories = policy["require_categories"]
    if not isinstance(categories, list) or not categories:
        raise GatePolicyError("require_categories 必须是非空列表")
    for name in categories:
        if name not in policy["categories"]:
            raise GatePolicyError(f"类别 {name!r} 缺少阈值配置")
    if not isinstance(policy["invariants"], dict):
        raise GatePolicyError("invariants 必须是对象")
    if "real" in policy:
        raise GatePolicyError("真实效果报告不使用门禁阈值，包括 holdout")
    return policy


def _metric_check(
    checks: List[dict],
    name: str,
    actual: object,
    threshold: float,
) -> None:
    passed = (
        isinstance(actual, (int, float))
        and not isinstance(actual, bool)
        and float(actual) >= float(threshold)
    )
    checks.append(
        {
            "name": name,
            "passed": passed,
            "actual": actual,
            "rule": f">= {threshold}",
        }
    )


def _at_most_check(
    checks: List[dict],
    name: str,
    actual: object,
    limit: int,
) -> None:
    passed = (
        isinstance(actual, int)
        and not isinstance(actual, bool)
        and actual <= int(limit)
    )
    checks.append(
        {
            "name": name,
            "passed": passed,
            "actual": actual,
            "rule": f"<= {limit}",
        }
    )


def _case_integrity(case: dict) -> Optional[str]:
    """检查单条用例内部字段是否自洽；返回问题描述或 None。"""
    if not isinstance(case, dict):
        return "用例不是对象"
    for key in ("case_id", "category", "query_id", "expected_ids", "returned", "matched_ids"):
        if key not in case:
            return f"用例缺少字段 {key}"
    returned = case["returned"]
    expected = case["expected_ids"]
    if not isinstance(returned, list) or not isinstance(expected, list):
        return "returned/expected_ids 必须是列表"
    ids = []
    for position, item in enumerate(returned, start=1):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return "returned 项格式错误"
        if item.get("rank") != position:
            return "returned 名次不连续"
        score = item.get("score")
        if not isinstance(score, (int, float)) or isinstance(score, bool):
            return "returned 分数不是数值"
        ids.append(item["id"])
    if len(set(ids)) != len(ids):
        return "returned 含重复 ID"
    top_ids = ids[: benchmark.EVAL_K]
    recomputed_matched = [target for target in expected if target in top_ids]
    if list(case["matched_ids"]) != recomputed_matched:
        return "matched_ids 与 returned 前 5 不一致"
    leaks = case.get("leaks", [])
    forbidden_hits = case.get("forbidden_hits", [])
    if not isinstance(leaks, list) or not isinstance(forbidden_hits, list):
        return "leaks/forbidden_hits 必须是列表"
    if any(item not in ids for item in leaks) or any(item not in ids for item in forbidden_hits):
        return "leaks/forbidden_hits 不是 returned 的子集"
    if expected:
        expected_recall = round(len(recomputed_matched) / len(expected), 6)
        if case.get("recall_at_5") != expected_recall:
            return "recall_at_5 与 returned 不一致"
        expected_hit = 1.0 if recomputed_matched else 0.0
        if case.get("hit_at_5") != expected_hit:
            return "hit_at_5 与 returned 不一致"
        first_rank = next(
            (pos for pos, target in enumerate(top_ids, start=1) if target in set(expected)),
            None,
        )
        expected_mrr = round(1.0 / first_rank, 6) if first_rank else 0.0
        if case.get("mrr_at_5") != expected_mrr:
            return "mrr_at_5 与 returned 不一致"
    else:
        if case.get("recall_at_5") is not None or case.get("hit_at_5") is not None:
            return "空预期用例的召回/命中字段应为 null"
        if case.get("empty_ok") is not None and case.get("empty_ok") != (len(ids) == 0):
            return "empty_ok 与 returned 不一致"
    return None


def _fixture_case_problems(report: dict, fixtures_dir: Path) -> List[str]:
    """按实际 corpus/suite 重算逐例契约与可见性；返回问题列表或空列表。"""
    corpus = ReplayCorpus.from_reports_jsonl(fixtures_dir / "corpus.jsonl")
    suite_cases = benchmark.load_cases(fixtures_dir / "suite.jsonl", corpus)
    cases = report.get("cases")
    if not isinstance(cases, list):
        return ["cases 不是列表"]
    report_ids = [case.get("case_id") if isinstance(case, dict) else None for case in cases]
    suite_ids = [case.case_id for case in suite_cases]
    if report_ids != suite_ids:
        return [f"用例与 suite.jsonl 不一致：报告 {report_ids}，suite {suite_ids}"]

    problems: List[str] = []
    for case, fixture in zip(cases, suite_cases):
        case_id = fixture.case_id
        expected = list(fixture.expected_ids)
        if case.get("category") != fixture.category:
            problems.append(
                f"{case_id}: category 应为 {fixture.category}，报告为 {case.get('category')!r}"
            )
        if case.get("query_id") != fixture.query_id:
            problems.append(
                f"{case_id}: query_id 应为 {fixture.query_id}，报告为 {case.get('query_id')!r}"
            )
        if case.get("description") != fixture.description:
            problems.append(f"{case_id}: description 与 suite.jsonl 不一致")
        if case.get("expected_ids") != expected:
            problems.append(
                f"{case_id}: expected_ids 应为 {expected}，报告为 {case.get('expected_ids')!r}"
            )
        actual_candidates = corpus.candidate_count(fixture.query_id)
        if case.get("candidate_count") != actual_candidates:
            problems.append(
                f"{case_id}: candidate_count 应为 {actual_candidates}，"
                f"报告为 {case.get('candidate_count')!r}"
            )
        returned = case.get("returned")
        if not isinstance(returned, list):
            problems.append(f"{case_id}: returned 不是列表")
            continue
        returned_ids: List[str] = []
        malformed = False
        for position, item in enumerate(returned, start=1):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                problems.append(f"{case_id}: returned 第 {position} 项缺少字符串 id")
                malformed = True
                break
            returned_ids.append(item["id"])
        if malformed:
            continue
        if len(returned_ids) > benchmark.EVAL_K:
            problems.append(
                f"{case_id}: 返回 {len(returned_ids)} 条，超过 top_k={benchmark.EVAL_K}"
            )
        invisible = [rid for rid in returned_ids if not corpus.is_visible(fixture.query_id, rid)]
        for rid in invisible:
            problems.append(
                f"{case_id}: returned 含不可见或未知 ID {rid}（查询 {fixture.query_id}）"
            )
        if case.get("leaks") != invisible:
            problems.append(
                f"{case_id}: leaks 与真实语料重算不一致（实际 {invisible}，"
                f"报告 {case.get('leaks')!r}）"
            )
        forbidden = set(fixture.forbidden_ids)
        forbidden_hits = [rid for rid in returned_ids if rid in forbidden]
        if case.get("forbidden_hits") != forbidden_hits:
            problems.append(
                f"{case_id}: forbidden_hits 与真实语料重算不一致（实际 {forbidden_hits}，"
                f"报告 {case.get('forbidden_hits')!r}）"
            )
        top_ids = returned_ids[: benchmark.EVAL_K]
        matched = [target for target in expected if target in top_ids]
        if case.get("matched_ids") != matched:
            problems.append(
                f"{case_id}: matched_ids 与真实 corpus/suite 重算不一致（实际 {matched}，"
                f"报告 {case.get('matched_ids')!r}）"
            )
        if expected:
            if case.get("empty_ok") is not None:
                problems.append(f"{case_id}: 非空预期用例 empty_ok 应为 null")
        else:
            expected_empty_ok = len(returned_ids) == 0
            if case.get("empty_ok") != expected_empty_ok:
                problems.append(
                    f"{case_id}: empty_ok 与真实返回是否为空不一致（实际 {expected_empty_ok}，"
                    f"报告 {case.get('empty_ok')!r}）"
                )
    return problems


def _reproduce_problems(report: dict, fixtures_dir: Path) -> List[str]:
    """用实际 corpus/suite 按报告变体重跑基准，逐例与摘要必须完全一致。"""
    variant = report.get("variant")
    if variant not in benchmark.VARIANTS:
        return [f"未知报告变体：{variant!r}"]
    rerun = benchmark.run_benchmark(fixtures_dir=fixtures_dir, variant=variant)
    keys = (
        "variant",
        "pool_limit",
        "fixtures",
        "summary",
        "categories",
        "cases",
        "invariants",
        "result_digest",
    )
    mismatched = [key for key in keys if report.get(key) != rerun.get(key)]
    if not mismatched:
        return []
    return [f"重跑基准与报告不一致：{', '.join(mismatched)}"]


def _real_problems(
    real: object,
    corpus_path: Path,
    qrels_dir: Path,
) -> List[str]:
    """核对 real 字段是否绑定本地快照数据并可由确定性重跑复现。"""
    if not isinstance(real, dict):
        return ["real 必须是对象"]
    problems: List[str] = []
    splits = real.get("splits")
    if not isinstance(splits, dict) or not splits:
        problems.append("real.splits 必须是非空对象")
        splits = {}
    split_names = sorted(name for name in splits if name != "holdout")
    if not split_names and not problems:
        return problems
    unknown_splits = [name for name in split_names if name not in benchmark.REAL_SPLITS]
    if unknown_splits:
        problems.append(f"real.splits 含未知分区：{unknown_splits}")
    try:
        actual_corpus_sha256 = benchmark.file_sha256(corpus_path)
    except OSError as exc:
        problems.append(f"本地快照 corpus 不可用：{exc}")
        return problems
    if real.get("corpus_sha256") != actual_corpus_sha256:
        problems.append("real.corpus_sha256 与本地快照不一致")
    expected_corpus = benchmark._display_path(corpus_path)
    if real.get("corpus") != expected_corpus:
        problems.append(f"real.corpus 应为 {expected_corpus}，报告为 {real.get('corpus')!r}")
    if real.get("top_k") != benchmark.REAL_TOP_K:
        problems.append(
            f"real.top_k 应为 {benchmark.REAL_TOP_K}，报告为 {real.get('top_k')!r}"
        )
    if real.get("metric_scope") != benchmark.REAL_METRIC_SCOPE:
        problems.append("real.metric_scope 与基准契约不一致")
    expected_qrels_sha256: Dict[str, str] = {}
    for name in split_names:
        if name not in benchmark.REAL_SPLITS:
            continue
        try:
            expected_qrels_sha256[name] = benchmark.file_sha256(
                qrels_dir / f"{name}.jsonl"
            )
        except OSError as exc:
            problems.append(f"本地 {name} 标签不可用：{exc}")
    reported_qrels_sha256 = real.get("qrels_sha256")
    if (
        not isinstance(reported_qrels_sha256, dict)
        or {name: value for name, value in reported_qrels_sha256.items() if name != "holdout"}
        != expected_qrels_sha256
    ):
        problems.append("real.qrels_sha256 与本地快照标签不一致")
    if problems:
        return problems
    try:
        if set(split_names) == set(benchmark.REAL_SPLITS):
            recomputed = benchmark.evaluate_real_snapshot(
                corpus_path,
                qrels_dir,
                split="all",
                top_k=benchmark.REAL_TOP_K,
            )
            recomputed_splits = recomputed["splits"]
        else:
            recomputed_splits = {}
            for name in split_names:
                recomputed = benchmark.evaluate_real_snapshot(
                    corpus_path,
                    qrels_dir,
                    split=name,
                    top_k=benchmark.REAL_TOP_K,
                )
                recomputed_splits.update(recomputed["splits"])
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return [f"无法重跑本地快照：{exc}"]
    for name in split_names:
        if splits.get(name) != recomputed_splits.get(name):
            problems.append(f"real.splits.{name} 与本地快照重跑结果不一致")
    return problems


def evaluate_gate(
    report: object,
    policy: dict,
    *,
    required_real_split: Optional[str] = None,
    fixtures_dir: Optional[Path] = None,
    snapshot_corpus: Optional[Path] = None,
    snapshot_qrels: Optional[Path] = None,
) -> dict:
    """按策略评估报告；任何不满足的条目都会进入 failed_checks。

    报告的语料与用例 SHA-256 会与 ``fixtures_dir``（默认仓库内 ``benchmarks/``）
    的实际文件重新计算比对；同时按实际 corpus/suite 校验逐例对应关系、返回 ID
    的查询时刻可见性与 leaks，并重跑基准逐例比对。若报告含 ``real`` 字段，
    还必须绑定本地快照 corpus/qrels 的 SHA-256，并由本地快照确定性重跑验证；
    文件缺失或任一不符都会失败关闭。
    """
    checks: List[dict] = []

    def finish() -> dict:
        failed = [item["name"] for item in checks if not item["passed"]]
        return {
            "passed": not failed,
            "variant": report.get("variant") if isinstance(report, dict) else None,
            "result_digest": report.get("result_digest") if isinstance(report, dict) else None,
            "policy_schema": policy.get("schema"),
            "checks": checks,
            "failed_checks": failed,
        }

    if not isinstance(report, dict):
        checks.append(
            {
                "name": "report.object",
                "passed": False,
                "actual": type(report).__name__,
                "rule": "JSON object",
            }
        )
        return finish()
    checks.append(
        {
            "name": "report.schema",
            "passed": report.get("schema") == config.BENCHMARK_REPORT_SCHEMA,
            "actual": report.get("schema"),
            "rule": config.BENCHMARK_REPORT_SCHEMA,
        }
    )
    checks.append(
        {
            "name": "report.version",
            "passed": report.get("version") == config.BENCHMARK_VERSION,
            "actual": report.get("version"),
            "rule": config.BENCHMARK_VERSION,
        }
    )
    required_fields = ("fixtures", "summary", "categories", "cases", "invariants", "result_digest")
    missing = [key for key in required_fields if key not in report]
    checks.append(
        {
            "name": "report.fields",
            "passed": not missing,
            "actual": "present" if not missing else f"missing={missing}",
            "rule": "包含全部基准报告字段",
        }
    )
    if missing:
        return finish()

    cases = report["cases"]
    fixtures = report["fixtures"]
    invariants = report["invariants"]
    summary = report["summary"]
    categories = report["categories"]
    if (
        not isinstance(cases, list)
        or not cases
        or not isinstance(fixtures, dict)
        or not isinstance(invariants, dict)
        or not isinstance(summary, dict)
        or not isinstance(categories, dict)
    ):
        checks.append(
            {
                "name": "report.types",
                "passed": False,
                "actual": "invalid",
                "rule": "cases 为非空列表，其余为对象",
            }
        )
        return finish()

    fixtures_ok = all(
        isinstance(fixtures.get(key), str) and len(fixtures[key]) == 64
        for key in ("corpus_sha256", "suite_sha256")
    )
    checks.append(
        {
            "name": "report.fixtures",
            "passed": fixtures_ok,
            "actual": {key: fixtures.get(key) for key in ("corpus_sha256", "suite_sha256")},
            "rule": "语料与用例 SHA-256 存在",
        }
    )
    fixture_directory = Path(fixtures_dir) if fixtures_dir is not None else benchmark.BENCHMARK_DIR
    for key, filename in (("corpus_sha256", "corpus.jsonl"), ("suite_sha256", "suite.jsonl")):
        declared = fixtures.get(key)
        try:
            actual = benchmark.file_sha256(fixture_directory / filename)
        except OSError as exc:
            actual = None
            detail = f"unavailable: {exc}"
        else:
            detail = actual
        checks.append(
            {
                "name": f"fixtures.{key}",
                "passed": isinstance(declared, str) and actual is not None and declared == actual,
                "actual": detail,
                "rule": f"等于 {fixture_directory / filename} 的实际 SHA-256（报告值 {declared}）",
            }
        )

    # 夹具绑定：报告中的逐例结果必须对应实际 suite，且返回 ID 在查询时刻真实可见。
    try:
        fixture_problems = _fixture_case_problems(report, fixture_directory)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        fixture_problems = [f"无法读取或校验夹具：{exc}"]
    checks.append(
        {
            "name": "report.fixture_cases",
            "passed": not fixture_problems,
            "actual": fixture_problems[0] if fixture_problems else "ok",
            "rule": "逐例对应 suite.jsonl，返回 ID 在查询时刻可见，leaks/metrics 按真实 corpus 重算一致",
        }
    )

    # 可复现性：用实际夹具按报告变体重跑，拒绝手工挑选的可见候选或伪造分数。
    try:
        reproduce_problems = _reproduce_problems(report, fixture_directory)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        reproduce_problems = [f"无法重跑夹具基准：{exc}"]
    checks.append(
        {
            "name": "report.reproduced",
            "passed": not reproduce_problems,
            "actual": reproduce_problems[0] if reproduce_problems else "ok",
            "rule": "使用实际 corpus/suite 重跑基准，逐例结果、摘要与哈希完全一致",
        }
    )

    # 报告内部一致性：摘要、用例与哈希必须能从逐条结果重算。
    problems: List[str] = []
    for case in cases:
        problem = _case_integrity(case)
        if problem:
            case_id = case.get("case_id") if isinstance(case, dict) else "?"
            problems.append(f"{case_id}: {problem}")
    checks.append(
        {
            "name": "report.case_integrity",
            "passed": not problems,
            "actual": problems[0] if problems else "ok",
            "rule": "逐用例字段自洽",
        }
    )
    try:
        recomputed_digest = benchmark.result_digest(cases)
    except (KeyError, TypeError, ValueError):
        recomputed_digest = None
    checks.append(
        {
            "name": "report.result_digest",
            "passed": recomputed_digest == report.get("result_digest"),
            "actual": report.get("result_digest"),
            "rule": recomputed_digest or "可重算哈希",
        }
    )
    try:
        recomputed_summary = benchmark.aggregate_cases(cases)
        recomputed_categories = {
            category: benchmark.aggregate_cases(
                [item for item in cases if item.get("category") == category]
            )
            for category in sorted(
                {
                    item.get("category")
                    for item in cases
                    if isinstance(item, dict) and isinstance(item.get("category"), str)
                }
            )
        }
    except (KeyError, TypeError, AttributeError):
        recomputed_summary = None
        recomputed_categories = None
    summary_consistent = recomputed_summary is not None and all(
        summary.get(metric) == recomputed_summary.get(metric)
        for metric in ("recall_at_5", "hit_at_5", "mrr_at_5")
    )
    categories_consistent = recomputed_categories is not None and set(categories) == set(
        recomputed_categories
    ) and all(
        categories[category].get(metric) == recomputed_categories[category].get(metric)
        for category in recomputed_categories
        for metric in ("recall_at_5", "hit_at_5", "mrr_at_5")
    )
    checks.append(
        {
            "name": "report.metrics_consistent",
            "passed": summary_consistent and categories_consistent,
            "actual": "consistent" if summary_consistent and categories_consistent else "mismatch",
            "rule": "summary/categories 可由 cases 重算",
        }
    )
    if recomputed_summary is not None and recomputed_categories is not None:
        metrics_summary = recomputed_summary
        metrics_categories = recomputed_categories
    else:
        metrics_summary = summary
        metrics_categories = categories

    # 覆盖范围与不变量。
    min_cases = policy.get("min_cases", {})
    for category in policy["require_categories"]:
        observed = metrics_categories.get(category)
        case_count = observed.get("cases") if isinstance(observed, dict) else 0
        required_count = int(min_cases.get(category, 1))
        checks.append(
            {
                "name": f"coverage.{category}",
                "passed": isinstance(observed, dict) and case_count >= required_count,
                "actual": case_count,
                "rule": f">= {required_count} cases",
            }
        )
    invariant_rules = policy["invariants"]
    _at_most_check(
        checks,
        "invariant.access_leaks",
        metrics_summary.get("access_leaks", invariants.get("access_leaks")),
        invariant_rules.get("max_access_leaks", 0),
    )
    _at_most_check(
        checks,
        "invariant.forbidden_hits",
        metrics_summary.get("forbidden_hits", invariants.get("forbidden_hits")),
        invariant_rules.get("max_forbidden_hits", 0),
    )
    _at_most_check(
        checks,
        "invariant.empty_result_violations",
        metrics_summary.get("empty_result_violations", invariants.get("empty_result_violations")),
        invariant_rules.get("max_empty_result_violations", 0),
    )
    if invariant_rules.get("require_suite_valid", True):
        checks.append(
            {
                "name": "invariant.suite_valid",
                "passed": invariants.get("suite_valid") is True,
                "actual": invariants.get("suite_valid"),
                "rule": "true",
            }
        )
    checks.append(
        {
            "name": "invariant.categories_consistent",
            "passed": set(invariants.get("categories_present", [])) == set(metrics_categories),
            "actual": invariants.get("categories_present"),
            "rule": "与用例类别集合一致",
        }
    )

    # 总指标与分类别指标阈值。
    for metric in sorted(policy["overall"]):
        _metric_check(
            checks,
            f"overall.{metric}",
            metrics_summary.get(metric),
            policy["overall"][metric],
        )
    for category in sorted(policy["categories"]):
        observed = metrics_categories.get(category)
        for metric in sorted(policy["categories"][category]):
            actual = observed.get(metric) if isinstance(observed, dict) else None
            _metric_check(
                checks,
                f"category.{category}.{metric}",
                actual,
                policy["categories"][category][metric],
            )

    # 真实开发分区只核验可复现性和可见性。留出字段对门禁无影响。
    real_splits: Dict[str, dict] = {}
    if "real" in report:
        corpus_path = (
            Path(snapshot_corpus) if snapshot_corpus is not None else benchmark.SNAPSHOT_CORPUS
        )
        qrels_dir = (
            Path(snapshot_qrels) if snapshot_qrels is not None else benchmark.SNAPSHOT_QRELS
        )
        try:
            real_problems = _real_problems(report["real"], corpus_path, qrels_dir)
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            real_problems = [f"无法核验 real 字段：{exc}"]
        checks.append(
            {
                "name": "real.verified",
                "passed": not real_problems,
                "actual": real_problems[0] if real_problems else "ok",
                "rule": "仅重跑开发分区，绑定 corpus/qrels SHA-256 并核对结果",
            }
        )
        if not real_problems:
            real_splits = {
                name: observed for name, observed in report["real"]["splits"].items()
                if name in benchmark.REAL_SPLITS
            }
    for name, observed in sorted(real_splits.items()):
        _at_most_check(
            checks, f"real.{name}.max_visibility_violations", observed["visibility_violations"], 0
        )
    if required_real_split is not None:
        present = required_real_split in real_splits
        checks.append(
            {
                "name": f"real.{required_real_split}.present",
                "passed": present,
                "actual": "present" if present else "missing",
                "rule": "报告包含经核验的开发分区",
            }
        )
    return finish()


def run_gate(
    *,
    fixtures_dir: Optional[Path] = None,
    variant: str = "reference",
    real: bool = False,
    real_split: str = "validation",
    policy_path: Optional[Path] = None,
    snapshot_corpus: Optional[Path] = None,
    snapshot_qrels: Optional[Path] = None,
) -> dict:
    """运行指定变体的基准并过门禁，返回基准报告与门禁结果。"""
    policy = load_policy(policy_path)
    report = benchmark.run_benchmark(
        fixtures_dir=fixtures_dir,
        variant=variant,
        real=real,
        real_split=real_split,
        snapshot_corpus=snapshot_corpus,
        snapshot_qrels=snapshot_qrels,
    )
    gate = evaluate_gate(
        report,
        policy,
        required_real_split=real_split if real else None,
        fixtures_dir=fixtures_dir,
        snapshot_corpus=snapshot_corpus,
        snapshot_qrels=snapshot_qrels,
    )
    return {"report": report, "gate": gate, "policy": policy}


def run_gate_selftest(
    *,
    fixtures_dir: Optional[Path] = None,
    real: bool = False,
    real_split: str = "validation",
    policy_path: Optional[Path] = None,
    snapshot_corpus: Optional[Path] = None,
    snapshot_qrels: Optional[Path] = None,
) -> dict:
    """参考版本应通过；故意缩小候选池的版本必须被门禁拦截。"""
    policy_path = _policy_path(policy_path)
    policy = load_policy(policy_path)
    reference_report = benchmark.run_benchmark(
        fixtures_dir=fixtures_dir,
        variant="reference",
        real=real,
        real_split=real_split,
        snapshot_corpus=snapshot_corpus,
        snapshot_qrels=snapshot_qrels,
    )
    release = evaluate_gate(
        reference_report,
        policy,
        required_real_split=real_split if real else None,
        fixtures_dir=fixtures_dir,
        snapshot_corpus=snapshot_corpus,
        snapshot_qrels=snapshot_qrels,
    )
    probe_report = benchmark.run_benchmark(
        fixtures_dir=fixtures_dir,
        variant="shrunk_pool",
        real=False,
    )
    probe_gate = evaluate_gate(probe_report, policy, fixtures_dir=fixtures_dir)
    blocked = not probe_gate["passed"]
    blocked_by_pool_regression = any(
        name.startswith("category.pool_regression.") for name in probe_gate["failed_checks"]
    )
    return {
        "passed": bool(release["passed"] and blocked and blocked_by_pool_regression),
        "release": release,
        "regression_probe": {
            "variant": "shrunk_pool",
            "pool_limit": benchmark.VARIANTS["shrunk_pool"],
            "expected_blocked": True,
            "blocked": blocked,
            "blocked_by_pool_regression": blocked_by_pool_regression,
            "gate": probe_gate,
        },
        "fixtures": reference_report["fixtures"],
        "reference_summary": reference_report["summary"],
        "policy_sha256": benchmark.file_sha256(policy_path),
    }
