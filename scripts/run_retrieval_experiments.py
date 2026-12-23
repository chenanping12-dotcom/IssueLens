"""在 Stage 1 冻结评测协议下离线比较 CPU 时间感知检索候选（仅 validation，绝不接触 holdout）。

每个候选在独立子进程中运行，避免跨候选内存叠加，并在无 tracemalloc 干扰下
准确记录建索引耗时、RSS 增量、峰值工作集与逐查询延迟（P50/P95/Mean/Max）。

用法（从 IssueLens 项目根目录执行）:
    py -m scripts.run_retrieval_experiments --verify-repro
    py -m scripts.run_retrieval_experiments --workers 4 --verify-repro
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gc
import json
import os
import platform
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from issuelens import benchmark, comparison, config, gate
from issuelens.replay import ReplayCorpus
from issuelens.retrieval import TimeAwareBM25Index
from issuelens.retrieval_candidates import (
    CandidateSpec,
    build_candidate_index,
    default_candidate_specs,
    generate_rankings_artifact,
)

PROJECT_ROOT = config.PROJECT_ROOT
OUT_DIR = PROJECT_ROOT / "reports" / "experiments"
VALIDATION_QUERIES_PATH = PROJECT_ROOT / "data" / "processed" / "queries" / "validation.jsonl"


def _load_query_ids(path: Path) -> List[str]:
    if "holdout" in path.name.lower():
        raise ValueError("实验脚本禁止读取 holdout 查询清单")
    query_ids: List[str] = []
    with path.open("r", encoding="utf-8", newline="") as stream:
        for line in stream:
            if not line.strip():
                continue
            obj = json.loads(line)
            query_ids.append(str(obj["query_id"]))
    return query_ids


def _percentile(sorted_vals: Sequence[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = p * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (pos - lo) * (sorted_vals[hi] - sorted_vals[lo])


def _get_memory_mb() -> Tuple[Optional[float], Optional[float]]:
    """返回 (rss_mb, peak_wset_mb)；psutil 不可用时返回 (None, None)。"""
    try:
        import psutil  # type: ignore

        info = psutil.Process(os.getpid()).memory_info()
        rss = round(info.rss / (1024 * 1024), 2)
        peak_raw = getattr(info, "peak_wset", None)
        peak = round(peak_raw / (1024 * 1024), 2) if peak_raw is not None else rss
        return rss, peak
    except Exception:
        return None, None


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _check_synthetic_suite(spec: Optional[CandidateSpec]) -> dict:
    """在 13 条固定合成契约夹具上核查零泄漏与类别表现（不修改门禁文件）。"""
    corpus = ReplayCorpus.from_reports_jsonl(benchmark.DEFAULT_CORPUS)
    cases = benchmark.load_cases(benchmark.DEFAULT_SUITE, corpus)
    if spec is None:
        index = TimeAwareBM25Index(corpus)
    else:
        index = build_candidate_index(spec, corpus)

    case_results = []
    for case in cases:
        hits = index.search(case.query_id, top_k=case.top_k)
        returned = [
            {"rank": rank, "id": hit.id, "score": round(hit.score, 6)}
            for rank, hit in enumerate(hits, start=1)
        ]
        returned_ids = [item["id"] for item in returned]
        expected = set(case.expected_ids)
        matched_ids = [t for t in case.expected_ids if t in returned_ids]
        hit_at_5 = None
        mrr_at_5 = None
        recall_at_5 = None
        if expected:
            recall_at_5 = round(len(matched_ids) / len(expected), 6)
            hit_at_5 = 1.0 if matched_ids else 0.0
            first_rank = next((pos for pos, t in enumerate(returned_ids, start=1) if t in expected), None)
            mrr_at_5 = round(1.0 / first_rank, 6) if first_rank else 0.0
        forbidden = set(case.forbidden_ids)
        leaks = [t for t in returned_ids if not corpus.is_visible(case.query_id, t)]
        forbidden_hits = [t for t in returned_ids if t in forbidden]
        empty_ok = (len(returned_ids) == 0) if case.expect_empty else None
        case_results.append(
            {
                "case_id": case.case_id,
                "category": case.category,
                "query_id": case.query_id,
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
        )

    summary = benchmark.aggregate_cases(case_results)
    categories = {
        cat: benchmark.aggregate_cases([item for item in case_results if item["category"] == cat])
        for cat in benchmark.SUITE_CATEGORIES
    }
    policy = gate.load_policy()
    passed = (
        summary["access_leaks"] == 0
        and summary["forbidden_hits"] == 0
        and summary["empty_result_violations"] == 0
        and summary["recall_at_5"] >= policy["overall"]["recall_at_5"]
        and summary["hit_at_5"] >= policy["overall"]["hit_at_5"]
        and summary["mrr_at_5"] >= policy["overall"]["mrr_at_5"]
        and all(
            categories[cat]["recall_at_5"] >= policy["categories"][cat]["recall_at_5"]
            and categories[cat]["hit_at_5"] >= policy["categories"][cat]["hit_at_5"]
            and categories[cat]["mrr_at_5"] >= policy["categories"][cat]["mrr_at_5"]
            for cat in benchmark.SUITE_CATEGORIES
        )
    )
    return {
        "passed_policy_thresholds": passed,
        "summary": summary,
        "categories": {
            cat: {
                "recall_at_5": vals["recall_at_5"],
                "hit_at_5": vals["hit_at_5"],
                "mrr_at_5": vals["mrr_at_5"],
                "access_leaks": vals["access_leaks"],
                "forbidden_hits": vals["forbidden_hits"],
            }
            for cat, vals in categories.items()
        },
    }


def _measure_build(builder) -> Tuple[object, dict]:
    gc.collect()
    rss_before, _ = _get_memory_mb()
    t0 = time.perf_counter()
    obj = builder()
    build_s = time.perf_counter() - t0
    rss_after, peak_wset = _get_memory_mb()
    rss_delta = (
        round(rss_after - rss_before, 2)
        if (rss_before is not None and rss_after is not None)
        else None
    )
    stats = {
        "build_seconds": round(build_s, 4),
        "rss_before_mb": rss_before,
        "rss_after_mb": rss_after,
        "rss_delta_mb": rss_delta,
        "peak_wset_mb": peak_wset,
    }
    return obj, stats


def _summarize_latency(latencies_ms: Sequence[float]) -> dict:
    ordered = sorted(latencies_ms)
    total_ms = sum(ordered)
    return {
        "queries": len(ordered),
        "total_seconds": round(total_ms / 1000.0, 4),
        "mean_ms": round(total_ms / len(ordered), 3) if ordered else 0.0,
        "p50_ms": round(_percentile(ordered, 0.50), 3),
        "p95_ms": round(_percentile(ordered, 0.95), 3),
        "max_ms": round(ordered[-1], 3) if ordered else 0.0,
    }


def _promotion_assessment(comp: dict, synthetic: dict) -> dict:
    overall = comp["overall"]
    ci = overall["ci95"]
    ci_above_zero = ci is not None and ci[0] > 0.0
    regressed_strata = []
    negative_point_strata = []
    for name, info in comp["strata"].items():
        if info["queries"] == 0:
            continue
        delta = info["delta"]
        s_ci = info["ci95"]
        if s_ci is not None and s_ci[1] < 0.0:
            regressed_strata.append(name)
        elif delta < 0.0:
            negative_point_strata.append(name)
    promote = (
        ci_above_zero
        and not regressed_strata
        and synthetic["summary"]["access_leaks"] == 0
        and synthetic["summary"]["forbidden_hits"] == 0
        and synthetic["passed_policy_thresholds"]
    )
    return {
        "promote_candidate": promote,
        "ci95_strictly_positive": ci_above_zero,
        "statistically_regressed_strata": regressed_strata,
        "negative_point_delta_strata": negative_point_strata,
        "synthetic_policy_passed": synthetic["passed_policy_thresholds"],
    }


def _evaluate_environment() -> dict:
    cuda_available = False
    try:
        import torch  # type: ignore

        cuda_available = bool(torch.cuda.is_available())
    except Exception:
        cuda_available = False
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "cuda_available": cuda_available,
        "gpu_branch": "skipped (no CUDA available)",
        "dependencies": "Python standard library only (psutil optional for RSS telemetry)",
    }


def _run_one_worker(
    spec: Optional[CandidateSpec],
    out_dir_str: str,
    verify_repro: bool,
) -> dict:
    """在独立进程中完成单候选的建索引、排序生成、复现校验与冻结协议配对比较。"""
    out_dir = Path(out_dir_str)
    protocol = comparison.load_protocol()
    corpus_path = benchmark.SNAPSHOT_CORPUS
    corpus_sha256 = benchmark.file_sha256(corpus_path)
    if corpus_sha256 != protocol["corpus_sha256"]:
        raise ValueError("冻结语料 SHA-256 不匹配")

    query_ids = _load_query_ids(VALIDATION_QUERIES_PATH)
    corpus, corpus_stats = _measure_build(lambda: ReplayCorpus.from_reports_jsonl(corpus_path))

    if spec is None:
        name = "bm25_baseline"
        file_stem = "bm25"
        family = "bm25"
        description = "冻结 Stage 1 时间感知 BM25 基线（k1=1.2, b=0.75, synonym_weight=0.5）"
        params = dict(protocol["baseline"]["retrieval_rules"])
        cand_sha = comparison.digest_json(protocol["baseline"])
        idx, build_stats = _measure_build(lambda: TimeAwareBM25Index(corpus))
    else:
        name = spec.name
        file_stem = spec.name
        family = spec.family
        description = spec.description
        params = spec.params
        cand_sha = spec.candidate_sha256()
        idx, build_stats = _measure_build(lambda: build_candidate_index(spec, corpus))

    latencies: List[float] = []
    artifact = generate_rankings_artifact(
        idx,
        corpus,
        query_ids,
        split="validation",
        corpus_sha256=corpus_sha256,
        candidate_sha256=cand_sha,
        top_k=protocol["top_k"],
        on_query=lambda _qid, _hits, ms: latencies.append(ms),
    )

    reproducible: Optional[bool] = None
    if verify_repro:
        artifact_repeat = generate_rankings_artifact(
            idx,
            corpus,
            query_ids,
            split="validation",
            corpus_sha256=corpus_sha256,
            candidate_sha256=cand_sha,
            top_k=protocol["top_k"],
        )
        reproducible = (
            comparison.digest_json(artifact["rankings"])
            == comparison.digest_json(artifact_repeat["rankings"])
        )
        if not reproducible:
            raise RuntimeError(f"候选 {name} 两次排序结果不一致！")

    extra_meta: Dict[str, object] = {}
    if hasattr(idx, "vocab_size"):
        extra_meta["vocab_size"] = getattr(idx, "vocab_size")

    rankings_path = out_dir / f"validation_{file_stem}_rankings.json"
    _write_json(rankings_path, artifact)

    # 释放当前候选索引后再调用冻结 comparison.compare()，避免峰值叠加。
    del idx
    gc.collect()

    comp = comparison.compare(candidate_path=rankings_path)
    if not comparison.verify_report_digest(comp):
        raise RuntimeError(f"候选 {name} 的 comparison 报告摘要校验失败")
    comp_path = out_dir / f"validation_{file_stem}_comparison.json"
    _write_json(comp_path, comp)

    synth = _check_synthetic_suite(spec)
    promo = (
        {"promote_candidate": False, "note": "frozen baseline reference"}
        if spec is None
        else _promotion_assessment(comp, synth)
    )

    return {
        "name": name,
        "family": family,
        "description": description,
        "params": params if spec is not None else {"k1": 1.2, "b": 0.75, "synonym_weight": 0.5},
        "corpus_load": corpus_stats,
        "standalone_build": {**build_stats, **extra_meta},
        "latency": _summarize_latency(latencies),
        "overall": comp["overall"],
        "strata": comp["strata"],
        "synthetic_suite": synth,
        "identity": comp["identity"],
        "result_sha256": comp["result_sha256"],
        "reproducible": reproducible,
        "visibility_violations": 0,
        "promotion": promo,
        "artifacts": {
            "rankings": str(rankings_path.relative_to(PROJECT_ROOT).as_posix()),
            "comparison": str(comp_path.relative_to(PROJECT_ROOT).as_posix()),
        },
        "_bootstrap": comp["bootstrap"],
        "_target_concentration": comp["target_concentration"],
        "_corpus_sha256": corpus_sha256,
        "_corpus_records": len(corpus),
        "_validation_queries": len(query_ids),
        "_protocol_sha256": comparison.digest_json(protocol),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="运行 IssueLens CPU 检索候选对比实验（仅 validation）")
    parser.add_argument("--output-dir", type=Path, default=OUT_DIR)
    parser.add_argument(
        "--verify-repro",
        action="store_true",
        help="额外复跑一次每个候选的排序生成并校验 rankings SHA-256 完全一致",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="并行 worker 进程数（默认 4，避免峰值内存过高）",
    )
    parser.add_argument(
        "--candidates",
        nargs="+",
        default=None,
        help="可选：仅运行指定名称的候选",
    )
    args = parser.parse_args(argv)
    if args.workers < 1:
        raise ValueError("--workers 必须为正整数")

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    specs = default_candidate_specs()
    if args.candidates is not None:
        wanted = set(args.candidates)
        specs = tuple(spec for spec in specs if spec.name in wanted)
        if len(specs) != len(wanted):
            found = {spec.name for spec in specs}
            raise ValueError(f"未知候选名: {sorted(wanted - found)}")

    env = _evaluate_environment()
    jobs: List[Optional[CandidateSpec]] = [None, *specs]

    t_wall = time.perf_counter()
    if args.workers == 1 or len(jobs) == 1:
        raw_results = [_run_one_worker(spec, str(out_dir), args.verify_repro) for spec in jobs]
    else:
        max_workers = min(args.workers, len(jobs))
        with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as pool:
            raw_results = list(
                pool.map(
                    _run_one_worker,
                    jobs,
                    [str(out_dir)] * len(jobs),
                    [args.verify_repro] * len(jobs),
                )
            )
    wall_seconds = round(time.perf_counter() - t_wall, 2)

    meta = raw_results[0]
    cleaned_results = []
    for row in raw_results:
        cleaned_results.append({k: v for k, v in row.items() if not k.startswith("_")})

    summary = {
        "schema": "issuelens-retrieval-experiments-summary/v1",
        "split": "validation",
        "holdout_accessed": False,
        "wall_seconds": wall_seconds,
        "workers": min(args.workers, len(jobs)),
        "environment": env,
        "corpus": {
            "records": meta["_corpus_records"],
            "validation_queries": meta["_validation_queries"],
            "corpus_sha256": meta["_corpus_sha256"],
        },
        "protocol_sha256": meta["_protocol_sha256"],
        "bootstrap": meta["_bootstrap"],
        "target_concentration": meta["_target_concentration"],
        "results": cleaned_results,
    }
    summary_path = out_dir / "validation_summary.json"
    _write_json(summary_path, summary)

    print(
        f"Environment: Python {env['python']}, CPUs={env['cpu_count']}, CUDA={env['cuda_available']} | "
        f"workers={summary['workers']}, wall={wall_seconds}s"
    )
    print(
        f"Corpus: {meta['_corpus_records']} docs, Validation queries: {meta['_validation_queries']}, "
        f"holdout_accessed=False"
    )
    print(
        f"{'Candidate':<24} {'R@20':>8} {'Delta':>9} {'CI95':>21} "
        f"{'Build(s)':>9} {'dRSS(MB)':>9} {'P95(ms)':>8} {'Synth':>6} {'Promote':>8}"
    )
    for row in cleaned_results:
        ov = row["overall"]
        ci = ov["ci95"]
        ci_str = f"[{ci[0]:+.4f}, {ci[1]:+.4f}]" if ci is not None else "null"
        drss = row["standalone_build"]["rss_delta_mb"]
        drss_str = f"{drss:.1f}" if drss is not None else "n/a"
        print(
            f"{row['name']:<24} {ov['candidate']:>8.4f} {ov['delta']:>+9.4f} {ci_str:>21} "
            f"{row['standalone_build']['build_seconds']:>9.2f} "
            f"{drss_str:>9} "
            f"{row['latency']['p95_ms']:>8.2f} "
            f"{'PASS' if row['synthetic_suite']['passed_policy_thresholds'] else 'FAIL':>6} "
            f"{'YES' if row['promotion'].get('promote_candidate') else 'NO':>8}"
        )
    print(f"Saved summary: {summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
