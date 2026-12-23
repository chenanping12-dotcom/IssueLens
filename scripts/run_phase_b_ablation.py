"""Phase B 后续消融与跨时间窗口（train 2020-2022）稳健性复核脚本。

说明：本脚本严格区分于 Phase A 预注册 8 候选；仅用于：
1. 在独立时间窗口 train（1,074 条查询）验证 Phase A 的两大发现并非 2023 validation 偶然波动；
2. 隔离「查询侧次线性 TF」效应（bm25f_t1_qtf）并测试无调参的强双路等权融合
   （bm25f_t2_qtf + char_tfidf_tb 的 equal normalized_sum 与 equal RRF）。
绝不访问 holdout。
"""

from __future__ import annotations

import concurrent.futures
import gc
import json
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

from issuelens import benchmark, comparison, config, labels, replay
from issuelens.pipeline import id_sort_key
from issuelens.retrieval import TimeAwareBM25Index
from issuelens.retrieval_candidates import (
    CandidateSpec,
    TimeAwareBM25FIndex,
    TimeAwareCharNgramTFIDFIndex,
    TimeAwareFusionIndex,
    build_candidate_index,
    generate_rankings_artifact,
)
from scripts.run_retrieval_experiments import (
    OUT_DIR,
    VALIDATION_QUERIES_PATH,
    _check_synthetic_suite,
    _load_query_ids,
    _measure_build,
    _promotion_assessment,
    _summarize_latency,
    _write_json,
)


def phase_b_specs() -> List[CandidateSpec]:
    return [
        CandidateSpec(
            name="bm25f_t1_qtf",
            family="bm25f",
            description="等权双字段 BM25F + 次线性查询词频（隔离 query TF 效应，w_t=1.0, w_b=1.0, b=0.75）",
            params={
                "k1": 1.2,
                "title_weight": 1.0,
                "body_weight": 1.0,
                "b_title": 0.75,
                "b_body": 0.75,
                "use_synonyms": True,
                "use_query_tf": True,
            },
        ),
        CandidateSpec(
            name="qtf_char_tb_norm_50",
            family="fusion_norm",
            description="BM25F(t2,qtf) 与 char_tfidf_tb(4-5g) 等权查询内归一化融合（w=0.5/0.5, depth=100）",
            params={
                "mode": "normalized_sum",
                "depth": 100,
                "bm25f": {
                    "k1": 1.2,
                    "title_weight": 2.0,
                    "body_weight": 1.0,
                    "b_title": 0.5,
                    "b_body": 0.75,
                    "use_synonyms": True,
                    "use_query_tf": True,
                },
                "bm25f_weight": 0.5,
                "char_weight": 0.5,
                "char_field": "title_body",
                "ngram_min": 4,
                "ngram_max": 5,
                "max_chars": 1500,
                "max_df_ratio": 0.85,
            },
        ),
        CandidateSpec(
            name="qtf_char_tb_rrf_eq",
            family="fusion_rrf",
            description="BM25F(t2,qtf) 与 char_tfidf_tb(4-5g) 等权 RRF 融合（k=60, w=1.0/1.0, depth=100）",
            params={
                "mode": "rrf",
                "rrf_k": 60.0,
                "depth": 100,
                "bm25f": {
                    "k1": 1.2,
                    "title_weight": 2.0,
                    "body_weight": 1.0,
                    "b_title": 0.5,
                    "b_body": 0.75,
                    "use_synonyms": True,
                    "use_query_tf": True,
                },
                "bm25f_weight": 1.0,
                "char_weight": 1.0,
                "char_field": "title_body",
                "ngram_min": 4,
                "ngram_max": 5,
                "max_chars": 1500,
                "max_df_ratio": 0.85,
            },
        ),
    ]


def _run_validation_ablation(spec: CandidateSpec) -> dict:
    protocol = comparison.load_protocol()
    corpus_path = benchmark.SNAPSHOT_CORPUS
    corpus_sha256 = benchmark.file_sha256(corpus_path)
    query_ids = _load_query_ids(VALIDATION_QUERIES_PATH)
    corpus = replay.ReplayCorpus.from_reports_jsonl(corpus_path)

    idx, build_stats = _measure_build(lambda: build_candidate_index(spec, corpus))
    latencies: List[float] = []
    cand_sha = spec.candidate_sha256()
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
    rankings_path = OUT_DIR / f"validation_{spec.name}_rankings.json"
    _write_json(rankings_path, artifact)

    del idx
    gc.collect()

    comp = comparison.compare(candidate_path=rankings_path)
    if not comparison.verify_report_digest(comp):
        raise RuntimeError(f"{spec.name} comparison 摘要校验失败")
    comp_path = OUT_DIR / f"validation_{spec.name}_comparison.json"
    _write_json(comp_path, comp)

    synth = _check_synthetic_suite(spec)
    promo = _promotion_assessment(comp, synth)
    return {
        "name": spec.name,
        "family": spec.family,
        "description": spec.description,
        "params": spec.params,
        "standalone_build": build_stats,
        "latency": _summarize_latency(latencies),
        "overall": comp["overall"],
        "strata": comp["strata"],
        "synthetic_suite": synth,
        "identity": comp["identity"],
        "result_sha256": comp["result_sha256"],
        "visibility_violations": 0,
        "promotion": promo,
        "artifacts": {
            "rankings": str(rankings_path.relative_to(config.PROJECT_ROOT).as_posix()),
            "comparison": str(comp_path.relative_to(config.PROJECT_ROOT).as_posix()),
        },
    }


def _run_train_check(mode: str) -> dict:
    """在独立时间窗口 train（2020-2022）计算 macro Recall@20 与可见性零泄漏。"""
    corpus = replay.ReplayCorpus.from_reports_jsonl(benchmark.SNAPSHOT_CORPUS)
    qrels = labels.load_split_qrels(benchmark.SNAPSHOT_QRELS, "train")
    qids = sorted(qrels.keys(), key=id_sort_key)

    def _build():
        if mode == "bm25":
            return TimeAwareBM25Index(corpus)
        if mode == "bm25f_t1_qtf":
            return TimeAwareBM25FIndex(
                corpus, title_weight=1.0, body_weight=1.0, b_title=0.75, b_body=0.75, use_query_tf=True
            )
        if mode == "bm25f_t2_qtf":
            return TimeAwareBM25FIndex(
                corpus, title_weight=2.0, body_weight=1.0, b_title=0.5, b_body=0.75, use_query_tf=True
            )
        if mode == "char_tfidf_tb":
            return TimeAwareCharNgramTFIDFIndex(
                corpus, field="title_body", ngram_min=4, ngram_max=5, max_chars=1500, max_df_ratio=0.85
            )
        if mode == "qtf_char_tb_norm_50":
            bf = TimeAwareBM25FIndex(
                corpus, title_weight=2.0, body_weight=1.0, b_title=0.5, b_body=0.75, use_query_tf=True
            )
            ct = TimeAwareCharNgramTFIDFIndex(
                corpus, field="title_body", ngram_min=4, ngram_max=5, max_chars=1500, max_df_ratio=0.85
            )
            return TimeAwareFusionIndex([(bf, 0.5), (ct, 0.5)], mode="normalized_sum", depth=100)
        raise ValueError(mode)

    idx, build_stats = _measure_build(_build)
    t0 = time.perf_counter()
    scores: Dict[str, float] = {}
    leaks = 0
    for qid in qids:
        hits = idx.search(qid, top_k=20)
        ranked = [h.id for h in hits]
        for tid in ranked:
            if not corpus.is_visible(qid, tid):
                leaks += 1
        scores[qid] = benchmark.query_recall(set(qrels[qid]["direct_target_ids"]), ranked)
    query_s = round(time.perf_counter() - t0, 2)
    return {
        "mode": mode,
        "split": "train",
        "queries": len(qids),
        "macro_recall_at_20": round(sum(scores.values()) / len(qids), 6),
        "build_seconds": build_stats["build_seconds"],
        "query_seconds": query_s,
        "rss_delta_mb": build_stats["rss_delta_mb"],
        "visibility_violations": leaks,
        "per_query": scores,
    }


def main() -> int:
    t_wall = time.perf_counter()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    specs = phase_b_specs()
    train_modes = ["bm25", "bm25f_t1_qtf", "bm25f_t2_qtf", "char_tfidf_tb", "qtf_char_tb_norm_50"]

    with concurrent.futures.ProcessPoolExecutor(max_workers=4) as pool:
        val_futures = [pool.submit(_run_validation_ablation, spec) for spec in specs]
        train_futures = [pool.submit(_run_train_check, m) for m in train_modes]
        val_results = [f.result() for f in val_futures]
        train_raw = [f.result() for f in train_futures]

    base_train = next(r for r in train_raw if r["mode"] == "bm25")["per_query"]
    train_summary = []
    for r in train_raw:
        pairs = [(base_train[q], r["per_query"][q]) for q in sorted(base_train, key=id_sort_key)]
        bs = comparison.paired_bootstrap(pairs, samples=10000, seed=20261222)
        train_summary.append({k: v for k, v in r.items() if k != "per_query"} | {"paired_vs_bm25": bs})

    payload = {
        "schema": "issuelens-phase-b-ablation/v1",
        "note": "Post-hoc follow-up ablation to isolate query TF, fuse strong orthogonal legs, and check out-of-window train generalization (no holdout accessed).",
        "holdout_accessed": False,
        "wall_seconds": round(time.perf_counter() - t_wall, 2),
        "validation_ablations": val_results,
        "train_sanity_check": train_summary,
    }
    out_path = OUT_DIR / "phase_b_summary.json"
    _write_json(out_path, payload)

    print("=== Phase B Validation Ablations (paired vs frozen BM25) ===")
    print(f"{'Candidate':<24} {'R@20':>8} {'Delta':>9} {'CI95':>21} {'Build(s)':>9} {'dRSS(MB)':>9} {'P95(ms)':>8} {'Synth':>6} {'Promote':>8}")
    for row in val_results:
        ov = row["overall"]
        ci = ov["ci95"]
        ci_str = f"[{ci[0]:+.4f}, {ci[1]:+.4f}]" if ci is not None else "null"
        drss = row["standalone_build"]["rss_delta_mb"]
        print(
            f"{row['name']:<24} {ov['candidate']:>8.4f} {ov['delta']:>+9.4f} {ci_str:>21} "
            f"{row['standalone_build']['build_seconds']:>9.2f} "
            f"{drss:>9.1f} "
            f"{row['latency']['p95_ms']:>8.2f} "
            f"{'PASS' if row['synthetic_suite']['passed_policy_thresholds'] else 'FAIL':>6} "
            f"{'YES' if row['promotion'].get('promote_candidate') else 'NO':>8}"
        )

    print("\n=== Out-of-Window Train Split Check (2020-2022, n=1074) ===")
    print(f"{'Mode':<24} {'R@20':>8} {'Delta':>9} {'CI95':>21} {'Build(s)':>9} {'Query(s)':>9} {'Leaks':>6}")
    for r in train_summary:
        bs = r["paired_vs_bm25"]
        ci = bs["ci95"]
        print(
            f"{r['mode']:<24} {r['macro_recall_at_20']:>8.4f} {bs['delta']:>+9.4f} "
            f"[{ci[0]:+.4f}, {ci[1]:+.4f}] {r['build_seconds']:>9.2f} {r['query_seconds']:>9.2f} {r['visibility_violations']:>6}"
        )
    print(f"Saved: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
