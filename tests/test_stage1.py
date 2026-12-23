"""IssueLens / Stage 1 聚焦测试。

全部输入为合成文本或本地已有原始文件；测试不读取 data/private 内容，
不打印工单原文或任何个人信息。
"""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

from issuelens import config, labels, pipeline, replay
from issuelens.__main__ import main as cli_main
from issuelens.build import build, export_data, publish
from issuelens.cleaning import clean_text, scan_residual_text
from issuelens.config import PROJECT_ROOT
from issuelens.data_io import InputValidationError, parse_associations_text, parse_reports_text
from issuelens.fetch import fetch_raw

RAW_DIR = PROJECT_ROOT / "data" / "raw"
RAW_PRESENT = all((RAW_DIR / name).is_file() for name in config.SOURCE["files"])
requires_raw = unittest.skipUnless(RAW_PRESENT, "缺少本地 data/raw 原始文件，跳过真实数据校验项")


def _new_temp_dir(prefix: str) -> Path:
    """创建继承默认权限的普通临时目录（避免 Windows 0o700 目录问题）。"""
    path = Path(tempfile.gettempdir()) / f"{prefix}-{uuid.uuid4().hex[:12]}"
    path.mkdir(parents=False, exist_ok=False)
    return path


def _report(
    rid: str,
    created: str,
    *,
    resolved: str = "",
    resolution: str = "",
    summary: str = "Synthetic title",
    description: str = "Synthetic body",
) -> dict:
    return {
        "Summary": summary,
        "Issue id": rid,
        "Status": "RESOLVED",
        "Priority": "--",
        "Resolution": resolution,
        "Created": created,
        "Resolved": resolved,
        "Description": description,
    }


def _assoc(query_id: str, duplicate_ids: str) -> dict:
    return {"Issue id": query_id, "Duplicate id": duplicate_ids}


class DataIoTest(unittest.TestCase):
    def test_multiline_quoted_report_csv(self) -> None:
        text = (
            "Summary,Issue id,Status,Priority,Resolution,Created,Resolved,Description\n"
            '"First line\nsecond line",1,NEW,--,,2021-01-01T00:00:00Z,,"Body line 1\nBody, line 2"\n'
            '"Synthetic title",2,NEW,--,,2021-01-02T00:00:00Z,,plain\n'
        )
        rows = parse_reports_text(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["Summary"], "First line\nsecond line")
        self.assertEqual(rows[0]["Description"], "Body line 1\nBody, line 2")
        self.assertEqual(rows[1]["Issue id"], "2")

    def test_multiline_quoted_association_csv_expands_tokens(self) -> None:
        text = 'Issue id,Duplicate id\n1,"10,\n11"\n'
        rows = parse_associations_text(text)
        self.assertEqual(rows[0]["Duplicate id"], "10,\n11")
        self.assertEqual(len(rows[0]["Duplicate id"].split(",")), 2)
        with self.assertRaises(InputValidationError):
            parse_reports_text(
                "Summary,Issue id,Status,Priority,Resolution,Created,Resolved,Description\n"
                "s,1,NEW,--,,2021-01-01T00:00:00Z,,d,extra\n"
            )


class ReportConflictTest(unittest.TestCase):
    def test_conflicting_and_folded_ids_are_excluded_with_conservation(self) -> None:
        reports = [
            _report("1", "2021-01-01T00:00:00Z", resolution="FIXED", summary="A", description="a"),
            _report("1", "2021-01-01T00:00:00Z", resolution="FIXED", summary="B", description="b"),
            _report("2", "2021-01-02T00:00:00Z", resolution="FIXED", summary="Same", description="s"),
            _report("2", "2021-01-02T00:00:00Z", resolution="FIXED", summary="Same", description="s"),
            _report("3", "2021-01-03T00:00:00Z", resolution="FIXED", summary="Ok", description="ok"),
            _report("bad", "2021-01-04T00:00:00Z", resolution="FIXED"),
        ]
        result = pipeline.run_pipeline(reports, [])
        for mode in ("pre_clean", "post_clean"):
            counts = result[mode]["report_counts"]
            self.assertEqual(counts["raw_rows"], 6)
            self.assertEqual(counts["id_invalid_rows"], 1)
            self.assertEqual(counts["id_conflict_groups"], 1)
            self.assertEqual(counts["id_conflict_rows"], 2)
            self.assertEqual(counts["duplicate_folded_rows"], 1)
            self.assertEqual(counts["unique_valid_ids"], 3)
            self.assertEqual(counts["unique_reports"], 2)
            self.assertEqual(counts["usable_reports"], 2)
            self.assertEqual(counts["reasons"]["id_invalid"], 1)
            self.assertEqual(counts["reasons"]["id_conflict"], 2)
            self.assertEqual(counts["reasons"]["duplicate_folded"], 1)
            self.assertEqual(
                counts["id_invalid_rows"]
                + counts["id_conflict_rows"]
                + counts["duplicate_folded_rows"]
                + counts["unique_reports"],
                counts["raw_rows"],
            )
            self.assertEqual(
                counts["usable_reports"]
                + counts["reasons"]["created_invalid"]
                + counts["reasons"]["raw_text_unusable"]
                + counts["reasons"]["cleaned_text_empty"]
                + counts["reasons"]["residual_reference"],
                counts["unique_reports"],
            )
            usable = result[mode]["reports"]
            self.assertNotIn("1", usable)
            self.assertIn("2", usable)
            self.assertIn("3", usable)
        self.assertEqual(len(result["exclusions"]), 4)


class TemporalBoundaryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reports = [
            _report("1", "2018-01-01T00:00:00Z", resolution="FIXED"),
            _report("10", "2020-01-01T00:00:00Z", resolution="FIXED"),
            _report(
                "6",
                "2021-01-01T08:00:00+08:00",
                resolution="FIXED",
            ),
            _report("101", "2021-01-01T00:00:00Z", resolved="2021-02-01T00:00:00Z", resolution="DUPLICATE"),
            _report("100", "2022-12-31T23:59:59Z", resolved="2023-01-01T00:00:00Z", resolution="DUPLICATE"),
            _report("200", "2023-01-01T00:00:00Z", resolved="2023-12-31T23:59:59Z", resolution="DUPLICATE"),
            _report("201", "2023-06-01T00:00:00Z", resolved="2024-01-01T00:00:00Z", resolution="DUPLICATE"),
            _report("300", "2024-01-01T00:00:00Z", resolved="2024-01-01T00:00:00Z", resolution="DUPLICATE"),
            _report("400", "2019-12-31T23:59:59Z", resolved="2020-01-15T00:00:00Z", resolution="DUPLICATE"),
            _report("500", "2023-01-01T08:00:00+08:00", resolved="2023-02-01T00:00:00Z", resolution="DUPLICATE"),
            _report("600", "2021-06-01T00:00:00Z", resolved="2021-07-01T00:00:00Z", resolution="DUPLICATE"),
            _report("601", "2021-01-01T00:00:00Z", resolved="2021-06-01T00:00:00Z", resolution="DUPLICATE"),
            _report("602", "2021-01-02T00:00:00Z", resolved="2021-05-31T23:59:59Z", resolution="DUPLICATE"),
        ]
        cls.associations = [
            _assoc("100", "1"),
            _assoc("200", "1"),
            _assoc("201", "1"),
            _assoc("300", "1"),
            _assoc("400", "1"),
            _assoc("500", "1"),
            _assoc("101", "6"),
            _assoc("600", "10"),
            _assoc("601", "10"),
            _assoc("602", "10"),
        ]
        cls.result = pipeline.run_pipeline(cls.reports, cls.associations)

    def test_utc_split_boundaries_and_same_time_across_offsets(self) -> None:
        pre = self.result["pre_clean"]
        post = self.result["post_clean"]
        self.assertEqual(pre["edge_counts"]["reasons"]["same_time"], 1)
        self.assertEqual(pre["edge_counts"]["reasons"]["created_out_of_range"], 1)
        self.assertEqual(post["edge_counts"]["reasons"]["late_label"], 2)
        splits = post["edge_counts"]["splits"]
        self.assertEqual(splits["train"]["direct_edges"], 4)
        self.assertEqual(splits["train"]["usable_edges"], 3)
        self.assertEqual(splits["train"]["late_label_edges"], 1)
        self.assertEqual(splits["validation"]["direct_edges"], 3)
        self.assertEqual(splits["validation"]["usable_edges"], 2)
        self.assertEqual(splits["validation"]["late_label_edges"], 1)
        self.assertEqual(splits["holdout"]["usable_edges"], 1)
        self.assertEqual(splits["holdout"]["late_label_edges"], 0)
        self.assertEqual(post["edge_counts"]["out_of_range"]["direct_edges"], 1)
        direct = post["direct_by_q"]
        self.assertNotIn("100", direct)
        self.assertNotIn("201", direct)
        self.assertNotIn("400", direct)
        self.assertEqual(direct["200"], ["1"])
        self.assertEqual(direct["500"], ["1"])
        self.assertEqual(direct["300"], ["1"])

    def test_late_labels_are_not_written_to_any_split(self) -> None:
        tmp = _new_temp_dir("issuelens-export")
        try:
            export_data(tmp, self.result)
            split_ids = {}
            for split in ("train", "validation", "holdout"):
                queries = [
                    json.loads(line)["query_id"]
                    for line in (tmp / "data/processed/queries" / f"{split}.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                qrels = [
                    json.loads(line)["query_id"]
                    for line in (tmp / "data/private/qrels" / f"{split}.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                    if line.strip()
                ]
                self.assertEqual(queries, qrels)
                split_ids[split] = set(queries)
            self.assertNotIn("100", split_ids["train"])
            self.assertNotIn("100", split_ids["validation"])
            self.assertNotIn("100", split_ids["holdout"])
            self.assertNotIn("201", split_ids["train"])
            self.assertNotIn("201", split_ids["validation"])
            self.assertNotIn("201", split_ids["holdout"])
            self.assertEqual(split_ids["train"], {"600", "601", "602"})
            self.assertEqual(split_ids["validation"], {"200", "500"})
            self.assertEqual(split_ids["holdout"], {"300"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_related_resolution_boundary_equal_and_one_second_before(self) -> None:
        related = self.result["post_clean"]["related_by_q"]
        self.assertEqual(related["600"], ["10", "602"])
        self.assertNotIn("601", related["600"])

    def test_timezone_offsets_are_normalized_to_utc(self) -> None:
        self.assertEqual(
            pipeline.format_utc(pipeline.parse_time("2023-01-01T08:00:00+08:00")),
            "2023-01-01T00:00:00Z",
        )
        self.assertEqual(
            pipeline.format_utc(pipeline.parse_time("2021-01-01T08:00:00+08:00")),
            "2021-01-01T00:00:00Z",
        )


class CleaningRulesTest(unittest.TestCase):
    def test_bug_version_and_short_see_reference_are_preserved(self) -> None:
        for text in ("Bug 123.0.4", "see 404", "Fixed in Bug 123.0.4 (see 404)"):
            with self.subTest(text=text):
                self.assertEqual(clean_text(text), text)
                self.assertEqual(scan_residual_text("", clean_text(text)), {})

    def test_bug_references_removed_and_residual_scan_triggers(self) -> None:
        self.assertEqual(clean_text("Bug 123"), "")
        self.assertEqual(clean_text("Issue 42"), "")
        self.assertEqual(clean_text("duplicate of bug 456"), "")
        self.assertEqual(clean_text("contact a@example.com"), "contact [EMAIL]")
        self.assertIn("residual_hash_id", scan_residual_text("", clean_text("see #12345")))
        self.assertIn("residual_explicit_ref", scan_residual_text("", clean_text("see 123456")))


class PipelineEdgesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        reports = [
            _report("100", "2021-06-01T00:00:00Z", resolved="2021-07-01T00:00:00Z", resolution="DUPLICATE"),
            _report("10", "2021-01-01T00:00:00Z", resolution="FIXED"),
            _report("11", "2021-02-01T00:00:00Z", resolution="FIXED"),
            _report("12", "2021-06-01T00:00:00Z", resolution="FIXED"),
            _report("13", "2021-08-01T00:00:00Z", resolution="FIXED"),
            _report("1", "2018-01-01T00:00:00Z", resolution="FIXED"),
            _report(
                "20",
                "2021-03-01T00:00:00Z",
                resolved="2021-04-01T00:00:00Z",
                resolution="FIXED",
                description="Regression in Bug 123.0.4, see 404 for details.",
            ),
            _report("30", "2021-05-01T00:00:00Z", resolved="2023-02-01T00:00:00Z", resolution="DUPLICATE"),
            _report("40", "2021-05-02T00:00:00Z", resolved="2020-01-01T00:00:00Z", resolution="DUPLICATE"),
            _report("41", "2021-05-03T00:00:00Z", resolved="", resolution="DUPLICATE"),
            _report("50", "2023-05-01T00:00:00Z", resolved="2024-02-01T00:00:00Z", resolution="DUPLICATE"),
            _report("60", "2024-05-01T00:00:00Z", resolved="2024-05-01T00:00:00Z", resolution="DUPLICATE"),
            _report("70", "2019-06-01T00:00:00Z", resolved="2019-07-01T00:00:00Z", resolution="DUPLICATE"),
            _report("80", "2021-04-01T00:00:00Z", resolution="FIXED", description="see #12345 for details"),
        ]
        associations = [
            _assoc("100", "10, 11, 12"),
            _assoc("100", "13"),
            _assoc("100", "100"),
            _assoc("100", "999"),
            _assoc("100", "10"),
            _assoc("100", "80"),
            _assoc("20", "10"),
            _assoc("30", "10"),
            _assoc("50", "10"),
            _assoc("60", "10"),
            _assoc("40", "10"),
            _assoc("41", "10"),
            _assoc("70", "1"),
            _assoc("100", "abc, 10"),
            _assoc("100", ""),
            _assoc("10", "100"),
        ]
        cls.result = pipeline.run_pipeline(reports, associations)

    def test_multi_id_expansion_and_count_conservation(self) -> None:
        pre = self.result["pre_clean"]["edge_counts"]
        post = self.result["post_clean"]["edge_counts"]
        self.assertEqual(pre["association_rows"], 16)
        self.assertEqual(pre["multi_id_rows"], 2)
        self.assertEqual(pre["raw_edges"], 19)
        self.assertEqual(post["raw_edges"], 19)
        self.assertEqual(sum(pre["reasons"].values()), 19)
        self.assertEqual(sum(post["reasons"].values()), 19)
        self.assertEqual(pre["dedup_edges"], 15)
        self.assertEqual(pre["usable_edges_total"], 4)
        self.assertEqual(post["usable_edges_total"], 3)
        self.assertEqual(post["usable_queries_total"], 2)
        self.assertEqual(
            self.result["pre_clean"]["direct_by_q"],
            {"60": ["10"], "100": ["10", "11", "80"]},
        )
        self.assertEqual(
            self.result["post_clean"]["direct_by_q"],
            {"60": ["10"], "100": ["10", "11"]},
        )
        self.assertEqual(pre["reciprocal_edges"], 2)

    def test_duplicate_edges_are_counted_once(self) -> None:
        self.assertEqual(self.result["pre_clean"]["edge_counts"]["reasons"]["duplicate_edge"], 2)
        self.assertEqual(self.result["post_clean"]["edge_counts"]["reasons"]["duplicate_edge"], 2)
        self.assertEqual(self.result["post_clean"]["direct_by_q"]["100"].count("10"), 1)

    def test_missing_endpoint_self_loop_future_and_same_time(self) -> None:
        pre = self.result["pre_clean"]["edge_counts"]["reasons"]
        self.assertEqual(pre["endpoint_missing"], 1)
        self.assertEqual(pre["self_loop"], 1)
        self.assertEqual(pre["future"], 2)
        self.assertEqual(pre["same_time"], 1)
        self.assertEqual(pre["id_invalid"], 2)
        self.assertEqual(pre["q_not_duplicate"], 1)
        self.assertEqual(pre["created_out_of_range"], 1)
        self.assertEqual(pre["resolved_missing_or_abnormal"], 2)
        for target in ("12", "13"):
            self.assertNotIn(target, self.result["pre_clean"]["direct_by_q"]["100"])

    def test_late_labels_stay_in_their_created_split(self) -> None:
        pre = self.result["pre_clean"]["edge_counts"]
        post = self.result["post_clean"]["edge_counts"]
        self.assertEqual(pre["splits"]["train"]["late_label_edges"], 1)
        self.assertEqual(pre["splits"]["validation"]["late_label_edges"], 1)
        self.assertEqual(pre["splits"]["holdout"]["late_label_edges"], 0)
        self.assertEqual(post["splits"]["train"]["late_label_edges"], 1)
        self.assertEqual(post["splits"]["validation"]["late_label_edges"], 1)
        self.assertEqual(post["splits"]["holdout"]["usable_edges"], 1)
        self.assertEqual(post["splits"]["train"]["usable_queries"], 1)
        self.assertEqual(post["splits"]["validation"]["usable_queries"], 0)
        self.assertEqual(post["splits"]["holdout"]["usable_queries"], 1)
        self.assertNotIn("30", self.result["post_clean"]["direct_by_q"])
        self.assertNotIn("50", self.result["post_clean"]["direct_by_q"])
        self.assertNotIn("40", self.result["post_clean"]["direct_by_q"])
        self.assertNotIn("41", self.result["post_clean"]["direct_by_q"])

    def test_report_post_clean_excludes_residual_and_preserves_version(self) -> None:
        post_reports = self.result["post_clean"]["reports"]
        self.assertIn("20", post_reports)
        self.assertEqual(
            post_reports["20"].body,
            "Regression in Bug 123.0.4, see 404 for details.",
        )
        self.assertNotIn("80", post_reports)
        self.assertEqual(
            self.result["post_clean"]["report_counts"]["reasons"]["residual_reference"], 1
        )
        post_edges = self.result["post_clean"]["edge_counts"]["reasons"]
        self.assertEqual(post_edges["endpoint_unavailable"], 1)
        self.assertEqual(self.result["pre_clean"]["edge_counts"]["reasons"]["endpoint_unavailable"], 0)

    def test_related_is_one_step_and_diagnostic_only(self) -> None:
        self.assertEqual(
            self.result["post_clean"]["related_by_q"],
            {"60": ["10", "100"], "100": ["10", "11"]},
        )
        self.assertEqual(
            self.result["post_clean"]["edge_counts"]["related"]["total"]["queries_with_related_larger"],
            1,
        )


class EdgePriorityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        reports = [
            _report("100", "2021-06-01T00:00:00Z", resolved="2021-07-01T00:00:00Z", resolution="DUPLICATE"),
            _report("20", "2021-03-01T00:00:00Z", resolved="2021-04-01T00:00:00Z", resolution="FIXED"),
            _report("10", "2021-01-01T00:00:00Z", resolution="FIXED"),
            _report("11", "2021-08-01T00:00:00Z", resolution="FIXED"),
            _report("12", "2021-03-01T00:00:00Z", resolution="FIXED"),
            _report("80", "2021-04-01T00:00:00Z", resolution="FIXED", description="see #12345"),
            _report("81", "2021-04-02T00:00:00Z", resolution="FIXED", description="see #12345"),
            _report("30", "2021-02-01T00:00:00Z", resolved="2021-03-01T00:00:00Z", resolution="DUPLICATE"),
            _report("40", "2021-05-01T00:00:00Z", resolved="2023-02-01T00:00:00Z", resolution="FIXED"),
            _report("50", "2019-06-01T00:00:00Z", resolved="2019-07-01T00:00:00Z", resolution="FIXED"),
            _report("1", "2018-01-01T00:00:00Z", resolution="FIXED"),
        ]
        associations = [
            _assoc("100", "999, 999"),
            _assoc("100", "10, 10"),
            _assoc("20", "11"),
            _assoc("20", "12"),
            _assoc("20", "10"),
            _assoc("100", "80"),
            _assoc("30", "30"),
            _assoc("40", "10"),
            _assoc("50", "1"),
            _assoc("81", "81"),
        ]
        cls.result = pipeline.run_pipeline(reports, associations)

    def _edge_reasons(self):
        return [
            (item["query_id"], item["target_id"], item["reason"])
            for item in self.result["exclusions"]
            if item["kind"] == "edge"
        ]

    def test_duplicate_wins_over_missing_endpoint_and_dedups_same_cell(self) -> None:
        edges = self._edge_reasons()
        self.assertEqual(edges.count(("100", "999", "endpoint_missing")), 1)
        self.assertEqual(edges.count(("100", "999", "duplicate_edge")), 1)
        self.assertEqual(edges.count(("100", "10", "duplicate_edge")), 1)

    def test_future_and_same_time_win_over_q_not_duplicate(self) -> None:
        edges = self._edge_reasons()
        self.assertIn(("20", "11", "future"), edges)
        self.assertIn(("20", "12", "same_time"), edges)
        self.assertIn(("20", "10", "q_not_duplicate"), edges)
        self.assertNotIn(("20", "11", "q_not_duplicate"), edges)
        self.assertNotIn(("20", "12", "q_not_duplicate"), edges)

    def test_self_loop_and_unavailable_precedence(self) -> None:
        pre = self.result["pre_clean"]["edge_counts"]
        post = self.result["post_clean"]["edge_counts"]
        self.assertEqual(pre["reasons"]["self_loop"], 2)
        self.assertEqual(pre["reasons"]["endpoint_unavailable"], 0)
        self.assertEqual(post["reasons"]["self_loop"], 1)
        self.assertEqual(post["reasons"]["endpoint_unavailable"], 2)
        edges = self._edge_reasons()
        self.assertNotIn(("81", "81", "self_loop"), edges)
        self.assertIn(("30", "30", "self_loop"), edges)
        self.assertIn(("100", "80", "endpoint_unavailable"), edges)

    def test_q_not_duplicate_wins_over_split_and_late_label(self) -> None:
        edges = self._edge_reasons()
        self.assertIn(("40", "10", "q_not_duplicate"), edges)
        self.assertIn(("50", "1", "q_not_duplicate"), edges)
        pre = self.result["pre_clean"]["edge_counts"]
        post = self.result["post_clean"]["edge_counts"]
        for counts in (pre, post):
            self.assertEqual(counts["reasons"]["late_label"], 0)
            self.assertEqual(counts["reasons"]["created_out_of_range"], 0)
            self.assertEqual(counts["reasons"]["usable"], 2 if counts is pre else 1)
            self.assertEqual(sum(counts["reasons"].values()), counts["raw_edges"])
            self.assertEqual(counts["raw_edges"], 12)
        self.assertEqual(self.result["post_clean"]["direct_by_q"], {"100": ["10"]})


class LabelsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _new_temp_dir("issuelens-labels")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_rows(self, name: str, rows) -> Path:
        path = self.tmp / name
        path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
            encoding="utf-8",
            newline="\n",
        )
        return path

    def test_reads_direct_and_related_qrels(self) -> None:
        self._write_rows(
            "train.jsonl",
            [
                {"query_id": "1", "direct_target_ids": ["10", "11"], "related_ids": ["10", "11", "12"]},
                {"query_id": "2", "direct_target_ids": ["20"], "related_ids": ["20"]},
                {"query_id": "3", "direct_target_ids": ["30"], "related_ids": ["30", "31"]},
            ],
        )
        qrels = labels.load_split_qrels(self.tmp, "train")
        self.assertEqual(set(qrels["1"]), {"direct_target_ids", "related_ids"})
        self.assertEqual(qrels["1"]["direct_target_ids"], ("10", "11"))
        self.assertEqual(qrels["1"]["related_ids"], ("10", "11", "12"))
        self.assertEqual(qrels["2"]["direct_target_ids"], ("20",))
        self.assertEqual(qrels["3"]["direct_target_ids"], ("30",))
        direct = labels.load_train_direct_targets(self.tmp)
        self.assertEqual(direct, {"1": ("10", "11"), "2": ("20",), "3": ("30",)})
        reader = labels.TrainingLabelReader(self.tmp)
        self.assertEqual(reader.query_ids(), ["1", "2", "3"])
        self.assertEqual(reader.direct_targets("1"), ("10", "11"))
        self.assertEqual(reader.direct_targets("999"), ())

    def test_rejects_duplicate_and_incomplete_rows(self) -> None:
        self._write_rows(
            "train.jsonl",
            [
                {"query_id": "1", "direct_target_ids": ["2"], "related_ids": ["2"]},
                {"query_id": "1", "direct_target_ids": ["3"], "related_ids": ["3"]},
            ],
        )
        with self.assertRaises(ValueError):
            labels.load_split_qrels(self.tmp, "train")
        self._write_rows(
            "train.jsonl",
            [{"query_id": "1", "direct_target_ids": ["2", "4"], "related_ids": ["2"]}],
        )
        with self.assertRaises(ValueError):
            labels.load_split_qrels(self.tmp, "train")
        self._write_rows("train.jsonl", [{"query_id": "1", "related_ids": ["2"]}])
        with self.assertRaises((KeyError, ValueError)):
            labels.load_split_qrels(self.tmp, "train")

    def test_training_reader_only_accesses_train_direct_targets(self) -> None:
        self._write_rows(
            "train.jsonl",
            [{"query_id": "1", "direct_target_ids": ["10"], "related_ids": ["10", "11"]}],
        )
        (self.tmp / "validation.jsonl").mkdir()
        (self.tmp / "holdout.jsonl").write_text("not valid json\n", encoding="utf-8")
        self.assertEqual(labels.load_train_direct_targets(self.tmp), {"1": ("10",)})
        reader = labels.TrainingLabelReader(self.tmp)
        self.assertEqual(reader.query_ids(), ["1"])
        self.assertEqual(reader.direct_targets("1"), ("10",))
        self.assertNotIn("11", reader.direct_targets("1"))
        self.assertEqual(reader.direct_targets("2"), ())

    def test_training_reader_does_not_require_related_ids(self) -> None:
        self._write_rows("train.jsonl", [{"query_id": "1", "direct_target_ids": ["10"]}])
        self.assertEqual(labels.load_train_direct_targets(self.tmp), {"1": ("10",)})
        with self.assertRaises(KeyError):
            labels.load_split_qrels(self.tmp, "train")

    def test_unknown_candidates_are_not_counted_as_negatives(self) -> None:
        entry = {
            "direct_target_ids": ("10",),
            "related_ids": ("10", "12"),
        }
        statuses = labels.classify_candidates(entry, ["10", "11", "12"])
        self.assertEqual(statuses, {"10": "relevant", "11": "unknown", "12": "unknown"})
        self.assertNotIn("negative", statuses.values())


class ReplayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = _new_temp_dir("issuelens-replay")
        self.corpus_path = self.tmp / "reports.jsonl"
        lines = [
            {"id": "1", "created_utc": "2020-01-01T00:00:00Z", "title": "Old", "body": "old body"},
            {"id": "2", "created_utc": "2021-01-01T00:00:00Z", "title": "Twin A", "body": "a"},
            {"id": "3", "created_utc": "2021-01-01T00:00:00Z", "title": "Twin B", "body": "b"},
            {"id": "4", "created_utc": "2021-06-01T00:00:00Z", "title": "Query", "body": "q"},
            {"id": "5", "created_utc": "2022-01-01T00:00:00Z", "title": "Future", "body": "f"},
            {"id": "6", "created_utc": "2021-06-01T00:00:00Z", "title": "Same time", "body": "s"},
            {
                "id": "7",
                "created_utc": "2021-06-01T08:00:00+08:00",
                "title": "Same instant offset",
                "body": "o",
            },
        ]
        self.corpus_path.write_text(
            "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
            encoding="utf-8",
            newline="\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_strict_temporal_visibility_hides_same_time_self_and_future(self) -> None:
        corpus = replay.ReplayCorpus.from_reports_jsonl(self.corpus_path)
        self.assertEqual(list(corpus.candidate_ids("4")), ["1", "2", "3"])
        self.assertEqual(corpus.candidate_count("4"), 3)
        self.assertEqual([r.id for r in corpus.iter_candidates("4")], ["1", "2", "3"])
        self.assertEqual(len(list(corpus.iter_all())), 7)
        self.assertTrue(corpus.is_visible("4", "1"))
        self.assertFalse(corpus.is_visible("4", "4"))
        self.assertFalse(corpus.is_visible("4", "5"))
        self.assertFalse(corpus.is_visible("4", "6"))
        self.assertFalse(corpus.is_visible("4", "7"))
        self.assertFalse(corpus.is_visible("4", "999"))
        meta = corpus.query_meta("4")
        self.assertEqual(
            meta,
            {
                "query_id": "4",
                "created_utc": "2021-06-01T00:00:00Z",
                "candidate_count": 3,
                "total_reports": 7,
            },
        )
        with self.assertRaises(KeyError):
            corpus.query("missing")

    def test_record_exposes_only_id_title_body(self) -> None:
        corpus = replay.ReplayCorpus.from_reports_jsonl(self.corpus_path)
        record = corpus.query("4")
        self.assertEqual([f.name for f in dataclasses.fields(record)], ["id", "title", "body"])
        self.assertEqual(record.scoring_fields(), ("Query", "q"))

    def test_rejects_private_paths_and_label_fields(self) -> None:
        for path in (
            PROJECT_ROOT / "data" / "private" / "qrels" / "train.jsonl",
            PROJECT_ROOT / "data" / "private" / "exclusions.jsonl",
        ):
            with self.assertRaises(ValueError):
                replay.ReplayCorpus.from_reports_jsonl(path)
        bad = self.tmp / "label_report.jsonl"
        bad.write_text(
            json.dumps(
                {
                    "id": "1",
                    "created_utc": "2020-01-01T00:00:00Z",
                    "title": "x",
                    "body": "y",
                    "direct_target_ids": ["2"],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            replay.ReplayCorpus.from_reports_jsonl(bad)
        qrels_like = self.tmp / "qrels_like.jsonl"
        qrels_like.write_text(
            json.dumps({"query_id": "1", "direct_target_ids": ["2"], "related_ids": ["2"]}) + "\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            replay.ReplayCorpus.from_reports_jsonl(qrels_like)

    def test_rejects_external_private_paths_across_case_symlinks_and_separators(self) -> None:
        valid_line = json.dumps(
            {
                "id": "1",
                "created_utc": "2020-01-01T00:00:00Z",
                "title": "Public report",
                "body": "public body",
            }
        ) + "\n"
        public = self.tmp / "public-corpus" / "reports.jsonl"
        public.parent.mkdir()
        public.write_text(valid_line, encoding="utf-8")
        loaded = replay.ReplayCorpus.from_reports_jsonl(public)
        self.assertEqual([record.id for record in loaded.iter_all()], ["1"])

        external_private = (
            self.tmp / "external-root" / "data" / "private" / "qrels" / "train.jsonl"
        )
        external_private.parent.mkdir(parents=True)
        external_private.write_text(valid_line, encoding="utf-8")
        case_private = self.tmp / "external-case" / "DATA" / "PRIVATE" / "labels.jsonl"
        case_private.parent.mkdir(parents=True)
        case_private.write_text(valid_line, encoding="utf-8")
        paths = [
            external_private,
            Path(str(external_private).replace("\\", "/")),
            Path(str(external_private).replace(os.sep, "/")),
            case_private,
        ]
        if os.name == "nt":
            mixed = str(external_private).replace("\\", "/", 1)
            paths.append(Path(mixed))
        for path in paths:
            with self.subTest(path=str(path)):
                with self.assertRaisesRegex(ValueError, "private"):
                    replay.ReplayCorpus.from_reports_jsonl(path)

        def _make_directory_link(link: Path, target: Path) -> bool:
            try:
                link.symlink_to(target, target_is_directory=True)
                return True
            except (OSError, NotImplementedError):
                if os.name == "nt":
                    created = subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                        capture_output=True, text=True,
                    )
                    return created.returncode == 0 and link.exists()
                return False

        public_link = self.tmp / "public-corpus-link"
        self.assertTrue(
            _make_directory_link(public_link, public.parent),
            "无法创建目录链接，无法验证符号链接路径解析",
        )
        self.assertEqual(
            [record.id for record in replay.ReplayCorpus.from_reports_jsonl(
                public_link / public.name
            ).iter_all()],
            ["1"],
        )
        private_link = self.tmp / "private-link"
        self.assertTrue(_make_directory_link(private_link, external_private.parent))
        with self.assertRaisesRegex(ValueError, "private"):
            replay.ReplayCorpus.from_reports_jsonl(private_link / external_private.name)

        private_named_link = self.tmp / "alias-root" / "private"
        private_named_link.parent.mkdir()
        self.assertTrue(_make_directory_link(private_named_link, public.parent))
        with self.assertRaisesRegex(ValueError, "private"):
            replay.ReplayCorpus.from_reports_jsonl(private_named_link / public.name)

    def test_replay_module_does_not_import_labels(self) -> None:
        sys.modules.pop("issuelens.labels", None)
        importlib.reload(replay)
        self.assertNotIn("issuelens.labels", sys.modules)


class BuildSafetyTest(unittest.TestCase):
    @requires_raw
    def test_deterministic_rebuild_hashes(self) -> None:
        base = _new_temp_dir("issuelens-build")
        try:
            root_a = base / "a"
            root_b = base / "b"
            root_a.mkdir()
            root_b.mkdir()
            manifest_a = build(root_a, RAW_DIR)
            manifest_b = build(root_b, RAW_DIR)
            self.assertEqual(manifest_a["outputs"], manifest_b["outputs"])
            self.assertEqual(
                (root_a / "reports" / "manifest.json").read_bytes(),
                (root_b / "reports" / "manifest.json").read_bytes(),
            )
            self.assertEqual(
                (root_a / "reports" / "audit.md").read_bytes(),
                (root_b / "reports" / "audit.md").read_bytes(),
            )
            self.assertTrue(manifest_a["reference_checks"]["all_match"])
            self.assertEqual(manifest_a["reference_checks"]["mismatch_count"], 0)
            self.assertEqual(list(root_a.glob(".build-*")), [])
            self.assertEqual(list(root_b.glob(".build-*")), [])
            self.assertEqual(manifest_a["post_clean"]["report_counts"]["usable_reports"], 24758)
            self.assertEqual(manifest_a["post_clean"]["edge_counts"]["usable_edges_total"], 1740)
            corpus = replay.ReplayCorpus.from_reports_jsonl(
                root_a / "data" / "processed" / "reports.jsonl"
            )
            with (root_a / "data" / "private" / "qrels" / "train.jsonl").open(
                encoding="utf-8"
            ) as qrels_file:
                first_qrels = json.loads(qrels_file.readline())
            self.assertEqual(
                set(first_qrels), {"query_id", "direct_target_ids", "related_ids"}
            )
            qrels = {
                split: labels.load_split_qrels(root_a / "data" / "private" / "qrels", split)
                for split in ("train", "validation", "holdout")
            }
            total_direct = 0
            for split, split_qrels in qrels.items():
                self.assertEqual(
                    len(split_qrels),
                    manifest_a["post_clean"]["edge_counts"]["splits"][split]["usable_queries"],
                )
                for qid, entry in split_qrels.items():
                    self.assertEqual(set(entry), {"direct_target_ids", "related_ids"})
                    self.assertTrue(entry["direct_target_ids"])
                    self.assertTrue(
                        set(entry["direct_target_ids"]).issubset(set(entry["related_ids"]))
                    )
                    total_direct += len(entry["direct_target_ids"])
                    for tid in entry["direct_target_ids"]:
                        self.assertNotEqual(qid, tid)
                        self.assertTrue(corpus.is_visible(qid, tid))
            self.assertEqual(total_direct, 1740)
            train_qrels = qrels["train"]
            self.assertTrue(any(len(e["direct_target_ids"]) > 1 for e in train_qrels.values()))
            by_target: dict = {}
            for qid, entry in train_qrels.items():
                for tid in entry["direct_target_ids"]:
                    by_target.setdefault(tid, []).append(qid)
            self.assertTrue(any(len(qids) > 1 for qids in by_target.values()))
            for qid, entry in train_qrels.items():
                candidates = list(corpus.candidate_ids(qid))
                if not set(entry["direct_target_ids"]).issubset(candidates):
                    continue
                if len(candidates) <= len(entry["direct_target_ids"]):
                    continue
                statuses = labels.classify_candidates(entry, candidates)
                self.assertIn("relevant", statuses.values())
                self.assertIn("unknown", statuses.values())
                self.assertNotIn("negative", statuses.values())
                break
            else:
                self.fail("没有找到同时含相关与未知候选的训练查询")
        finally:
            shutil.rmtree(base, ignore_errors=True)

    def test_failed_input_does_not_overwrite_existing_outputs(self) -> None:
        root = _new_temp_dir("issuelens-root")
        bad_raw = _new_temp_dir("issuelens-badraw")
        try:
            (root / "reports").mkdir()
            (root / "data" / "processed").mkdir(parents=True)
            sentinels = {
                root / "reports" / "manifest.json": b'{"sentinel": true}\n',
                root / "reports" / "audit.md": b"sentinel audit\n",
                root / "data" / "processed" / "reports.jsonl": b"sentinel reports\n",
            }
            for path, content in sentinels.items():
                path.write_bytes(content)
            with self.assertRaises(InputValidationError):
                build(root, bad_raw)
            for path, content in sentinels.items():
                self.assertEqual(path.read_bytes(), content)
            self.assertEqual(list(root.glob(".build-*")), [])
        finally:
            shutil.rmtree(root, ignore_errors=True)
            shutil.rmtree(bad_raw, ignore_errors=True)

    def test_corrupt_cached_raw_file_is_not_overwritten(self) -> None:
        raw = _new_temp_dir("issuelens-corruptraw")
        try:
            corrupt = raw / "Firefox_bugs.csv.zip"
            payload = b"not a valid archive"
            corrupt.write_bytes(payload)
            with self.assertRaises(InputValidationError):
                fetch_raw(raw, offline=True)
            self.assertEqual(corrupt.read_bytes(), payload)
            self.assertEqual([p.name for p in raw.iterdir()], ["Firefox_bugs.csv.zip"])
        finally:
            shutil.rmtree(raw, ignore_errors=True)

    def test_publish_rolls_back_previous_files_on_failure(self) -> None:
        root = _new_temp_dir("issuelens-publish")
        try:
            staging = root / "staging"
            staging.mkdir()
            (root / "a.txt").write_text("old a", encoding="utf-8")
            (root / "b.txt").mkdir()
            (staging / "a.txt").write_text("new a", encoding="utf-8")
            (staging / "b.txt").write_text("new b", encoding="utf-8")
            with self.assertRaises(IsADirectoryError):
                publish(root, staging, ["a.txt", "b.txt"])
            self.assertEqual((root / "a.txt").read_text(encoding="utf-8"), "old a")
            self.assertTrue((root / "b.txt").is_dir())
            self.assertTrue((staging / "b.txt").is_file())
        finally:
            shutil.rmtree(root, ignore_errors=True)


class CliTest(unittest.TestCase):
    def _run_with_capture(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main(argv)
        return code, out.getvalue(), err.getvalue()

    @requires_raw
    def test_fetch_cli_outputs_parseable_json(self) -> None:
        code, stdout, stderr = self._run_with_capture(["fetch", "--raw-dir", str(RAW_DIR)])
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual([item["action"] for item in payload], ["verified_local", "verified_local"])

    def test_replay_cli_and_private_corpus_guard(self) -> None:
        tmp = _new_temp_dir("issuelens-cli")
        try:
            corpus = tmp / "reports.jsonl"
            corpus.write_text(
                json.dumps(
                    {"id": "1", "created_utc": "2020-01-01T00:00:00Z", "title": "t", "body": "b"}
                )
                + "\n"
                + json.dumps(
                    {"id": "2", "created_utc": "2021-01-01T00:00:00Z", "title": "q", "body": "b"}
                )
                + "\n"
                + json.dumps(
                    {"id": "3", "created_utc": "2021-01-01T00:00:00Z", "title": "s", "body": "b"}
                )
                + "\n",
                encoding="utf-8",
            )
            code, stdout, stderr = self._run_with_capture(
                ["replay", "2", "--check", "1", "2", "3", "--corpus", str(corpus)]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload["candidate_count"], 1)
            self.assertEqual(payload["visible"], {"1": True, "2": False, "3": False})
            private = PROJECT_ROOT / "data" / "private" / "qrels" / "train.jsonl"
            code, _stdout, stderr = self._run_with_capture(
                ["replay", "1", "--corpus", str(private)]
            )
            self.assertEqual(code, 1)
            self.assertIn("data/private", stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
