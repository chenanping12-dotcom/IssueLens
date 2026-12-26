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
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path

from issuelens import api, config, local_datasets, webapp, workbench
from issuelens.__main__ import main as cli_main

CORPUS_PATH = config.resolve_fixtures_dir() / "corpus.jsonl"
WEB_ROOT = webapp.web_root()


def _start_server(
    corpus_path: Path,
    *,
    retriever: str = "stage2",
    review_path: Path | None = None,
    dataset_name: str | None = None,
    local_datasets_dir: Path | None = None,
):
    events = []
    server = api.create_server(
        corpus_path=corpus_path,
        host="127.0.0.1",
        port=0,
        retriever=retriever,
        access_log=events.append,
        review_path=review_path,
        dataset_name=dataset_name,
        local_datasets_dir=local_datasets_dir,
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
                for item in case["response"]["results"]:
                    self.assertEqual(
                        set(item["evidence"]),
                        {"title", "snippet", "created_utc", "source"},
                    )
                    self.assertEqual(item["evidence"]["source"], "合成演示夹具")
                    self.assertRegex(
                        item["evidence"]["created_utc"],
                        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$",
                    )
                    self.assertLess(item["evidence"]["created_utc"], request["cutoff"])

        # 固定场景真实行为断言（防止未来漂移后仍沿用旧 bundle）。
        cases = workbench.bundle_cases_by_id(self.bundle)
        error_code = cases["error-code-match"]
        self.assertEqual(error_code["response"]["status"], "ok")
        self.assertEqual(error_code["response"]["results"][0]["id"], "900003")
        self.assertIn("ERR_PROXY_114", error_code["response"]["results"][0]["evidence"]["snippet"])
        self.assertEqual(
            error_code["response"]["results"][0]["evidence"]["created_utc"],
            "2020-03-01T00:00:00Z",
        )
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
        # 用户页只保留查重任务本身，不再承载评测、技术视图或面试演示叙事。
        for forbidden_narrative in (
            "train 早期时间窗口聚合", "当前未调用外部模型服务", "聚合评测", "面试",
            "技术说明", "评测", "策略", "分数", "演示脚本", "架构图",
        ):
            self.assertNotIn(forbidden_narrative, html_text)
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
        self.assertEqual(len(by_tag.get("label", [])), 4)
        label_for = {attrs.get("for") for attrs in by_tag["label"]}
        self.assertTrue(
            {"query-title", "query-description", "query-cutoff", "dataset-select"} <= label_for
        )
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
        # 用户页不再包含技术/面试/评测/教程式区块与视图切换。
        for removed_id in (
            "about", "tech-showcase", "view-user", "view-tech", "hero-tech-cta",
            "hero-cta", "workflow-strip",
        ):
            self.assertFalse(
                any(attrs.get("id") == removed_id for _tag, attrs in tags),
                f"removed element {removed_id} still present",
            )
        self.assertFalse(any("script-jump" in attrs.get("class", "") for attrs in by_tag.get("button", [])))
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
        # 320px 下不出现超过视口的固定宽度。
        fixed_widths = [
            int(match.group(1))
            for match in re.finditer(r"(?<![-\w])width:\s*(\d+)px", css)
        ]
        self.assertTrue(all(width <= 320 for width in fixed_widths), fixed_widths)

        # 首屏一句话说明用途；语言支持与静态/实时范围按实际能力陈述。
        self.assertIn("输入工单标题和描述，查找可能重复或相似的历史工单。", text)
        self.assertIn("当前仅支持英文工单检索", text)
        self.assertIn("暂不支持中文分词", text)
        self.assertIn("文件只在浏览器内读取，不会上传", text)
        self.assertIn("第一行非空文本作为标题", text)
        self.assertIn("仅支持 .txt / .md / .text", app_js)
        self.assertIn("固定 5 个只读示例", text)
        self.assertIn("公开静态回放（只读）", text)
        self.assertIn("不支持自由输入、导入数据集或保存复核", text)
        # 当前数据集与可复制的本机工单导入示例。
        self.assertIn('id="dataset-card"', html)
        self.assertIn('id="dataset-name"', html)
        self.assertIn('id="dataset-meta"', html)
        self.assertIn('id="dataset-toggle"', html)
        self.assertIn('id="dataset-panel"', html)
        self.assertIn('id="dataset-example"', html)
        self.assertIn('id="copy-dataset-example"', html)
        self.assertIn('id="dataset-file"', html)
        self.assertIn('id="dataset-import-status"', html)
        self.assertIn('"created_utc":"2024-01-05T09:00:00Z"', text)
        self.assertIn("ERR_PROXY_114", text)
        self.assertIn("文件内容只发送到本机工作台并保存在本机应用数据目录", text)
        self.assertIn("复核记录与该数据集绑定", text)
        # 复核默认留在页内。只有经过 live 来源检查才显示保存按钮与历史入口。
        for element_id in ("save-review", "review-history", "history-toggle"):
            attrs = next(attrs for _tag, attrs in tags if attrs.get("id") == element_id)
            self.assertIn("hidden", attrs)
        self.assertIn("工单输入与正文不入库", text)
        self.assertIn("下一步", html)
        self.assertIn("role=\"alert\"", html)
        self.assertIn('id="source-description"', html)
        self.assertIn('id="language-note"', html)
        self.assertIn('id="import-button"', html)
        self.assertIn('id="import-file"', html)
        self.assertNotIn("不可信", html)
        for term in ("面试", "技术说明", "评测", "策略", "分数"):
            self.assertNotIn(term, html)
            self.assertNotIn(term, app_js)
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
        with tempfile.TemporaryDirectory() as tmp:
            server, thread, base, _events = _start_server(CORPUS_PATH, review_path=Path(tmp) / "reviews.sqlite3")
            try:
                env["ISSUELENS_LIVE_REVIEW_URL"] = base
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
            finally:
                _stop_server(server, thread)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("workbench browser tests passed", result.stdout)


class LocalReviewHistoryTest(unittest.TestCase):
    SEARCH = {
        "title": "Pinned tabs lost after restart", "body": "temporary body marker",
        "cutoff": "2021-05-01T00:00:00Z", "top_k": 3, "include_evidence": True,
    }

    @contextlib.contextmanager
    def server(self, path: Path | None):
        server, thread, base, events = _start_server(CORPUS_PATH, review_path=path)
        try:
            yield base, events
        finally:
            _stop_server(server, thread)

    def test_saves_one_immutable_record_and_reads_it_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reviews.sqlite3"
            with self.server(path) as (base, events):
                route = base + api.REVIEW_PATH
                self.assertEqual(json.loads(_request(route)[2]), {"reviews": []})
                self.assertFalse(path.exists())
                status, _, body = _post_json(base + "/search", self.SEARCH)
                self.assertEqual(status, 200)
                search = json.loads(body)
                payload = {
                    "review_id": search["review_id"],
                    "decisions": [{"rank": 1, "verdict": "duplicate"}],
                }
                with ThreadPoolExecutor(max_workers=2) as pool:
                    responses = list(pool.map(lambda _: _post_json(route, payload), range(2)))
                self.assertEqual(sorted(status for status, _, _ in responses), [200, 201])
                self.assertEqual(responses[0][2], responses[1][2])
                saved = json.loads(responses[0][2])["review"]
                self.assertEqual(saved["decisions"], [{
                    "rank": 1, "candidate_id": search["results"][0]["id"], "verdict": "duplicate",
                }])
                self.assertEqual(saved["retrieval_sha256"], search["retrieval_sha256"])
                self.assertEqual(saved["corpus_sha256"], api.CANONICAL_SYNTHETIC_CORPUS_SHA256)
                self.assertEqual(saved["data_origin"], "synthetic_fixture")
                self.assertEqual(saved["returned_candidates"], len(search["results"]))
                self.assertNotIn(self.SEARCH["title"], json.dumps(saved))
                self.assertNotIn(self.SEARCH["body"], json.dumps(saved))
                self.assertNotIn(self.SEARCH["body"].encode(), path.read_bytes())
                self.assertTrue(any(event["path"] == api.REVIEW_PATH for event in events))
                self.assertNotIn(payload["review_id"], json.dumps(events))
                self.assertEqual(_request(base + "/workbench-reviews.sqlite3")[0], 404)
                self.assertNotIn("review_id", _request(base + "/data/demo_bundle.json")[2].decode())
                changed = {**payload, "decisions": [{"rank": 1, "verdict": "unknown"}]}
                self.assertEqual(json.loads(_post_json(route, changed)[2])["error"], "review_conflict")
                unsaved = json.loads(_post_json(base + "/search", self.SEARCH)[2])["review_id"]
            with self.server(path) as (base, _):
                route = base + api.REVIEW_PATH
                recent = json.loads(_request(route)[2])["reviews"]
                self.assertEqual(len(recent), 1)
                self.assertEqual(
                    {key: value for key, value in recent[0].items() if key != "decisions"},
                    {key: value for key, value in saved.items() if key != "decisions"},
                )
                self.assertEqual(recent[0]["decisions"], [{
                    "rank": 1,
                    "candidate_id": search["results"][0]["id"],
                    "verdict": "duplicate",
                    "candidate_title": "Pinned tabs vanish after restart",
                    "candidate_created_utc": "2020-02-01T00:00:00Z",
                }])
                # 候选标题只在读取时按当前语料解析，不写入 SQLite，也不返回正文。
                self.assertNotIn("Pinned tabs vanish after restart".encode(), path.read_bytes())
                self.assertEqual(_post_json(route, payload)[0], 200)
                expired = {**payload, "review_id": unsaved}
                status, _, body = _post_json(route, expired)
                self.assertEqual((status, json.loads(body)["error"]), (409, "review_expired"))

    def test_review_gates_reject_invalid_submissions_and_sources(self):
        with self.server(None) as (base, _):
            self.assertEqual(_request(base + api.REVIEW_PATH)[0], 404)
            self.assertNotIn("review_id", json.loads(_post_json(base + "/search", self.SEARCH)[2]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reviews.sqlite3"
            api_service = api.RetrievalService(api.ReplayCorpus.from_reports_jsonl(CORPUS_PATH))
            with self.assertRaisesRegex(ValueError, "数据集"):
                api.create_server(service=api_service, review_path=path)
            with self.assertRaisesRegex(ValueError, "127.0.0.1"):
                api.create_server(corpus_path=CORPUS_PATH, host="0.0.0.0", review_path=path)
            with self.server(path) as (base, _):
                route = base + api.REVIEW_PATH
                search = json.loads(_post_json(base + "/search", self.SEARCH)[2])
                payload = {
                    "review_id": search["review_id"], "decisions": [{"rank": 1, "verdict": "similar"}],
                }
                body = json.dumps(payload).encode()
                for headers in ({"Origin": "https://example.test"}, {"Host": "example.test"}):
                    with self.subTest(headers=headers):
                        self.assertEqual(_request(route, headers=headers)[0], 404)
                        self.assertEqual(_request(route, method="POST", body=body, headers={
                            "Content-Type": "application/json", **headers,
                        })[0], 404)
                self.assertEqual(_request(route, method="POST", body=body)[0], 415)
                for bad in (
                    {**payload, "title": "unwanted text"},
                    {**payload, "decisions": [{"rank": 99, "verdict": "unknown"}]},
                    {**payload, "decisions": payload["decisions"] * 2},
                ):
                    self.assertEqual(_post_json(route, bad)[0], 400)
                no_history = {**self.SEARCH, "cutoff": "2020-01-01T00:00:00Z"}
                self.assertNotIn("review_id", json.loads(_post_json(base + "/search", no_history)[2]))
                self.assertEqual(json.loads(_request(route)[2]), {"reviews": []})
                self.assertFalse(path.exists())

    def test_storage_error_keeps_search_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.sqlite3"
            path.write_text("invalid database", encoding="utf-8")
            with self.server(path) as (base, _):
                search_status, _, body = _post_json(base + "/search", self.SEARCH)
                self.assertEqual(search_status, 200)
                payload = {
                    "review_id": json.loads(body)["review_id"], "decisions": [{"rank": 1, "verdict": "unknown"}],
                }
                route = base + api.REVIEW_PATH
                for response in (_request(route), _post_json(route, payload)):
                    status, _, body = response
                    self.assertEqual((status, json.loads(body)["error"]), (503, "review_unavailable"))
                    self.assertNotIn(path.name.encode(), body)


class LocalDatasetParserTest(unittest.TestCase):
    ROWS = [
        {
            "id": "101",
            "created_utc": "2024-01-10T10:00:00Z",
            "title": "Upload timeout with ERR_UPLOAD_500",
            "body": "Uploads fail with ERR_UPLOAD_500 when payload exceeds 8 MB.",
        },
        {
            "id": "102",
            "created_utc": "2024-02-01T09:00:00Z",
            "title": "Pinned tabs lost after restart",
            "body": "Pinned tabs are lost when the browser restarts.",
        },
    ]

    def _jsonl(self, rows):
        return "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"

    def test_jsonl_json_and_csv_share_canonical_identity(self):
        rows = self.ROWS
        from_jsonl = local_datasets.parse_dataset(self._jsonl(rows), "team.jsonl")
        from_jsonl_reordered = local_datasets.parse_dataset(
            self._jsonl(list(reversed(rows))), "another-name.jsonl"
        )
        from_csv = local_datasets.parse_dataset(
            "id,created_utc,title,body\r\n" + "\r\n".join(
                f'{row["id"]},{row["created_utc"]},"{row["title"]}","{row["body"]}"'
                for row in rows
            ) + "\r\n",
            "team.csv",
        )
        from_json_array = local_datasets.parse_dataset(
            json.dumps(rows, ensure_ascii=False), "team.json"
        )
        from_json_object = local_datasets.parse_dataset(
            json.dumps({"tickets": rows}, ensure_ascii=False), "team.json"
        )
        ids = {
            from_jsonl["dataset_id"],
            from_jsonl_reordered["dataset_id"],
            from_csv["dataset_id"],
            from_json_array["dataset_id"],
            from_json_object["dataset_id"],
        }
        self.assertEqual(len(ids), 1, ids)
        summary = from_jsonl["summary"]
        self.assertEqual(summary["reports"], 2)
        self.assertEqual(summary["time_min"], "2024-01-10T10:00:00Z")
        self.assertEqual(summary["time_max"], "2024-02-01T09:00:00Z")
        # 同一集合不同文件名不改变内容身份；名称只用于展示。
        self.assertEqual(from_jsonl["dataset_name"], "team.jsonl")

    def test_rejects_out_of_bounds_and_invalid_fields(self):
        row = self.ROWS[0]
        cases = [
            (self._jsonl([{**row, "extra": "x"}]), "字段不符"),
            (self._jsonl([{**row, "title": "x" * 513}]), "title"),
            (self._jsonl([{**row, "body": "x" * 8193}]), "body"),
            (self._jsonl([{**row, "body": ""}]), "ok-empty-body"),
            (self._jsonl([{**row, "id": "TCK-1"}]), "id"),
            (self._jsonl([{**row, "id": 101}]), "字符串"),
            (self._jsonl([{**row, "title": ""}]), "title"),
            (self._jsonl([{**row, "created_utc": "2024-01-10T10:00:00"}]), "created_utc"),
            (self._jsonl([
                row, {**row, "created_utc": "2024-01-11T00:00:00Z"},
            ]), "重复"),
            ("{bad json}\n", "JSON"),
            (self._jsonl([{**row, "body": "x" * (2 * 1024 * 1024)}]), "2 MB"),
        ]
        for content, needle in cases:
            if needle == "ok-empty-body":
                parsed = local_datasets.parse_dataset(content, "team.jsonl")
                self.assertEqual(parsed["summary"]["reports"], 1)
                continue
            with self.subTest(needle=needle):
                with self.assertRaisesRegex(local_datasets.DatasetImportError, needle):
                    local_datasets.parse_dataset(content, "team.jsonl")
        too_many = "".join(
            json.dumps({"id": str(2000 + index), "created_utc": "2024-01-01T00:00:00Z",
                        "title": "t", "body": "b"}) + "\n"
            for index in range(2001)
        )
        with self.assertRaisesRegex(local_datasets.DatasetImportError, "2000"):
            local_datasets.parse_dataset(too_many, "team.jsonl")
        with self.assertRaisesRegex(local_datasets.DatasetImportError, "仅支持"):
            local_datasets.parse_dataset("[]", "team.xlsx")
        with self.assertRaisesRegex(local_datasets.DatasetImportError, "没有可用"):
            local_datasets.parse_dataset("\n\n", "team.jsonl")

    def test_checked_in_example_matches_copyable_ui_example(self):
        example = config.PROJECT_ROOT / "examples" / "team_tickets.jsonl"
        parsed = local_datasets.parse_dataset_file(example)
        self.assertEqual(parsed["dataset_name"], "team_tickets.jsonl")
        self.assertEqual(parsed["summary"]["reports"], 3)
        self.assertEqual(parsed["summary"]["time_min"], "2024-01-05T09:00:00Z")
        self.assertEqual(parsed["summary"]["time_max"], "2024-03-01T08:15:00Z")
        html = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
        for row in parsed["rows"]:
            compact = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            self.assertIn(compact, html)

    def test_store_load_and_list_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "datasets"
            parsed = local_datasets.parse_dataset(self._jsonl(self.ROWS), "team.jsonl")
            tickets, meta = local_datasets.store_dataset(parsed, root)
            self.assertEqual(meta["dataset_id"], parsed["dataset_id"])
            self.assertEqual(meta["dataset_name"], "team.jsonl")
            self.assertEqual(meta["data_origin"], "custom_corpus")
            loaded_path, loaded_meta = local_datasets.load_dataset(parsed["dataset_id"], root)
            self.assertEqual(loaded_path, tickets)
            self.assertEqual(loaded_meta["dataset_id"], parsed["dataset_id"])
            listed = local_datasets.list_datasets(root)
            self.assertEqual([item["dataset_id"] for item in listed], [parsed["dataset_id"]])
            self.assertNotIn("Upload timeout", json.dumps(listed))
            with self.assertRaises(local_datasets.DatasetImportError):
                local_datasets.load_dataset("../escape", root)


class LocalDatasetWorkflowTest(unittest.TestCase):
    ROWS = [
        {
            "id": "101",
            "created_utc": "2024-01-10T10:00:00Z",
            "title": "Upload timeout with ERR_UPLOAD_500",
            "body": "Uploads fail with ERR_UPLOAD_500 when payload exceeds 8 MB.",
        },
        {
            "id": "102",
            "created_utc": "2024-02-01T09:00:00Z",
            "title": "Pinned tabs lost after restart",
            "body": "Pinned tabs are lost when the browser restarts.",
        },
        {
            "id": "103",
            "created_utc": "2024-02-01T09:00:00Z",
            "title": "Same-time ticket must stay hidden",
            "body": "Created at the exact cutoff; strict time boundary hides it.",
        },
        {
            "id": "104",
            "created_utc": "2024-03-01T12:00:00Z",
            "title": "Future ticket must stay hidden",
            "body": "Created after the cutoff.",
        },
    ]
    CONTENT = "\n".join(json.dumps(row, ensure_ascii=False) for row in ROWS) + "\n"
    SEARCH = {
        "title": "Upload timeout with ERR_UPLOAD_500",
        "body": "Uploads fail with ERR_UPLOAD_500 when payload exceeds 8 MB.",
        "cutoff": "2024-02-01T09:00:00Z",
        "top_k": 3,
        "include_evidence": True,
    }

    def test_import_search_time_boundary_review_and_dataset_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            review_file = Path(tmp) / "reviews.sqlite3"
            server, thread, base, events = _start_server(CORPUS_PATH, review_path=review_file)
            try:
                initial = json.loads(_request(base + api.DATASETS_PATH)[2])
                initial_id = initial["current"]["dataset_id"]
                self.assertEqual(initial_id, api.CANONICAL_SYNTHETIC_CORPUS_SHA256)
                self.assertTrue(initial["initial"]["dataset_name"])
                self.assertEqual(initial["saved"], [])
                self.assertEqual({item["path"] for item in events}, {api.DATASETS_PATH})

                status, _, body = _post_json(
                    base + api.DATASET_PATH,
                    {"filename": "team_upload.jsonl", "content": self.CONTENT},
                )
                self.assertEqual(status, 201, body)
                imported = json.loads(body)["dataset"]
                self.assertRegex(imported["dataset_id"], r"^[0-9a-f]{64}$")
                self.assertEqual(imported["dataset_name"], "team_upload.jsonl")
                self.assertEqual(imported["data_origin"], "custom_corpus")
                self.assertEqual(imported["reports"], 4)
                self.assertEqual(imported["time_min"], "2024-01-10T10:00:00Z")
                self.assertEqual(imported["time_max"], "2024-03-01T12:00:00Z")
                self.assertEqual(imported["review_binding"], "dataset_id")
                self.assertNotIn("ERR_UPLOAD_500", body.decode("utf-8"))
                self.assertNotIn(tmp, body.decode("utf-8"))

                health = json.loads(_request(base + "/health")[2])
                self.assertEqual(health["data_origin"], "custom_corpus")
                self.assertFalse(health["synthetic"])
                self.assertFalse(health["public_demo_eligible"])
                self.assertEqual(health["dataset"], imported)
                self.assertIs(health["local_reviews"], True)
                ready = json.loads(_request(base + "/ready")[2])
                self.assertEqual(ready["dataset"], imported)
                self.assertIs(ready["local_reviews"], True)

                search_status, _, search_body = _post_json(base + "/search", self.SEARCH)
                self.assertEqual(search_status, 200, search_body)
                search = json.loads(search_body)
                self.assertEqual(search["status"], "ok")
                self.assertEqual([item["id"] for item in search["results"]], ["101"])
                evidence = search["results"][0]["evidence"]
                self.assertEqual(evidence["title"], "Upload timeout with ERR_UPLOAD_500")
                self.assertIn("Uploads fail with ERR_UPLOAD_500", evidence["snippet"])
                self.assertEqual(evidence["created_utc"], "2024-01-10T10:00:00Z")
                self.assertEqual(evidence["source"], "team_upload.jsonl")
                self.assertNotIn("ERR_PROXY_114", search_body.decode("utf-8"))
                self.assertRegex(search["review_id"], r"^[0-9a-f]{32}$")

                review_id = search["review_id"]
                payload = {
                    "review_id": review_id,
                    "decisions": [{"rank": 1, "verdict": "duplicate"}],
                }
                route = base + api.REVIEW_PATH
                with ThreadPoolExecutor(max_workers=2) as pool:
                    responses = list(pool.map(lambda _: _post_json(route, payload), range(2)))
                self.assertEqual(sorted(item[0] for item in responses), [200, 201])
                self.assertEqual(responses[0][2], responses[1][2])
                saved = json.loads(responses[0][2])["review"]
                self.assertEqual(saved["dataset_id"], imported["dataset_id"])
                self.assertEqual(saved["corpus_sha256"], imported["dataset_id"])
                self.assertEqual(saved["dataset_name"], "team_upload.jsonl")
                self.assertEqual(saved["data_origin"], "custom_corpus")
                self.assertEqual(saved["returned_candidates"], 1)
                self.assertEqual(saved["decisions"], [{
                    "rank": 1, "candidate_id": "101", "verdict": "duplicate",
                }])
                db_bytes = review_file.read_bytes()
                self.assertNotIn(b"ERR_UPLOAD_500", db_bytes)
                self.assertNotIn(b"Upload timeout", db_bytes)
                self.assertNotIn(self.SEARCH["body"].encode("utf-8"), db_bytes)

                history = json.loads(_request(route)[2])["reviews"]
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["review_id"], review_id)
                self.assertEqual(history[0]["dataset_id"], imported["dataset_id"])
                self.assertEqual(
                    history[0]["decisions"][0]["candidate_title"],
                    "Upload timeout with ERR_UPLOAD_500",
                )
                self.assertEqual(
                    history[0]["decisions"][0]["candidate_created_utc"],
                    "2024-01-10T10:00:00Z",
                )

                # 换成初始合成数据集：不显示该自定义数据集的历史，旧复核编号失效。
                switch = _post_json(
                    base + api.DATASET_SELECT_PATH, {"dataset_id": initial_id}
                )
                self.assertEqual(switch[0], 200, switch[2])
                self.assertEqual(json.loads(switch[2])["dataset"]["data_origin"], "synthetic_fixture")
                self.assertEqual(json.loads(_request(route)[2]), {"reviews": []})
                expired = _post_json(route, payload)
                self.assertEqual(
                    (expired[0], json.loads(expired[2])["error"]),
                    (409, "review_expired"),
                )

                datasets = json.loads(_request(base + api.DATASETS_PATH)[2])
                self.assertEqual(
                    [item["dataset_id"] for item in datasets["saved"]],
                    [imported["dataset_id"]],
                )
                reselect = _post_json(
                    base + api.DATASET_SELECT_PATH, {"dataset_id": imported["dataset_id"]}
                )
                self.assertEqual(reselect[0], 200, reselect[2])
                self.assertEqual(json.loads(reselect[2])["dataset"], imported)
                history = json.loads(_request(route)[2])["reviews"]
                self.assertEqual([item["review_id"] for item in history], [review_id])
                # 切换/重载后相同判定仍是同一回执，不追加记录。
                retry = _post_json(route, payload)
                self.assertEqual(retry[0], 200)
                self.assertEqual(json.loads(retry[2])["review"], saved)
                conflict = _post_json(route, {
                    "review_id": review_id,
                    "decisions": [{"rank": 1, "verdict": "similar"}],
                })
                self.assertEqual(
                    (conflict[0], json.loads(conflict[2])["error"]),
                    (409, "review_conflict"),
                )
                self.assertEqual(
                    len(json.loads(_request(route)[2])["reviews"]), 1
                )

                # 访问日志只包含固定路由模板，不记录工单正文、文件名或标题。
                logged = json.dumps(events, ensure_ascii=True)
                self.assertIn(api.DATASET_PATH, logged)
                self.assertIn(api.DATASET_SELECT_PATH, logged)
                self.assertIn(api.DATASETS_PATH, logged)
                for secret in ("ERR_UPLOAD_500", "Upload timeout", "team_upload.jsonl", review_id):
                    self.assertNotIn(secret, logged)
                routes = {event["path"] for event in events}
                self.assertTrue(
                    routes <= {
                        "/health", "/ready", "/search", api.REVIEW_PATH,
                        api.DATASETS_PATH, api.DATASET_PATH, api.DATASET_SELECT_PATH,
                    },
                    routes,
                )
                self.assertEqual(_request(base + "/workbench-reviews.sqlite3")[0], 404)
                self.assertEqual(_request(base + "/workbench/datasets")[0], 200)
            finally:
                _stop_server(server, thread)

    def test_invalid_imports_reject_without_touching_active_dataset(self):
        with tempfile.TemporaryDirectory() as tmp:
            review_file = Path(tmp) / "reviews.sqlite3"
            server, thread, base, _events = _start_server(CORPUS_PATH, review_path=review_file)
            try:
                before = json.loads(_request(base + "/health")[2])["dataset"]
                invalid_cases = [
                    ({"filename": "bad.xlsx", "content": "[]"}, "仅支持"),
                    ({"filename": "bad.jsonl", "content": "{bad}\n"}, "JSON"),
                    ({"filename": "bad.jsonl", "content": json.dumps({
                        "id": "1", "created_utc": "2024-01-01T00:00:00", "title": "x", "body": "y"
                    })}, "created_utc"),
                    ({"filename": "bad.jsonl", "content": json.dumps({
                        "id": "abc", "created_utc": "2024-01-01T00:00:00Z", "title": "x", "body": "y"
                    })}, "id"),
                    ({"filename": "bad.jsonl", "content": json.dumps({
                        "id": "1", "created_utc": "2024-01-01T00:00:00Z", "title": "x"
                    })}, "缺少"),
                    ({"filename": "bad.jsonl", "content": json.dumps({
                        "id": "1", "created_utc": "2024-01-01T00:00:00Z", "title": "x", "body": "y", "label": "dup"
                    })}, "多出"),
                    ({"filename": "bad.jsonl", "content": ""}, "没有可用"),
                    ({"filename": "bad.jsonl", "content": "x" * (2 * 1024 * 1024 + 1)}, "2 MB"),
                ]
                for payload, needle in invalid_cases:
                    status, _, body = _post_json(base + api.DATASET_PATH, payload)
                    error = json.loads(body)
                    self.assertEqual((status, error["error"]), (400, "invalid_dataset"), body)
                    self.assertIn(needle, error["detail"])
                    self.assertNotIn(tmp, error["detail"])
                self.assertEqual(json.loads(_request(base + "/health")[2])["dataset"], before)
                self.assertEqual(json.loads(_request(base + api.DATASETS_PATH)[2])["saved"], [])
                self.assertFalse(review_file.exists())
                # 来源/请求体类型与同源边界继续 fail closed。
                wrong_type = _request(
                    base + api.DATASET_PATH,
                    method="POST",
                    body=b"not-json",
                    headers={"Content-Type": "text/plain"},
                )
                self.assertEqual(wrong_type[0], 415)
                evil = _request(
                    base + api.DATASET_PATH,
                    method="POST",
                    body=json.dumps({
                        "filename": "team.jsonl", "content": self.CONTENT,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": "http://evil.example"},
                )
                self.assertEqual(evil[0], 404)
                self.assertEqual(json.loads(_request(base + api.DATASETS_PATH)[2])["saved"], [])
            finally:
                _stop_server(server, thread)

    def test_restart_keeps_receipt_and_same_review_id_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            datasets_dir = Path(tmp) / "datasets"
            review_file = Path(tmp) / "reviews.sqlite3"
            parsed = local_datasets.parse_dataset(self.CONTENT, "team_upload.jsonl")
            tickets, meta = local_datasets.store_dataset(parsed, datasets_dir)
            route_payload = None
            saved = None
            server, thread, base, _events = _start_server(
                tickets, review_path=review_file, dataset_name=meta["dataset_name"],
                local_datasets_dir=datasets_dir,
            )
            try:
                search = json.loads(_post_json(base + "/search", self.SEARCH)[2])
                route_payload = {
                    "review_id": search["review_id"],
                    "decisions": [{"rank": 1, "verdict": "duplicate"}],
                }
                status, _, body = _post_json(base + api.REVIEW_PATH, route_payload)
                self.assertEqual(status, 201, body)
                saved = json.loads(body)["review"]
            finally:
                _stop_server(server, thread)

            # 模拟重启：重新从同一本机数据集文件启动，共用同一 SQLite。
            server, thread, base, _events = _start_server(
                tickets, review_path=review_file, dataset_name=meta["dataset_name"],
                local_datasets_dir=datasets_dir,
            )
            try:
                history = json.loads(_request(base + api.REVIEW_PATH)[2])["reviews"]
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["review_id"], saved["review_id"])
                self.assertEqual(history[0]["reviewed_at"], saved["reviewed_at"])
                self.assertEqual(history[0]["decisions"][0]["candidate_title"], self.SEARCH["title"])
                self.assertEqual(
                    history[0]["decisions"][0]["candidate_created_utc"], "2024-01-10T10:00:00Z"
                )
                retry = _post_json(base + api.REVIEW_PATH, route_payload)
                self.assertEqual(retry[0], 200)
                self.assertEqual(json.loads(retry[2])["review"], saved)
                conflict = _post_json(base + api.REVIEW_PATH, {
                    "review_id": saved["review_id"],
                    "decisions": [{"rank": 1, "verdict": "unknown"}],
                })
                self.assertEqual(
                    (conflict[0], json.loads(conflict[2])["error"]),
                    (409, "review_conflict"),
                )
                self.assertEqual(
                    len(json.loads(_request(base + api.REVIEW_PATH)[2])["reviews"]), 1
                )
            finally:
                _stop_server(server, thread)

    def test_checked_in_example_dataset_supports_proxy_triage_flow(self):
        example = config.PROJECT_ROOT / "examples" / "team_tickets.jsonl"
        with tempfile.TemporaryDirectory() as tmp:
            review_file = Path(tmp) / "reviews.sqlite3"
            server, thread, base, _events = _start_server(
                CORPUS_PATH, review_path=review_file
            )
            try:
                status, _, body = _post_json(base + api.DATASET_PATH, {
                    "filename": example.name,
                    "content": example.read_text(encoding="utf-8"),
                })
                self.assertEqual(status, 201, body)
                dataset = json.loads(body)["dataset"]
                self.assertEqual(dataset["dataset_name"], "team_tickets.jsonl")
                self.assertEqual(dataset["data_origin"], "custom_corpus")
                self.assertEqual(dataset["reports"], 3)
                self.assertEqual(dataset["time_min"], "2024-01-05T09:00:00Z")
                self.assertEqual(dataset["time_max"], "2024-03-01T08:15:00Z")

                proxy = {
                    "title": "Proxy failure with ERR_PROXY_114",
                    "body": (
                        "After enabling the local proxy, every request fails with "
                        "ERR_PROXY_114. Repro: 1) start dev server 2) open proxy "
                        "settings 3) request /api/health."
                    ),
                    "cutoff": "2024-01-06T00:00:00Z",
                    "top_k": 3,
                    "include_evidence": True,
                }
                first = json.loads(_post_json(base + "/search", proxy)[2])
                self.assertEqual(first["status"], "ok")
                self.assertEqual([item["id"] for item in first["results"]], ["1001"])
                evidence = first["results"][0]["evidence"]
                self.assertEqual(evidence["title"], "Proxy failure with ERR_PROXY_114")
                self.assertIn("ERR_PROXY_114", evidence["snippet"])
                self.assertIn("Repro:", evidence["snippet"])
                self.assertEqual(evidence["created_utc"], "2024-01-05T09:00:00Z")
                self.assertEqual(evidence["source"], "team_tickets.jsonl")
                self.assertEqual(first["cutoff_utc"], "2024-01-06T00:00:00Z")

                # 同刻记录仍被严格排除，晚 1 秒才可见。
                before = json.loads(_post_json(base + "/search", {
                    "title": "Pinned tabs disappear after restart",
                    "body": "Pinned tabs are lost when the browser restarts.",
                    "cutoff": "2024-02-10T14:30:00Z",
                    "top_k": 3,
                    "include_evidence": True,
                })[2])
                self.assertNotIn("1002", [item["id"] for item in before["results"]])
                after = json.loads(_post_json(base + "/search", {
                    "title": "Pinned tabs disappear after restart",
                    "body": "Pinned tabs are lost when the browser restarts.",
                    "cutoff": "2024-02-10T14:30:01Z",
                    "top_k": 3,
                    "include_evidence": True,
                })[2])
                self.assertEqual(after["status"], "ok")
                self.assertEqual(after["results"][0]["id"], "1002")
                self.assertEqual(
                    after["results"][0]["evidence"]["title"],
                    "Pinned tabs disappear after restart",
                )
                self.assertNotIn("1003", [item["id"] for item in after["results"]])

                payload = {
                    "review_id": first["review_id"],
                    "decisions": [{"rank": 1, "verdict": "duplicate"}],
                }
                saved_status, _, saved_body = _post_json(base + api.REVIEW_PATH, payload)
                self.assertEqual(saved_status, 201, saved_body)
                saved = json.loads(saved_body)["review"]
                self.assertEqual(saved["dataset_id"], dataset["dataset_id"])
                self.assertEqual(saved["dataset_name"], "team_tickets.jsonl")
                retry = _post_json(base + api.REVIEW_PATH, payload)
                self.assertEqual(retry[0], 200)
                self.assertEqual(json.loads(retry[2])["review"], saved)
                history = json.loads(_request(base + api.REVIEW_PATH)[2])["reviews"]
                self.assertEqual(len(history), 1)
                self.assertEqual(
                    history[0]["decisions"][0]["candidate_title"],
                    "Proxy failure with ERR_PROXY_114",
                )
                self.assertEqual(
                    history[0]["decisions"][0]["candidate_created_utc"],
                    "2024-01-05T09:00:00Z",
                )
            finally:
                _stop_server(server, thread)

    def test_cli_dataset_entry_and_invalid_file_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dataset_file = tmp_path / "team_upload.jsonl"
            dataset_file.write_text(self.CONTENT, encoding="utf-8")
            env = os.environ.copy()
            env["ISSUELENS_APP_DATA_DIR"] = str(tmp_path / "appdata" / "IssueLens")
            env["PYTHONUTF8"] = "1"
            proc = subprocess.Popen(
                [
                    sys.executable, "-m", "issuelens", "workbench",
                    "--dataset", str(dataset_file), "--local-reviews",
                    "--host", "127.0.0.1", "--port", "0", "--no-access-log",
                ],
                cwd=str(config.PROJECT_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            try:
                line = proc.stdout.readline()
                self.assertTrue(
                    line, proc.stderr.read() if proc.poll() is not None else "no startup banner"
                )
                banner = json.loads(line)
                self.assertEqual(banner["status"], "serving")
                self.assertIs(banner["fixtures_only"], False)
                self.assertIs(banner["synthetic"], False)
                self.assertIs(banner["local_reviews"], True)
                self.assertEqual(banner["data_origin"], "custom_corpus")
                self.assertEqual(banner["dataset"]["dataset_name"], "team_upload.jsonl")
                self.assertEqual(banner["dataset"]["reports"], 4)
                self.assertIn("POST /workbench/dataset", banner["endpoints"])
                self.assertIn("POST /workbench/dataset/select", banner["endpoints"])
                self.assertIn("本机自有工单", banner["warning"])
                base = f"http://{banner['host']}:{banner['port']}"
                health = json.loads(_request(base + "/health")[2])
                self.assertEqual(health["dataset"], banner["dataset"])
                self.assertEqual(health["data_origin"], "custom_corpus")
                search = json.loads(_post_json(base + "/search", self.SEARCH)[2])
                self.assertEqual(search["status"], "ok")
                self.assertEqual([item["id"] for item in search["results"]], ["101"])
                saved_root = tmp_path / "appdata" / "IssueLens" / "datasets"
                self.assertEqual(
                    [item["dataset_name"] for item in local_datasets.list_datasets(saved_root)],
                    ["team_upload.jsonl"],
                )
            finally:
                proc.terminate()
                try:
                    proc.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate(timeout=15)

            bad_file = tmp_path / "bad.jsonl"
            bad_file.write_text('{"id":"1","title":"missing fields"}\n', encoding="utf-8")
            bad = subprocess.run(
                [
                    sys.executable, "-m", "issuelens", "workbench",
                    "--dataset", str(bad_file), "--local-reviews", "--no-access-log",
                ],
                cwd=str(config.PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("字段不符", bad.stderr)
            self.assertNotIn("Traceback", bad.stderr)
            self.assertNotIn(str(tmp_path), bad.stderr)
            conflict = subprocess.run(
                [
                    sys.executable, "-m", "issuelens", "workbench",
                    "--dataset", str(dataset_file), "--fixtures-dir", str(CORPUS_PATH.parent),
                    "--no-access-log",
                ],
                cwd=str(config.PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertNotEqual(conflict.returncode, 0)
            self.assertIn("--fixtures-dir", conflict.stderr)


class ProductOwnerProxyAcceptanceTest(unittest.TestCase):
    SEARCH = {
        "title": "Proxy failure with ERR_PROXY_114",
        "body": (
            "After enabling the local proxy, every request fails with ERR_PROXY_114. "
            "Repro: 1) start dev server 2) open proxy settings 3) request /api/health."
        ),
        "cutoff": "2021-07-01T00:00:00Z",
        "top_k": 3,
        "include_evidence": True,
    }

    def test_proxy_triage_acceptance_round_trip(self):
        rows = {
            row["id"]: row
            for row in (
                json.loads(line)
                for line in CORPUS_PATH.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
        }
        with tempfile.TemporaryDirectory() as tmp:
            review_file = Path(tmp) / "reviews.sqlite3"
            server, thread, base, events = _start_server(CORPUS_PATH, review_path=review_file)
            saved = None
            search = None
            try:
                health = json.loads(_request(base + "/health")[2])
                dataset = health["dataset"]
                self.assertEqual(dataset["dataset_id"], api.CANONICAL_SYNTHETIC_CORPUS_SHA256)
                self.assertEqual(dataset["data_origin"], "synthetic_fixture")
                self.assertEqual(dataset["reports"], 34)
                self.assertEqual(dataset["time_min"], "2020-01-01T00:00:00Z")
                self.assertEqual(dataset["time_max"], "2021-07-02T00:00:00Z")
                self.assertIs(health["synthetic"], True)

                status, _, body = _post_json(base + "/search", self.SEARCH)
                self.assertEqual(status, 200, body)
                search = json.loads(body)
                self.assertEqual(search["status"], "ok")
                self.assertEqual(search["cutoff_utc"], self.SEARCH["cutoff"])
                ids = [item["id"] for item in search["results"]]
                self.assertEqual(ids[0], "900104")
                self.assertIn("900003", ids)
                for item in search["results"]:
                    self.assertLess(rows[item["id"]]["created_utc"], self.SEARCH["cutoff"])
                    self.assertIsInstance(item["evidence"]["title"], str)
                    self.assertIsInstance(item["evidence"]["snippet"], str)
                    self.assertEqual(item["evidence"]["created_utc"], rows[item["id"]]["created_utc"])
                    self.assertEqual(item["evidence"]["source"], "合成演示夹具")
                    self.assertLess(item["evidence"]["created_utc"], self.SEARCH["cutoff"])
                top = search["results"][0]
                self.assertEqual(top["evidence"]["title"], "Proxy failure with ERR_PROXY_114")
                self.assertIn("ERR_PROXY_114", top["evidence"]["snippet"])
                self.assertIn("Requests fail with ERR_PROXY_114", top["evidence"]["snippet"])
                self.assertEqual(rows["900104"]["created_utc"], "2021-03-01T00:00:00Z")
                proxy_rule = next(item for item in search["results"] if item["id"] == "900003")
                self.assertIn("ERR_PROXY_114", proxy_rule["evidence"]["snippet"])
                self.assertGreaterEqual(
                    rows["900003"]["created_utc"], dataset["time_min"]
                )

                # 时间边界：同一时刻的记录也不作为候选。
                boundary = _post_json(
                    base + "/search", {**self.SEARCH, "cutoff": "2021-03-01T00:00:00Z"}
                )
                self.assertEqual(boundary[0], 200)
                boundary_data = json.loads(boundary[2])
                boundary_ids = [item["id"] for item in boundary_data["results"]]
                self.assertEqual(boundary_data["status"], "ok")
                self.assertNotIn("900104", boundary_ids)
                self.assertTrue(boundary_ids)
                for ticket_id in boundary_ids:
                    self.assertLess(rows[ticket_id]["created_utc"], "2021-03-01T00:00:00Z")

                # 弱证据：只有低权重词项时标 low_confidence，不发出复核编号。
                weak = _post_json(base + "/search", {
                    "title": "the and of", "body": "", "cutoff": "2021-07-01T00:00:00Z",
                    "top_k": 3, "include_evidence": True,
                })
                self.assertEqual(weak[0], 200)
                weak_data = json.loads(weak[2])
                self.assertEqual(weak_data["status"], "low_confidence")
                self.assertTrue(weak_data["results"])
                self.assertNotIn("review_id", weak_data)

                # 空结果：截止时间早于任何历史工单。
                empty = _post_json(base + "/search", {
                    **self.SEARCH, "cutoff": "2020-01-01T00:00:00Z",
                })
                self.assertEqual(empty[0], 200)
                empty_data = json.loads(empty[2])
                self.assertEqual(empty_data["status"], "empty")
                self.assertEqual(empty_data["empty_reason"], "no_candidates_before_cutoff")
                self.assertEqual(empty_data["results"], [])
                self.assertNotIn("review_id", empty_data)

                # 人工判定 duplicate 并保存；重复保存与超时重试只留同一轮。
                payload = {
                    "review_id": search["review_id"],
                    "decisions": [{"rank": 1, "verdict": "duplicate"}],
                }
                status, _, body = _post_json(base + api.REVIEW_PATH, payload)
                self.assertEqual(status, 201, body)
                saved = json.loads(body)["review"]
                self.assertEqual(saved["review_id"], search["review_id"])
                self.assertEqual(saved["dataset_id"], api.CANONICAL_SYNTHETIC_CORPUS_SHA256)
                self.assertEqual(saved["dataset_name"], dataset["dataset_name"])
                self.assertEqual(saved["data_origin"], "synthetic_fixture")
                self.assertEqual(saved["cutoff_utc"], self.SEARCH["cutoff"])
                self.assertEqual(saved["returned_candidates"], len(search["results"]))
                self.assertEqual(saved["decisions"], [{
                    "rank": 1, "candidate_id": "900104", "verdict": "duplicate",
                }])
                with ThreadPoolExecutor(max_workers=3) as pool:
                    retries = list(pool.map(
                        lambda _: _post_json(base + api.REVIEW_PATH, payload), range(3)
                    ))
                self.assertEqual([item[0] for item in retries], [200, 200, 200])
                for _, _, retry_body in retries:
                    self.assertEqual(json.loads(retry_body)["review"], saved)
                history = json.loads(_request(base + api.REVIEW_PATH)[2])["reviews"]
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["reviewed_at"], saved["reviewed_at"])
                self.assertEqual(
                    history[0]["decisions"][0]["candidate_title"],
                    "Proxy failure with ERR_PROXY_114",
                )
                self.assertEqual(
                    history[0]["decisions"][0]["candidate_created_utc"],
                    "2021-03-01T00:00:00Z",
                )
                self.assertNotIn("Repro:", json.dumps(history))
                self.assertNotIn(b"ERR_PROXY_114", review_file.read_bytes())
                self.assertNotIn(b"Repro:", review_file.read_bytes())
                logged = json.dumps(events, ensure_ascii=True)
                self.assertNotIn("ERR_PROXY_114", logged)
                self.assertNotIn("Repro:", logged)
                self.assertNotIn(search["review_id"], logged)
            finally:
                _stop_server(server, thread)

            # 重启后再次查看同一回执，重试仍不追加记录。
            server, thread, base, _events = _start_server(
                CORPUS_PATH, review_path=review_file
            )
            try:
                history = json.loads(_request(base + api.REVIEW_PATH)[2])["reviews"]
                self.assertEqual(len(history), 1)
                self.assertEqual(history[0]["review_id"], saved["review_id"])
                self.assertEqual(history[0]["reviewed_at"], saved["reviewed_at"])
                self.assertEqual(history[0]["dataset_name"], saved["dataset_name"])
                self.assertEqual(history[0]["decisions"][0]["verdict"], "duplicate")
                self.assertEqual(
                    history[0]["decisions"][0]["candidate_title"],
                    "Proxy failure with ERR_PROXY_114",
                )
                retry = _post_json(base + api.REVIEW_PATH, {
                    "review_id": saved["review_id"],
                    "decisions": [{"rank": 1, "verdict": "duplicate"}],
                })
                self.assertEqual(retry[0], 200)
                self.assertEqual(json.loads(retry[2])["review"], saved)
                changed = _post_json(base + api.REVIEW_PATH, {
                    "review_id": saved["review_id"],
                    "decisions": [{"rank": 1, "verdict": "similar"}],
                })
                self.assertEqual(
                    (changed[0], json.loads(changed[2])["error"]),
                    (409, "review_conflict"),
                )
                self.assertEqual(
                    len(json.loads(_request(base + api.REVIEW_PATH)[2])["reviews"]), 1
                )
                # 公开静态包仍只是固定合成回放，不含本机复核记录。
                bundle = _request(base + "/data/demo_bundle.json")[2]
                self.assertNotIn(b"review_id", bundle)
                self.assertNotIn(b"workbench-reviews", bundle)
            finally:
                _stop_server(server, thread)


class WorkbenchCliHelpTest(unittest.TestCase):
    def test_workbench_and_search_help_expose_required_options(self) -> None:
        for argv, expected in (
            (["--help"], ("workbench", "search", "serve")),
            (["workbench", "--help"], ("--local-reviews", "--dataset", "本地数据集导入")),
            (["search", "--help"], ("--title", "--cutoff", "--include-evidence")),
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as raised:
                    cli_main(argv)
            self.assertEqual(raised.exception.code, 0, argv)
            text = out.getvalue()
            for needle in expected:
                self.assertIn(needle, text, f"{argv} help lacks {needle}")
            self.assertEqual(err.getvalue(), "", argv)


if __name__ == "__main__":
    unittest.main()
