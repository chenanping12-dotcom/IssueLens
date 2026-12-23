"""验收反例。只操作临时生成的虚构工单，不移动项目数据。"""

import json
import shutil
import unittest

from issuelens import replay
from issuelens.build import export_data
from issuelens.pipeline import run_pipeline
from tests.test_stage1 import _assoc, _new_temp_dir, _report


class ReplayContractTest(unittest.TestCase):
    def setUp(self):
        self.root = _new_temp_dir("issuelens-contract")
        self.addCleanup(shutil.rmtree, self.root)
        self.reports = [
            _report("1", "2020-05-01T00:00:00Z", summary="历史工单", description=""),
            _report("2", "2022-11-20T00:00:00Z", resolved="2023-03-01T00:00:00Z",
                    resolution="DUPLICATE"),
            _report("3", "2022-12-01T00:00:00Z", resolved="2022-12-02T00:00:00Z",
                    resolution="DUPLICATE"),
            _report("4", "2024-01-03T00:00:00Z"),
        ]
        self.links = [_assoc("2", "1"), _assoc("3", "1")]

    def snapshot(self, folder):
        base = self.root / folder
        result = run_pipeline(self.reports, self.links)
        export_data(base, result)
        return result, base

    @staticmethod
    def history(corpus_path):
        corpus = replay.ReplayCorpus.from_reports_jsonl(corpus_path)
        return [(r.id, r.scoring_fields()) for r in corpus.iter_candidates("3")]

    def test_future_changes_and_absent_labels_do_not_alter_history(self):
        _, before = self.snapshot("before")
        self.reports[0].update(Resolution="FIXED", Resolved="2025-01-01T00:00:00Z")
        self.reports[1].update(Resolution="FIXED", Resolved="2024-04-01T00:00:00Z")
        self.reports[-1].update(Summary="Edited later", Description="Future change")
        self.links.append(_assoc("4", "3"))
        _, after = self.snapshot("after")
        for name in ("data/processed/queries/train.jsonl", "data/private/qrels/train.jsonl"):
            self.assertEqual((before / name).read_bytes(), (after / name).read_bytes())
        expected = self.history(before / "data/processed/reports.jsonl")
        self.assertEqual([q for q, _ in expected], ["1", "2"])
        self.assertEqual(expected[0][1], ("历史工单", ""))
        # 只把共享语料复制到空目录，回放时此处不存在任何标签文件。
        isolated = self.root / "isolated" / "data" / "processed" / "reports.jsonl"
        isolated.parent.mkdir(parents=True)
        shutil.copyfile(after / "data/processed/reports.jsonl", isolated)
        self.assertEqual(self.history(isolated), expected)

    def test_late_query_remains_searchable_but_has_no_supervision(self):
        result, base = self.snapshot("late")
        self.assertEqual([r["reason"] for r in result["exclusions"]
                          if r.get("query_id") == "2"], ["late_label"])
        self.assertIn("2", [q for q, _ in self.history(base / "data/processed/reports.jsonl")])
        for directory in ("data/processed/queries", "data/private/qrels"):
            for name in ("train", "validation", "holdout"):
                lines = (base / directory / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertEqual([json.loads(line)["query_id"] for line in lines],
                                 ["3"] if name == "train" else [])

    def test_five_edges_lose_one_target_after_quarantine(self):
        self.reports.append(_report("5", "2020-06-01T00:00:00Z", description="see #12345"))
        links = [_assoc("3", target) for target in ("1", "1", "2", "5", "3")]
        result = run_pipeline(self.reports, links)
        for stage, targets in (("pre_clean", ["1", "2", "5"]), ("post_clean", ["1", "2"])):
            self.assertEqual(result[stage]["direct_by_q"], {"3": targets})
            counts = result[stage]["edge_counts"]
            self.assertEqual(counts["usable_queries_total"], 1)
            self.assertEqual(counts["reasons"]["duplicate_edge"], 1)
            self.assertEqual(counts["reasons"]["self_loop"], 1)
            self.assertEqual(counts["reasons"]["endpoint_unavailable"], 3 - len(targets))
            self.assertEqual(sum(counts["reasons"].values()), 5)

    def test_one_second_changes_only_the_diagnostic_set_for_query(self):
        self.reports[1]["Resolved"] = self.reports[2]["Created"]
        first, a = self.snapshot("at")
        self.reports[1]["Resolved"] = "2022-11-30T23:59:59Z"
        second, b = self.snapshot("earlier")
        self.assertEqual(first["post_clean"]["direct_by_q"], second["post_clean"]["direct_by_q"])
        self.assertEqual(first["post_clean"]["related_by_q"]["3"], ["1"])
        self.assertEqual(second["post_clean"]["related_by_q"]["3"], ["1", "2"])
        self.assertEqual(self.history(a / "data/processed/reports.jsonl"),
                         self.history(b / "data/processed/reports.jsonl"))
