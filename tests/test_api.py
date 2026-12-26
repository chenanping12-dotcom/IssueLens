"""新工单 triage 检索 API 的独立测试。

只使用仓库内固定合成语料、临时目录与本地回环 HTTP；不读取真实工单正文，
不访问 data/private，不联网，不固定硬件性能断言。
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from issuelens import api, benchmark, config
from issuelens.__main__ import main as cli_main
from tests.test_stage1 import _new_temp_dir


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(argv)
    return code, out.getvalue(), err.getvalue()


def _parse_utc(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def _format_utc(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _fixture_rows() -> dict:
    rows = {}
    for line in benchmark.DEFAULT_CORPUS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        row["_created"] = _parse_utc(row["created_utc"])
        rows[row["id"]] = row
    return rows


def _write_corpus(path: Path, rows: list) -> None:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


class SearchServiceContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = _fixture_rows()
        cls.stage2 = api.RetrievalService.from_corpus_path(benchmark.DEFAULT_CORPUS)
        cls.bm25 = api.RetrievalService.from_corpus_path(benchmark.DEFAULT_CORPUS, retriever="bm25")

    def test_stage2_selection_is_bound_to_frozen_candidate_with_proven_gain(self) -> None:
        evidence_path = Path(__file__).resolve().parent / "fixtures" / "stage2_evidence.json"
        summary = json.loads(evidence_path.read_text(encoding="utf-8"))
        self.assertEqual(summary["holdout_accessed"], False)
        validation = {
            item["name"]: item for item in summary["validation_ablations"]
        }["qtf_char_tb_rrf_eq"]
        # Phase B 的 train 窗口与 validation 都只记录了等权融合 qtf_char_tb_norm_50；
        # 它与本 API 采用的 RRF 等权融合在 validation 上分数完全相同（0.5707）。
        validation_alt = {
            item["name"]: item for item in summary["validation_ablations"]
        }["qtf_char_tb_norm_50"]
        train = {item["mode"]: item for item in summary["train_sanity_check"]}["qtf_char_tb_norm_50"]
        self.assertEqual(
            validation["overall"]["candidate"], validation_alt["overall"]["candidate"]
        )
        self.assertEqual(api.STAGE2_SPEC.candidate_sha256(), api.STAGE2_CANDIDATE_SHA256)
        self.assertEqual(validation["identity"]["candidate_sha256"], api.STAGE2_CANDIDATE_SHA256)
        self.assertEqual(validation["params"], api.STAGE2_SPEC.params)
        self.assertTrue(validation["synthetic_suite"]["passed_policy_thresholds"])
        self.assertEqual(summary["holdout_accessed"], False)
        self.assertGreater(validation["overall"]["delta"], 0.0)
        self.assertGreater(validation["overall"]["ci95"][0], 0.0)
        self.assertGreater(train["paired_vs_bm25"]["delta"], 0.0)
        self.assertGreater(train["paired_vs_bm25"]["ci95"][0], 0.0)
        self.assertEqual(self.stage2.retriever, "qtf_char_tb_rrf_eq")
        self.assertIn("stage2", self.stage2.retrieval_version)
        self.assertIn("qtf_char_tb_rrf_eq", self.stage2.retrieval_version)
        self.assertEqual(self.stage2.candidate_sha256, api.STAGE2_CANDIDATE_SHA256)
        self.assertNotEqual(self.stage2.retrieval_sha256, api.STAGE2_CANDIDATE_SHA256)
        metadata = self.stage2.retrieval_metadata()
        self.assertEqual(metadata["candidate_sha256"], api.STAGE2_CANDIDATE_SHA256)
        self.assertEqual(metadata["sha256"], self.stage2.retrieval_sha256)
        self.assertEqual(metadata["runtime_hash_schema"], "issuelens-retrieval-runtime/v1")
        expected_deps = {}
        for relative in ("issuelens/retrieval.py", "issuelens/replay.py", "issuelens/pipeline.py"):
            source = (config.PROJECT_ROOT / relative).read_bytes()
            expected_deps[relative] = hashlib.sha256(source).hexdigest()
        self.assertEqual(metadata["dependencies"], expected_deps)
        self.assertEqual(
            self.stage2.retrieval_sha256,
            api._runtime_sha256(api.STAGE2_CANDIDATE_SHA256, expected_deps),
        )
        self.assertEqual(self.bm25.retriever, "bm25")
        self.assertIn("bm25", self.bm25.retrieval_version)
        self.assertNotEqual(self.bm25.retrieval_sha256, self.stage2.retrieval_sha256)
        self.assertEqual(self.bm25.retrieval_metadata()["dependencies"], expected_deps)

    def test_bm25_custom_parameters_are_reflected_in_metadata_and_hash(self) -> None:
        default_metadata = self.bm25.retrieval_metadata()
        custom = api.RetrievalService.from_corpus_path(
            benchmark.DEFAULT_CORPUS, retriever="bm25", k1=1.7, b=0.6
        )
        metadata = custom.retrieval_metadata()
        self.assertEqual(metadata["params"]["k1"], 1.7)
        self.assertEqual(metadata["params"]["b"], 0.6)
        self.assertEqual(metadata["params"]["default_top_k"], 10)
        self.assertEqual(metadata["params"]["max_top_k"], 50)
        self.assertNotEqual(metadata["params"], default_metadata["params"])
        self.assertNotEqual(metadata["candidate_sha256"], default_metadata["candidate_sha256"])
        self.assertNotEqual(custom.retrieval_sha256, self.bm25.retrieval_sha256)
        self.assertNotEqual(custom.retrieval_sha256, api.STAGE2_CANDIDATE_SHA256)
        self.assertEqual(
            custom.retrieval_sha256,
            api._runtime_sha256(metadata["candidate_sha256"], metadata["dependencies"]),
        )

    def test_search_matches_replay_exactly_for_every_fixture_query(self) -> None:
        for service in (self.stage2, self.bm25):
            with self.subTest(retriever=service.retriever):
                for query_id, row in self.rows.items():
                    with self.subTest(query_id=query_id):
                        cutoff = _format_utc(row["_created"])
                        replay_payload = service.query(query_id, top_k=5, include_text=False)
                        search_payload = service.search(
                            row["title"], row["body"], cutoff=cutoff, top_k=5
                        )
                        self.assertEqual(
                            [(item["id"], item["score"]) for item in search_payload["results"]],
                            [(item["id"], item["score"]) for item in replay_payload["results"]],
                        )
                        self.assertEqual(
                            search_payload["candidate_count"], replay_payload["candidate_count"]
                        )
                        ids = [item["id"] for item in search_payload["results"]]
                        self.assertNotIn(query_id, ids)
                        for candidate_id in ids:
                            self.assertLess(self.rows[candidate_id]["_created"], row["_created"])

    def test_strict_cutoff_boundary_excludes_same_time_future_and_returns_empty(self) -> None:
        tmp = _new_temp_dir("issuelens-search-cutoff")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path = tmp / "reports.jsonl"
        text_title = "Pinned tabs vanish after restart ERR_TRIAGE_1"
        text_body = "All pinned tabs are lost when the browser restarts with error ERR_TRIAGE_1."
        _write_corpus(
            corpus_path,
            [
                {"id": "1", "created_utc": "2020-01-01T00:00:00Z", "title": text_title, "body": text_body},
                {"id": "2", "created_utc": "2020-01-02T00:00:00Z", "title": text_title, "body": text_body},
                {"id": "3", "created_utc": "2020-01-02T00:00:00Z", "title": text_title, "body": text_body},
                {"id": "4", "created_utc": "2020-01-03T00:00:00Z", "title": text_title, "body": text_body},
            ],
        )
        service = api.RetrievalService.from_corpus_path(corpus_path)
        created = {
            "1": _parse_utc("2020-01-01T00:00:00Z"),
            "2": _parse_utc("2020-01-02T00:00:00Z"),
            "3": _parse_utc("2020-01-02T00:00:00Z"),
            "4": _parse_utc("2020-01-03T00:00:00Z"),
        }
        cases = [
            ("2020-01-01T00:00:00Z", 0, []),
            ("2020-01-02T00:00:00Z", 1, ["1"]),
            ("2020-01-03T00:00:00Z", 3, ["1", "2", "3"]),
            ("2020-01-04T00:00:00Z", 4, ["1", "2", "3", "4"]),
        ]
        for cutoff, visible, expected in cases:
            with self.subTest(cutoff=cutoff):
                payload = service.search(text_title, text_body, cutoff=cutoff, top_k=10)
                ids = [item["id"] for item in payload["results"]]
                self.assertEqual(payload["candidate_count"], visible)
                self.assertEqual(sorted(ids, key=int), expected)
                cutoff_dt = _parse_utc(cutoff)
                for candidate_id in ids:
                    self.assertLess(created[candidate_id], cutoff_dt)
                for hidden in ("2", "3", "4"):
                    if cutoff_dt <= created[hidden]:
                        self.assertNotIn(hidden, ids)
                if not ids:
                    self.assertEqual(payload["status"], "empty")
                    self.assertEqual(payload["empty_reason"], "no_candidates_before_cutoff")
        # 同一时刻的 +08:00 被拒绝，UTC 两种写法等价。
        with self.assertRaises(ValueError):
            service.search(text_title, cutoff="2020-01-02T08:00:00+08:00")
        z_payload = service.search(text_title, cutoff="2020-01-02T00:00:00Z", top_k=5)
        offset_payload = service.search(text_title, cutoff="2020-01-02T00:00:00+00:00", top_k=5)
        self.assertEqual(z_payload["cutoff_utc"], "2020-01-02T00:00:00Z")
        self.assertEqual(z_payload["results"], offset_payload["results"])

    def test_cutoff_validation_empty_status_and_evidence(self) -> None:
        for bad in (
            None, "", "   ", "2020-01-01", "2020-01-01T00:00:00",
            "2020-01-01T00:00:00+08:00", "not-a-time", 123, True,
            "2020-01-01T00:00:00.1234567Z",
            "2020-01-01T00:00:00.123456789+00:00",
        ):
            with self.subTest(cutoff=bad), self.assertRaises(ValueError):
                self.stage2.search("crash", cutoff=bad)
        micros = self.stage2.search(
            "Pinned tabs lost", cutoff="2021-05-02T00:00:00.123456Z", top_k=1
        )
        self.assertEqual(micros["cutoff_utc"], "2021-05-02T00:00:00.123456Z")
        empty = self.stage2.search("qqqzzzxxx", cutoff="2021-05-02T00:00:00Z", top_k=5)
        self.assertEqual(empty["status"], "empty")
        self.assertFalse(empty["low_confidence"])
        self.assertEqual(empty["empty_reason"], "no_matching_terms")
        self.assertEqual(empty["results"], [])
        self.assertGreater(empty["candidate_count"], 0)
        punctuation = self.stage2.search("!!! ???", cutoff="2021-05-02T00:00:00Z")
        self.assertEqual(punctuation["status"], "empty")
        self.assertEqual(punctuation["empty_reason"], "no_matching_terms")

        low = self.stage2.search("the and of", cutoff="2021-05-02T00:00:00Z", top_k=3)
        self.assertEqual(low["status"], "low_confidence")
        self.assertTrue(low["low_confidence"])
        self.assertTrue(low["results"])
        self.assertLess(low["results"][0]["score"], api.LOW_CONFIDENCE_THRESHOLDS["qtf_char_tb_rrf_eq"])
        self.assertEqual(set(low["results"][0]), {"rank", "id", "score"})

        ok = self.stage2.search(
            "Pinned tabs lost after restart",
            "All pinned tabs are lost when the browser is restarted.",
            cutoff="2021-05-02T00:00:00Z",
            top_k=3,
            include_evidence=True,
        )
        self.assertEqual(ok["status"], "ok")
        self.assertFalse(ok["low_confidence"])
        evidence = ok["results"][0]["evidence"]
        self.assertEqual(set(evidence), {"title", "snippet", "created_utc", "source"})
        self.assertEqual(evidence["source"], "合成演示夹具")
        self.assertRegex(evidence["created_utc"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertLessEqual(len(evidence["title"]), api.MAX_EVIDENCE_TITLE_CHARS)
        self.assertLessEqual(len(evidence["snippet"]), api.MAX_EVIDENCE_SNIPPET_CHARS)
        self.assertNotIn("\n", evidence["snippet"])
        raw = json.dumps(ok, ensure_ascii=False)
        for hidden in ("direct_target_ids", "related_ids", "leaks"):
            self.assertNotIn(hidden, raw)
        self.assertNotIn('"body"', raw)

    def test_evidence_truncates_long_candidate_text(self) -> None:
        tmp = _new_temp_dir("issuelens-search-evidence")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path = tmp / "reports.jsonl"
        _write_corpus(
            corpus_path,
            [
                {
                    "id": "1",
                    "created_utc": "2020-01-01T00:00:00Z",
                    "title": ("crash dialog " * 40).strip(),
                    "body": ("crash dialog " * 200).strip(),
                }
            ],
        )
        service = api.RetrievalService.from_corpus_path(corpus_path)
        payload = service.search(
            "crash dialog", cutoff="2020-01-02T00:00:00Z", top_k=1, include_evidence=True
        )
        self.assertEqual(payload["results"][0]["id"], "1")
        evidence = payload["results"][0]["evidence"]
        self.assertEqual(evidence["created_utc"], "2020-01-01T00:00:00Z")
        self.assertEqual(evidence["source"], "reports.jsonl")
        self.assertEqual(len(evidence["title"]), api.MAX_EVIDENCE_TITLE_CHARS)
        self.assertEqual(len(evidence["snippet"]), api.MAX_EVIDENCE_SNIPPET_CHARS)
        self.assertTrue(evidence["snippet"].endswith("…"))

    def test_field_limits_top_k_and_validation(self) -> None:
        cutoff = "2021-05-02T00:00:00Z"
        for title in ("", "   ", None, 123):
            with self.subTest(title=title), self.assertRaises(ValueError):
                self.stage2.search(title, cutoff=cutoff)
        for body in (None, 123, ["x"]):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.stage2.search("crash", body, cutoff=cutoff)
        with self.assertRaises(ValueError):
            self.stage2.search("x" * (api.MAX_TITLE_CHARS + 1), cutoff=cutoff)
        with self.assertRaises(ValueError):
            self.stage2.search("crash", "x" * (api.MAX_BODY_CHARS + 1), cutoff=cutoff)
        self.assertEqual(self.stage2.search("x" * api.MAX_TITLE_CHARS, cutoff=cutoff)["status"], "empty")
        self.assertEqual(
            self.stage2.search("qqqzzzxxx", "x" * api.MAX_BODY_CHARS, cutoff=cutoff)["status"], "empty"
        )
        for k in (1, 2, api.config.RETRIEVAL_RULES["max_top_k"]):
            with self.subTest(top_k=k):
                payload = self.stage2.search("Pinned tabs lost", cutoff=cutoff, top_k=k)
                self.assertEqual(payload["top_k"], k)
                self.assertLessEqual(len(payload["results"]), k)
        for bad in (0, -1, api.config.RETRIEVAL_RULES["max_top_k"] + 1, True, "3", 2.5):
            with self.subTest(top_k=bad), self.assertRaises(ValueError):
                self.stage2.search("crash", cutoff=cutoff, top_k=bad)
        self.assertEqual(self.stage2.search("crash", cutoff=cutoff)["top_k"], 10)
        with self.assertRaises(ValueError):
            self.stage2.search("crash", cutoff=cutoff, include_evidence="yes")
        with self.assertRaises(ValueError):
            api.RetrievalService.from_corpus_path(benchmark.DEFAULT_CORPUS, retriever="nope")
        with self.assertRaises(ValueError):
            api.RetrievalService.from_corpus_path(benchmark.DEFAULT_CORPUS, k1=1.2)
        private = config.PROJECT_ROOT / "data" / "private" / "qrels" / "train.jsonl"
        with self.assertRaises(ValueError):
            api.RetrievalService.from_corpus_path(private)
        external = _new_temp_dir("issuelens-external-private")
        self.addCleanup(shutil.rmtree, external, True)
        external_private = external / "data" / "private" / "qrels" / "train.jsonl"
        external_private.parent.mkdir(parents=True)
        external_private.write_text(
            '{"id":"1","created_utc":"2020-01-01T00:00:00Z","title":"x","body":"y"}\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "private"):
            api.RetrievalService.from_corpus_path(external_private)

    def test_replay_query_contract_is_preserved(self) -> None:
        payload = self.stage2.query("900104", top_k=2, include_text=False)
        self.assertEqual(payload["query_id"], "900104")
        self.assertEqual(payload["results"][0]["id"], "900003")
        self.assertEqual(set(payload["results"][0]), {"rank", "id", "score"})
        self.assertIn("retrieval_version", payload)
        self.assertNotIn("body", payload)
        with self.assertRaises(KeyError):
            self.stage2.query("900999")
        for bad in (0, 51, True, "3", -1):
            with self.subTest(top_k=bad), self.assertRaises(ValueError):
                self.stage2.query("900104", top_k=bad)
        with self.assertRaises(ValueError):
            self.stage2.query("")
        full = self.stage2.query("900104", top_k=1, include_text=True)
        self.assertIn("title", full["results"][0])
        self.assertIn("body", full["results"][0])
        raw = json.dumps(full, ensure_ascii=False)
        for hidden in ("direct_target_ids", "related_ids", "leaks"):
            self.assertNotIn(hidden, raw)


class SearchHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = _fixture_rows()
        cls.logs: list = []
        cls.server = api.create_server(
            corpus_path=benchmark.DEFAULT_CORPUS, access_log=cls.logs.append
        )
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=10)

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    @staticmethod
    def _request(url: str, data: bytes | None = None, method: str | None = None, headers=None):
        request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def _post_search(self, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._request(
            self._url("/search"), data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )

    def test_post_search_contract_strict_cutoff_and_evidence(self) -> None:
        cutoff = "2021-05-02T00:00:00Z"
        cutoff_dt = _parse_utc(cutoff)
        status, payload = self._post_search({
            "title": "Pinned tabs lost after restart",
            "body": "All pinned tabs are lost when the browser is restarted.",
            "cutoff": cutoff,
            "top_k": 5,
            "include_evidence": True,
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["low_confidence"])
        self.assertEqual(payload["retriever"], "qtf_char_tb_rrf_eq")
        self.assertIn("stage2", payload["retrieval_version"])
        self.assertEqual(payload["candidate_sha256"], api.STAGE2_CANDIDATE_SHA256)
        self.assertEqual(payload["retrieval_sha256"], self.server.query_service.retrieval_sha256)
        self.assertNotEqual(payload["retrieval_sha256"], api.STAGE2_CANDIDATE_SHA256)
        self.assertEqual(payload["cutoff_utc"], cutoff)
        self.assertEqual(payload["candidate_count"], 26)
        self.assertNotIn("total_reports", payload)
        self.assertEqual(payload["top_k"], 5)
        ids = [item["id"] for item in payload["results"]]
        self.assertEqual(ids[:2], ["900002", "900109"])
        self.assertEqual([item["rank"] for item in payload["results"]], [1, 2, 3, 4, 5])
        for item in payload["results"]:
            self.assertLess(self.rows[item["id"]]["_created"], cutoff_dt)
            self.assertEqual(set(item), {"rank", "id", "score", "evidence"})
            self.assertEqual(
                set(item["evidence"]), {"title", "snippet", "created_utc", "source"}
            )
            self.assertEqual(item["evidence"]["created_utc"], self.rows[item["id"]]["created_utc"])
            self.assertEqual(item["evidence"]["source"], "合成演示夹具")
            self.assertLess(item["evidence"]["created_utc"], cutoff)
            self.assertLessEqual(len(item["evidence"]["snippet"]), api.MAX_EVIDENCE_SNIPPET_CHARS)
        # 新工单本身不在语料中；900109 创建于 05-01，早于 05-02 截止时刻，因此可作为候选。
        self.assertIsInstance(next(item for item in payload["results"] if item["id"] == "900109"), dict)
        raw = json.dumps(payload, ensure_ascii=False)
        for hidden in ("direct_target_ids", "related_ids", "leaks", '"body"'):
            self.assertNotIn(hidden, raw)

        status, compact = self._post_search({
            "title": "Pinned tabs lost after restart",
            "cutoff": "2021-05-01T00:00:00Z",
            "top_k": 2,
        })
        self.assertEqual(status, 200)
        self.assertEqual(compact["results"][0]["id"], "900002")
        self.assertEqual(set(compact["results"][0]), {"rank", "id", "score"})

    def test_http_400_validation_errors(self) -> None:
        cases = [
            ("malformed", b"not json"),
            ("array", b"[]"),
            ("null", b"null"),
            ("empty", b""),
            ("missing_title", {"cutoff": "2021-05-02T00:00:00Z"}),
            ("empty_title", {"title": "  ", "cutoff": "2021-05-02T00:00:00Z"}),
            ("title_type", {"title": 123, "cutoff": "2021-05-02T00:00:00Z"}),
            ("missing_cutoff", {"title": "crash"}),
            ("naive_cutoff", {"title": "crash", "cutoff": "2021-05-02T00:00:00"}),
            ("offset_cutoff", {"title": "crash", "cutoff": "2021-05-02T08:00:00+08:00"}),
            ("bad_cutoff", {"title": "crash", "cutoff": "not-a-time"}),
            ("cutoff_too_precise", {"title": "crash", "cutoff": "2021-05-02T00:00:00.1234567Z"}),
            ("cutoff_type", {"title": "crash", "cutoff": 123}),
            ("body_type", {"title": "crash", "body": 123, "cutoff": "2021-05-02T00:00:00Z"}),
            ("title_limit", {"title": "x" * (api.MAX_TITLE_CHARS + 1), "cutoff": "2021-05-02T00:00:00Z"}),
            ("body_limit", {"title": "crash", "body": "x" * (api.MAX_BODY_CHARS + 1), "cutoff": "2021-05-02T00:00:00Z"}),
            ("top_k_zero", {"title": "crash", "cutoff": "2021-05-02T00:00:00Z", "top_k": 0}),
            ("top_k_high", {"title": "crash", "cutoff": "2021-05-02T00:00:00Z", "top_k": 51}),
            ("top_k_str", {"title": "crash", "cutoff": "2021-05-02T00:00:00Z", "top_k": "3"}),
            ("top_k_bool", {"title": "crash", "cutoff": "2021-05-02T00:00:00Z", "top_k": True}),
            ("top_k_null", {"title": "crash", "cutoff": "2021-05-02T00:00:00Z", "top_k": None}),
            ("evidence_type", {"title": "crash", "cutoff": "2021-05-02T00:00:00Z", "include_evidence": "yes"}),
            ("unknown_field", {"title": "crash", "cutoff": "2021-05-02T00:00:00Z", "extra": 1}),
        ]
        for name, payload in cases:
            with self.subTest(case=name):
                if isinstance(payload, bytes):
                    status, response = self._request(
                        self._url("/search"), data=payload, method="POST",
                        headers={"Content-Type": "application/json"},
                    )
                else:
                    status, response = self._post_search(payload)
                self.assertEqual(status, 400, response)
                self.assertEqual(response["error"], "invalid_request")
        duplicate = (
            b'{"title":"crash","title":"freeze","cutoff":"2021-05-02T00:00:00Z"}'
        )
        status, response = self._request(
            self._url("/search"), data=duplicate, method="POST",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(response["error"], "invalid_request")
        self.assertIn("重复键", response["detail"])
        status, response = self._request(self._url("/search?extra=1"), data=b"{}", method="POST")
        self.assertEqual(status, 400)
        status, response = self._request(self._url("/health?extra=1"))
        self.assertEqual(status, 400)
        status, response = self._request(self._url("/query/900104?extra=1"))
        self.assertEqual(status, 400)

    def test_http_404_405_and_413(self) -> None:
        status, payload = self._request(self._url("/nope"))
        self.assertEqual(status, 404)
        status, payload = self._request(self._url("/nope"), data=b"{}", method="POST")
        self.assertEqual(status, 404)
        status, payload = self._request(self._url("/query/900999"))
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"], "query_not_found")
        traversal = "/query/" + urllib.parse.quote("../data/private/qrels/train.jsonl")
        status, payload = self._request(self._url(traversal))
        self.assertEqual(status, 404)

        for path, method in (
            ("/search", "GET"),
            ("/search", "PUT"),
            ("/search", "DELETE"),
            ("/search", "PATCH"),
            ("/search", "OPTIONS"),
            ("/query", "GET"),
            ("/query/900104", "POST"),
            ("/health", "POST"),
            ("/ready", "POST"),
        ):
            with self.subTest(path=path, method=method):
                status, payload = self._request(self._url(path), method=method)
                self.assertEqual(status, 405)
                self.assertEqual(payload["error"], "method_not_allowed")

        huge = json.dumps({
            "title": "x",
            "body": "a" * (api.MAX_REQUEST_BYTES + 16),
            "cutoff": "2021-05-02T00:00:00Z",
        }).encode("utf-8")
        self.assertGreater(len(huge), api.MAX_REQUEST_BYTES)
        status, payload = self._request(
            self._url("/search"), data=huge, method="POST",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 413)
        self.assertEqual(payload["error"], "payload_too_large")
        self.assertNotIn("aaaaaa", json.dumps(payload))

    def test_health_and_readiness_behavior(self) -> None:
        status, health = self._request(self._url("/health"))
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["reports"], 34)
        self.assertEqual(health["retriever"], "qtf_char_tb_rrf_eq")
        metadata = health["retrieval_config"]
        service = self.server.query_service
        self.assertEqual(metadata["name"], "qtf_char_tb_rrf_eq")
        self.assertEqual(metadata["version"], health["retrieval_version"])
        self.assertEqual(metadata["sha256"], service.retrieval_sha256)
        self.assertEqual(metadata["candidate_sha256"], api.STAGE2_CANDIDATE_SHA256)
        self.assertNotEqual(metadata["sha256"], metadata["candidate_sha256"])
        self.assertEqual(
            set(metadata["dependencies"]),
            {"issuelens/retrieval.py", "issuelens/replay.py", "issuelens/pipeline.py"},
        )
        self.assertEqual(metadata["family"], "fusion_rrf")
        self.assertEqual(metadata["params"], api.STAGE2_SPEC.params)
        self.assertEqual(metadata["evidence_splits"], ["validation", "train"])
        self.assertFalse(metadata["holdout_used"])
        self.assertIn("旧门禁阈值", metadata["holdout_note"])
        status, ready = self._request(self._url("/ready"))
        self.assertEqual(status, 200)
        self.assertEqual(ready["status"], "ready")
        self.assertTrue(ready["ready"])
        self.assertEqual(ready["reports"], 34)
        self.assertEqual(ready["indexed_docs"], 34)
        self.assertEqual(ready["retrieval_config"]["sha256"], service.retrieval_sha256)

        tmp = _new_temp_dir("issuelens-search-empty-corpus")
        self.addCleanup(shutil.rmtree, tmp, True)
        empty_path = tmp / "reports.jsonl"
        empty_path.write_text("", encoding="utf-8")
        server = api.create_server(corpus_path=empty_path, retriever="bm25")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, health = self._request(f"http://127.0.0.1:{port}/health")
            self.assertEqual(status, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["reports"], 0)
            status, ready = self._request(f"http://127.0.0.1:{port}/ready")
            self.assertEqual(status, 503)
            self.assertEqual(ready["status"], "not_ready")
            self.assertFalse(ready["ready"])
            self.assertEqual(ready["indexed_docs"], 0)
            body = json.dumps({
                "title": "crash", "cutoff": "2021-05-02T00:00:00Z"
            }).encode("utf-8")
            status, result = self._request(
                f"http://127.0.0.1:{port}/search", data=body, method="POST",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(result["status"], "empty")
            self.assertEqual(result["empty_reason"], "no_candidates_before_cutoff")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)

    def test_access_log_never_records_body_title_or_labels(self) -> None:
        before = len(self.logs)
        secret_title = "SECRET_TITLE_7c2b9e"
        secret_body = "SECRET_BODY_4f8a1d with private token"
        status, payload = self._post_search({
            "title": secret_title,
            "body": secret_body,
            "cutoff": "2021-05-02T00:00:00Z",
            "top_k": 3,
        })
        self.assertEqual(status, 200)
        self.assertNotIn(secret_title, json.dumps(payload, ensure_ascii=False))
        self.assertNotIn(secret_body, json.dumps(payload, ensure_ascii=False))
        status, _ = self._request(self._url("/health"))
        self.assertEqual(status, 200)
        status, _ = self._request(self._url("/query/900104?top_k=1&text=0"))
        self.assertEqual(status, 200)
        new_logs = self.logs[before:]
        self.assertGreaterEqual(len(new_logs), 3)
        for entry in new_logs:
            self.assertEqual(set(entry), {"event", "method", "path", "status"})
            self.assertEqual(entry["event"], "http_request")
        serialized = json.dumps(new_logs, ensure_ascii=False)
        for secret in (
            secret_title, secret_body, "SECRET", "direct_target_ids", "related_ids", "900104"
        ):
            self.assertNotIn(secret, serialized)
        self.assertIn({"event": "http_request", "method": "POST", "path": "/search", "status": 200}, new_logs)
        self.assertIn(
            {"event": "http_request", "method": "GET", "path": "/query/<query_id>", "status": 200},
            new_logs,
        )

    def test_concurrent_searches_are_deterministic(self) -> None:
        service = self.server.query_service
        cases = []
        for query_id, cutoff in (
            ("900104", "2021-05-01T00:00:00Z"),
            ("900109", "2021-05-01T00:00:00Z"),
            ("900116", "2021-07-02T00:00:00Z"),
            ("900110", "2021-06-01T00:00:00Z"),
        ):
            row = self.rows[query_id]
            expected = service.search(
                row["title"], row["body"], cutoff=cutoff, top_k=5
            )
            payload = {
                "title": row["title"],
                "body": row["body"],
                "cutoff": cutoff,
                "top_k": 5,
            }
            cases.append((payload, expected))

        def _one(index: int):
            payload, expected = cases[index % len(cases)]
            status, response = self._post_search(payload)
            return status, response, expected

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_one, range(32)))
        for status, response, expected in results:
            self.assertEqual(status, 200)
            self.assertEqual(response["status"], expected["status"])
            self.assertEqual(
                [(item["id"], item["score"]) for item in response["results"]],
                [(item["id"], item["score"]) for item in expected["results"]],
            )
            cutoff_dt = _parse_utc(response["cutoff_utc"])
            for item in response["results"]:
                self.assertLess(self.rows[item["id"]]["_created"], cutoff_dt)

    def test_replay_http_routes_are_retained(self) -> None:
        status, payload = self._request(self._url("/query/900104?top_k=2&text=0"))
        self.assertEqual(status, 200)
        self.assertEqual(payload["results"][0]["id"], "900003")
        self.assertEqual(set(payload["results"][0]), {"rank", "id", "score"})
        self.assertIn("retrieval_version", payload)
        status, payload = self._request(self._url("/query/900104?top_k=abc"))
        self.assertEqual(status, 400)
        status, payload = self._request(self._url("/query/900104?top_k=1&top_k=2"))
        self.assertEqual(status, 400)
        body = json.dumps({"query_id": "900116", "top_k": 3, "include_text": False}).encode("utf-8")
        status, payload = self._request(
            self._url("/query"), data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertIn("900016", [item["id"] for item in payload["results"]])
        self.assertNotIn("900116", [item["id"] for item in payload["results"]])
        status, payload = self._request(
            self._url("/query"),
            data=json.dumps({"query_id": "900104", "include_text": "yes"}).encode("utf-8"),
            method="POST",
        )
        self.assertEqual(status, 400)


class SearchCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = _fixture_rows()

    def test_cli_search_supports_stage2_and_bm25_with_evidence(self) -> None:
        row = self.rows["900109"]
        cutoff = "2021-05-01T00:00:00Z"
        base = [
            "search", "--title", row["title"], "--body", row["body"],
            "--cutoff", cutoff, "--top-k", "3", "--corpus", str(benchmark.DEFAULT_CORPUS),
        ]
        code, stdout, stderr = _run_cli(base + ["--include-evidence"])
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["retriever"], "qtf_char_tb_rrf_eq")
        self.assertIn("stage2", payload["retrieval_version"])
        self.assertLessEqual(len(payload["results"]), 3)
        self.assertEqual(set(payload["results"][0]), {"rank", "id", "score", "evidence"})
        for item in payload["results"]:
            self.assertLess(self.rows[item["id"]]["_created"], _parse_utc(cutoff))
            self.assertEqual(item["evidence"]["created_utc"], self.rows[item["id"]]["created_utc"])
            self.assertEqual(item["evidence"]["source"], "合成演示夹具")

        code, stdout, stderr = _run_cli(base + ["--retriever", "bm25"])
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["retriever"], "bm25")
        self.assertIn("bm25", payload["retrieval_version"])
        self.assertEqual(payload["results"][0]["id"], "900002")
        self.assertEqual(set(payload["results"][0]), {"rank", "id", "score"})

    def test_cli_search_rejects_bad_cutoff_and_oversized_fields(self) -> None:
        code, _stdout, stderr = _run_cli([
            "search", "--title", "crash", "--cutoff", "2021-05-02T00:00:00",
            "--corpus", str(benchmark.DEFAULT_CORPUS),
        ])
        self.assertEqual(code, 1)
        self.assertIn("cutoff", stderr)
        code, _stdout, stderr = _run_cli([
            "search", "--title", "x" * (api.MAX_TITLE_CHARS + 1),
            "--cutoff", "2021-05-02T00:00:00Z",
            "--corpus", str(benchmark.DEFAULT_CORPUS),
        ])
        self.assertEqual(code, 1)
        self.assertIn("title", stderr)

    def test_cli_bench_api_reports_latency_throughput_and_no_ticket_text(self) -> None:
        args = [
            "bench-api", "--corpus", str(benchmark.DEFAULT_CORPUS), "--retriever", "bm25",
            "--mode", "search", "--requests", "4", "--warmup", "1",
            "--concurrency", "2", "--top-k", "3",
        ]
        code, stdout, stderr = _run_cli(args)
        self.assertEqual(code, 0, stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["schema"], "issuelens-api-bench/v1")
        self.assertEqual(payload["mode"], "search")
        self.assertEqual(payload["retriever"], "bm25")
        self.assertEqual(payload["requests"], 4)
        self.assertEqual(payload["warmup"], 1)
        self.assertEqual(payload["concurrency"], 2)
        self.assertEqual(payload["top_k"], 3)
        self.assertEqual(payload["errors"], 0)
        self.assertGreater(payload["throughput_rps"], 0.0)
        for key in ("min", "mean", "p50", "p95", "p99", "max"):
            self.assertIn(key, payload["latency_ms"])
            self.assertIsInstance(payload["latency_ms"][key], float)
        self.assertLessEqual(payload["latency_ms"]["p50"], payload["latency_ms"]["p95"])
        self.assertLessEqual(payload["latency_ms"]["p95"], payload["latency_ms"]["max"])
        self.assertIn("python", payload["environment"])
        self.assertIn("cpu_count", payload["environment"])
        memory = payload["memory"]
        for key in ("before_index_build", "after_index_build", "after_requests", "index_build_rss_delta_mb"):
            self.assertIn(key, memory)
        if memory["after_index_build"] is not None:
            self.assertIn("rss_mb", memory["after_index_build"])
            self.assertGreater(memory["after_index_build"]["rss_mb"], 0.0)
        for row in self.rows.values():
            self.assertNotIn(row["title"], stdout)
            self.assertNotIn(row["body"], stdout)
        code, stdout, stderr = _run_cli([
            "bench-api", "--corpus", str(benchmark.DEFAULT_CORPUS), "--retriever", "bm25",
            "--mode", "query", "--requests", "2", "--warmup", "0", "--top-k", "2",
        ])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["mode"], "query")

    def test_cli_supports_explicit_data_and_fixtures_directories(self) -> None:
        tmp = _new_temp_dir("issuelens-storage-options")
        self.addCleanup(shutil.rmtree, tmp, True)
        data_root = tmp / "dataset"
        (data_root / "processed").mkdir(parents=True)
        shutil.copyfile(benchmark.DEFAULT_CORPUS, data_root / "processed" / "reports.jsonl")
        row = self.rows["900109"]
        base = [
            "search", "--title", row["title"], "--body", row["body"],
            "--cutoff", "2021-05-01T00:00:00Z", "--top-k", "2",
        ]
        code, stdout, stderr = _run_cli(base + ["--data-dir", str(data_root)])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["retriever"], "qtf_char_tb_rrf_eq")
        with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(data_root)}):
            code, stdout, stderr = _run_cli(base)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["results"][0]["id"], "900002")
        code, stdout, stderr = _run_cli(base + ["--fixtures-dir", str(benchmark.BENCHMARK_DIR)])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["results"][0]["id"], "900002")
        empty_data = tmp / "empty-data"
        empty_data.mkdir()
        code, _stdout, stderr = _run_cli(base + ["--data-dir", str(empty_data)])
        self.assertEqual(code, 1)
        self.assertIn("未找到语料", stderr)

    def test_cli_query_keeps_replay_and_retriever_switch(self) -> None:
        for retriever in ("stage2", "bm25"):
            code, stdout, stderr = _run_cli([
                "query", "900104", "--corpus", str(benchmark.DEFAULT_CORPUS),
                "--top-k", "2", "--no-text", "--retriever", retriever,
            ])
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload["results"][0]["id"], "900003")
            self.assertEqual(set(payload["results"][0]), {"rank", "id", "score"})
            if retriever == "stage2":
                self.assertEqual(payload["retriever"], "qtf_char_tb_rrf_eq")
            else:
                self.assertEqual(payload["retriever"], "bm25")


class PackagingConfigTest(unittest.TestCase):
    def test_clean_install_and_container_config_present(self) -> None:
        import tomllib

        root = config.PROJECT_ROOT
        pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["dependencies"], [])
        self.assertGreaterEqual(pyproject["project"]["requires-python"], ">=3.11")
        self.assertEqual(pyproject["project"]["scripts"]["issuelens"], "issuelens.__main__:main")
        self.assertIn("issuelens.resources", pyproject["tool"]["setuptools"]["packages"])
        package_data = pyproject["tool"]["setuptools"]["package-data"]["issuelens"]
        self.assertIn("resources/benchmarks/*.json", package_data)
        self.assertIn("resources/benchmarks/*.jsonl", package_data)
        resources = root / "issuelens" / "resources" / "benchmarks"
        for name in (
            "corpus.jsonl",
            "suite.jsonl",
            "gate_policy.json",
            "comparison_protocol.json",
        ):
            with self.subTest(resource=name):
                self.assertTrue((resources / name).is_file())
                self.assertEqual((resources / name).read_bytes(), (root / "benchmarks" / name).read_bytes())
        dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('"python", "-m", "issuelens", "serve"', dockerfile)
        self.assertIn("HEALTHCHECK", dockerfile)
        self.assertIn("127.0.0.1:8765:8765", dockerfile)
        self.assertIn('issuelens.retrieval.default="qtf_char_tb_rrf_eq"', dockerfile)
        self.assertIn('issuelens.retrieval.candidate.sha256="' + api.STAGE2_CANDIDATE_SHA256 + '"', dockerfile)
        self.assertIn('issuelens.retrieval.sha256="' + api.RetrievalService.from_corpus_path(
            benchmark.DEFAULT_CORPUS
        ).retrieval_sha256 + '"', dockerfile)

    def test_dockerignore_excludes_nested_python_caches_but_keeps_bundled_fixtures(self) -> None:
        """按 moby/patternmatcher 的 MatchesOrParentMatches 语义检查 .dockerignore。

        Docker/BuildKit 的 `.dockerignore` 模式相对构建上下文根匹配（并检查父目录前缀），
        不带 `**/` 的 `__pycache__/` 或 `*.py[cod]` 不会排除 `issuelens/__pycache__` 下的缓存。
        """
        import posixpath
        import re

        root = config.PROJECT_ROOT
        patterns = []
        for raw in (root / ".dockerignore").read_text(encoding="utf-8").splitlines():
            text = raw.strip()
            if not text or text.startswith("#"):
                continue
            negated = text.startswith("!")
            pattern = text[1:].strip() if negated else text
            cleaned = posixpath.normpath(pattern).lstrip("/")
            if cleaned and cleaned != ".":
                patterns.append((negated, cleaned))

        regex_cache: dict[str, re.Pattern] = {}

        def _pattern_regex(pattern: str) -> re.Pattern:
            if pattern in regex_cache:
                return regex_cache[pattern]
            out = ["^"]
            index = 0
            while index < len(pattern):
                ch = pattern[index]
                if ch == "*":
                    if pattern.startswith("**/", index):
                        out.append("(?:.*/)?")
                        index += 3
                    elif pattern.startswith("**", index):
                        out.append(".*")
                        index += 2
                    else:
                        out.append("[^/]*")
                        index += 1
                elif ch == "?":
                    out.append("[^/]")
                    index += 1
                elif ch == "[":
                    end = pattern.find("]", index + 1)
                    if end == -1:
                        out.append(re.escape(ch))
                        index += 1
                    else:
                        out.append(pattern[index:end + 1])
                        index = end + 1
                else:
                    out.append(re.escape(ch))
                    index += 1
            compiled = re.compile("".join(out) + "$")
            regex_cache[pattern] = compiled
            return compiled

        def ignored(rel: str) -> bool:
            parts = [part for part in rel.split("/") if part]
            candidates = ["/".join(parts[: index + 1]) for index in range(len(parts))]
            result = False
            for negated, pattern in patterns:
                if any(ch in pattern for ch in "*?["):
                    regex = _pattern_regex(pattern)
                    hit = any(regex.match(candidate) for candidate in candidates)
                else:
                    hit = any(candidate == pattern for candidate in candidates)
                if hit:
                    result = not negated
            return result

        for rel in (
            "__pycache__/x.pyc",
            "issuelens/__pycache__/api.cpython-313.pyc",
            "issuelens/resources/__pycache__/__init__.cpython-313.pyc",
            "issuelens/foo.pyc",
            "issuelens/foo.pyd",
        ):
            with self.subTest(ignored=rel):
                self.assertTrue(ignored(rel), rel)
        for rel in (
            "issuelens/resources/benchmarks/corpus.jsonl",
            "issuelens/resources/benchmarks/suite.jsonl",
            "issuelens/resources/benchmarks/gate_policy.json",
            "issuelens/resources/benchmarks/comparison_protocol.json",
            "issuelens/api.py",
            "pyproject.toml",
            "README.md",
        ):
            with self.subTest(kept=rel):
                self.assertFalse(ignored(rel), rel)
        for rel in (
            "data/processed/reports.jsonl",
            "data/private/qrels/train.jsonl",
            "reports/audit.md",
            "benchmarks/corpus.jsonl",
            "tests/test_api.py",
            "scripts/check_retrieval.py",
            "docs/triage-api.md",
            ".git/config",
            ".venv/pyvenv.cfg",
            "Dockerfile",
            ".dockerignore",
            ".github/workflows/docker-gate.yml",
            "docker-gate-artifacts/runtime-summary.json",
        ):
            with self.subTest(excluded=rel):
                self.assertTrue(ignored(rel), rel)

    def test_evidence_fixture_is_sanitized_and_local_reports_not_required(self) -> None:
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "stage2_evidence.json"
        self.assertTrue(fixture_path.is_file())
        payload = json.loads(fixture_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], "issuelens-stage2-evidence-fixture/v1")
        self.assertFalse(payload["holdout_accessed"])

        def _keys(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield key
                    yield from _keys(item)
            elif isinstance(value, list):
                for item in value:
                    yield from _keys(item)

        self.assertFalse(
            {"direct_target_ids", "related_ids", "leaks"}.intersection(_keys(payload))
        )
        raw = fixture_path.read_text(encoding="utf-8")
        for label_key in ("direct_target_ids", "related_ids"):
            self.assertNotIn(label_key, raw)


class ServeTerminationTest(unittest.TestCase):
    def test_sigterm_handler_requests_termination_without_thread_shutdown(self) -> None:
        from issuelens import __main__ as cli

        with mock.patch.object(cli.os, "write") as write:
            with self.assertRaises(cli._TerminationRequested):
                cli._handle_sigterm(signal.SIGTERM, None)
        write.assert_called_once_with(2, cli.SIGTERM_HANDLED_MARKER_BYTES)
        self.assertEqual(
            cli.SIGTERM_HANDLED_MARKER_BYTES,
            b'{"event":"shutdown_signal","signal":"SIGTERM"}\n',
        )

    def _run_serve_with_signal(self, signal_name: str) -> subprocess.CompletedProcess:
        harness = (
            "import signal, sys, threading\n"
            "from issuelens.__main__ import main\n"
            f"threading.Timer(1.5, lambda: signal.raise_signal(signal.{signal_name})).start()\n"
            "sys.exit(main(['serve', '--fixtures-dir', 'benchmarks', '--port', '0', "
            "'--retriever', 'bm25', '--no-access-log']))\n"
        )
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return subprocess.run(
            [sys.executable, "-c", harness],
            cwd=str(config.PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_serve_exits_zero_after_sigterm_with_fixed_marker(self) -> None:
        proc = self._run_serve_with_signal("SIGTERM")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"status": "serving"', proc.stdout)
        marker = '{"event":"shutdown_signal","signal":"SIGTERM"}'
        self.assertEqual(proc.stderr.count(marker), 1, proc.stderr)
        self.assertNotIn(marker, proc.stdout)

    def test_serve_interrupt_without_sigterm_emits_no_marker(self) -> None:
        proc = self._run_serve_with_signal("SIGINT")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"status": "serving"', proc.stdout)
        self.assertNotIn("shutdown_signal", proc.stderr)


if __name__ == "__main__":
    unittest.main()
