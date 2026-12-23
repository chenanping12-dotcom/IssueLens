"""检索基准、发布门禁与查询 API 的聚焦测试。

只使用仓库内固定合成语料、临时目录与本地处理产物；不读取真实工单正文，
不联网，不打印任何工单原文。真实快照的分区基线由命令行另行执行。
"""

from __future__ import annotations

import contextlib
import copy
import importlib
import io
import json
import shutil
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from issuelens import api, benchmark, config, gate, replay
from issuelens.__main__ import main as cli_main
from issuelens.build import export_data
from issuelens.pipeline import run_pipeline
from issuelens.retrieval import TimeAwareBM25Index, query_terms, tokenize
from tests.test_stage1 import _assoc, _new_temp_dir, _report


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(argv)
    return code, out.getvalue(), err.getvalue()


class BenchmarkFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.corpus = replay.ReplayCorpus.from_reports_jsonl(benchmark.DEFAULT_CORPUS)
        cls.cases = benchmark.load_cases(benchmark.DEFAULT_SUITE, cls.corpus)
        cls.policy = gate.load_policy()

    def test_suite_covers_all_required_categories(self) -> None:
        counts = {}
        for case in self.cases:
            counts[case.category] = counts.get(case.category, 0) + 1
        self.assertEqual(set(counts), set(benchmark.SUITE_CATEGORIES))
        self.assertEqual(set(counts), set(self.policy["require_categories"]))
        for category, minimum in self.policy["min_cases"].items():
            self.assertGreaterEqual(counts.get(category, 0), minimum, category)
        multi = [case for case in self.cases if case.category == "multi_evidence"]
        self.assertTrue(multi)
        self.assertTrue(any(len(case.expected_ids) >= 2 for case in multi))
        access = [case for case in self.cases if case.category == "access_boundary"]
        self.assertTrue(any(case.expect_empty for case in access))
        self.assertTrue(all(case.forbidden_ids for case in access))
        pool = [case for case in self.cases if case.category == "pool_regression"]
        self.assertEqual(len(pool), 2)

    def test_fixture_targets_respect_visibility_contract(self) -> None:
        for case in self.cases:
            self.assertTrue(case.expected_ids or case.expect_empty)
            for target in case.expected_ids:
                self.assertTrue(self.corpus.is_visible(case.query_id, target))
            for target in case.forbidden_ids:
                self.assertFalse(self.corpus.is_visible(case.query_id, target))
        # 同一时刻的报告（含时区偏移折算后同刻）与未来报告都不可见。
        visible_before = set(self.corpus.candidate_ids("900112"))
        self.assertEqual(len(visible_before), 27)
        for hidden in ("900112", "900113", "900114"):
            self.assertNotIn(hidden, visible_before)
        self.assertIn("900109", visible_before)
        self.assertEqual(self.corpus.candidate_count("900109"), 24)
        for hidden in ("900109", "900110", "900111"):
            self.assertNotIn(hidden, set(self.corpus.candidate_ids("900109")))
        self.assertEqual(self.corpus.candidate_count("900118"), 0)

    def test_suite_rejects_invalid_fixtures(self) -> None:
        tmp = _new_temp_dir("issuelens-suite")
        try:
            bad_cases = [
                {"case_id": "x", "category": "rule_id", "query_id": "900001", "expected_ids": ["900002"], "top_k": 5},
                {"case_id": "x", "category": "unknown", "query_id": "900104", "expected_ids": ["900003"], "top_k": 5},
                {"case_id": "y", "category": "access_boundary", "query_id": "900109",
                 "expected_ids": ["900002"], "top_k": 5, "forbidden_ids": ["900002"]},
                {"case_id": "z", "category": "rule_id", "query_id": "900104", "expected_ids": ["900003"], "top_k": 3},
            ]
            for index, row in enumerate(bad_cases):
                path = tmp / f"bad-{index}.jsonl"
                path.write_text(json.dumps(row) + "\n", encoding="utf-8")
                with self.subTest(row=row), self.assertRaises(benchmark.BenchmarkFixtureError):
                    benchmark.load_cases(path, self.corpus)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_rule_ids_and_versions_are_tokenized_whole(self) -> None:
        self.assertIn("r-114", tokenize("rule R-114 blocks traffic"))
        self.assertIn("r-1140", tokenize("rule R-1140 misses subdomains"))
        self.assertNotIn("r-114", tokenize("rule R-1140 misses subdomains"))
        self.assertIn("err_proxy_114", tokenize("fails with ERR_PROXY_114"))
        self.assertIn("123.0.4", tokenize("version 123.0.4 regression"))
        self.assertIn("high-dpi", tokenize("high-dpi screen"))
        self.assertIn("high", tokenize("high-dpi screen"))
        self.assertIn("dpi", tokenize("high-dpi screen"))

    def test_synonyms_expand_queries_with_lower_weight(self) -> None:
        terms = query_terms("pinned tabs vanished after reopening browser")
        self.assertEqual(terms.get("pin"), 1.0)
        self.assertIn("lost", terms)
        self.assertIn("disappear", terms)
        self.assertIn("restart", terms)
        self.assertLess(terms["lost"], 1.0)
        sound = query_terms("sound stops")
        self.assertIn("audio", sound)
        # 索引侧不做同义扩展，只有查询侧扩展。
        self.assertEqual(tokenize("sound stops"), ["sound", "stop"])


class BenchmarkEvaluationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.policy = gate.load_policy()
        cls.reference = benchmark.run_benchmark()
        cls.shrunk = benchmark.run_benchmark(variant="shrunk_pool")

    def test_reference_meets_policy_and_covers_every_category(self) -> None:
        summary = self.reference["summary"]
        self.assertEqual(summary["cases"], 13)
        self.assertEqual(summary["expected_targets"], 14)
        self.assertEqual(summary["recall_at_5"], 1.0)
        self.assertEqual(summary["hit_at_5"], 1.0)
        self.assertGreaterEqual(summary["mrr_at_5"], self.policy["overall"]["mrr_at_5"])
        self.assertEqual(summary["access_leaks"], 0)
        self.assertEqual(summary["forbidden_hits"], 0)
        self.assertEqual(summary["empty_result_violations"], 0)
        self.assertEqual(
            self.reference["invariants"]["categories_present"],
            sorted(benchmark.SUITE_CATEGORIES),
        )
        for category in benchmark.SUITE_CATEGORIES:
            observed = self.reference["categories"][category]
            self.assertGreaterEqual(observed["cases"], self.policy["min_cases"][category])
            self.assertEqual(observed["recall_at_5"], 1.0, category)
            self.assertEqual(observed["hit_at_5"], 1.0, category)
            self.assertGreaterEqual(
                observed["mrr_at_5"], self.policy["categories"][category]["mrr_at_5"], category
            )

    def test_rule_id_and_paraphrase_cases_rank_expected_first(self) -> None:
        cases = {item["case_id"]: item for item in self.reference["cases"]}
        for case_id, item in cases.items():
            if item["category"] in ("rule_id", "paraphrase"):
                with self.subTest(case_id=case_id):
                    self.assertEqual(item["returned"][0]["id"], item["expected_ids"][0])
                    self.assertEqual(item["mrr_at_5"], 1.0)

    def test_multi_evidence_returns_every_labeled_target(self) -> None:
        cases = [item for item in self.reference["cases"] if item["category"] == "multi_evidence"]
        self.assertEqual(len(cases), 2)
        for item in cases:
            with self.subTest(case_id=item["case_id"]):
                top_ids = [hit["id"] for hit in item["returned"]]
                self.assertEqual(len(item["expected_ids"]), 2)
                for target in item["expected_ids"]:
                    self.assertIn(target, top_ids)
                    self.assertTrue(any(hit["id"] == target and hit["rank"] <= 5 for hit in item["returned"]))

    def test_access_boundary_never_leaks_self_same_time_or_future(self) -> None:
        cases = {item["case_id"]: item for item in self.reference["cases"]}
        for case in benchmark.load_cases(benchmark.DEFAULT_SUITE, replay.ReplayCorpus.from_reports_jsonl(benchmark.DEFAULT_CORPUS)):
            if case.category != "access_boundary":
                continue
            item = cases[case.case_id]
            returned_ids = [hit["id"] for hit in item["returned"]]
            with self.subTest(case_id=case.case_id):
                self.assertEqual(item["leaks"], [])
                self.assertEqual(item["forbidden_hits"], [])
                for forbidden in case.forbidden_ids:
                    self.assertNotIn(forbidden, returned_ids)
        self.assertEqual(self.reference["cases"][10]["returned"], [])
        self.assertEqual(self.reference["cases"][10]["empty_ok"], True)

    def test_candidate_pool_shrink_regression_is_reproducible(self) -> None:
        reference_cases = {item["case_id"]: item for item in self.reference["cases"]}
        shrunk_cases = {item["case_id"]: item for item in self.shrunk["cases"]}
        for case_id in ("pool-newest-visible-target", "pool-newest-visible-followup"):
            with self.subTest(case_id=case_id):
                self.assertEqual(reference_cases[case_id]["expected_ids"], ["900016"])
                self.assertIn("900016", [hit["id"] for hit in reference_cases[case_id]["returned"]])
                self.assertNotIn("900016", [hit["id"] for hit in shrunk_cases[case_id]["returned"]])
                self.assertEqual(shrunk_cases[case_id]["matched_ids"], [])
        self.assertEqual(self.shrunk["variant"], "shrunk_pool")
        self.assertEqual(self.shrunk["pool_limit"], benchmark.VARIANTS["shrunk_pool"])
        self.assertLess(self.shrunk["summary"]["recall_at_5"], 0.5)
        self.assertEqual(self.shrunk["categories"]["pool_regression"]["recall_at_5"], 0.0)

    def test_report_is_deterministic_and_has_no_timestamps(self) -> None:
        again = benchmark.run_benchmark()
        self.assertEqual(again, self.reference)
        self.assertEqual(
            json.dumps(again, ensure_ascii=False, sort_keys=True),
            json.dumps(self.reference, ensure_ascii=False, sort_keys=True),
        )
        self.assertEqual(len(self.reference["result_digest"]), 64)
        self.assertNotIn("generated_at", self.reference)
        self.assertNotIn("timestamp", self.reference)

    def test_real_snapshot_harness_on_exported_synthetic_data(self) -> None:
        root = _new_temp_dir("issuelens-real-eval")
        try:
            reports = [
                _report("1", "2020-01-01T00:00:00Z", summary="Pinned tabs lost", description="Pinned tabs vanish after restart."),
                _report("2", "2020-02-01T00:00:00Z", summary="Pinned tabs gone", description="Pinned tabs lost on browser restart."),
                _report("3", "2021-01-01T00:00:00Z", resolved="2021-02-01T00:00:00Z",
                        resolution="DUPLICATE", summary="Pinned tabs lost again",
                        description="Pinned tabs vanish after restart."),
                _report("4", "2021-01-02T00:00:00Z", resolved="2021-02-02T00:00:00Z",
                        resolution="DUPLICATE", summary="Other", description="Unrelated session cookie issue."),
            ]
            result = run_pipeline(reports, [_assoc("3", "1, 2"), _assoc("4", "1")])
            export_data(root, result)
            real = benchmark.evaluate_real_snapshot(
                root / "data/processed/reports.jsonl",
                root / "data/private/qrels",
                split="train",
            )
            observed = real["splits"]["train"]
            self.assertEqual(observed["queries"], 2)
            self.assertEqual(observed["targets"], 3)
            self.assertEqual(observed["multi_target_queries"], 1)
            self.assertEqual(observed["visibility_violations"], 0)
            self.assertGreater(observed["recall_at_5"], 0.0)
            self.assertLessEqual(observed["recall_at_20"], 1.0)
            self.assertNotIn("related", real)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class GateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.policy = gate.load_policy()
        cls.reference = benchmark.run_benchmark()
        cls.shrunk = benchmark.run_benchmark(variant="shrunk_pool")

    def test_reference_report_passes_gate(self) -> None:
        result = gate.evaluate_gate(self.reference, self.policy)
        self.assertTrue(result["passed"], result["failed_checks"])
        self.assertEqual(result["failed_checks"], [])
        self.assertTrue(all(item["passed"] for item in result["checks"]))

    def test_shrunk_pool_report_is_blocked_with_specific_metric_failures(self) -> None:
        result = gate.evaluate_gate(self.shrunk, self.policy)
        self.assertFalse(result["passed"])
        self.assertIn("overall.recall_at_5", result["failed_checks"])
        self.assertIn("category.pool_regression.recall_at_5", result["failed_checks"])
        self.assertIn("category.rule_id.recall_at_5", result["failed_checks"])
        self.assertEqual(result["variant"], "shrunk_pool")

    def test_selftest_proves_release_passes_and_probe_is_blocked(self) -> None:
        result = gate.run_gate_selftest()
        self.assertTrue(result["passed"])
        self.assertTrue(result["release"]["passed"])
        probe = result["regression_probe"]
        self.assertTrue(probe["blocked"])
        self.assertTrue(probe["blocked_by_pool_regression"])
        self.assertFalse(probe["gate"]["passed"])
        self.assertEqual(len(result["policy_sha256"]), 64)

    def test_tampered_fixture_hashes_are_blocked(self) -> None:
        # 回归：只改报告中的夹具哈希，不改用例与指标，门禁也必须失败。
        tampered = copy.deepcopy(self.reference)
        tampered["fixtures"]["corpus_sha256"] = "0" * 64
        tampered["fixtures"]["suite_sha256"] = "f" * 64
        result = gate.evaluate_gate(tampered, self.policy)
        self.assertFalse(result["passed"])
        self.assertIn("fixtures.corpus_sha256", result["failed_checks"])
        self.assertIn("fixtures.suite_sha256", result["failed_checks"])
        for key, check_name in (
            ("corpus_sha256", "fixtures.corpus_sha256"),
            ("suite_sha256", "fixtures.suite_sha256"),
        ):
            single = copy.deepcopy(self.reference)
            single["fixtures"][key] = "1" * 64
            with self.subTest(field=key):
                single_result = gate.evaluate_gate(single, self.policy)
                self.assertFalse(single_result["passed"])
                self.assertIn(check_name, single_result["failed_checks"])
        tmp = _new_temp_dir("issuelens-fixture-tamper")
        try:
            path = tmp / "tampered.json"
            path.write_text(json.dumps(tampered), encoding="utf-8")
            code, stdout, _stderr = _run_cli(["gate", "--report", str(path)])
            self.assertEqual(code, 1)
            payload = json.loads(stdout)
            self.assertFalse(payload["passed"])
            self.assertIn("fixtures.corpus_sha256", payload["gate"]["failed_checks"])
            self.assertIn("fixtures.suite_sha256", payload["gate"]["failed_checks"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fixture_hash_check_fails_closed_and_binds_custom_dir(self) -> None:
        tmp = _new_temp_dir("issuelens-fixtures-dir")
        try:
            missing = gate.evaluate_gate(self.reference, self.policy, fixtures_dir=tmp / "missing")
            self.assertFalse(missing["passed"])
            self.assertIn("fixtures.corpus_sha256", missing["failed_checks"])
            self.assertIn("fixtures.suite_sha256", missing["failed_checks"])
            (tmp / "corpus.jsonl").write_bytes(benchmark.DEFAULT_CORPUS.read_bytes() + b"\n")
            shutil.copyfile(benchmark.DEFAULT_SUITE, tmp / "suite.jsonl")
            custom_report = benchmark.run_benchmark(fixtures_dir=tmp)
            self.assertTrue(gate.evaluate_gate(custom_report, self.policy, fixtures_dir=tmp)["passed"])
            mismatch = gate.evaluate_gate(custom_report, self.policy)
            self.assertFalse(mismatch["passed"])
            self.assertIn("fixtures.corpus_sha256", mismatch["failed_checks"])
            self.assertTrue(gate.run_gate(fixtures_dir=tmp)["gate"]["passed"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_tampered_case_visibility_is_blocked(self) -> None:
        # 回归：保留真实 fixture 哈希，把 access 用例的非目标候选换成未来报告 900111，
        # 清空 leaks 并重算指标/摘要/摘要哈希；报告自洽，但旧门禁会错误放行。
        tampered = copy.deepcopy(self.reference)
        access_case = next(
            item for item in tampered["cases"] if item["case_id"] == "access-same-time-and-future"
        )
        target_ids = set(access_case["expected_ids"])
        replaced = False
        for item in access_case["returned"]:
            if item["id"] not in target_ids:
                item["id"] = "900111"
                replaced = True
                break
        self.assertTrue(replaced, "access 用例应至少含一个非目标候选")
        access_case["leaks"] = []
        access_case["forbidden_hits"] = []
        cases = tampered["cases"]
        top_ids = {item["id"] for item in access_case["returned"][: benchmark.EVAL_K]}
        access_case["matched_ids"] = [
            target for target in access_case["expected_ids"] if target in top_ids
        ]
        tampered["summary"] = benchmark.aggregate_cases(cases)
        tampered["categories"] = {
            category: benchmark.aggregate_cases(
                [item for item in cases if item["category"] == category]
            )
            for category in sorted({item["category"] for item in cases})
        }
        tampered["invariants"] = {
            "suite_valid": True,
            "categories_present": sorted(tampered["categories"]),
            "access_leaks": tampered["summary"]["access_leaks"],
            "forbidden_hits": tampered["summary"]["forbidden_hits"],
            "empty_result_violations": tampered["summary"]["empty_result_violations"],
        }
        tampered["result_digest"] = benchmark.result_digest(cases)
        self.assertEqual(tampered["fixtures"], self.reference["fixtures"])
        result = gate.evaluate_gate(tampered, self.policy)
        self.assertFalse(result["passed"])
        self.assertIn("report.fixture_cases", result["failed_checks"])
        self.assertIn("report.reproduced", result["failed_checks"])
        fixture_check = next(
            item for item in result["checks"] if item["name"] == "report.fixture_cases"
        )
        self.assertIn("access-same-time-and-future", fixture_check["actual"])
        self.assertIn("900111", fixture_check["actual"])
        tmp = _new_temp_dir("issuelens-case-visibility")
        try:
            path = tmp / "tampered-case.json"
            path.write_text(json.dumps(tampered), encoding="utf-8")
            code, stdout, _stderr = _run_cli(["gate", "--report", str(path)])
            self.assertEqual(code, 1)
            payload = json.loads(stdout)
            self.assertFalse(payload["passed"])
            self.assertIn("report.fixture_cases", payload["gate"]["failed_checks"])
            self.assertIn("report.reproduced", payload["gate"]["failed_checks"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_forged_real_metrics_are_blocked(self) -> None:
        # 回归：正常合成报告手工添加 train/validation/holdout 全 1.0 且零违例的
        # real.splits，report 模式与 CLI gate --report 都必须拒绝。
        def forged_split() -> dict:
            return {
                "queries": 999,
                "targets": 999,
                "multi_target_queries": 0,
                "candidate_positions": 999999,
                "recall_at_5": 1.0,
                "recall_at_20": 1.0,
                "hit_at_5": 1.0,
                "mrr_at_5": 1.0,
                "visibility_violations": 0,
            }

        forged_real = {
            "corpus": "data/processed/reports.jsonl",
            "corpus_sha256": "a" * 64,
            "qrels_sha256": {
                "train": "b" * 64,
                "validation": "c" * 64,
                "holdout": "d" * 64,
            },
            "top_k": 20,
            "metric_scope": "direct_target_ids only; related_ids not used; aggregate only",
            "splits": {name: forged_split() for name in ("train", "validation", "holdout")},
        }
        tampered = copy.deepcopy(self.reference)
        tampered["real"] = forged_real
        result = gate.evaluate_gate(tampered, self.policy)
        self.assertFalse(result["passed"])
        self.assertIn("real.verified", result["failed_checks"])
        verified = next(item for item in result["checks"] if item["name"] == "real.verified")
        self.assertFalse(verified["passed"])
        # 即使只带旧门禁读取的 splits 字段也必须失败关闭。
        minimal = copy.deepcopy(self.reference)
        minimal["real"] = {"splits": forged_real["splits"]}
        self.assertFalse(gate.evaluate_gate(minimal, self.policy)["passed"])
        tmp = _new_temp_dir("issuelens-real-forged")
        try:
            path = tmp / "forged-real.json"
            path.write_text(json.dumps(tampered), encoding="utf-8")
            code, stdout, _stderr = _run_cli(["gate", "--report", str(path)])
            self.assertEqual(code, 1)
            payload = json.loads(stdout)
            self.assertFalse(payload["passed"])
            self.assertIn("real.verified", payload["gate"]["failed_checks"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_real_section_requires_local_snapshot_recomputation(self) -> None:
        tmp = _new_temp_dir("issuelens-real-gate")
        try:
            reports = [
                _report("1", "2020-01-01T00:00:00Z", summary="Pinned tabs lost",
                        description="Pinned tabs vanish after restart."),
                _report("2", "2020-02-01T00:00:00Z", summary="Pinned tabs gone",
                        description="Pinned tabs lost on browser restart."),
                _report("3", "2021-01-01T00:00:00Z", resolved="2021-02-01T00:00:00Z",
                        resolution="DUPLICATE", summary="Pinned tabs lost again",
                        description="Pinned tabs vanish after restart."),
                _report("4", "2021-01-02T00:00:00Z", resolved="2021-02-02T00:00:00Z",
                        resolution="DUPLICATE", summary="Other",
                        description="Unrelated session cookie issue."),
            ]
            result = run_pipeline(reports, [_assoc("3", "1, 2"), _assoc("4", "1")])
            export_data(tmp, result)
            corpus_path = tmp / "data/processed/reports.jsonl"
            qrels_dir = tmp / "data/private/qrels"
            report = benchmark.run_benchmark(
                real=True,
                real_split="train",
                snapshot_corpus=corpus_path,
                snapshot_qrels=qrels_dir,
            )
            real = report["real"]
            self.assertEqual(real["corpus_sha256"], benchmark.file_sha256(corpus_path))
            self.assertEqual(
                real["qrels_sha256"],
                {"train": benchmark.file_sha256(qrels_dir / "train.jsonl")},
            )
            verified = gate.evaluate_gate(
                report,
                self.policy,
                snapshot_corpus=corpus_path,
                snapshot_qrels=qrels_dir,
            )
            self.assertTrue(verified["passed"], verified["failed_checks"])
            wrong_source = gate.evaluate_gate(report, self.policy)
            self.assertFalse(wrong_source["passed"])
            self.assertIn("real.verified", wrong_source["failed_checks"])
            # 保留正确数据身份但伪造 splits 数值，重跑比对必须拦截。
            forged = copy.deepcopy(report)
            forged["real"]["splits"]["train"] = {
                "queries": 2,
                "targets": 3,
                "multi_target_queries": 1,
                "candidate_positions": 1,
                "recall_at_5": 1.0,
                "recall_at_20": 1.0,
                "hit_at_5": 1.0,
                "mrr_at_5": 1.0,
                "visibility_violations": 0,
            }
            rejected = gate.evaluate_gate(
                forged,
                self.policy,
                snapshot_corpus=corpus_path,
                snapshot_qrels=qrels_dir,
            )
            self.assertFalse(rejected["passed"])
            self.assertIn("real.verified", rejected["failed_checks"])
            real_check = next(
                item for item in rejected["checks"] if item["name"] == "real.verified"
            )
            self.assertIn("real.splits.train", real_check["actual"])
            self.assertTrue(
                gate.run_gate(
                    real=True,
                    real_split="train",
                    snapshot_corpus=corpus_path,
                    snapshot_qrels=qrels_dir,
                )["gate"]["passed"]
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_tampered_report_is_blocked(self) -> None:
        tampered = copy.deepcopy(self.reference)
        tampered["summary"]["recall_at_5"] = 0.5
        result = gate.evaluate_gate(tampered, self.policy)
        self.assertFalse(result["passed"])
        self.assertIn("report.metrics_consistent", result["failed_checks"])

        tampered = copy.deepcopy(self.reference)
        tampered["cases"][0]["returned"][0]["score"] = 999.0
        result = gate.evaluate_gate(tampered, self.policy)
        self.assertIn("report.result_digest", result["failed_checks"])

        tampered = copy.deepcopy(self.reference)
        access_case = next(item for item in tampered["cases"] if item["category"] == "access_boundary")
        access_case["returned"].insert(0, {"rank": 1, "id": "900110", "score": 99.0})
        for rank, item in enumerate(access_case["returned"], start=1):
            item["rank"] = rank
        result = gate.evaluate_gate(tampered, self.policy)
        self.assertFalse(result["passed"])
        self.assertIn("report.case_integrity", result["failed_checks"])

    def test_gate_blocks_malformed_report_and_invalid_policy(self) -> None:
        result = gate.evaluate_gate([], self.policy)
        self.assertFalse(result["passed"])
        self.assertIn("report.object", result["failed_checks"])
        result = gate.evaluate_gate({"schema": "wrong"}, self.policy)
        self.assertFalse(result["passed"])
        self.assertIn("report.fields", result["failed_checks"])
        tmp = _new_temp_dir("issuelens-policy")
        try:
            bad = tmp / "policy.json"
            bad.write_text(json.dumps({"schema": "wrong"}), encoding="utf-8")
            with self.assertRaises(gate.GatePolicyError):
                gate.load_policy(bad)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_real_gate_requires_matching_real_section(self) -> None:
        result = gate.evaluate_gate(self.reference, self.policy, required_real_split="validation")
        self.assertFalse(result["passed"])
        self.assertIn("real.validation.present", result["failed_checks"])

    def test_cli_gate_exit_codes_and_report_mode(self) -> None:
        code, stdout, stderr = _run_cli(["gate"])
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertTrue(payload["passed"])
        self.assertTrue(payload["release"]["passed"])
        self.assertTrue(payload["regression_probe"]["blocked"])

        code, stdout, stderr = _run_cli(["gate", "--no-probe"])
        self.assertEqual(code, 0, stderr)
        self.assertTrue(json.loads(stdout)["passed"])

        code, stdout, stderr = _run_cli(["gate", "--variant", "shrunk_pool"])
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertFalse(payload["passed"])
        self.assertIn("category.pool_regression.recall_at_5", payload["gate"]["failed_checks"])

        tmp = _new_temp_dir("issuelens-gate-cli")
        try:
            good = tmp / "good.json"
            bad = tmp / "bad.json"
            good.write_text(json.dumps(self.reference), encoding="utf-8")
            bad.write_text(json.dumps(self.shrunk), encoding="utf-8")
            code, stdout, stderr = _run_cli(["gate", "--report", str(good)])
            self.assertEqual(code, 0, stderr)
            self.assertTrue(json.loads(stdout)["passed"])
            code, stdout, _stderr = _run_cli(["gate", "--report", str(bad)])
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(stdout)["passed"])
            code, _stdout, stderr = _run_cli(["gate", "--report", str(good), "--real"])
            self.assertEqual(code, 1)
            self.assertIn("不能与", stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_cli_bench_output_is_reproducible(self) -> None:
        tmp = _new_temp_dir("issuelens-bench-cli")
        try:
            first = tmp / "first.json"
            second = tmp / "second.json"
            code, stdout, stderr = _run_cli(["bench", "--output", str(first)])
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload, json.loads(first.read_text(encoding="utf-8")))
            code, _stdout, stderr = _run_cli(["bench", "--output", str(second)])
            self.assertEqual(code, 0, stderr)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            code, _stdout, _stderr = _run_cli(["bench", "--variant", "shrunk_pool"])
            self.assertEqual(code, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TimeAwareRetrievalTest(unittest.TestCase):
    def test_future_text_changes_do_not_affect_earlier_query_scores(self) -> None:
        tmp = _new_temp_dir("issuelens-temporal")
        try:
            lines = [
                json.loads(line)
                for line in benchmark.DEFAULT_CORPUS.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            baseline_corpus = replay.ReplayCorpus.from_reports_jsonl(benchmark.DEFAULT_CORPUS)
            baseline = TimeAwareBM25Index(baseline_corpus)
            base_hits = [(h.id, round(h.score, 6)) for h in baseline.search("900109", top_k=5)]

            mutated = []
            for row in lines:
                row = dict(row)
                if row["id"] == "900111":
                    row["title"] = "Pinned tabs lost after restart"
                    row["body"] = "Pinned tabs are lost when the browser restarts."
                mutated.append(row)
            mutated.append({
                "id": "900999",
                "created_utc": "2021-05-02T00:00:00Z",
                "title": "Pinned tabs lost after restart",
                "body": "Pinned tabs are lost when the browser restarts. " * 20,
            })
            corpus_path = tmp / "reports.jsonl"
            corpus_path.write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in mutated),
                encoding="utf-8",
            )
            changed_corpus = replay.ReplayCorpus.from_reports_jsonl(corpus_path)
            changed = TimeAwareBM25Index(changed_corpus)
            changed_hits = [(h.id, round(h.score, 6)) for h in changed.search("900109", top_k=5)]
            self.assertEqual(changed_hits, base_hits)
            self.assertNotIn("900111", [hit_id for hit_id, _ in changed_hits])
            self.assertNotIn("900999", [hit_id for hit_id, _ in changed_hits])
            # 另一个更晚查询可以看到新增的未来报告，但看不到同刻或自身。
            later = changed.search("900115", top_k=40)
            later_ids = [hit.id for hit in later]
            self.assertNotIn("900115", later_ids)
            self.assertEqual(len(later_ids), len(set(later_ids)))
            for hit_id in later_ids:
                self.assertTrue(changed_corpus.is_visible("900115", hit_id))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_retrieval_and_api_do_not_import_labels(self) -> None:
        for name in ("issuelens.labels",):
            sys.modules.pop(name, None)
        importlib.reload(replay)
        importlib.reload(api)
        self.assertNotIn("issuelens.labels", sys.modules)


class QueryApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = _new_temp_dir("issuelens-api")
        cls.service = api.RetrievalService.from_corpus_path(benchmark.DEFAULT_CORPUS)
        cls.server = api.create_server(corpus_path=benchmark.DEFAULT_CORPUS)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=10)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    @staticmethod
    def _request(url: str, data: bytes | None = None, method: str | None = None, headers=None):
        request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_service_query_returns_ranked_visible_candidates_only(self) -> None:
        payload = self.service.query("900109", top_k=5)
        self.assertEqual(payload["query_id"], "900109")
        self.assertEqual(payload["candidate_count"], 24)
        self.assertEqual(payload["total_reports"], 34)
        self.assertEqual(payload["top_k"], 5)
        ids = [item["id"] for item in payload["results"]]
        self.assertEqual(ids[0], "900002")
        self.assertEqual([item["rank"] for item in payload["results"]], list(range(1, len(ids) + 1)))
        scores = [item["score"] for item in payload["results"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        for item in payload["results"]:
            self.assertIn("title", item)
            self.assertIn("body", item)
            self.assertTrue(self.service._corpus.is_visible("900109", item["id"]))
        for hidden in ("900109", "900110", "900111"):
            self.assertNotIn(hidden, ids)
        raw = json.dumps(payload, ensure_ascii=False)
        for label_key in ("direct_target_ids", "related_ids", "leaks"):
            self.assertNotIn(label_key, raw)

    def test_service_validation_and_private_path_guard(self) -> None:
        compact = self.service.query("900104", top_k=2, include_text=False)
        self.assertEqual(set(compact["results"][0]), {"rank", "id", "score"})
        self.assertEqual(compact["results"][0]["id"], "900003")
        with self.assertRaises(KeyError):
            self.service.query("900999")
        for bad in (0, 51, True, "3", -1):
            with self.subTest(top_k=bad), self.assertRaises(ValueError):
                self.service.query("900104", top_k=bad)
        with self.assertRaises(ValueError):
            self.service.query("")
        private = config.PROJECT_ROOT / "data" / "private" / "qrels" / "train.jsonl"
        with self.assertRaises(ValueError):
            api.RetrievalService.from_corpus_path(private)
        with self.assertRaises(ValueError):
            api.create_server(corpus_path=private)

    def test_http_get_post_health_and_errors(self) -> None:
        status, payload = self._request(self._url("/health"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["reports"], 34)

        status, payload = self._request(self._url("/query/900104?top_k=2"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["results"][0]["id"], "900003")
        self.assertIn("title", payload["results"][0])
        self.assertNotIn("direct_target_ids", json.dumps(payload))

        status, payload = self._request(self._url("/query/900104?top_k=2&text=0"))
        self.assertEqual(status, 200)
        self.assertEqual(set(payload["results"][0]), {"rank", "id", "score"})

        body = json.dumps({"query_id": "900116", "top_k": 3, "include_text": False}).encode("utf-8")
        status, payload = self._request(self._url("/query"), data=body, method="POST",
                                       headers={"Content-Type": "application/json"})
        self.assertEqual(status, 200)
        ids = [item["id"] for item in payload["results"]]
        self.assertIn("900016", ids)
        self.assertNotIn("900116", ids)

        status, payload = self._request(self._url("/query/900118"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["results"], [])
        self.assertEqual(payload["candidate_count"], 0)

        status, payload = self._request(self._url("/query/900999"))
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "query_not_found")

        status, payload = self._request(self._url("/query/900104?top_k=abc"))
        self.assertEqual(status, 400)
        status, payload = self._request(self._url("/query/900104?top_k=0"))
        self.assertEqual(status, 400)
        status, payload = self._request(self._url("/query/900104?text=maybe"))
        self.assertEqual(status, 400)
        status, payload = self._request(self._url("/query/900104?top_k=1&top_k=2"))
        self.assertEqual(status, 400)

        status, payload = self._request(self._url("/nope"))
        self.assertEqual(status, 404)
        status, payload = self._request(self._url("/query"), data=b"not json", method="POST")
        self.assertEqual(status, 400)
        status, payload = self._request(
            self._url("/query"),
            data=json.dumps({"query_id": "900104", "extra": 1}).encode("utf-8"),
            method="POST",
        )
        self.assertEqual(status, 400)
        status, payload = self._request(
            self._url("/query"),
            data=json.dumps({"query_id": "900104", "include_text": "yes"}).encode("utf-8"),
            method="POST",
        )
        self.assertEqual(status, 400)
        status, payload = self._request(self._url("/health"), method="POST")
        self.assertEqual(status, 405)
        status, payload = self._request(self._url("/query"), method="PUT")
        self.assertEqual(status, 405)

        status, payload = self._request(
            self._url("/query/" + urllib.parse.quote("../data/private/qrels/train.jsonl"))
        )
        self.assertEqual(status, 404)

    def test_http_responses_never_expose_self_or_future(self) -> None:
        status, payload = self._request(self._url("/query/900109?top_k=20"))
        self.assertEqual(status, 200)
        ids = [item["id"] for item in payload["results"]]
        for hidden in ("900109", "900110", "900111"):
            self.assertNotIn(hidden, ids)
        visible = set(replay.ReplayCorpus.from_reports_jsonl(benchmark.DEFAULT_CORPUS).candidate_ids("900109"))
        for item in payload["results"]:
            self.assertIn(item["id"], visible)
            self.assertNotIn("direct_target_ids", item)
            self.assertNotIn("related_ids", item)

    def test_cli_query_on_fixture_and_guard(self) -> None:
        code, stdout, stderr = _run_cli(
            ["query", "900104", "--corpus", str(benchmark.DEFAULT_CORPUS), "--top-k", "2", "--no-text"]
        )
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["results"][0]["id"], "900003")
        self.assertEqual(set(payload["results"][0]), {"rank", "id", "score"})
        private = config.PROJECT_ROOT / "data" / "private" / "qrels" / "train.jsonl"
        code, _stdout, stderr = _run_cli(["query", "1", "--corpus", str(private)])
        self.assertEqual(code, 1)
        self.assertIn("data/private", stderr)


if __name__ == "__main__":
    unittest.main()
