"""时间感知 CPU 检索候选模块的单元测试。

只使用仓库内固定合成语料与临时目录；不读取真实工单、不访问 holdout、不联网。
"""

from __future__ import annotations

import importlib
import json
import shutil
import sys
import unittest
from pathlib import Path

from issuelens import benchmark, comparison, config, replay
from issuelens.retrieval import TimeAwareBM25Index
from issuelens.retrieval_candidates import (
    TimeAwareBM25FIndex,
    TimeAwareCharNgramTFIDFIndex,
    TimeAwareFusionIndex,
    build_candidate_index,
    default_candidate_specs,
    extract_char_ngrams,
    generate_rankings_artifact,
)
from scripts import run_retrieval_experiments
from tests.test_stage1 import _new_temp_dir


class CharNgramExtractionTest(unittest.TestCase):
    def test_extracts_bounded_ngrams_and_short_words(self) -> None:
        grams = extract_char_ngrams("R-114 a ERR_PROXY_114", ngram_min=3, ngram_max=5)
        self.assertIn("<r-11", grams)
        self.assertIn("-114>", grams)
        self.assertIn("<a>", grams)
        self.assertIn("<err_", grams)
        self.assertIn("114>", grams)
        self.assertEqual(extract_char_ngrams(""), {})

    def test_max_chars_cap_is_deterministic(self) -> None:
        long_text = "alpha beta gamma " * 50
        first = extract_char_ngrams(long_text, max_chars=25)
        second = extract_char_ngrams(long_text + " unique_tail_token", max_chars=25)
        self.assertEqual(first, second)
        self.assertNotIn("<uniq", first)


class CandidateTemporalContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _new_temp_dir("issuelens-cand-temporal")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.base_corpus = replay.ReplayCorpus.from_reports_jsonl(benchmark.DEFAULT_CORPUS)

        lines = [
            json.loads(line)
            for line in benchmark.DEFAULT_CORPUS.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        mutated = []
        for row in lines:
            row = dict(row)
            if row["id"] == "900111":
                row["title"] = "Pinned tabs lost after restart"
                row["body"] = "Pinned tabs are lost when the browser restarts. " * 10
            mutated.append(row)
        # 追加大量极相似未来文档，任何全局 df/avgdl/doc_norm 泄漏都会改变历史查询分数。
        for i in range(15):
            mutated.append(
                {
                    "id": str(901000 + i),
                    "created_utc": "2021-05-02T00:00:00Z",
                    "title": "Pinned tabs lost after restart ZQ_PROBE_991 ERR_PROXY_114",
                    "body": "Pinned tabs vanish restart browser error ERR_PROXY_114 " * 15,
                }
            )
        mutated_path = self.tmp / "reports.jsonl"
        mutated_path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in mutated),
            encoding="utf-8",
        )
        self.mutated_corpus = replay.ReplayCorpus.from_reports_jsonl(mutated_path)

    def _build_all(self, corpus: replay.ReplayCorpus) -> dict:
        bm25 = TimeAwareBM25Index(corpus)
        bm25f = TimeAwareBM25FIndex(corpus, title_weight=2.0, body_weight=1.0, b_title=0.5, b_body=0.75)
        bm25f_qtf = TimeAwareBM25FIndex(corpus, title_weight=2.0, body_weight=1.0, use_query_tf=True)
        char_title = TimeAwareCharNgramTFIDFIndex(corpus, field="title", ngram_min=3, ngram_max=5)
        char_tb = TimeAwareCharNgramTFIDFIndex(corpus, field="title_body", ngram_min=4, ngram_max=5)
        rrf = TimeAwareFusionIndex([(bm25, 1.0), (char_title, 1.0)], mode="rrf", rrf_k=60.0, depth=20)
        norm = TimeAwareFusionIndex(
            [(bm25, 0.65), (char_title, 0.35)], mode="normalized_sum", depth=20
        )
        return {
            "bm25f": bm25f,
            "bm25f_qtf": bm25f_qtf,
            "char_title": char_title,
            "char_tb": char_tb,
            "fusion_rrf": rrf,
            "fusion_norm": norm,
        }

    def test_future_mutations_and_additions_never_change_earlier_scores(self) -> None:
        base_indexes = self._build_all(self.base_corpus)
        mut_indexes = self._build_all(self.mutated_corpus)
        # 900109 早于 900111/901000+，且与 900110 同刻。
        for name in base_indexes:
            with self.subTest(retriever=name):
                base_hits = [
                    (h.id, round(h.score, 9))
                    for h in base_indexes[name].search("900109", top_k=20)
                ]
                mut_hits = [
                    (h.id, round(h.score, 9))
                    for h in mut_indexes[name].search("900109", top_k=20)
                ]
                self.assertEqual(mut_hits, base_hits)
                ids = [doc_id for doc_id, _ in mut_hits]
                self.assertNotIn("900109", ids)
                self.assertNotIn("900110", ids)
                self.assertNotIn("900111", ids)
                for doc_id in ids:
                    self.assertTrue(self.mutated_corpus.is_visible("900109", doc_id))

    def test_timezone_offset_same_time_and_empty_history(self) -> None:
        indexes = self._build_all(self.base_corpus)
        for name, index in indexes.items():
            with self.subTest(retriever=name):
                # 900112 为 +08:00，与 900113 同刻，早于 900114。
                hits = index.search("900112", top_k=20)
                ids = [hit.id for hit in hits]
                for hidden in ("900112", "900113", "900114"):
                    self.assertNotIn(hidden, ids)
                for hit_id in ids:
                    self.assertTrue(self.base_corpus.is_visible("900112", hit_id))
                # 最早时刻无历史候选
                self.assertEqual(index.search("900118", top_k=5), [])

    def test_pool_limit_and_empty_fields_are_safe(self) -> None:
        path = self.tmp / "edge_corpus.jsonl"
        rows = [
            {"id": "1", "created_utc": "2020-01-01T00:00:00Z", "title": "", "body": "only body crash"},
            {"id": "2", "created_utc": "2020-01-02T00:00:00Z", "title": "only title crash", "body": ""},
            {"id": "3", "created_utc": "2020-01-03T00:00:00Z", "title": "", "body": ""},
            {"id": "4", "created_utc": "2020-01-04T00:00:00Z", "title": "crash", "body": "crash"},
        ]
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        corpus = replay.ReplayCorpus.from_reports_jsonl(path)
        for name, index in self._build_all(corpus).items():
            with self.subTest(retriever=name):
                self.assertEqual(index.search("4", top_k=5, pool_limit=0), [])
                limited = [h.id for h in index.search("4", top_k=5, pool_limit=1)]
                self.assertTrue(set(limited).issubset({"1"}))

    def test_all_default_specs_have_zero_leaks_on_synthetic_suite(self) -> None:
        cases = benchmark.load_cases(benchmark.DEFAULT_SUITE, self.base_corpus)
        for spec in default_candidate_specs():
            with self.subTest(candidate=spec.name):
                index = build_candidate_index(spec, self.base_corpus)
                self.assertEqual(spec.candidate_sha256(), spec.candidate_sha256())
                for case in cases:
                    hits = index.search(case.query_id, top_k=case.top_k)
                    returned_ids = [h.id for h in hits]
                    self.assertEqual(len(returned_ids), len(set(returned_ids)))
                    for doc_id in returned_ids:
                        self.assertTrue(self.base_corpus.is_visible(case.query_id, doc_id))
                    for forbidden in case.forbidden_ids:
                        self.assertNotIn(forbidden, returned_ids)
                    if case.expect_empty:
                        self.assertEqual(returned_ids, [])

    def test_candidates_are_deterministic_and_do_not_import_labels(self) -> None:
        sys.modules.pop("issuelens.labels", None)
        import issuelens.retrieval_candidates as rc

        importlib.reload(rc)
        self.assertNotIn("issuelens.labels", sys.modules)

        spec = default_candidate_specs()[0]
        idx = rc.build_candidate_index(spec, self.base_corpus)
        qids = ["900101", "900104", "900109", "900118"]
        first = rc.generate_rankings_artifact(
            idx,
            self.base_corpus,
            qids,
            split="validation",
            corpus_sha256="a" * 64,
            candidate_sha256=spec.candidate_sha256(),
            top_k=5,
        )
        second = rc.generate_rankings_artifact(
            idx,
            self.base_corpus,
            qids,
            split="validation",
            corpus_sha256="a" * 64,
            candidate_sha256=spec.candidate_sha256(),
            top_k=5,
        )
        self.assertEqual(first, second)
        self.assertEqual(comparison.digest_json(first), comparison.digest_json(second))

    def test_runner_rejects_holdout_query_file(self) -> None:
        with self.assertRaisesRegex(ValueError, "holdout"):
            run_retrieval_experiments._load_query_ids(Path("data/processed/queries/holdout.jsonl"))

    def test_parameter_validation(self) -> None:
        with self.assertRaises(ValueError):
            TimeAwareBM25FIndex(self.base_corpus, title_weight=0.0, body_weight=0.0)
        with self.assertRaises(ValueError):
            TimeAwareBM25FIndex(self.base_corpus, b_title=1.5)
        with self.assertRaises(ValueError):
            TimeAwareCharNgramTFIDFIndex(self.base_corpus, field="invalid")
        with self.assertRaises(ValueError):
            TimeAwareFusionIndex([], mode="rrf")
        with self.assertRaises(ValueError):
            TimeAwareFusionIndex([(TimeAwareBM25Index(self.base_corpus), 1.0)], mode="bad")


if __name__ == "__main__":
    unittest.main()
