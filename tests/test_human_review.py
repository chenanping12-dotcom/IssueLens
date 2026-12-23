"""人工复核 schema、导入校验与只读离线评估回归测试。"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from issuelens import api, config, review
from issuelens.__main__ import main as cli_main
from issuelens.pipeline import parse_time
from issuelens.replay import ReplayCorpus

FIXTURE = config.PROJECT_ROOT / "benchmarks" / review.DEFAULT_FIXTURE_NAME
CORPUS = config.PROJECT_ROOT / "benchmarks" / "corpus.jsonl"
PACKAGED_FIXTURE = (
    config.PACKAGE_DIR / "resources" / "benchmarks" / review.DEFAULT_FIXTURE_NAME
)


def _fixture_rows():
    return [
        json.loads(line)
        for line in FIXTURE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_rows(path: Path, rows):
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
        newline="\n",
    )


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(argv)
    return code, out.getvalue(), err.getvalue()


class HumanReviewFixtureTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _write_mutated(self, rows, name="review.jsonl") -> Path:
        path = self.root / name
        _write_rows(path, rows)
        return path

    def _assert_invalid(self, path: Path, pattern: str) -> None:
        with self.assertRaisesRegex(review.ReviewValidationError, pattern):
            review.validate_review_file(path, corpus_path=CORPUS)

    def test_fixture_covers_contract_and_all_candidates_precede_cutoff(self) -> None:
        summary = review.validate_review_file(FIXTURE, corpus_path=CORPUS)
        self.assertTrue(summary["valid"])
        self.assertEqual(summary["records"], 6)
        self.assertEqual(summary["queries"], 6)
        self.assertEqual(summary["response_groups"], 6)
        self.assertEqual(summary["reviewers"], 1)
        self.assertEqual(summary["scenarios"], list(review.SCENARIOS))
        self.assertEqual(summary["corpus_sha256"], review._file_sha256(CORPUS))
        self.assertEqual(
            summary["retrieval_sha256"],
            api.retrieval_identity("stage2")["retrieval_sha256"],
        )
        self.assertEqual(summary["candidate_sha256"], api.STAGE2_CANDIDATE_SHA256)
        self.assertEqual(summary["retriever"], "qtf_char_tb_rrf_eq")

        rows = _fixture_rows()
        self.assertEqual({row["scenario"] for row in rows}, set(review.SCENARIOS))
        self.assertEqual({row["verdict"] for row in rows}, set(review.VERDICTS))
        self.assertEqual({row["response_status"] for row in rows}, set(review.RESPONSE_STATUSES))
        self.assertTrue(any(row["evidence_sufficient"] for row in rows))
        self.assertTrue(any(not row["evidence_sufficient"] for row in rows))
        no_result = [row for row in rows if row["scenario"] == "no_result"]
        self.assertEqual(len(no_result), 1)
        self.assertIsNone(no_result[0]["candidate_id"])

        corpus = ReplayCorpus.from_reports_jsonl(CORPUS)
        records = review.load_review_records(FIXTURE)
        for record in records:
            if record.candidate_id is None:
                continue
            self.assertNotEqual(record.candidate_id, record.query_id)
            candidate_created = parse_time(
                corpus.query_meta(record.candidate_id)["created_utc"]
            )
            self.assertLess(candidate_created, record.cutoff)
            self.assertTrue(corpus.is_visible(record.query_id, record.candidate_id))
        self.assertEqual(FIXTURE.read_bytes(), PACKAGED_FIXTURE.read_bytes())
        self.assertEqual(
            review._file_sha256(FIXTURE), review.SYNTHETIC_FIXTURE_SHA256
        )

    def test_eval_metrics_are_stable_and_marked_synthetic(self) -> None:
        report = review.evaluate_review_file(FIXTURE, corpus_path=CORPUS)
        self.assertEqual(report["schema"], review.REPORT_SCHEMA)
        self.assertTrue(report["evidence_scope"]["synthetic_fixture"])
        self.assertEqual(
            report["evidence_scope"]["quality_evidence"],
            "none_synthetic_contract_fixture",
        )
        self.assertIn("不是真实人工标注", report["evidence_scope"]["note"])
        self.assertTrue(review.verify_report_digest(report))
        self.assertEqual(report["identity"]["retriever"], "qtf_char_tb_rrf_eq")
        self.assertEqual(
            report["identity"]["retrieval_sha256"],
            api.retrieval_identity("stage2")["retrieval_sha256"],
        )
        metrics = report["metrics"]
        self.assertEqual(
            metrics["samples"],
            {
                "records": 6,
                "queries": 6,
                "response_groups": 6,
                "candidate_records": 5,
                "decisive_candidate_records": 3,
                "positive_candidate_records": 1,
                "reviewers": 1,
            },
        )
        self.assertEqual(metrics["positive_candidate_coverage"], 0.166667)
        self.assertEqual(metrics["false_positive_rate"], 0.666667)
        self.assertEqual(metrics["unknown_rate"], 0.5)
        self.assertEqual(metrics["refusal_rate"], 0.333333)
        self.assertEqual(metrics["unknown_or_refusal_rate"], 0.5)
        self.assertEqual(metrics["evidence_sufficiency_rate"], 0.5)

        by_scenario = report["by_scenario"]
        self.assertEqual(list(by_scenario), list(review.SCENARIOS))
        self.assertEqual(by_scenario["true_duplicate"]["positive_candidate_coverage"], 1.0)
        self.assertEqual(by_scenario["true_duplicate"]["false_positive_rate"], 0.0)
        self.assertEqual(by_scenario["similar_non_duplicate"]["false_positive_rate"], 1.0)
        self.assertEqual(by_scenario["irrelevant"]["false_positive_rate"], 1.0)
        self.assertIsNone(
            by_scenario["insufficient_evidence"]["false_positive_rate"]
        )
        self.assertEqual(by_scenario["insufficient_evidence"]["unknown_rate"], 1.0)
        self.assertEqual(by_scenario["no_result"]["samples"]["candidate_records"], 0)
        self.assertEqual(by_scenario["no_result"]["refusal_rate"], 1.0)
        self.assertEqual(by_scenario["low_confidence"]["refusal_rate"], 1.0)
        self.assertEqual(by_scenario["low_confidence"]["unknown_rate"], 1.0)

        agreement = report["agreement"]
        self.assertEqual(agreement["status"], "unavailable")
        self.assertEqual(agreement["reason"], "no_multi_reviewer_items")
        self.assertIsNone(agreement["verdict_agreement"])
        self.assertEqual(agreement["multi_reviewer_items"], 0)

        copied = self.root / "copied_fixture.jsonl"
        shutil.copyfile(FIXTURE, copied)
        self.assertEqual(report, review.evaluate_review_file(copied, corpus_path=CORPUS))

        changed = copy.deepcopy(report)
        changed["metrics"]["false_positive_rate"] = 0.0
        self.assertFalse(review.verify_report_digest(changed))
        changed = copy.deepcopy(report)
        changed["by_scenario"]["true_duplicate"]["samples"]["records"] = 99
        self.assertFalse(review.verify_report_digest(changed))
        changed = copy.deepcopy(report)
        del changed["result_sha256"]
        self.assertFalse(review.verify_report_digest(changed))

    def test_cli_eval_validate_and_cross_process_stability(self) -> None:
        code, first, err = _run_cli(["review-eval"])
        self.assertEqual(code, 0, err)
        code, second, err = _run_cli(["review-eval"])
        self.assertEqual(code, 0, err)
        self.assertEqual(first, second)
        report = json.loads(first)
        self.assertTrue(review.verify_report_digest(report))
        self.assertTrue(report["evidence_scope"]["synthetic_fixture"])

        code, validate_out, err = _run_cli(["review-validate"])
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(validate_out)["valid"])
        code, alias_out, err = _run_cli(["review-import"])
        self.assertEqual(code, 0, err)
        self.assertEqual(validate_out, alias_out)

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        outputs = []
        for _ in range(2):
            run = subprocess.run(
                [sys.executable, "-m", "issuelens", "review-eval"],
                cwd=str(config.PROJECT_ROOT),
                env=env,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(run.returncode, 0, run.stderr.decode("utf-8", "replace"))
            outputs.append(run.stdout)
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(json.loads(outputs[0].decode("utf-8")), report)

    def test_read_only_and_explicit_output_only(self) -> None:
        input_copy = self.root / "review.jsonl"
        corpus_copy = self.root / "corpus.jsonl"
        report_path = self.root / "report.json"
        shutil.copyfile(FIXTURE, input_copy)
        shutil.copyfile(CORPUS, corpus_copy)
        before = (input_copy.read_bytes(), corpus_copy.read_bytes())

        report = review.evaluate_review_file(input_copy, corpus_path=corpus_copy)
        self.assertTrue(review.verify_report_digest(report))
        self.assertEqual(before, (input_copy.read_bytes(), corpus_copy.read_bytes()))

        code, out, err = _run_cli(
            [
                "review-eval",
                "--input",
                str(input_copy),
                "--corpus",
                str(corpus_copy),
                "--output",
                str(report_path),
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(report, json.loads(out))
        self.assertEqual(report, json.loads(report_path.read_text(encoding="utf-8")))
        self.assertEqual(before, (input_copy.read_bytes(), corpus_copy.read_bytes()))
        self.assertNotIn(str(self.root), json.dumps(report, ensure_ascii=False))

    def test_multi_reviewer_simple_agreement(self) -> None:
        rows = _fixture_rows()
        extra = []
        # 4 个条目有第二位评审者：3 个 verdict 一致，1 个不一致。
        for index, reviewer_verdict in ((0, "duplicate"), (1, "irrelevant"), (3, "unknown"), (4, "unknown")):
            row = copy.deepcopy(rows[index])
            row["reviewer_id"] = "synthetic_reviewer_b"
            row["verdict"] = reviewer_verdict
            if index == 1:
                # 分歧判定本身也必须满足其场景自洽契约。
                row["scenario"] = "irrelevant"
                row["reason_code"] = "unrelated"
            extra.append(row)
        path = self._write_mutated(rows + extra, "multi_reviewer.jsonl")
        report = review.evaluate_review_file(path, corpus_path=CORPUS)
        agreement = report["agreement"]
        self.assertEqual(agreement["status"], "available")
        self.assertIsNone(agreement["reason"])
        self.assertEqual(agreement["multi_reviewer_items"], 4)
        self.assertEqual(agreement["comparable_pairs"], 4)
        self.assertEqual(agreement["agreed_pairs"], 3)
        self.assertEqual(agreement["unanimous_items"], 3)
        self.assertEqual(agreement["verdict_agreement"], 0.75)
        self.assertEqual(agreement["evidence_sufficient_agreement"], 1.0)
        self.assertEqual(report["metrics"]["samples"]["reviewers"], 2)
        # unknown 仍然不被计入误报分母。
        self.assertEqual(report["metrics"]["false_positive_rate"], 0.6)

    def test_scenario_decision_contract_rejects_contradictions(self) -> None:
        rows = _fixture_rows()
        for scenario, contract in review.SCENARIO_CONTRACTS.items():
            base = next(row for row in rows if row["scenario"] == scenario)
            valid_path = self._write_mutated([base], f"valid_{scenario}.jsonl")
            summary = review.validate_review_file(valid_path, corpus_path=CORPUS)
            self.assertEqual(summary["scenarios"], [scenario])

            for verdict in review.VERDICTS:
                if verdict == contract["verdict"]:
                    continue
                row = copy.deepcopy(base)
                row["verdict"] = verdict
                with self.subTest(scenario=scenario, field="verdict", value=verdict):
                    self._assert_invalid(
                        self._write_mutated(
                            [row], f"bad_verdict_{scenario}_{verdict}.jsonl"
                        ),
                        "矛盾",
                    )

            row = copy.deepcopy(base)
            if contract["response_status"] == "empty":
                row["response_status"] = "ok"
                row["candidate_id"] = "900002"
            elif contract["response_status"] == "ok":
                row["response_status"] = "empty"
                row["candidate_id"] = None
            else:
                row["response_status"] = "ok"
            with self.subTest(scenario=scenario, field="response_status"):
                self._assert_invalid(
                    self._write_mutated([row], f"bad_status_{scenario}.jsonl"), "矛盾"
                )

            row = copy.deepcopy(base)
            row["evidence_sufficient"] = not contract["evidence_sufficient"]
            with self.subTest(scenario=scenario, field="evidence_sufficient"):
                self._assert_invalid(
                    self._write_mutated(
                        [row], f"bad_evidence_{scenario}.jsonl"
                    ),
                    "矛盾",
                )

            wrong_reason = next(
                code for code in review.REASON_CODES
                if code not in contract["reason_codes"]
            )
            row = copy.deepcopy(base)
            row["reason_code"] = wrong_reason
            with self.subTest(scenario=scenario, field="reason_code"):
                self._assert_invalid(
                    self._write_mutated(
                        [row], f"bad_reason_{scenario}.jsonl"
                    ),
                    "矛盾",
                )

        # 明确覆盖任务指出的两类语义矛盾示例。
        low_confidence = copy.deepcopy(rows[5])
        low_confidence["verdict"] = "irrelevant"
        self._assert_invalid(
            self._write_mutated([low_confidence], "low_confidence_irrelevant.jsonl"),
            "矛盾",
        )
        no_result = copy.deepcopy(rows[4])
        no_result["verdict"] = "duplicate"
        self._assert_invalid(
            self._write_mutated([no_result], "no_result_duplicate.jsonl"),
            "矛盾",
        )

    def test_import_validation_rejects_duplicate_keys(self) -> None:
        rows = _fixture_rows()
        first = json.dumps(rows[0], ensure_ascii=False)
        raw = first[:-1] + ',"verdict":"similar"}\n'
        path = self.root / "duplicate_json_key.jsonl"
        path.write_text(raw, encoding="utf-8", newline="\n")
        self._assert_invalid(path, "重复键")

        duplicate_row = self._write_mutated(rows + [copy.deepcopy(rows[0])], "duplicate_record.jsonl")
        self._assert_invalid(duplicate_row, "重复键")

    def test_import_validation_rejects_unknown_and_sensitive_fields(self) -> None:
        rows = _fixture_rows()
        unknown_verdict = copy.deepcopy(rows)
        unknown_verdict[0]["verdict"] = "maybe"
        self._assert_invalid(self._write_mutated(unknown_verdict, "bad_verdict.jsonl"), "verdict")

        for field, value in (
            ("body", "raw ticket text"),
            ("title", "raw title"),
            ("tags", ["duplicate"]),
            ("direct_target_ids", ["900002"]),
            ("comment", "free text"),
        ):
            mutated = copy.deepcopy(rows)
            mutated[0][field] = value
            with self.subTest(field=field):
                self._assert_invalid(
                    self._write_mutated(mutated, f"bad_{field}.jsonl"), "敏感正文/标签字段"
                )

        extra = copy.deepcopy(rows)
        extra[0]["notes_summary"] = "unknown field"
        self._assert_invalid(self._write_mutated(extra, "unknown_field.jsonl"), "未知字段")

        bad_reviewer = copy.deepcopy(rows)
        bad_reviewer[0]["reviewer_id"] = "alice@example.com"
        self._assert_invalid(
            self._write_mutated(bad_reviewer, "bad_reviewer.jsonl"), "reviewer_id"
        )

        bad_type = copy.deepcopy(rows)
        bad_type[0]["evidence_sufficient"] = "yes"
        self._assert_invalid(
            self._write_mutated(bad_type, "bad_type.jsonl"), "evidence_sufficient"
        )

    def test_import_validation_rejects_version_hash_mismatch(self) -> None:
        rows = _fixture_rows()
        bad_corpus = copy.deepcopy(rows)
        bad_corpus[0]["corpus_sha256"] = "0" * 64
        self._assert_invalid(
            self._write_mutated(bad_corpus, "bad_corpus_hash.jsonl"), "数据版本哈希不匹配"
        )
        bad_retrieval = copy.deepcopy(rows)
        bad_retrieval[1]["retrieval_sha256"] = "f" * 64
        self._assert_invalid(
            self._write_mutated(bad_retrieval, "bad_retrieval_hash.jsonl"),
            "检索版本哈希不匹配",
        )
        with self.assertRaisesRegex(review.ReviewValidationError, "检索版本哈希不匹配"):
            review.validate_review_file(FIXTURE, corpus_path=CORPUS, retriever="bm25")

    def test_import_validation_rejects_future_same_time_and_self_candidates(self) -> None:
        rows = _fixture_rows()
        # 自引用：候选等于查询自身。
        self_row = copy.deepcopy(rows)
        self_row[0]["candidate_id"] = self_row[0]["query_id"]
        self._assert_invalid(self._write_mutated(self_row, "self.jsonl"), "自引用候选")

        # 同刻候选（900109 与 900110 创建时间相同）。
        same_time = copy.deepcopy(rows)
        same_time[0]["candidate_id"] = "900110"
        self._assert_invalid(
            self._write_mutated(same_time, "same_time.jsonl"), "未来或同刻候选"
        )

        # 未来候选（900111 晚于 cutoff）。
        future = copy.deepcopy(rows)
        future[0]["candidate_id"] = "900111"
        self._assert_invalid(
            self._write_mutated(future, "future.jsonl"), "未来或同刻候选"
        )

        # 提前 cutoff 会落入未来候选/早于查询创建时间的拒绝路径。
        early = copy.deepcopy(rows)
        early[5]["cutoff_utc"] = "2021-07-01T00:00:00Z"
        self._assert_invalid(
            self._write_mutated(early, "early_cutoff.jsonl"), "早于查询创建时间"
        )

        # 非 UTC cutoff、缺失候选、缺失查询与状态不一致。
        non_utc = copy.deepcopy(rows)
        non_utc[0]["cutoff_utc"] = "2021-05-01T08:00:00+08:00"
        self._assert_invalid(
            self._write_mutated(non_utc, "non_utc.jsonl"), "cutoff_utc 非法"
        )

        missing_candidate = copy.deepcopy(rows)
        missing_candidate[0]["candidate_id"] = "999999"
        self._assert_invalid(
            self._write_mutated(missing_candidate, "missing_candidate.jsonl"),
            "candidate_id 不在语料中",
        )

        missing_query = copy.deepcopy(rows)
        missing_query[0]["query_id"] = "999999"
        self._assert_invalid(
            self._write_mutated(missing_query, "missing_query.jsonl"),
            "query_id 不在语料中",
        )

        bad_status = copy.deepcopy(rows)
        bad_status[5]["response_status"] = "ok"
        self._assert_invalid(
            self._write_mutated(bad_status, "bad_status.jsonl"), "low_confidence 场景"
        )

        inconsistent = copy.deepcopy(rows)
        extra = copy.deepcopy(rows[0])
        extra["reviewer_id"] = "synthetic_reviewer_b"
        extra["scenario"] = "low_confidence"
        extra["response_status"] = "low_confidence"
        extra["verdict"] = "unknown"
        extra["evidence_sufficient"] = False
        extra["reason_code"] = "low_confidence_threshold"
        inconsistent.append(extra)
        self._assert_invalid(
            self._write_mutated(inconsistent, "inconsistent_status.jsonl"), "不一致"
        )

        empty = self.root / "empty.jsonl"
        empty.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(review.ReviewValidationError, "不含任何记录"):
            review.load_review_records(empty)

    def test_cli_reports_invalid_input_with_nonzero_exit(self) -> None:
        rows = _fixture_rows()
        rows[0]["verdict"] = "maybe"
        bad = self._write_mutated(rows, "bad_cli.jsonl")
        code, out, err = _run_cli(
            ["review-validate", "--input", str(bad), "--corpus", str(CORPUS)]
        )
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("verdict", err)
        self.assertIn("IssueLens 执行失败", err)


class CliHelpTest(unittest.TestCase):
    def test_top_level_help_renders_percent_and_exits_zero(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as raised:
                cli_main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        help_text = out.getvalue()
        self.assertIn("95% CI", help_text)
        self.assertIn("review-eval", help_text)
        self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
