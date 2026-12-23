import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from issuelens import benchmark, comparison, config, gate


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


class BootstrapTest(unittest.TestCase):
    def test_resampling_preserves_pairing(self):
        settings = {"samples": 1000, "seed": 19}
        equal_systems = [(1.0, 1.0), (0.0, 0.0), (0.5, 0.5)]
        self.assertEqual(comparison.paired_bootstrap(equal_systems, **settings)["ci95"], [0, 0])
        opposing_systems = [(0.0, 1.0), (1.0, 0.0), (0.0, 1.0)]
        first = comparison.paired_bootstrap(opposing_systems, **settings)
        self.assertEqual(first, comparison.paired_bootstrap(opposing_systems, **settings))
        self.assertAlmostEqual(first["delta"], 1 / 3)
        self.assertAlmostEqual(first["delta"], first["candidate"] - first["baseline"])
        self.assertEqual(first["ci95"], [-1, 1])

    def test_empty_and_single_query_have_no_interval(self):
        for pairs, delta in [([], None), ([(0.5, 1)], 0.5)]:
            result = comparison.paired_bootstrap(pairs, samples=100, seed=19)
            self.assertEqual(result["queries"], len(pairs))
            self.assertEqual(result["delta"], delta)
            self.assertIsNone(result["ci95"])


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.corpus = self.root / "reports.jsonl"
        self.validation = self.root / "validation.jsonl"
        self.holdout = self.root / "holdout.jsonl"
        self.protocol_path = self.root / "comparison_protocol.json"
        self.candidate_path = self.root / "candidate.json"

        write_jsonl(self.corpus, [
            {"id": str(i), "created_utc": f"2023-01-0{i}T00:00:00Z", "title": title, "body": ""}
            for i, title in enumerate(["Crash", "Other", "  crash  ", "Crash ERR_TAB_123 123.0"], 1)
        ])
        rows = [
            {"query_id": "3", "direct_target_ids": ["1", "2"], "related_ids": ["1", "2"]},
            {"query_id": "4", "direct_target_ids": ["1"], "related_ids": ["1", "2"]},
        ]
        write_jsonl(self.validation, rows)
        write_jsonl(self.holdout, rows[1:])
        protocol = comparison.load_protocol()
        protocol["corpus_sha256"] = benchmark.file_sha256(self.corpus)
        protocol["qrels_sha256"] = {
            split: benchmark.file_sha256(self.root / f"{split}.jsonl")
            for split in ("validation", "holdout")
        }
        protocol["bootstrap"]["samples"] = 100
        self.protocol_path.write_text(json.dumps(protocol), encoding="utf-8")
        self.protocol_expected_sha256 = comparison.digest_json(protocol)
        self.artifact = {
            "schema": comparison.RANKINGS_SCHEMA,
            "split": "validation",
            "corpus_sha256": protocol["corpus_sha256"],
            "candidate_sha256": "1" * 64,
            "top_k": 20,
            "rankings": {"4": [], "3": ["2"]},
        }

    def run_comparison(self, *, frozen=None):
        self.candidate_path.write_text(json.dumps(self.artifact), encoding="utf-8")
        return comparison.compare(
            corpus_path=self.corpus,
            qrels_dir=self.root,
            protocol_path=self.protocol_path,
            expected_protocol_sha256=self.protocol_expected_sha256,
            candidate_path=self.candidate_path,
            frozen_candidate_sha256=frozen,
        )

    def test_rejects_seed_mutation_without_trusted_digest(self):
        protocol = comparison.load_protocol()
        self.assertEqual(
            comparison.digest_json(protocol), comparison.EXPECTED_PROTOCOL_SHA256
        )
        mutated = copy.deepcopy(protocol)
        mutated["bootstrap"]["seed"] += 1
        mutated_path = self.root / "mutated_seed_protocol.json"
        mutated_path.write_text(json.dumps(mutated), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "digest"):
            comparison.load_protocol(mutated_path)
        with self.assertRaisesRegex(ValueError, "digest"):
            comparison.compare(
                corpus_path=self.corpus,
                qrels_dir=self.root,
                protocol_path=mutated_path,
            )
        mutated["protocol_sha256"] = comparison.digest_json(mutated)
        mutated_path.write_text(json.dumps(mutated), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "digest"):
            comparison.load_protocol(mutated_path)

        with self.assertRaisesRegex(ValueError, "digest"):
            comparison.load_protocol(self.protocol_path)
        custom = comparison.load_protocol(
            self.protocol_path, expected_sha256=self.protocol_expected_sha256
        )
        self.assertEqual(custom["bootstrap"]["samples"], 100)

    def test_canonical_and_packaged_protocols_match_trusted_digest_and_are_synced(self):
        source = config.PROJECT_ROOT / "benchmarks" / "comparison_protocol.json"
        packaged = (
            config.PACKAGE_DIR / "resources" / "benchmarks" / "comparison_protocol.json"
        )
        self.assertEqual(source.read_bytes(), packaged.read_bytes())
        for path in (source, packaged):
            with self.subTest(path=str(path)):
                protocol = comparison.load_protocol(path)
                self.assertEqual(
                    comparison.digest_json(protocol),
                    comparison.EXPECTED_PROTOCOL_SHA256,
                )
        mutated = copy.deepcopy(comparison.load_protocol(packaged))
        mutated["bootstrap"]["seed"] += 1
        mutated_path = self.root / "packaged_seed_mutated.json"
        mutated_path.write_text(json.dumps(mutated), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "digest"):
            comparison.load_protocol(mutated_path)

    def test_macro_recall_strata_and_concentration(self):
        result = self.run_comparison()
        self.assertEqual(result["overall"], {
            "queries": 2, "baseline": 0.75, "candidate": 0.25, "delta": -0.5, "ci95": [-1, 0]
        })
        for stratum in ("exact_title", "no_exact_title", "error_code_or_version", "multi_target"):
            self.assertEqual(result["strata"][stratum]["queries"], 1)
            self.assertIsNone(result["strata"][stratum]["ci95"])
        self.assertEqual(result["strata"]["short_text"]["queries"], 2)
        self.assertEqual(result["strata"]["longer_text"]["queries"], 0)
        self.assertEqual(result["target_concentration"], {
            "distinct_direct_targets": 2, "direct_target_edges": 3, "most_frequent_target_query_count": 2
        })

    def test_frozen_identity_and_result_hash_binding(self):
        report = self.run_comparison()
        self.assertEqual(report, self.run_comparison())
        self.assertTrue(comparison.verify_report_digest(report))
        for field in ("protocol_sha256", "corpus_sha256", "qrels_sha256", "baseline_sha256",
                      "candidate_artifact_sha256", "candidate_rankings_sha256"):
            changed = copy.deepcopy(report)
            changed["identity"][field] = "f" * 64
            self.assertFalse(comparison.verify_report_digest(changed))
        changed = copy.deepcopy(report)
        changed["overall"]["delta"] = 0.0
        self.assertFalse(comparison.verify_report_digest(changed))

        self.artifact["rankings"]["3"] = ["1"]
        changed_rankings = self.run_comparison()
        self.assertEqual(report["overall"], changed_rankings["overall"])
        self.assertNotEqual(report["result_sha256"], changed_rankings["result_sha256"])

        with mock.patch.dict(config.RETRIEVAL_RULES, {"bm25_k1": 2.0}):
            with self.assertRaisesRegex(ValueError, "BM25 rules"):
                self.run_comparison()
        self.validation.write_bytes(self.validation.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "qrels SHA-256"):
            self.run_comparison()
        saved = self.corpus.read_bytes()
        self.corpus.write_bytes(saved + b"\n")
        self.artifact["corpus_sha256"] = benchmark.file_sha256(self.corpus)
        with self.assertRaisesRegex(ValueError, "Corpus SHA-256"):
            self.run_comparison()

    def test_holdout_isolated_from_validation_and_gate(self):
        expected = self.run_comparison()
        report = benchmark.run_benchmark(
            real=True, snapshot_corpus=self.corpus, snapshot_qrels=self.root
        )
        policy = gate.load_policy()
        self.assertNotIn("real", policy)

        def run_gate():
            return gate.evaluate_gate(
                report, policy, required_real_split="validation",
                snapshot_corpus=self.corpus, snapshot_qrels=self.root,
            )

        gate_result = run_gate()
        self.assertTrue(gate_result["passed"], gate_result["failed_checks"])
        self.holdout.unlink()
        report["real"]["splits"]["holdout"] = {"recall_at_20": -1}
        report["real"]["qrels_sha256"]["holdout"] = "irrelevant"
        self.assertEqual(expected, self.run_comparison())
        self.assertEqual(gate_result, run_gate())
        with self.assertRaisesRegex(ValueError, "holdout"):
            gate.run_gate(real=True, real_split="holdout", snapshot_corpus=self.corpus,
                          snapshot_qrels=self.root)

    def test_final_holdout_requires_matching_freeze_and_separate_artifact(self):
        self.artifact.update(split="holdout", rankings={"4": ["1"]})
        with self.assertRaisesRegex(ValueError, "split"):
            self.run_comparison()
        with self.assertRaisesRegex(ValueError, "declared final freeze"):
            self.run_comparison(frozen="2" * 64)
        result = self.run_comparison(frozen="1" * 64)
        self.assertEqual(result["purpose"], "final_evaluation")
        self.assertEqual(result["overall"]["queries"], 1)

    def test_rejects_incomplete_or_invisible_rankings(self):
        self.artifact["rankings"] = {"3": ["2"]}
        with self.assertRaisesRegex(ValueError, "exactly the frozen query set"):
            self.run_comparison()
        self.artifact["rankings"]["4"] = []
        self.artifact["rankings"]["3"] = ["4"]
        with self.assertRaisesRegex(ValueError, "invisible"):
            self.run_comparison()

