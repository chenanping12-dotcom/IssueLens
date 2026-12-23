"""错误分析、低置信阈值一致性、API 基准元数据与路径防护合并的回归测试。

只使用仓库内固定合成语料与临时目录；不读取真实工单正文、不访问 holdout、不联网。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from issuelens import api, benchmark, comparison, config, error_analysis, labels, replay
from issuelens.__main__ import main as cli_main
from tests.test_stage1 import _new_temp_dir


def _run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(argv)
    return code, out.getvalue(), err.getvalue()


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
        newline="\n",
    )


def _make_mini_dataset(tmp: Path) -> tuple[Path, Path]:
    """构建覆盖 exact_title、short_text、error_code、multi_target、empty 的合成数据集。"""
    corpus_rows = [
        {
            "id": "100",
            "created_utc": "2020-01-01T00:00:00Z",
            "title": "Pinned tabs lost after restart",
            "body": "Pinned tabs vanish whenever the browser restarts after installing update 121.0.2 on desktop.",
        },
        {
            "id": "101",
            "created_utc": "2020-01-02T00:00:00Z",
            "title": "Audio device crackle ERR_AUDIO_7",
            "body": "Sound output produces crackling noise ERR_AUDIO_7 during video playback in multiple tabs and windows.",
        },
        {
            "id": "102",
            "created_utc": "2020-01-03T00:00:00Z",
            "title": "Bookmarks toolbar overlap",
            "body": "Bookmarks toolbar icons overlap each other when resizing the browser window narrower on laptop displays.",
        },
        # 查询 200：最早时刻（无历史候选）-> no_candidates_before_cutoff（测试用合成构造，指向 100 的测试单独处理）
        # 查询 201：exact_title + longer_text + error_code_or_version + single_target
        {
            "id": "201",
            "created_utc": "2023-02-01T00:00:00Z",
            "title": "Pinned tabs lost after restart",
            "body": (
                "Pinned tabs disappear after browser restart on version 121.0.2 with repeated profile "
                "reload steps across several open windows and restored session tabs when closing the browser normally."
            ),
        },
        # 查询 202：no_exact_title + short_text + no_error_code_or_version + single_target
        {
            "id": "202",
            "created_utc": "2023-02-02T00:00:00Z",
            "title": "zzzqqq",
            "body": "yyyxxx",
        },
        # 查询 203：no_exact_title + longer_text + multi_target + error_code_or_version
        {
            "id": "203",
            "created_utc": "2023-02-03T00:00:00Z",
            "title": "Sound crackle and toolbar issue ERR_AUDIO_7",
            "body": (
                "Audio playback crackles with ERR_AUDIO_7 and bookmarks toolbar icons also overlap when "
                "resizing windows on laptop displays after enabling hardware acceleration and playing streaming video content."
            ),
        },
        # 查询 204：仅停用词 -> low_confidence (score < 0.02)
        {
            "id": "204",
            "created_utc": "2023-02-04T00:00:00Z",
            "title": "the and of",
            "body": "the and of is to in",
        },
    ]
    corpus_path = tmp / "data" / "processed" / "reports.jsonl"
    qrels_dir = tmp / "data" / "private" / "qrels"
    _write_jsonl(corpus_path, corpus_rows)
    _write_jsonl(
        qrels_dir / "validation.jsonl",
        [
            {"query_id": "201", "direct_target_ids": ["100"], "related_ids": ["100"]},
            {"query_id": "202", "direct_target_ids": ["102"], "related_ids": ["102"]},
            {"query_id": "203", "direct_target_ids": ["101", "102"], "related_ids": ["101", "102"]},
            {"query_id": "204", "direct_target_ids": ["100"], "related_ids": ["100"]},
        ],
    )
    _write_jsonl(
        qrels_dir / "train.jsonl",
        [
            {"query_id": "102", "direct_target_ids": ["100"], "related_ids": ["100"]},
        ],
    )
    # 故意放置一个损坏的 holdout 文件：任何误读都会立即暴露失败。
    holdout_path = qrels_dir / "holdout.jsonl"
    holdout_path.write_text("MUST_NEVER_BE_READ_NOT_JSON{{{", encoding="utf-8")
    return corpus_path, qrels_dir


def _write_synthetic_protocol(
    tmp: Path,
    corpus_path: Path,
    qrels_dir: Path,
    *,
    holdout_sha256: str = "0" * 64,
) -> tuple[Path, str]:
    """基于真实冻结协议构造测试协议副本，仅替换语料与 qrels 哈希。"""
    base = json.loads(json.dumps(comparison.load_protocol()))
    base["corpus_sha256"] = benchmark.file_sha256(corpus_path)
    base["qrels_sha256"] = {
        "train": benchmark.file_sha256(qrels_dir / "train.jsonl"),
        "validation": benchmark.file_sha256(qrels_dir / "validation.jsonl"),
        "holdout": holdout_sha256,
    }
    proto_path = tmp / "test_comparison_protocol.json"
    proto_path.write_text(json.dumps(base, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return proto_path, comparison.digest_json(base)


def _generate_valid_rankings(
    corpus_path: Path,
    qrels_dir: Path,
    *,
    split: str,
    retriever: str,
    top_k: int = 20,
    include_metadata: bool = False,
) -> dict:
    service = api.RetrievalService.from_corpus_path(corpus_path, retriever=retriever)
    corpus = replay.ReplayCorpus.from_reports_jsonl(corpus_path)
    qrels = labels.load_split_qrels(qrels_dir, split)
    rankings = {
        qid: [hit.id for hit in service._index.search(qid, top_k=top_k)]  # type: ignore[attr-defined]
        for qid in sorted(qrels, key=error_analysis.id_sort_key)
    }
    artifact: dict = {
        "schema": comparison.RANKINGS_SCHEMA,
        "split": split,
        "top_k": top_k,
        "corpus_sha256": benchmark.file_sha256(corpus_path),
        "candidate_sha256": service.candidate_sha256,
        "rankings": rankings,
    }
    if include_metadata:
        meta = service.retrieval_metadata()
        artifact["retriever"] = service.retriever
        artifact["retrieval_version"] = service.retrieval_version
        artifact["retrieval_sha256"] = service.retrieval_sha256
        artifact["config"] = meta
    return artifact


class LowConfidenceThresholdConsistencyTest(unittest.TestCase):
    def test_threshold_consistent_across_api_metadata_fixture_and_docs(self) -> None:
        stage2_threshold = api.LOW_CONFIDENCE_THRESHOLDS["qtf_char_tb_rrf_eq"]
        bm25_threshold = api.LOW_CONFIDENCE_THRESHOLDS["bm25"]
        spec = api.LOW_CONFIDENCE_THRESHOLD_SPECS["qtf_char_tb_rrf_eq"]
        self.assertEqual(stage2_threshold, 0.02)
        self.assertEqual(bm25_threshold, 1.0)
        self.assertEqual(spec["threshold"], stage2_threshold)
        self.assertAlmostEqual(spec["single_leg_rank1_ceiling"], round(1.0 / 61.0, 6))
        self.assertGreater(stage2_threshold, spec["single_leg_rank1_ceiling"])
        self.assertAlmostEqual(spec["dual_leg_rank1_ceiling"], round(2.0 / 61.0, 6))

        identity = api.retrieval_identity("stage2")
        self.assertEqual(identity["low_confidence_threshold"], stage2_threshold)
        self.assertEqual(identity["low_confidence_threshold_spec"]["formula"], spec["formula"])

        service = api.RetrievalService.from_corpus_path(benchmark.DEFAULT_CORPUS)
        meta = service.retrieval_metadata()
        self.assertEqual(meta["low_confidence_threshold"], stage2_threshold)
        self.assertEqual(meta["low_confidence_threshold_spec"]["single_leg_rank1_ceiling"], 0.016393)
        self.assertEqual(service.health()["retrieval_config"]["low_confidence_threshold"], stage2_threshold)
        self.assertEqual(service.readiness()["retrieval_config"]["low_confidence_threshold"], stage2_threshold)

        bm25_meta = api.retrieval_identity("bm25")
        self.assertEqual(bm25_meta["low_confidence_threshold"], bm25_threshold)

        fixture = json.loads(
            (Path(__file__).resolve().parent / "fixtures" / "stage2_evidence.json").read_text(encoding="utf-8")
        )
        policy = fixture["low_confidence_policy"]
        self.assertEqual(policy["source"], "issuelens.api.LOW_CONFIDENCE_THRESHOLDS")
        self.assertEqual(policy["qtf_char_tb_rrf_eq"]["threshold"], stage2_threshold)
        self.assertEqual(policy["qtf_char_tb_rrf_eq"]["single_leg_rank1_ceiling"], 0.016393)
        self.assertEqual(policy["bm25"]["threshold"], bm25_threshold)

        triage_doc = (config.PROJECT_ROOT / "docs" / "triage-api.md").read_text(encoding="utf-8")
        self.assertIn("0.02", triage_doc)
        self.assertIn("0.016393", triage_doc)
        self.assertIn("0.0164", triage_doc)
        review_doc = (config.PROJECT_ROOT / "docs" / "human-review.md").read_text(encoding="utf-8")
        self.assertIn("0.02", review_doc)
        self.assertIn("0.0164", review_doc)

    def test_single_leg_rank1_below_threshold_is_low_confidence(self) -> None:
        service = api.RetrievalService.from_corpus_path(benchmark.DEFAULT_CORPUS)
        low = service.search("the and of", cutoff="2021-05-02T00:00:00Z", top_k=3)
        self.assertEqual(low["status"], "low_confidence")
        self.assertTrue(low["low_confidence"])
        top = low["results"][0]["score"]
        self.assertAlmostEqual(top, round(1.0 / 61.0, 6))
        self.assertLess(top, api.LOW_CONFIDENCE_THRESHOLDS["qtf_char_tb_rrf_eq"])

        # 模拟介于 0.0164 与 0.02 之间的 top-1 分数，确认仍按统一阈值 0.02 判为 low_confidence。
        class _FakeHit:
            def __init__(self, hid: str, score: float) -> None:
                self.id = hid
                self.score = score

        class _FakeBound:
            def __init__(self, score: float) -> None:
                self._score = score

            def search(self, query_id: str, top_k: int = 10):
                return [_FakeHit("900002", self._score)]

        with mock.patch.object(api, "_bind_index", return_value=_FakeBound(0.018)):
            mid = service.search("Pinned tabs", cutoff="2021-05-02T00:00:00Z", top_k=1)
        self.assertEqual(mid["status"], "low_confidence")
        self.assertTrue(mid["low_confidence"])

        with mock.patch.object(api, "_bind_index", return_value=_FakeBound(0.02)):
            edge_ok = service.search("Pinned tabs", cutoff="2021-05-02T00:00:00Z", top_k=1)
        self.assertEqual(edge_ok["status"], "ok")
        self.assertFalse(edge_ok["low_confidence"])


class ErrorAnalysisTest(unittest.TestCase):
    def test_deterministic_report_slices_no_leak_and_no_holdout(self) -> None:
        tmp = _new_temp_dir("issuelens-error-analysis")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path, qrels_dir = _make_mini_dataset(tmp)
        proto_path, proto_sha = _write_synthetic_protocol(tmp, corpus_path, qrels_dir)

        with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(tmp / "data")}):
            report_a = error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                splits=("validation", "train"),
                retriever="stage2",
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
                depth=20,
            )
            report_b = error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                splits=("validation", "train"),
                retriever="stage2",
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
                depth=20,
            )
        self.assertEqual(report_a["result_sha256"], report_b["result_sha256"])
        self.assertTrue(error_analysis.verify_report_digest(report_a))
        tampered = json.loads(json.dumps(report_a))
        tampered["splits"]["validation"]["overall"]["queries"] += 1
        self.assertFalse(error_analysis.verify_report_digest(tampered))

        self.assertEqual(report_a["schema"], "issuelens-error-analysis/v1")
        self.assertEqual(report_a["identity"]["protocol_sha256"], proto_sha)
        self.assertIsNone(report_a["identity"]["review_input_sha256"])
        self.assertIsNone(report_a["identity"]["review_report_sha256"])
        self.assertFalse(report_a["evidence_scope"]["holdout_accessed"])
        self.assertEqual(report_a["evidence_scope"]["human_review_status"], "unavailable")
        self.assertIsNone(report_a["evidence_scope"]["real_review_summary"])
        self.assertEqual(report_a["config"]["low_confidence_threshold"], 0.02)

        val = report_a["splits"]["validation"]
        self.assertEqual(val["leaks"], {"self": 0, "future": 0, "same_time": 0, "unknown": 0})
        ov = val["overall"]
        self.assertEqual(ov["queries"], 4)
        self.assertEqual(ov["human_review"]["status"], "unavailable")
        self.assertEqual(sum(ov["failure_types"].values()), ov["queries"])
        self.assertEqual(sum(ov["rank_buckets"].values()), ov["queries"])

        slices = val["slices"]
        self.assertEqual(slices["exact_title"]["queries"], 1)
        self.assertEqual(slices["no_exact_title"]["queries"], 3)
        self.assertEqual(slices["short_text"]["queries"], 2)  # 202 和 204
        self.assertEqual(slices["longer_text"]["queries"], 2)  # 201 和 203
        self.assertEqual(slices["error_code_or_version"]["queries"], 2)
        self.assertEqual(slices["multi_target"]["queries"], 1)
        self.assertEqual(slices["status_empty"]["queries"], 1)
        self.assertEqual(slices["status_low_confidence"]["queries"], 1)
        self.assertEqual(slices["exact_title"]["recall_at_20"], 1.0)
        self.assertEqual(slices["status_empty"]["failure_types"]["no_results"], 1)
        self.assertEqual(
            slices["status_low_confidence"]["failure_types"]["low_confidence_hit"]
            + slices["status_low_confidence"]["failure_types"]["low_confidence_miss"],
            1,
        )

        # 不得泄露工单正文、标题、原始标签字段或本地路径。
        md = error_analysis.render_markdown(report_a)
        for blob in (json.dumps(report_a, ensure_ascii=False), md):
            for forbidden in (
                "Pinned tabs lost after restart",
                "ERR_AUDIO_7",
                "Bookmarks toolbar icons overlap",
                "direct_target_ids",
                "related_ids",
                str(tmp),
                str(corpus_path),
            ):
                self.assertNotIn(forbidden, blob)
        self.assertIn("unavailable", md)
        self.assertIn(report_a["result_sha256"], md)

    def test_p1_rejects_disguised_holdout_uncontrolled_qrels_symlinks_and_hash_mismatch(self) -> None:
        tmp = _new_temp_dir("issuelens-ea-p1-guard")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path, qrels_dir = _make_mini_dataset(tmp)

        # 构造一个合成 holdout 文件内容并计算其哈希，写入测试协议的 holdout 字段。
        disguised_content = (
            json.dumps({"query_id": "201", "direct_target_ids": ["100"], "related_ids": ["100"]})
            + "\n"
        )
        holdout_copy_src = tmp / "fake_holdout_source.jsonl"
        holdout_copy_src.write_text(disguised_content, encoding="utf-8", newline="\n")
        fake_holdout_sha = benchmark.file_sha256(holdout_copy_src)
        proto_path, proto_sha = _write_synthetic_protocol(
            tmp, corpus_path, qrels_dir, holdout_sha256=fake_holdout_sha
        )

        # 1. 非冻结分区（holdout / test）在 Python API 与 CLI 都被拒绝。
        with self.assertRaisesRegex(ValueError, "holdout"):
            error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                splits=("holdout",),
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
            )
        with self.assertRaisesRegex(ValueError, "不支持的分析分区"):
            error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                splits=("test",),
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
            )
        with self.assertRaises(SystemExit) as cm:
            _run_cli([
                "error-analysis", "--split", "holdout", "--corpus", str(corpus_path),
                "--qrels-dir", str(qrels_dir),
            ])
        self.assertEqual(cm.exception.code, 2)

        # 2. 不受控的临时 qrels_dir（即使文件名叫 validation.jsonl 且哈希吻合）必须被拒绝。
        evil_dir = tmp / "evil_qrels"
        evil_dir.mkdir()
        shutil.copyfile(qrels_dir / "validation.jsonl", evil_dir / "validation.jsonl")
        with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(tmp / "data")}):
            with self.assertRaisesRegex(ValueError, "受控") as ctx:
                error_analysis.run_error_analysis(
                    corpus_path=corpus_path,
                    qrels_dir=evil_dir,
                    splits=("validation",),
                    protocol_path=proto_path,
                    expected_protocol_sha256=proto_sha,
                )
            self.assertNotIn(str(tmp), str(ctx.exception))

        # 3. 将 holdout 内容伪装复制为受控目录下的 validation.jsonl，必须被显式拦截。
        orig_val_bytes = (qrels_dir / "validation.jsonl").read_bytes()
        try:
            shutil.copyfile(holdout_copy_src, qrels_dir / "validation.jsonl")
            with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(tmp / "data")}):
                with self.assertRaisesRegex(ValueError, "伪装的 holdout") as ctx:
                    error_analysis.run_error_analysis(
                        corpus_path=corpus_path,
                        qrels_dir=qrels_dir,
                        splits=("validation",),
                        protocol_path=proto_path,
                        expected_protocol_sha256=proto_sha,
                    )
                self.assertNotIn(str(tmp), str(ctx.exception))
        finally:
            (qrels_dir / "validation.jsonl").write_bytes(orig_val_bytes)

        # 4. 内容被篡改 1 字节的 validation.jsonl 必须因 SHA-256 不符被拒绝。
        try:
            (qrels_dir / "validation.jsonl").write_bytes(orig_val_bytes + b"\n")
            with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(tmp / "data")}):
                with self.assertRaisesRegex(ValueError, "qrels SHA-256"):
                    error_analysis.run_error_analysis(
                        corpus_path=corpus_path,
                        qrels_dir=qrels_dir,
                        splits=("validation",),
                        protocol_path=proto_path,
                        expected_protocol_sha256=proto_sha,
                    )
        finally:
            (qrels_dir / "validation.jsonl").write_bytes(orig_val_bytes)

        # 5. 默认生产冻结协议锚点下，将任意文件复制到临时 validation.jsonl 通过 CLI 调用必须失败且不泄露路径。
        code, _stdout, stderr = _run_cli([
            "error-analysis", "--split", "validation", "--corpus", str(corpus_path),
            "--qrels-dir", str(evil_dir),
        ])
        self.assertEqual(code, 1)
        self.assertNotIn(str(tmp), stderr)

        # 6. 符号链接 validation.jsonl -> holdout.jsonl 必须被拒绝。
        sym_data = tmp / "sym_data"
        sym_qrels = sym_data / "private" / "qrels"
        sym_qrels.mkdir(parents=True)
        shutil.copyfile(holdout_copy_src, sym_qrels / "holdout.jsonl")
        sym_val = sym_qrels / "validation.jsonl"
        try:
            sym_val.symlink_to(sym_qrels / "holdout.jsonl")
            has_symlink = True
        except (OSError, NotImplementedError):
            has_symlink = False
        if has_symlink:
            with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(sym_data)}):
                with self.assertRaisesRegex(ValueError, "符号链接"):
                    error_analysis.run_error_analysis(
                        corpus_path=corpus_path,
                        qrels_dir=sym_qrels,
                        splits=("validation",),
                        protocol_path=proto_path,
                        expected_protocol_sha256=proto_sha,
                    )

        # 7. 默认无 expected_protocol_sha256 时，合成 corpus 必须被真实冻结协议拒绝。
        with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(tmp / "data")}):
            with self.assertRaisesRegex(ValueError, "语料 SHA-256"):
                error_analysis.run_error_analysis(
                    corpus_path=corpus_path,
                    qrels_dir=qrels_dir,
                    splits=("validation",),
                )

        # 8. 祖先目录 junction/symlink（不仅是叶节点）必须被拒绝。
        def _make_dir_link(link: Path, target: Path) -> bool:
            try:
                link.symlink_to(target, target_is_directory=True)
                return True
            except (OSError, NotImplementedError):
                if os.name == "nt":
                    res = subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                        capture_output=True,
                        text=True,
                    )
                    return res.returncode == 0 and link.exists()
                return False

        ancestor_link = tmp / "ancestor_data_link"
        self.assertTrue(_make_dir_link(ancestor_link, tmp / "data"))
        with self.assertRaisesRegex(ValueError, "符号链接|重解析点") as ctx:
            error_analysis.run_error_analysis(
                corpus_path=ancestor_link / "processed" / "reports.jsonl",
                qrels_dir=qrels_dir,
                splits=("validation",),
                data_dir=tmp / "data",
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
            )
        self.assertNotIn(str(tmp), str(ctx.exception))

        with self.assertRaisesRegex(ValueError, "符号链接|重解析点"):
            error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=ancestor_link / "private" / "qrels",
                splits=("validation",),
                data_dir=ancestor_link,
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
            )

        # 9. 上级目录跳转 `..` 逃逸必须被拒绝。
        with self.assertRaisesRegex(ValueError, "上级目录跳转"):
            error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=tmp / "data" / "private" / "qrels" / ".." / "qrels",
                splits=("validation",),
                data_dir=tmp / "data",
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
            )

        # 10. 通用 I/O 错误（os.open 失败）不得回显绝对路径。
        with mock.patch.object(
            os, "open", side_effect=PermissionError(13, "denied", str(corpus_path))
        ):
            with self.assertRaises(ValueError) as ctx:
                error_analysis.run_error_analysis(
                    corpus_path=corpus_path,
                    qrels_dir=qrels_dir,
                    splits=("validation",),
                    data_dir=tmp / "data",
                    protocol_path=proto_path,
                    expected_protocol_sha256=proto_sha,
                )
            self.assertNotIn(str(tmp), str(ctx.exception))
            self.assertNotIn(str(corpus_path), str(ctx.exception))

    def test_p2_rankings_binding_rejects_spoofing_and_verifies_repro(self) -> None:
        tmp = _new_temp_dir("issuelens-ea-p2-rankings")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path, qrels_dir = _make_mini_dataset(tmp)
        proto_path, proto_sha = _write_synthetic_protocol(tmp, corpus_path, qrels_dir)

        stage2_art = _generate_valid_rankings(
            corpus_path, qrels_dir, split="validation", retriever="stage2", include_metadata=True
        )
        bm25_art = _generate_valid_rankings(
            corpus_path, qrels_dir, split="validation", retriever="bm25", include_metadata=True
        )

        def _write_art(name: str, obj: object) -> Path:
            path = tmp / name
            path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            return path

        def _run(path: Path, retriever: str = "stage2"):
            with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(tmp / "data")}):
                return error_analysis.run_error_analysis(
                    corpus_path=corpus_path,
                    qrels_dir=qrels_dir,
                    splits=("validation",),
                    retriever=retriever,
                    protocol_path=proto_path,
                    expected_protocol_sha256=proto_sha,
                    rankings_path=path,
                )

        # 合法 Stage 2 rankings（含元数据）通过并标记 rankings_reproduced=True。
        ok = _run(_write_art("good_stage2.json", stage2_art), retriever="stage2")
        self.assertEqual(
            ok["splits"]["validation"]["score_source"], "unavailable_from_rankings_artifact"
        )
        self.assertTrue(ok["splits"]["validation"]["rankings_reproduced"])
        self.assertIsNone(ok["splits"]["validation"]["overall"]["score_summary"])

        # 合法 BM25 rankings（含元数据）通过。
        ok_bm25 = _run(_write_art("good_bm25.json", bm25_art), retriever="bm25")
        self.assertTrue(ok_bm25["splits"]["validation"]["rankings_reproduced"])

        # 1. Stage 2 rankings 直接伪装成 BM25（candidate_sha256 / retriever 错配）必须拒绝。
        with self.assertRaisesRegex(ValueError, "candidate_sha256"):
            _run(_write_art("stage2_as_bm25.json", stage2_art), retriever="bm25")

        # 2. 篡改 candidate_sha256 与 metadata 为 BM25，但保留 Stage 2 候选排名列表（若不同则必被复跑校验拦截）。
        if stage2_art["rankings"] != bm25_art["rankings"]:
            forged = json.loads(json.dumps(bm25_art))
            forged["rankings"] = stage2_art["rankings"]
            with self.assertRaisesRegex(ValueError, "重跑结果不一致"):
                _run(_write_art("forged_bm25.json", forged), retriever="bm25")

        # 3. 篡改 retriever / retrieval_version / retrieval_sha256 / config 字段均被拒绝。
        for field, bad_val, pattern in (
            ("retriever", "bm25", "retriever"),
            ("retrieval_version", "issuelens-bm25/v1", "retrieval_version"),
            ("retrieval_sha256", "1" * 64, "retrieval_sha256"),
            ("top_k", 10, "top_k"),
            ("top_k", True, "top_k"),
            ("extra_field", 1, "未知字段"),
        ):
            mutated = json.loads(json.dumps(stage2_art))
            mutated[field] = bad_val
            with self.subTest(field=field, bad_val=bad_val):
                with self.assertRaisesRegex(ValueError, pattern):
                    _run(_write_art(f"bad_{field}.json", mutated), retriever="stage2")

        for cfg_key, bad_val in (
            ("name", "bm25"),
            ("version", "issuelens-bm25/v1"),
            ("sha256", "2" * 64),
            ("candidate_sha256", "3" * 64),
            ("runtime_hash_schema", "other/v1"),
            ("dependencies", {"issuelens/retrieval.py": "0" * 64}),
            ("family", "bm25"),
            ("low_confidence_threshold", 0.0164),
            ("low_confidence_threshold", True),
            ("low_confidence_threshold_spec", {"threshold": 0.02}),
            ("params", {"k1": 9.9}),
            ("evidence_splits", ["validation", "holdout"]),
            ("holdout_used", True),
            ("holdout_note", "tampered"),
            ("unknown_nested", 123),
        ):
            mutated = json.loads(json.dumps(stage2_art))
            mutated["config"][cfg_key] = bad_val
            with self.subTest(cfg_key=cfg_key, bad_val=bad_val):
                with self.assertRaisesRegex(ValueError, "config"):
                    _run(_write_art("bad_cfg.json", mutated), retriever="stage2")

        # 布尔值伪装 int/float 必须被严格类型校验拒绝。
        bool_param = json.loads(json.dumps(bm25_art))
        bool_param["config"]["params"]["default_top_k"] = True
        with self.assertRaisesRegex(ValueError, "config"):
            _run(_write_art("bool_param.json", bool_param), retriever="bm25")

        # 非规范化候选 ID（空白字符 / 前导零）必须被拒绝。
        ws_id = json.loads(json.dumps(stage2_art))
        ws_id["rankings"]["201"] = [" 100 "]
        with self.assertRaisesRegex(ValueError, "格式非法"):
            _run(_write_art("ws_id.json", ws_id), retriever="stage2")

        lead_zero = json.loads(json.dumps(stage2_art))
        lead_zero["rankings"]["201"] = ["0100"]
        with self.assertRaisesRegex(ValueError, "unknown|格式非法"):
            _run(_write_art("lead_zero.json", lead_zero), retriever="stage2")

        # 缺失任意嵌套 config 必需字段必须被拒绝。
        missing_cfg = json.loads(json.dumps(stage2_art))
        del missing_cfg["config"]["holdout_note"]
        with self.assertRaisesRegex(ValueError, "缺少必要字段"):
            _run(_write_art("missing_cfg.json", missing_cfg), retriever="stage2")

        # BM25 只接受单一可信 candidate_sha256（拒绝旧/另一套 protocol baseline hash）。
        proto_obj = json.loads(proto_path.read_text(encoding="utf-8"))
        alt_bm25 = json.loads(json.dumps(bm25_art))
        alt_bm25["candidate_sha256"] = comparison.digest_json(proto_obj["baseline"])
        alt_bm25["config"]["candidate_sha256"] = alt_bm25["candidate_sha256"]
        with self.assertRaisesRegex(ValueError, "candidate_sha256"):
            _run(_write_art("alt_bm25.json", alt_bm25), retriever="bm25")

        # rankings 位于 private/ 路径下必须被拒绝。
        priv_rank = tmp / "data" / "private" / "rankings.json"
        priv_rank.write_text(json.dumps(stage2_art), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "private"):
            _run(priv_rank, retriever="stage2")

        # 4. 伪造含自身候选、重复 ID、超长列表的 rankings 必须被拒绝。
        self_leak = json.loads(json.dumps(stage2_art))
        self_leak["rankings"]["201"] = ["201"]
        with self.assertRaisesRegex(ValueError, "泄漏"):
            _run(_write_art("self_leak.json", self_leak), retriever="stage2")

        dup_rank = json.loads(json.dumps(stage2_art))
        dup_rank["rankings"]["201"] = ["100", "100"]
        with self.assertRaisesRegex(ValueError, "格式非法"):
            _run(_write_art("dup_rank.json", dup_rank), retriever="stage2")

        # 5. JSON 重复键必须被拒绝。
        dup_key_path = tmp / "dup_key.json"
        dup_key_path.write_text(
            '{"schema":"issuelens-candidate-rankings/v1","schema":"issuelens-candidate-rankings/v1"}',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ValueError, "重复键"):
            _run(dup_key_path, retriever="stage2")

    def test_synthetic_review_fixture_stays_unavailable_as_real_review(self) -> None:
        tmp = _new_temp_dir("issuelens-ea-review-fixture")
        self.addCleanup(shutil.rmtree, tmp, True)
        qrels_dir = tmp / "data" / "private" / "qrels"
        _write_jsonl(
            qrels_dir / "validation.jsonl",
            [{"query_id": "900109", "direct_target_ids": ["900002"], "related_ids": ["900002"]}],
        )
        _write_jsonl(
            qrels_dir / "train.jsonl",
            [{"query_id": "900104", "direct_target_ids": ["900003"], "related_ids": ["900003"]}],
        )
        proto_path, proto_sha = _write_synthetic_protocol(
            tmp, benchmark.DEFAULT_CORPUS, qrels_dir
        )
        with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(tmp / "data")}):
            report = error_analysis.run_error_analysis(
                corpus_path=benchmark.DEFAULT_CORPUS,
                qrels_dir=qrels_dir,
                splits=("validation",),
                retriever="stage2",
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
                review_input=benchmark.BENCHMARK_DIR / "human_review_fixture.jsonl",
                depth=20,
            )
        scope = report["evidence_scope"]
        expected_review_sha = benchmark.file_sha256(
            benchmark.BENCHMARK_DIR / "human_review_fixture.jsonl"
        )
        self.assertEqual(report["identity"]["review_input_sha256"], expected_review_sha)
        self.assertEqual(
            report["identity"]["review_report_sha256"],
            scope["synthetic_fixture_summary"]["result_sha256"],
        )
        self.assertEqual(scope["human_review_input_sha256"], expected_review_sha)
        self.assertEqual(
            scope["human_review_report_sha256"],
            scope["synthetic_fixture_summary"]["result_sha256"],
        )
        self.assertEqual(scope["data_source"], "synthetic_fixture")
        self.assertEqual(scope["human_review_status"], "unavailable")
        self.assertEqual(scope["human_review_reason"], "only_synthetic_contract_fixture_available")
        self.assertTrue(scope["synthetic_fixture_used"])
        self.assertIsNone(scope["real_review_summary"])
        self.assertEqual(scope["synthetic_fixture_summary"]["agreement_status"], "unavailable")
        md = error_analysis.render_markdown(report)
        self.assertIn("合成夹具披露", md)
        self.assertIn(expected_review_sha, md)

    def test_non_synthetic_review_and_single_read_binding(self) -> None:
        tmp = _new_temp_dir("issuelens-ea-review-bind")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path, qrels_dir = _make_mini_dataset(tmp)
        proto_path, proto_sha = _write_synthetic_protocol(tmp, corpus_path, qrels_dir)
        ident = api.retrieval_identity("stage2")
        review_path = tmp / "external_review.jsonl"
        _write_jsonl(
            review_path,
            [
                {
                    "schema": "issuelens-human-review/v1",
                    "query_id": "201",
                    "candidate_id": "100",
                    "cutoff_utc": "2023-02-01T00:00:00Z",
                    "scenario": "true_duplicate",
                    "response_status": "ok",
                    "verdict": "duplicate",
                    "evidence_sufficient": True,
                    "reason_code": "same_root_cause",
                    "reviewer_id": "reviewer_ext_1",
                    "reviewed_at": "2024-01-01T00:00:00Z",
                    "corpus_sha256": benchmark.file_sha256(corpus_path),
                    "retrieval_sha256": ident["retrieval_sha256"],
                }
            ],
        )
        import issuelens.labels as labels_mod

        expected_review_sha = benchmark.file_sha256(review_path)
        with (
            mock.patch.object(replay.ReplayCorpus, "from_reports_jsonl", side_effect=AssertionError("不得重复打开语料")),
            mock.patch.object(labels_mod, "load_split_qrels", side_effect=AssertionError("不得重复打开 qrels")),
            mock.patch.object(error_analysis.review, "evaluate_review_file", side_effect=AssertionError("不得重复打开 review")),
        ):
            report = error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                splits=("validation",),
                retriever="stage2",
                data_dir=tmp / "data",
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
                review_input=review_path,
                depth=20,
            )
        self.assertEqual(report["identity"]["review_input_sha256"], expected_review_sha)
        self.assertIsNotNone(report["identity"]["review_report_sha256"])
        self.assertEqual(report["evidence_scope"]["human_review_status"], "available")
        self.assertEqual(
            report["evidence_scope"]["real_review_summary"]["input_sha256"],
            expected_review_sha,
        )
        self.assertEqual(
            report["evidence_scope"]["real_review_summary"]["result_sha256"],
            report["identity"]["review_report_sha256"],
        )

        # review 位于 private/ 路径下必须被拒绝。
        priv_review = tmp / "data" / "private" / "ext_review.jsonl"
        shutil.copyfile(review_path, priv_review)
        with self.assertRaisesRegex(ValueError, "private"):
            error_analysis.run_error_analysis(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                splits=("validation",),
                retriever="stage2",
                data_dir=tmp / "data",
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
                review_input=priv_review,
                depth=20,
            )

    def test_crlf_compatibility_and_canonical_review_digest(self) -> None:
        tmp = _new_temp_dir("issuelens-ea-crlf")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path, qrels_dir = _make_mini_dataset(tmp)
        for p in (corpus_path, qrels_dir / "validation.jsonl", qrels_dir / "train.jsonl"):
            lf_text = p.read_bytes().decode("utf-8").replace("\r\n", "\n")
            p.write_bytes(lf_text.replace("\n", "\r\n").encode("utf-8"))
        proto_path, proto_sha = _write_synthetic_protocol(tmp, corpus_path, qrels_dir)
        ident = api.retrieval_identity("stage2")
        rev_row = {
            "schema": "issuelens-human-review/v1",
            "query_id": "201",
            "candidate_id": "100",
            "cutoff_utc": "2023-02-01T00:00:00Z",
            "scenario": "true_duplicate",
            "response_status": "ok",
            "verdict": "duplicate",
            "evidence_sufficient": True,
            "reason_code": "same_root_cause",
            "reviewer_id": "reviewer_crlf",
            "reviewed_at": "2024-01-01T00:00:00Z",
            "corpus_sha256": benchmark.file_sha256(corpus_path),
            "retrieval_sha256": ident["retrieval_sha256"],
        }
        rev_lf = tmp / "rev_lf.jsonl"
        rev_crlf = tmp / "rev_crlf.jsonl"
        line_lf = json.dumps(rev_row, ensure_ascii=False) + "\n"
        rev_lf.write_bytes(line_lf.encode("utf-8"))
        rev_crlf.write_bytes(line_lf.replace("\n", "\r\n").encode("utf-8"))
        rep_lf = error_analysis.review.evaluate_review_file(rev_lf, corpus_path=corpus_path)
        rep_crlf = error_analysis.review.evaluate_review_file(rev_crlf, corpus_path=corpus_path)
        self.assertNotEqual(rep_lf["input"]["sha256"], rep_crlf["input"]["sha256"])
        self.assertEqual(rep_lf["input"]["canonical_sha256"], rep_crlf["input"]["canonical_sha256"])

        report = error_analysis.run_error_analysis(
            corpus_path=corpus_path,
            qrels_dir=qrels_dir,
            splits=("validation", "train"),
            retriever="stage2",
            data_dir=tmp / "data",
            protocol_path=proto_path,
            expected_protocol_sha256=proto_sha,
            review_input=rev_crlf,
            depth=20,
        )
        self.assertEqual(report["splits"]["validation"]["overall"]["queries"], 4)
        self.assertEqual(report["evidence_scope"]["human_review_status"], "available")

    def test_missing_corpus_and_private_overrides_do_not_leak_paths(self) -> None:
        tmp = _new_temp_dir("issuelens-no-path-leak")
        self.addCleanup(shutil.rmtree, tmp, True)
        missing_data = tmp / "nonexistent_dataset"
        code, _out, err = _run_cli(["search", "--title", "x", "--cutoff", "2024-01-01T00:00:00Z", "--data-dir", str(missing_data)])
        self.assertEqual(code, 1)
        self.assertIn("未找到语料", err)
        self.assertNotIn(str(tmp), err)

        with self.assertRaisesRegex(ValueError, "private"):
            config.resolve_data_dir(tmp / "private")
        with self.assertRaisesRegex(ValueError, "private"):
            config.resolve_fixtures_dir(tmp / "private")

        # 原始 CLI/env override 为指向 private 的目录 junction 时，必须在 resolve 前被拒绝。
        real_priv = tmp / "real_store" / "private"
        real_priv.mkdir(parents=True)
        alias = tmp / "alias_to_priv"
        try:
            alias.symlink_to(real_priv, target_is_directory=True)
            has_link = True
        except (OSError, NotImplementedError):
            if os.name == "nt":
                res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(alias), str(real_priv)],
                    capture_output=True,
                    text=True,
                )
                has_link = res.returncode == 0 and alias.exists()
            else:
                has_link = False
        if has_link:
            with self.assertRaisesRegex(ValueError, "符号链接|重解析点"):
                config.resolve_data_dir(alias)
            with self.assertRaisesRegex(ValueError, "符号链接|重解析点"):
                config.resolve_fixtures_dir(alias)
            with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(alias)}):
                with self.assertRaisesRegex(ValueError, "符号链接|重解析点"):
                    config.resolve_data_dir()
            # CLI review-eval / error-analysis 的 --fixtures-dir 为 junction 必须在读取前被拒绝。
            code, _out, err = _run_cli(["review-eval", "--fixtures-dir", str(alias)])
            self.assertEqual(code, 1)
            self.assertNotIn(str(tmp), err)
            code, _out, err = _run_cli(["error-analysis", "--fixtures-dir", str(alias)])
            self.assertEqual(code, 1)
            self.assertNotIn(str(tmp), err)

        # review-eval 缺失输入/语料报错不得回显绝对路径。
        missing_rev = tmp / "nope_review.jsonl"
        missing_cor = tmp / "nope_corpus.jsonl"
        code, _out, err = _run_cli(["review-eval", "--input", str(missing_rev), "--corpus", str(missing_cor)])
        self.assertEqual(code, 1)
        self.assertNotIn(str(tmp), err)

    def test_crlf_synthetic_fixture_stays_marked_synthetic_by_canonical_hash(self) -> None:
        tmp = _new_temp_dir("issuelens-crlf-syn-fixture")
        self.addCleanup(shutil.rmtree, tmp, True)
        orig_fixture = benchmark.BENCHMARK_DIR / "human_review_fixture.jsonl"
        crlf_fixture = tmp / "human_review_fixture_crlf.jsonl"
        lf_text = orig_fixture.read_bytes().decode("utf-8").replace("\r\n", "\n")
        crlf_fixture.write_bytes(lf_text.replace("\n", "\r\n").encode("utf-8"))
        # 确认原始字节哈希不同，但规范化哈希一致且仍被判定为合成夹具。
        self.assertNotEqual(benchmark.file_sha256(orig_fixture), benchmark.file_sha256(crlf_fixture))
        report = error_analysis.review.evaluate_review_file(
            crlf_fixture, corpus_path=benchmark.DEFAULT_CORPUS
        )
        self.assertTrue(report["evidence_scope"]["synthetic_fixture"])
        self.assertEqual(report["evidence_scope"]["fixture_match_basis"], "canonical_fixture_sha256")
        self.assertEqual(report["evidence_scope"]["quality_evidence"], "none_synthetic_contract_fixture")
        self.assertEqual(
            report["input"]["canonical_sha256"],
            error_analysis.review.SYNTHETIC_FIXTURE_CANONICAL_SHA256,
        )

        # 在 error-analysis 中同样不会被当作真实人工证据。
        qrels_dir = tmp / "data" / "private" / "qrels"
        _write_jsonl(
            qrels_dir / "validation.jsonl",
            [{"query_id": "900109", "direct_target_ids": ["900002"], "related_ids": ["900002"]}],
        )
        _write_jsonl(
            qrels_dir / "train.jsonl",
            [{"query_id": "900104", "direct_target_ids": ["900003"], "related_ids": ["900003"]}],
        )
        proto_path, proto_sha = _write_synthetic_protocol(tmp, benchmark.DEFAULT_CORPUS, qrels_dir)
        ea = error_analysis.run_error_analysis(
            corpus_path=benchmark.DEFAULT_CORPUS,
            qrels_dir=qrels_dir,
            splits=("validation",),
            retriever="stage2",
            data_dir=tmp / "data",
            protocol_path=proto_path,
            expected_protocol_sha256=proto_sha,
            review_input=crlf_fixture,
            depth=20,
        )
        self.assertEqual(ea["evidence_scope"]["human_review_status"], "unavailable")
        self.assertTrue(ea["evidence_scope"]["synthetic_fixture_used"])
        self.assertIsNone(ea["evidence_scope"]["real_review_summary"])

    def test_comparison_rejects_disguised_holdout_and_metadata_spoof(self) -> None:
        tmp = _new_temp_dir("issuelens-comp-guard")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path, qrels_dir = _make_mini_dataset(tmp)
        fake_holdout = tmp / "fake_holdout.jsonl"
        fake_holdout.write_text(
            json.dumps({"query_id": "201", "direct_target_ids": ["100"], "related_ids": ["100"]}) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        proto_path, proto_sha = _write_synthetic_protocol(
            tmp, corpus_path, qrels_dir, holdout_sha256=benchmark.file_sha256(fake_holdout)
        )
        # 1. 伪装 holdout 作为 validation.jsonl 被拒绝。
        orig_val = (qrels_dir / "validation.jsonl").read_bytes()
        try:
            shutil.copyfile(fake_holdout, qrels_dir / "validation.jsonl")
            with self.assertRaisesRegex(ValueError, "holdout"):
                comparison.compare(
                    corpus_path=corpus_path,
                    qrels_dir=qrels_dir,
                    protocol_path=proto_path,
                    expected_protocol_sha256=proto_sha,
                )
        finally:
            (qrels_dir / "validation.jsonl").write_bytes(orig_val)

        # 2. 工件带部分或错配 metadata 时拒绝（必须完整四字段且与真实身份一致）。
        partial_art = _generate_valid_rankings(
            corpus_path, qrels_dir, split="validation", retriever="stage2", include_metadata=True
        )
        del partial_art["config"]
        partial_path = tmp / "partial_art.json"
        partial_path.write_text(json.dumps(partial_art), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "missing required metadata keys"):
            comparison.compare(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
                candidate_path=partial_path,
            )

        bad_art = _generate_valid_rankings(
            corpus_path, qrels_dir, split="validation", retriever="stage2", include_metadata=True
        )
        bad_art["retriever"] = "bm25"
        art_path = tmp / "bad_art.json"
        art_path.write_text(json.dumps(bad_art), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "retriever differs"):
            comparison.compare(
                corpus_path=corpus_path,
                qrels_dir=qrels_dir,
                protocol_path=proto_path,
                expected_protocol_sha256=proto_sha,
                candidate_path=art_path,
            )

        # 3. 合法内置 Stage 2 工件逐查询重放校验通过，无 artifact 自比明确标注未复核候选。
        good_art = _generate_valid_rankings(
            corpus_path, qrels_dir, split="validation", retriever="stage2", include_metadata=True
        )
        good_path = tmp / "good_comp_art.json"
        good_path.write_text(json.dumps(good_art), encoding="utf-8")
        verified = comparison.compare(
            corpus_path=corpus_path,
            qrels_dir=qrels_dir,
            protocol_path=proto_path,
            expected_protocol_sha256=proto_sha,
            candidate_path=good_path,
        )
        self.assertTrue(verified["identity"]["candidate_verified"])
        self.assertEqual(verified["identity"]["candidate_verification_mode"], "reproduced_builtin_retriever")

        self_comp = comparison.compare(
            corpus_path=corpus_path,
            qrels_dir=qrels_dir,
            protocol_path=proto_path,
            expected_protocol_sha256=proto_sha,
        )
        self.assertFalse(self_comp["identity"]["candidate_verified"])
        self.assertEqual(
            self_comp["identity"]["candidate_verification_mode"],
            "baseline_self_comparison_no_artifact",
        )

        # 4. corpus/qrels JSONL 重复键必须被 comparison 拒绝。
        dup_qrels_dir = tmp / "dup_qrels"
        dup_qrels_dir.mkdir()
        (dup_qrels_dir / "validation.jsonl").write_text(
            '{"query_id":"201","query_id":"201","direct_target_ids":["100"],"related_ids":["100"]}\n',
            encoding="utf-8",
        )
        dup_proto_path, dup_proto_sha = _write_synthetic_protocol(
            tmp,
            corpus_path,
            qrels_dir,
        )
        dup_proto_obj = json.loads(dup_proto_path.read_text(encoding="utf-8"))
        dup_proto_obj["qrels_sha256"]["validation"] = benchmark.file_sha256(dup_qrels_dir / "validation.jsonl")
        dup_proto_path.write_text(json.dumps(dup_proto_obj), encoding="utf-8")
        dup_proto_sha = comparison.digest_json(dup_proto_obj)
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            comparison.compare(
                corpus_path=corpus_path,
                qrels_dir=dup_qrels_dir,
                protocol_path=dup_proto_path,
                expected_protocol_sha256=dup_proto_sha,
            )

    def test_cli_data_dir_overrides_bad_env_and_rejects_fixtures_junction(self) -> None:
        tmp = _new_temp_dir("issuelens-cli-precedence")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path, qrels_dir = _make_mini_dataset(tmp)
        proto_path, proto_sha = _write_synthetic_protocol(tmp, corpus_path, qrels_dir)
        shutil.copyfile(proto_path, tmp / "comparison_protocol.json")

        # 即使 ISSUELENS_DATA_DIR 指向 private，显式合法 --data-dir 必须优先通过。
        bad_env = {**os.environ, config.ENV_DATA_DIR: str(tmp / "private")}
        with (
            mock.patch.dict(os.environ, bad_env, clear=True),
            mock.patch.object(comparison, "EXPECTED_PROTOCOL_SHA256", proto_sha),
        ):
            code, stdout, stderr = _run_cli([
                "error-analysis",
                "--split", "validation",
                "--retriever", "stage2",
                "--data-dir", str(tmp / "data"),
                "--fixtures-dir", str(tmp),
                "--depth", "20",
            ])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(stdout)["splits"]["validation"]["overall"]["queries"], 4)

        # 即使 ISSUELENS_FIXTURES_DIR 指向 private，显式合法 --fixtures-dir 必须优先通过。
        bad_fix_env = {**os.environ, config.ENV_FIXTURES_DIR: str(tmp / "private")}
        with mock.patch.dict(os.environ, bad_fix_env, clear=True):
            resolved = config.resolve_fixtures_dir(tmp)
        self.assertEqual(resolved, tmp.resolve())

    def test_cli_independent_data_dir_writes_json_and_markdown(self) -> None:
        tmp = _new_temp_dir("issuelens-ea-cli")
        self.addCleanup(shutil.rmtree, tmp, True)
        corpus_path, qrels_dir = _make_mini_dataset(tmp)
        proto_path, proto_sha = _write_synthetic_protocol(tmp, corpus_path, qrels_dir)
        shutil.copyfile(proto_path, tmp / "comparison_protocol.json")
        json_out = tmp / "out" / "ea.json"
        md_out = tmp / "out" / "ea.md"
        # 不设置 ISSUELENS_DATA_DIR，仅通过 --data-dir 指向独立数据目录。
        env_clean = {k: v for k, v in os.environ.items() if k != config.ENV_DATA_DIR}
        with (
            mock.patch.dict(os.environ, env_clean, clear=True),
            mock.patch.object(comparison, "EXPECTED_PROTOCOL_SHA256", proto_sha),
        ):
            code, stdout, stderr = _run_cli([
                "error-analysis",
                "--split", "validation",
                "--retriever", "stage2",
                "--data-dir", str(tmp / "data"),
                "--fixtures-dir", str(tmp),
                "--depth", "20",
                "--output", str(json_out),
                "--markdown", str(md_out),
            ])
        self.assertEqual(code, 0, stderr)
        parsed = json.loads(stdout)
        self.assertEqual(parsed, json.loads(json_out.read_text(encoding="utf-8")))
        self.assertTrue(md_out.is_file())
        self.assertIn(parsed["result_sha256"], md_out.read_text(encoding="utf-8"))


class ApiBenchMetadataTest(unittest.TestCase):
    def test_api_bench_records_full_ops_metadata_without_paths_or_labels(self) -> None:
        payload = api.run_api_benchmark(
            corpus_path=benchmark.DEFAULT_CORPUS,
            retriever="stage2",
            mode="search",
            requests_count=3,
            warmup=1,
            concurrency=1,
            top_k=3,
        )
        identity = api.retrieval_identity("stage2")
        self.assertEqual(payload["schema"], "issuelens-api-bench/v1")
        self.assertEqual(payload["retrieval_sha256"], identity["retrieval_sha256"])
        self.assertEqual(payload["candidate_sha256"], identity["candidate_sha256"])
        self.assertEqual(payload["corpus_sha256"], benchmark.file_sha256(benchmark.DEFAULT_CORPUS))
        self.assertIsNone(payload["qrels_sha256"])
        self.assertFalse(payload["qrels_used"])
        self.assertFalse(payload["holdout_used"])
        self.assertEqual(payload["data_scope"], "synthetic_fixture")
        self.assertIn("T", payload["measured_at_utc"])
        self.assertTrue(payload["measured_at_utc"].endswith("Z"))
        for key in ("corpus_load_seconds", "index_build_seconds", "startup_seconds", "wall_seconds"):
            self.assertIsInstance(payload[key], float)
            self.assertGreaterEqual(payload[key], 0.0)
        self.assertEqual(payload["config"]["low_confidence_threshold"], 0.02)
        self.assertEqual(payload["config"]["sha256"], identity["retrieval_sha256"])
        raw = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(str(benchmark.DEFAULT_CORPUS), raw)
        self.assertNotIn("direct_target_ids", raw)


class PrivatePathGuardConsolidationTest(unittest.TestCase):
    def test_config_guard_reuses_frozen_replay_guard_and_covers_data_dir(self) -> None:
        # 确认 config.py 不再重复定义 _has_private_component / _normalized_path_text。
        self.assertFalse(hasattr(config, "_has_private_component"))
        self.assertFalse(hasattr(config, "_normalized_path_text"))
        # 确认 replay.py 仍匹配 Stage 1 冻结协议哈希。
        protocol = comparison.load_protocol()
        replay_sha = hashlib.sha256(
            (config.PROJECT_ROOT / "issuelens" / "replay.py").read_text(encoding="utf-8").encode("utf-8")
        ).hexdigest()
        self.assertEqual(replay_sha, protocol["baseline"]["source_sha256"]["issuelens/replay.py"])

        tmp = _new_temp_dir("issuelens-private-guard")
        self.addCleanup(shutil.rmtree, tmp, True)
        public_file = tmp / "public" / "reports.jsonl"
        public_file.parent.mkdir(parents=True)
        public_file.write_text('{"id":"1"}\n', encoding="utf-8")
        config.reject_private_path(public_file)
        config.reject_private_path(str(public_file))

        # 自定义数据目录的 private 即使指向无 "private" 字样的目录也必须被拒绝。
        data_root = tmp / "custom_data"
        secret_real = tmp / "secret_store"
        secret_real.mkdir(parents=True)
        secret_file = secret_real / "qrels.jsonl"
        secret_file.write_text("{}\n", encoding="utf-8")
        private_link = data_root / "private"
        data_root.mkdir(parents=True)
        try:
            private_link.symlink_to(secret_real, target_is_directory=True)
        except (OSError, NotImplementedError):
            if os.name == "nt":
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(private_link), str(secret_real)],
                    capture_output=True,
                    check=True,
                )
        with mock.patch.dict(os.environ, {config.ENV_DATA_DIR: str(data_root)}):
            with self.assertRaisesRegex(ValueError, "private"):
                config.reject_private_path(secret_file)
            with self.assertRaisesRegex(ValueError, "private"):
                config.reject_private_path(private_link / "qrels.jsonl")
        with self.assertRaisesRegex(ValueError, "private"):
            config.reject_private_path(tmp / "DATA" / "PRIVATE" / "train.jsonl")
        with self.assertRaisesRegex(ValueError, "private"):
            config.reject_private_path(str(tmp / "a" / "private" / "b.jsonl").replace("\\", "/"))
        # 确认调用确实委托给 replay._reject_private_path。
        with mock.patch.object(replay, "_reject_private_path", wraps=replay._reject_private_path) as spy:
            config.reject_private_path(public_file)
            spy.assert_called_once()


if __name__ == "__main__":
    unittest.main()
