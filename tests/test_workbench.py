"""第一阶段用户工作台测试：合成回放契约、静态发布白名单与安全边界。

测试只使用仓库内合成夹具与临时目录；不读取真实语料、qrels 或 private 报告，
不联网；JS 适配器测试在存在 Node.js 时运行，否则明确跳过。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

from issuelens import api, config, webapp, workbench
from issuelens.__main__ import main as cli_main

CORPUS_PATH = config.resolve_fixtures_dir() / "corpus.jsonl"
WEB_ROOT = webapp.web_root()


def _start_server(corpus_path: Path, *, retriever: str = "stage2"):
    events = []
    server = api.create_server(
        corpus_path=corpus_path,
        host="127.0.0.1",
        port=0,
        retriever=retriever,
        access_log=events.append,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, thread, f"http://{host}:{port}", events


def _stop_server(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=10)


def _request(url: str, *, method: str = "GET", body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _post_json(url: str, payload: object) -> tuple[int, dict, bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _request(url, method="POST", body=body, headers={"Content-Type": "application/json"})


def _fixture_rows() -> dict:
    rows = {}
    for line in CORPUS_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rows[row["id"]] = row
    return rows


def _find_browser() -> str | None:
    env_path = os.environ.get("ISSUELENS_BROWSER_PATH")
    candidates: list[str | None] = [env_path]
    candidates.extend([
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ])
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


class _MarkupCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict]] = []
        self.text_chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag.lower(), {key.lower(): (value or "") for key, value in attrs}))

    def handle_data(self, data):
        if data.strip():
            self.text_chunks.append(data.strip())


class DemoBundleContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = _fixture_rows()
        cls.bundle_bytes = (WEB_ROOT / "data" / "demo_bundle.json").read_bytes()
        cls.bundle = json.loads(cls.bundle_bytes.decode("utf-8"))
        cls.service = api.RetrievalService.from_corpus_path(CORPUS_PATH)

    def test_demo_bundle_matches_live_service_field_by_field(self) -> None:
        self.assertEqual(self.bundle["schema"], workbench.DEMO_BUNDLE_SCHEMA)
        self.assertIs(self.bundle["synthetic"], True)
        self.assertEqual(self.bundle["data_origin"], "synthetic_fixture")
        self.assertEqual(self.bundle["product_schema"], workbench.PRODUCT_RESULT_SCHEMA)
        self.assertEqual(
            [case["id"] for case in self.bundle["cases"]],
            list(workbench.case_def_ids()),
        )
        self.assertEqual(len(self.bundle["cases"]), 5)
        self.assertEqual(
            self.bundle["corpus_sha256"],
            workbench.CANONICAL_SYNTHETIC_CORPUS_SHA256,
        )
        self.assertEqual(
            self.bundle["corpus_sha256"],
            hashlib.sha256(CORPUS_PATH.read_bytes()).hexdigest(),
        )
        retrieval = self.bundle["retrieval"]
        self.assertEqual(retrieval["retriever"], self.service.retriever)
        self.assertEqual(retrieval["retrieval_version"], self.service.retrieval_version)
        self.assertEqual(retrieval["retrieval_sha256"], self.service.retrieval_sha256)
        self.assertEqual(retrieval["candidate_sha256"], self.service.candidate_sha256)
        self.assertEqual(
            self.bundle["live_defaults"],
            workbench.live_default_request(),
        )

        for case in self.bundle["cases"]:
            request = case["request"]
            with self.subTest(case=case["id"]):
                self.assertEqual(
                    set(request),
                    {"title", "body", "cutoff", "top_k", "include_evidence"},
                )
                self.assertIs(request["include_evidence"], True)
                live_response = self.service.search(
                    request["title"],
                    request["body"],
                    cutoff=request["cutoff"],
                    top_k=request["top_k"],
                    include_evidence=True,
                )
                diff = workbench._first_difference(live_response, case["response"])
                self.assertIsNone(diff, diff)
                self.assertEqual(case["response"], live_response)

        # 固定场景真实行为断言（防止未来漂移后仍沿用旧 bundle）。
        cases = workbench.bundle_cases_by_id(self.bundle)
        error_code = cases["error-code-match"]
        self.assertEqual(error_code["response"]["status"], "ok")
        self.assertEqual(error_code["response"]["results"][0]["id"], "900003")
        self.assertIn("ERR_PROXY_114", error_code["response"]["results"][0]["evidence"]["snippet"])
        paraphrase = cases["paraphrase"]
        self.assertEqual(paraphrase["response"]["status"], "ok")
        self.assertEqual(paraphrase["response"]["results"][0]["id"], "900002")
        cutoff_case = cases["time-cutoff"]
        cutoff_ids = [item["id"] for item in cutoff_case["response"]["results"]]
        for forbidden in ("900109", "900110", "900111"):
            self.assertNotIn(forbidden, cutoff_ids)
        self.assertEqual(cutoff_case["response"]["status"], "ok")
        low = cases["low-confidence"]
        self.assertEqual(low["request"]["title"], "the and of")
        self.assertEqual(low["request"]["body"], "")
        self.assertEqual(low["response"]["status"], "low_confidence")
        self.assertTrue(low["response"]["results"])
        # 普通 UI 展示文案必须中性可理解，隐藏机械 stopword 原查询与内部 ID。
        display = low["display_request"]
        self.assertEqual(set(display), {"title", "body"})
        self.assertNotIn("the and of", display["title"].lower())
        self.assertNotIn("the and of", display["body"].lower())
        self.assertNotIn("low-confidence", display["title"])
        self.assertNotIn("low-confidence", display["body"])
        self.assertTrue(display["title"].strip())
        self.assertTrue(display["body"].strip())
        for stopword in ("the", "and", "of"):
            self.assertNotIn(f" {stopword} ", f" {display['title']} {display['body']} ".lower())
        for other in self.bundle["cases"]:
            if other["id"] != "low-confidence":
                self.assertNotIn("display_request", other)
        empty = cases["no-history"]
        self.assertEqual(empty["response"]["status"], "empty")
        self.assertEqual(empty["response"]["empty_reason"], "no_candidates_before_cutoff")
        self.assertEqual(empty["response"]["results"], [])

        # 人工复核契约夹具 900116 的实时输出仍为 ok，不能拿它当低置信示例。
        row = self.rows["900116"]
        response_900116 = self.service.search(
            row["title"], row["body"], cutoff="2021-07-02T00:00:00Z", top_k=3, include_evidence=True
        )
        self.assertEqual(response_900116["status"], "ok")

    def test_demo_bundle_is_deterministic_and_stale_is_rejected(self) -> None:
        fresh = workbench.build_demo_bundle(CORPUS_PATH)
        self.assertEqual(workbench.serialize_json(fresh), self.bundle_bytes)
        self.assertIsNone(workbench._first_difference(fresh, self.bundle))
        text = self.bundle_bytes.decode("utf-8")
        self.assertNotIn(str(config.PROJECT_ROOT), text)
        self.assertNotIn("generated_at", text)
        self.assertNotIn("data/private", text)
        self.assertNotIn("qrels", text)
        # 已提交 bundle 被改动时，校验必须失败而不是静默沿用。
        tampered = workbench.clone_bundle(self.bundle)
        tampered["cases"][0]["response"]["status"] = "empty"
        with self.assertRaises(ValueError):
            workbench.validate_demo_bundle(tampered, CORPUS_PATH)

    def test_public_static_build_only_accepts_canonical_synthetic_corpus(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="issuelens-workbench-custom-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        custom_dir = tmp / "fixtures"
        custom_dir.mkdir()
        custom_corpus = custom_dir / "corpus.jsonl"
        original = CORPUS_PATH.read_text(encoding="utf-8")
        custom_corpus.write_text(
            original.replace(
                "Startup crash while loading profile",
                "Custom corpus startup crash while loading profile",
                1,
            ),
            encoding="utf-8",
        )
        self.assertNotEqual(
            hashlib.sha256(custom_corpus.read_bytes()).hexdigest(),
            workbench.CANONICAL_SYNTHETIC_CORPUS_SHA256,
        )
        with self.assertRaises(ValueError):
            workbench.build_demo_bundle(custom_corpus)
        out = tmp / "pages"
        with self.assertRaises(ValueError):
            workbench.build_release_dir(out, custom_corpus)
        with self.assertRaises(ValueError):
            workbench.validate_demo_bundle(self.bundle, custom_corpus)
        # 即使把 custom 内容伪造成 synthetic/data_origin 字段，清单也按 canonical hash 拒绝。
        forged = workbench.clone_bundle(self.bundle)
        forged["data_origin"] = "custom_corpus"
        forged["corpus_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            workbench.release_manifest_from_bundle(WEB_ROOT, forged)
        forged = workbench.clone_bundle(self.bundle)
        forged["corpus_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            workbench.release_manifest_from_bundle(WEB_ROOT, forged)
        # CLI 的 --fixtures-dir 自定义语料同样不能生成/校验公开静态包。
        proc = subprocess.run(
            [
                sys.executable, "-m", "scripts.build_demo_site",
                "--fixtures-dir", str(custom_dir), "--check",
            ],
            cwd=str(config.PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("canonical", proc.stderr + proc.stdout)

    def test_static_release_manifest_is_synthetic_only_and_whitelisted(self) -> None:
        manifest = workbench.verify_release(WEB_ROOT)
        self.assertEqual(manifest["schema"], workbench.RELEASE_MANIFEST_SCHEMA)
        self.assertIs(manifest["synthetic_only"], True)
        self.assertEqual(manifest["data_origin"], "synthetic_fixture")
        self.assertEqual(manifest["public_data_policy"], "synthetic_fixture_only")
        self.assertEqual(
            manifest["bundle"]["corpus_sha256"],
            workbench.CANONICAL_SYNTHETIC_CORPUS_SHA256,
        )
        self.assertEqual(
            [entry["path"] for entry in manifest["files"]],
            list(webapp.RELEASE_HASHED_FILES),
        )
        actual_files = sorted(
            path.relative_to(WEB_ROOT).as_posix()
            for path in WEB_ROOT.rglob("*")
            if path.is_file()
        )
        self.assertEqual(actual_files, sorted(webapp.RELEASE_FILE_PATHS))
        for entry in manifest["files"]:
            path = WEB_ROOT / entry["path"]
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])
            self.assertNotIn("jsonl", path.name.lower())
        for relative in actual_files:
            self.assertNotIn("private", relative.lower())
            self.assertNotIn("qrels", relative.lower())
            self.assertNotIn("reports", relative.lower())
            text = (WEB_ROOT / relative).read_text(encoding="utf-8").lower()
            for fragment in workbench.FORBIDDEN_CONTENT_FRAGMENTS:
                self.assertNotIn(fragment.lower(), text, relative)

        # 发布目录构建只产出白名单文件，且与已提交合成 bundle 一致。
        tmp = Path(tempfile.mkdtemp(prefix="issuelens-workbench-release-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        out = tmp / "pages"
        built = workbench.build_release_dir(out, CORPUS_PATH)
        self.assertEqual(
            sorted(path.relative_to(out).as_posix() for path in out.rglob("*") if path.is_file()),
            sorted(webapp.RELEASE_FILE_PATHS),
        )
        self.assertEqual(built["bundle"]["case_count"], 5)
        self.assertEqual((out / "data" / "demo_bundle.json").read_bytes(), self.bundle_bytes)
        self.assertFalse((out / "data" / "processed").exists())
        self.assertFalse((out / "data" / "private").exists())
        self.assertFalse(any(path.suffix == ".jsonl" for path in out.rglob("*")))

        # 篡改 bundle 后清单校验失败。
        bundle_path = out / "data" / "demo_bundle.json"
        bundle_path.write_bytes(bundle_path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workbench.verify_release(out)

        # 输出目录非空时拒绝覆盖，避免混入非白名单文件。
        with self.assertRaises(ValueError):
            workbench.build_release_dir(out, CORPUS_PATH)

    def test_private_corpus_path_is_rejected(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="issuelens-workbench-private-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        private_dir = tmp / "private"
        private_dir.mkdir()
        shutil.copyfile(CORPUS_PATH, private_dir / "corpus.jsonl")
        with self.assertRaises(ValueError):
            workbench.build_demo_bundle(private_dir / "corpus.jsonl")

    def test_comparison_report_binding_fails_closed_on_hash_or_identity_mismatch(self) -> None:
        from issuelens import comparison

        tmp = Path(tempfile.mkdtemp(prefix="issuelens-workbench-cmp-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        expected_candidate = self.service.candidate_sha256
        expected_baseline = api.retrieval_identity("bm25")["candidate_sha256"]
        expected_protocol = comparison.EXPECTED_PROTOCOL_SHA256
        corpus_digest = "a" * 64
        labels_digest = "b" * 64

        def _write_report(name: str, report_obj: dict, *, recompute: bool = True) -> Path:
            obj = json.loads(json.dumps(report_obj))
            if recompute:
                payload = {k: v for k, v in obj.items() if k != "result_sha256"}
                canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
                obj["result_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            path = tmp / name
            path.write_text(json.dumps(obj), encoding="utf-8")
            return path

        valid_obj = {
            "schema": workbench.COMPARISON_REPORT_SCHEMA,
            "split": "validation",
            "purpose": "development",
            "primary_metric": "macro_recall_at_20",
            "top_k": 20,
            "identity": {
                "protocol_sha256": expected_protocol,
                "corpus_sha256": corpus_digest,
                "qrels_sha256": labels_digest,
                "baseline_sha256": expected_baseline,
                "candidate_sha256": expected_candidate,
            },
            "overall": {
                "queries": 205,
                "baseline": 0.4,
                "candidate": 0.5,
                "delta": 0.1,
                "ci95": [0.05, 0.15],
            },
            "result_sha256": "0" * 64,
        }
        valid_path = _write_report("valid.json", valid_obj)
        bound = workbench.load_verified_comparison_metrics(
            valid_path,
            expected_candidate_sha256=expected_candidate,
            expected_corpus_sha256=corpus_digest,
            expected_labels_sha256=labels_digest,
        )
        self.assertEqual(bound["status"], "verified_bound")
        self.assertEqual(bound["candidate_sha256"], expected_candidate)
        self.assertEqual(bound["protocol_sha256"], expected_protocol)
        self.assertEqual(bound["labels_sha256"], labels_digest)
        self.assertNotIn("qrels", json.dumps(bound).lower())

        # 通过 build_release_dir 绑定合法报告时，manifest 可通过 verify_release。
        out_ok = tmp / "pages-bound"
        manifest = workbench.build_release_dir(
            out_ok,
            CORPUS_PATH,
            comparison_report=valid_path,
            expected_corpus_sha256=corpus_digest,
            expected_labels_sha256=labels_digest,
        )
        self.assertEqual(manifest["evaluation_metrics"]["status"], "verified_bound")
        workbench.verify_release(out_ok)

        # 篡改 result_sha256 或内容 -> fail closed。
        tampered = _write_report("tampered.json", valid_obj)
        tampered_obj = json.loads(tampered.read_text(encoding="utf-8"))
        tampered_obj["overall"]["candidate"] = 0.9
        tampered_obj["overall"]["delta"] = 0.5
        tampered.write_text(json.dumps(tampered_obj), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "result_sha256"):
            workbench.load_verified_comparison_metrics(
                tampered, expected_candidate_sha256=expected_candidate
            )

        # 各类身份/协议/语料/标签/分区/自比/schema 不匹配 -> fail closed。
        bad_cases = [
            ("bad-candidate", {"identity": {**valid_obj["identity"], "candidate_sha256": "c" * 64}}, "candidate_sha256"),
            ("self-compare", {"identity": {**valid_obj["identity"], "candidate_sha256": expected_baseline}}, "candidate_sha256"),
            ("bad-protocol", {"identity": {**valid_obj["identity"], "protocol_sha256": "d" * 64}}, "protocol_sha256"),
            ("bad-baseline", {"identity": {**valid_obj["identity"], "baseline_sha256": "e" * 64}}, "baseline_sha256"),
            ("holdout", {"split": "holdout"}, "holdout"),
            ("bad-schema", {"schema": "other/v1"}, "schema"),
            ("bad-delta", {"overall": {**valid_obj["overall"], "delta": 0.2}}, "delta"),
        ]
        for label, patch, msg in bad_cases:
            with self.subTest(case=label):
                obj = {**valid_obj, **patch}
                bad_path = _write_report(f"{label}.json", obj)
                with self.assertRaisesRegex(ValueError, msg):
                    workbench.load_verified_comparison_metrics(
                        bad_path,
                        expected_candidate_sha256=expected_candidate,
                        expected_corpus_sha256=corpus_digest,
                        expected_labels_sha256=labels_digest,
                    )

        # 当期望候选身份与基线相同时，仍必须拒绝自比报告作为候选提升证据。
        self_cmp_path = _write_report(
            "bm25-self.json",
            {
                **valid_obj,
                "identity": {**valid_obj["identity"], "candidate_sha256": expected_baseline},
                "overall": {**valid_obj["overall"], "candidate": 0.4, "delta": 0.0, "ci95": [0.0, 0.0]},
            },
        )
        with self.assertRaisesRegex(ValueError, "自比"):
            workbench.load_verified_comparison_metrics(
                self_cmp_path,
                expected_candidate_sha256=expected_baseline,
            )

        # 语料/标签哈希不匹配 -> fail closed。
        with self.assertRaisesRegex(ValueError, "corpus_sha256"):
            workbench.load_verified_comparison_metrics(
                valid_path,
                expected_candidate_sha256=expected_candidate,
                expected_corpus_sha256="f" * 64,
            )
        with self.assertRaisesRegex(ValueError, "labels_sha256"):
            workbench.load_verified_comparison_metrics(
                valid_path,
                expected_candidate_sha256=expected_candidate,
                expected_labels_sha256="f" * 64,
            )

        # 若本地存在旧协议或 BM25 自比报告，CLI --comparison-report 必须 fail closed。
        for rel in (
            "reports/comparison_validation.json",
            "reports/experiments/validation_qtf_char_tb_rrf_eq_comparison.json",
        ):
            report_file = config.PROJECT_ROOT / rel
            if report_file.is_file():
                with self.subTest(local_report=rel):
                    proc = subprocess.run(
                        [
                            sys.executable, "-m", "scripts.build_demo_site",
                            "--check", "--comparison-report", str(report_file),
                        ],
                        cwd=str(config.PROJECT_ROOT),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                    )
                    self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        # 静态页面和演示脚本不得硬编码未绑定的提升对比数字或“零外部推理成本”。
        html_text = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
        demo_doc = (config.PROJECT_ROOT / "docs" / "demo-script.md").read_text(encoding="utf-8")
        for forbidden_claim in ("0.4268", "0.5707", "+0.1439", "0.0951", "0.1951", "零外部推理成本"):
            self.assertNotIn(forbidden_claim, html_text)
            self.assertNotIn(forbidden_claim, demo_doc)
        self.assertIn("train 早期时间窗口聚合（非 holdout）", html_text)
        self.assertIn("当前未调用外部模型服务", html_text)
        self.assertIn("train 早期时间窗口聚合（非 holdout", demo_doc)
        self.assertIn("当前未调用外部模型服务", demo_doc)
        manifest = workbench.verify_release(WEB_ROOT)
        self.assertEqual(manifest["evaluation_metrics"]["status"], "unbound")

    def test_user_facing_docs_do_not_claim_unbound_validation_uplift(self) -> None:
        readme = (config.PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        human_review = (config.PROJECT_ROOT / "docs" / "human-review.md").read_text(encoding="utf-8")
        triage_doc = (config.PROJECT_ROOT / "docs" / "triage-api.md").read_text(encoding="utf-8")
        exp_doc = (config.PROJECT_ROOT / "docs" / "retrieval-experiments.md").read_text(encoding="utf-8")
        error_doc = (config.PROJECT_ROOT / "docs" / "error-analysis.md").read_text(encoding="utf-8")
        demo_doc = (config.PROJECT_ROOT / "docs" / "demo-script.md").read_text(encoding="utf-8")
        workbench_doc = (config.PROJECT_ROOT / "docs" / "user-workbench.md").read_text(encoding="utf-8")
        html_text = (WEB_ROOT / "index.html").read_text(encoding="utf-8")

        # 主 README 与 human-review 入口不得保留无绑定 validation uplift 结论。
        for text, name in ((readme, "README.md"), (human_review, "docs/human-review.md")):
            for forbidden in ("0.5707", "0.4268", "+0.1439", "0.0951", "0.1951", "冻结结论", "冻结的 validation 证据"):
                self.assertNotIn(forbidden, text, f"{name} contains {forbidden}")
            self.assertIn("protocol_sha256", text, name)
            self.assertIn("非当前版本验证", text, name)
            self.assertIn("BM25 自比", text, name)

        # 保留历史数值的档案文档必须显著标注 legacy / 旧协议 hash 不匹配 / 非当前验证。
        for text, name in (
            (triage_doc, "docs/triage-api.md"),
            (exp_doc, "docs/retrieval-experiments.md"),
        ):
            self.assertIn("历史实验档案声明", text, name)
            self.assertIn("非当前版本验证", text, name)
            self.assertIn("不得用于面试证明当前提升", text, name)
            self.assertIn("982fd136", text, name)
            self.assertIn("20ed4e92", text, name)
            self.assertNotIn("Train 独立时间窗口", text, name)
            self.assertNotIn("完全独立的早期时间窗口", text, name)
            self.assertNotIn("两个不相交时间窗口均稳定显著超越基线，无过拟合迹象", text, name)

        # error-analysis、workbench、demo-script 与技术面板口径一致。
        self.assertIn("早期训练窗口聚合（非 holdout", error_doc)
        self.assertIn("unbound", workbench_doc)
        for text, name in ((demo_doc, "docs/demo-script.md"), (html_text, "index.html")):
            for forbidden in ("0.4268", "0.5707", "+0.1439", "0.0951", "0.1951", "零外部推理成本", "独立时间窗口", "独立窗口"):
                self.assertNotIn(forbidden, text, f"{name} contains {forbidden}")


class WorkbenchServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server, cls.thread, cls.base, cls.events = _start_server(CORPUS_PATH)
        cls.bundle = json.loads((WEB_ROOT / "data" / "demo_bundle.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls) -> None:
        _stop_server(cls.server, cls.thread)

    def test_serves_root_and_whitelisted_assets_and_preserves_api(self) -> None:
        status, headers, body = _request(self.base + "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(b'<html lang="zh-CN">', body)
        self.assertIn("Content-Security-Policy", headers)
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        for route, relative, content_type in (
            ("/index.html", "index.html", "text/html"),
            ("/styles.css", "styles.css", "text/css"),
            ("/app.js", "app.js", "text/javascript"),
            ("/lib/sha256.js", "lib/sha256.js", "text/javascript"),
            ("/lib/contract.js", "lib/contract.js", "text/javascript"),
            ("/lib/static-source.js", "lib/static-source.js", "text/javascript"),
            ("/lib/live-source.js", "lib/live-source.js", "text/javascript"),
            ("/data/demo_bundle.json", "data/demo_bundle.json", "application/json"),
            ("/release_manifest.json", "release_manifest.json", "application/json"),
        ):
            with self.subTest(route=route):
                status, headers, asset_body = _request(self.base + route)
                self.assertEqual(status, 200)
                self.assertIn(content_type, headers.get("Content-Type", ""))
                self.assertEqual(asset_body, (WEB_ROOT / relative).read_bytes())

        status, _headers, body = _request(self.base + "/?mode=static")
        self.assertEqual(status, 200)
        self.assertEqual(body, (WEB_ROOT / "index.html").read_bytes())
        for bad in (
            "/?mode=other",
            "/?extra=1",
            "/styles.css?x=1",
            "/data/demo_bundle.json?x=1",
        ):
            with self.subTest(bad=bad):
                status, _headers, _body = _request(self.base + bad)
                self.assertEqual(status, 400)
        for missing in (
            "/data/processed/reports.jsonl",
            "/data/private/qrels/train.jsonl",
            "/../data/private/qrels/train.jsonl",
            "/qrels/train.jsonl",
            "/nope",
        ):
            with self.subTest(missing=missing):
                status, _headers, _body = _request(self.base + missing)
                self.assertEqual(status, 404)

        status, headers, body = _request(self.base + "/", method="POST", body=b"{}")
        self.assertEqual(status, 405)
        self.assertEqual(headers.get("Allow"), "GET")

        status, _headers, body = _request(self.base + "/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertEqual(health["service"], "issuelens-query")
        self.assertEqual(health["data_origin"], "synthetic_fixture")
        self.assertIs(health["synthetic"], True)
        self.assertIs(health["public_demo_eligible"], True)
        status, _headers, body = _request(self.base + "/ready")
        self.assertEqual(status, 200)
        ready = json.loads(body)
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["data_origin"], "synthetic_fixture")
        self.assertIs(ready["synthetic"], True)
        self.assertIs(ready["public_demo_eligible"], True)

        # 每个固定示例都能从 live POST /search 逐字段复现。
        for case in self.bundle["cases"]:
            with self.subTest(case=case["id"]):
                status, _headers, body = _post_json(self.base + "/search", case["request"])
                self.assertEqual(status, 200)
                live_response = json.loads(body)
                self.assertEqual(live_response, case["response"])

        # 现有回放 API 保持兼容。
        status, _headers, body = _request(self.base + "/query/900104?top_k=2&text=0")
        self.assertEqual(status, 200)
        replay = json.loads(body)
        self.assertEqual(replay["results"][0]["id"], "900003")

        # 静态访问日志只保留固定路由模板，不记录原查询串或未知路径原文。
        paths = [event["path"] for event in self.events]
        self.assertIn("/", paths)
        self.assertIn("<static>", paths)
        self.assertNotIn("mode", json.dumps(self.events))
        self.assertNotIn("reports.jsonl", json.dumps(self.events))

    def test_live_source_provenance_grades_and_unknown_fails_closed(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="issuelens-workbench-provenance-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        original = CORPUS_PATH.read_text(encoding="utf-8")
        custom_bytes = original.replace(
            "Startup crash while loading profile",
            "Custom corpus startup crash while loading profile",
            1,
        ).encode("utf-8")
        custom_path = tmp / "custom.jsonl"
        custom_path.write_bytes(custom_bytes)
        self.assertEqual(api.classify_corpus_source(CORPUS_PATH), "synthetic_fixture")
        self.assertEqual(api.classify_corpus_source(custom_path), "custom_corpus")
        real_dir = tmp / "data" / "processed"
        real_dir.mkdir(parents=True)
        real_path = real_dir / "reports.jsonl"
        real_path.write_bytes(custom_bytes)
        self.assertEqual(api.classify_corpus_source(real_path), "local_real")
        self.assertEqual(api.classify_corpus_source(tmp / "missing.jsonl"), "unknown")
        self.assertEqual(
            api.source_metadata("unexpected-origin"),
            {"data_origin": "unknown", "synthetic": False, "public_demo_eligible": False},
        )

        server, thread, base, _events = _start_server(custom_path, retriever="bm25")
        try:
            health = json.loads(_request(base + "/health")[2])
            self.assertEqual(health["data_origin"], "custom_corpus")
            self.assertIs(health["synthetic"], False)
            self.assertIs(health["public_demo_eligible"], False)
            ready = json.loads(_request(base + "/ready")[2])
            self.assertEqual(ready["data_origin"], "custom_corpus")
            self.assertIs(ready["synthetic"], False)
            self.assertIs(ready["public_demo_eligible"], False)
            status, _headers, body = _post_json(
                base + "/search",
                {"title": "Custom corpus startup crash", "cutoff": "2021-07-01T00:00:00Z"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["status"], "ok")
        finally:
            _stop_server(server, thread)

        # 无法确认来源（如直接构造内存语料/未知 service）必须 fail closed 为非合成。
        unknown_service = api.RetrievalService(
            api.ReplayCorpus.from_reports_jsonl(CORPUS_PATH), retriever="bm25"
        )
        unknown_health = unknown_service.health()
        self.assertEqual(unknown_health["data_origin"], "unknown")
        self.assertIs(unknown_health["synthetic"], False)
        self.assertIs(unknown_health["public_demo_eligible"], False)
        self.assertEqual(
            unknown_service.readiness()["data_origin"],
            "unknown",
        )

    def test_http_error_states_are_clear_and_safe(self) -> None:
        status, _headers, body = _request(
            self.base + "/search", method="POST", body=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 400)
        payload = json.loads(body)
        self.assertEqual(payload["error"], "invalid_request")
        self.assertNotIn("Traceback", body.decode("utf-8", "replace"))

        status, _headers, body = _post_json(
            self.base + "/search", {"title": "", "cutoff": "2021-05-01T00:00:00Z"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "invalid_request")

        status, _headers, body = _post_json(
            self.base + "/search",
            {"title": "x" * (api.MAX_TITLE_CHARS + 1), "cutoff": "2021-05-01T00:00:00Z"},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "invalid_request")

        status, _headers, body = _post_json(
            self.base + "/search",
            {"title": "x", "cutoff": "2021-05-01T00:00:00Z", "body": "y" * (api.MAX_BODY_CHARS + 1)},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "invalid_request")

        status, _headers, body = _request(
            self.base + "/search", method="POST", body=b"x" * (api.MAX_REQUEST_BYTES + 10),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 413)
        self.assertEqual(json.loads(body)["error"], "payload_too_large")

        status, _headers, _body = _request(self.base + "/search")
        self.assertEqual(status, 405)

        # 未就绪：空合成语料的 /ready 503，供 live UI 显示“服务尚未就绪”而非回放静态结果。
        tmp = Path(tempfile.mkdtemp(prefix="issuelens-workbench-empty-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        empty_corpus = tmp / "corpus.jsonl"
        empty_corpus.write_text("", encoding="utf-8")
        server, thread, base, _events = _start_server(empty_corpus, retriever="bm25")
        try:
            status, _headers, body = _request(base + "/ready")
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(body)["status"], "not_ready")
            # 既有 /search 兼容行为保持不变：空语料仍返回 200 empty；live UI 会先检查
            # /ready 并把 503 显示为“尚未就绪”，不会静默回放静态结果。
            status, _headers, body = _post_json(
                base + "/search", {"title": "x", "cutoff": "2021-05-01T00:00:00Z"}
            )
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["status"], "empty")
            self.assertEqual(payload["empty_reason"], "no_candidates_before_cutoff")
        finally:
            _stop_server(server, thread)

    def test_accessibility_markup_and_safety_markers(self) -> None:
        html = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
        css = (WEB_ROOT / "styles.css").read_text(encoding="utf-8")
        app_js = (WEB_ROOT / "app.js").read_text(encoding="utf-8")
        contract_js = (WEB_ROOT / "lib" / "contract.js").read_text(encoding="utf-8")
        collector = _MarkupCollector()
        collector.feed(html)
        tags = collector.tags
        by_tag: dict[str, list[dict]] = {}
        for tag, attrs in tags:
            by_tag.setdefault(tag, []).append(attrs)
        text = " ".join(collector.text_chunks)
        self.assertEqual(by_tag["html"][0].get("lang"), "zh-CN")
        viewport = [attrs for attrs in by_tag["meta"] if attrs.get("name") == "viewport"]
        self.assertTrue(viewport)
        self.assertIn("width=device-width", viewport[0].get("content", ""))
        meta_csp = [
            attrs for attrs in by_tag["meta"]
            if attrs.get("http-equiv", "").lower() == "content-security-policy"
        ]
        self.assertEqual(len(meta_csp), 1)
        meta_csp_content = meta_csp[0].get("content", "")
        for directive in (
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self'",
            "connect-src 'self'",
            "base-uri 'none'",
            "form-action 'self'",
        ):
            self.assertIn(directive, meta_csp_content)
        # frame-ancestors 在 meta CSP 中按规范被忽略；静态页面不能借此宣称防嵌入。
        self.assertNotIn("frame-ancestors", meta_csp_content)
        self.assertNotIn("frame-ancestors", html)
        skip_links = [attrs for attrs in by_tag["a"] if attrs.get("class") == "skip-link"]
        self.assertTrue(skip_links)
        self.assertEqual(skip_links[0].get("href"), "#main")
        self.assertIn("main", by_tag)
        self.assertEqual(by_tag["main"][0].get("id"), "main")
        self.assertEqual(len(by_tag.get("h1", [])), 1)
        self.assertIn("header", by_tag)
        self.assertIn("footer", by_tag)
        self.assertIn("form", by_tag)
        self.assertEqual(len(by_tag.get("label", [])), 3)
        label_for = {attrs.get("for") for attrs in by_tag["label"]}
        self.assertTrue({"query-title", "query-description", "query-cutoff"} <= label_for)
        input_by_id = {
            attrs.get("id"): attrs for tag in ("input", "textarea") for attrs in by_tag.get(tag, [])
        }
        self.assertEqual(input_by_id["query-title"].get("maxlength"), "512")
        self.assertIn("required", input_by_id["query-title"])
        self.assertEqual(input_by_id["query-description"].get("maxlength"), "8192")
        self.assertEqual(input_by_id["query-cutoff"].get("value"), workbench.LIVE_DEFAULT_CUTOFF)
        for button in by_tag.get("button", []):
            self.assertIn(button.get("type"), {"button", "submit"})
        submit_buttons = [
            attrs for attrs in by_tag.get("button", []) if attrs.get("type") == "submit"
        ]
        self.assertEqual(len(submit_buttons), 1)
        self.assertEqual(submit_buttons[0].get("id"), "search-submit")
        roles = {attrs.get("role") for _tag, attrs in tags if attrs.get("role")}
        self.assertIn("status", roles)
        self.assertIn("alert", roles)
        live_regions = [
            attrs for _tag, attrs in tags
            if attrs.get("aria-live") == "polite" and attrs.get("role") == "status"
        ]
        self.assertEqual(len(live_regions), 1)
        self.assertEqual(live_regions[0].get("id"), "status-announcer")
        review_summary = [attrs for attrs in by_tag["p"] if attrs.get("id") == "review-summary"]
        self.assertTrue(review_summary)
        self.assertNotIn("aria-live", review_summary[0])
        review_confirmation = [attrs for attrs in by_tag["div"] if attrs.get("id") == "review-confirmation"]
        self.assertTrue(review_confirmation)
        self.assertNotIn("role", review_confirmation[0])
        self.assertNotIn("aria-live", review_confirmation[0])
        complete_buttons = [attrs for attrs in by_tag["button"] if attrs.get("id") == "complete-review"]
        self.assertTrue(complete_buttons)
        self.assertIn("disabled", complete_buttons[0])
        self.assertFalse(any(attrs.get("id") == "restart-review" for attrs in by_tag["button"]))
        empty_prompt_index = next(
            index for index, (tag, attrs) in enumerate(tags)
            if tag == "p" and attrs.get("id") == "empty-prompt"
        )
        summary_index = next(
            index for index, (tag, attrs) in enumerate(tags)
            if tag == "div" and attrs.get("id") == "result-summary"
        )
        matches_index = next(
            index for index, (tag, attrs) in enumerate(tags)
            if tag == "div" and attrs.get("id") == "matches"
        )
        self.assertLess(empty_prompt_index, summary_index)
        self.assertLess(empty_prompt_index, matches_index)
        results = [attrs for attrs in by_tag["section"] if attrs.get("id") == "results-region"]
        self.assertTrue(results)
        self.assertEqual(results[0].get("aria-labelledby"), "results-heading")
        self.assertEqual(results[0].get("aria-busy"), "false")
        abouts = [attrs for attrs in by_tag["details"] if attrs.get("id") == "about"]
        self.assertTrue(abouts)
        self.assertNotIn("open", abouts[0])
        self.assertTrue(by_tag.get("summary"))
        for tag_name in ("script", "link"):
            for attrs in by_tag.get(tag_name, []):
                self.assertNotIn("onclick", attrs)
        self.assertNotIn("<script>", html.lower())
        self.assertNotIn("javascript:", html.lower())
        for tag, attrs in tags:
            for key in attrs:
                self.assertFalse(key.lower().startswith("on"), f"inline handler {tag}.{key}")
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(forbidden, app_js)
        for storage in ("localStorage", "sessionStorage", "document.cookie", "indexedDB", "sendBeacon"):
            self.assertNotIn(storage, app_js)
            self.assertNotIn(storage, contract_js)
        self.assertNotIn("/query", app_js)
        self.assertNotIn("/query", contract_js)
        self.assertNotIn("/query", html)

        self.assertIn(":focus-visible", css)
        self.assertIn("@media (max-width: 480px)", css)
        self.assertIn("overflow-wrap", css)
        self.assertIn("min-width: 0", css)
        self.assertIn('input[aria-invalid="true"]', css)
        self.assertIn("min-height: 2.75rem", css)
        self.assertIn("鉴权", html)
        self.assertIn("云端", html)
        # 320px 下不出现超过视口的固定宽度。
        fixed_widths = [
            int(match.group(1))
            for match in re.finditer(r"(?<![-\w])width:\s*(\d+)px", css)
        ]
        self.assertTrue(all(width <= 320 for width in fixed_widths), fixed_widths)

        # 主界面与关于区：合成边界、页内匿名复核、低置信/无结果说明。
        self.assertIn("合成", text)
        self.assertIn("不保存", text)
        self.assertIn("不导出", text)
        self.assertIn("聚合评测", text)
        self.assertIn("证据不足", html)
        self.assertIn("未知", html)
        self.assertIn("下一步", html)
        self.assertIn("role=\"alert\"", html)
        self.assertIn('id="source-description"', html)
        for term in ("不可信",):
            self.assertNotIn(term, html)
        # 普通 UI/脚本不包含低置信夹具原查询文本或内部查询 ID。
        for source_text in (html, app_js, contract_js):
            self.assertNotIn("the and of", source_text)
            self.assertNotIn("900104", source_text)
        self.assertIn("classifyDataSource", contract_js)
        self.assertIn("classifyDataSource", app_js)

        # 静态 Pages 无法设置响应头：文档必须明确说明不提供 frame-ancestors，
        # 并留下自托管 server-header 配置 TODO，避免把本机响应头误写成 Pages 已生效。
        workbench_doc = (config.PROJECT_ROOT / "docs" / "user-workbench.md").read_text(encoding="utf-8")
        readme = (config.PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        triage_doc = (config.PROJECT_ROOT / "docs" / "triage-api.md").read_text(encoding="utf-8")
        self.assertIn("GitHub Pages", workbench_doc)
        self.assertIn("frame-ancestors", workbench_doc)
        self.assertIn("不提供", workbench_doc)
        self.assertIn("不宣称具备 anti-framing 防护", workbench_doc)
        self.assertIn("TODO(server-header)", workbench_doc)
        self.assertIn("不提供自定义响应 CSP 头", readme)
        self.assertIn("TODO(server-header)", readme)
        self.assertIn("GitHub Pages 不提供自定义响应头", triage_doc)
        self.assertIn("TODO(server-header)", triage_doc)

    def test_workbench_cli_defaults_to_synthetic_fixtures_even_with_repo_data(self) -> None:
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "issuelens", "workbench",
                "--host", "127.0.0.1", "--port", "0", "--retriever", "bm25",
                "--no-access-log",
            ],
            cwd=str(config.PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            line = proc.stdout.readline()
            self.assertTrue(line, proc.stderr.read() if proc.poll() is not None else "no startup banner")
            banner = json.loads(line)
            self.assertEqual(banner["status"], "serving")
            self.assertEqual(banner["mode"], "workbench")
            self.assertIs(banner["fixtures_only"], True)
            self.assertEqual(banner["retriever"], "bm25")
            self.assertEqual(banner["reports"], len(_fixture_rows()))
            base = f"http://{banner['host']}:{banner['port']}"
            status, _headers, body = _request(base + "/")
            self.assertEqual(status, 200)
            self.assertIn("工单查重工作台".encode("utf-8"), body)
            status, _headers, body = _post_json(
                base + "/search",
                {"title": "Pinned tabs lost after restart", "cutoff": "2021-05-02T00:00:00Z"},
            )
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["retriever"], "bm25")
            self.assertTrue(payload["results"])
        finally:
            proc.terminate()
            try:
                _stdout, _stderr = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                _stdout, _stderr = proc.communicate(timeout=15)

    def test_js_adapter_live_errors_and_cross_mode_consistency(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js 不可用，跳过 JS 适配器执行测试")
        env = os.environ.copy()
        env["ISSUELENS_WEB_DIR"] = str(WEB_ROOT)
        env["ISSUELENS_WORKBENCH_BASE_URL"] = self.base
        script = config.PROJECT_ROOT / "tests" / "workbench_js_test.mjs"
        result = subprocess.run(
            [node, str(script)],
            cwd=str(config.PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("workbench JS tests passed", result.stdout)

    def test_browser_timeout_loading_focus_integrity_and_review_regressions(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js 不可用，跳过无头浏览器回归")
        browser = _find_browser()
        if not browser:
            self.skipTest("Chromium/Edge 不可用，跳过无头浏览器回归")
        env = os.environ.copy()
        env["ISSUELENS_WEB_DIR"] = str(WEB_ROOT)
        env["ISSUELENS_BROWSER_PATH"] = browser
        script = config.PROJECT_ROOT / "tests" / "workbench_browser_test.mjs"
        result = subprocess.run(
            [node, str(script)],
            cwd=str(config.PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("workbench browser tests passed", result.stdout)


if __name__ == "__main__":
    unittest.main()
