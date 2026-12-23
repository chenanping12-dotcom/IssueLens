"""隔离 build/install 冒烟：干净源码 -> wheel -> 全新 venv -> 已安装 CLI。

本测试不读取仓库内被 .gitignore 排除的 data/ 或 reports/，只复制已提交源码；
安装后从与仓库无关的空目录运行已安装的 ``issuelens gate`` 与 ``issuelens serve``。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path

from issuelens import api, config


def _clean_env(extra: dict | None = None) -> dict:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("ISSUELENS_") or key in ("PYTHONPATH", "PYTHONHOME"):
            env.pop(key, None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra:
        env.update(extra)
    return env


class InstalledPackageSmokeTest(unittest.TestCase):
    def test_isolated_wheel_build_install_gate_and_serve(self) -> None:
        root = config.PROJECT_ROOT
        tmp = Path(tempfile.mkdtemp(prefix="issuelens-install-smoke-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        source = tmp / "src"

        def _ignore(directory: str, names: list[str]) -> set[str]:
            ignored = set()
            for name in names:
                if name in {
                    "data", "reports", ".venv", "__pycache__", ".pytest_cache",
                    "build", ".git", "dist",
                } or name.endswith(".egg-info") or name.endswith(".pyc"):
                    ignored.add(name)
            return ignored

        shutil.copytree(root, source, ignore=_ignore)
        self.assertFalse((source / "reports").exists())
        self.assertFalse((source / "data").exists())

        env = _clean_env()
        # 干净源码（无 reports/、无 data/）直接运行独立 API 测试，覆盖证据夹具脱钩。
        clean_tests = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_api", "-q"],
            cwd=str(source), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180,
        )
        self.assertEqual(
            clean_tests.returncode, 0, clean_tests.stdout + clean_tests.stderr
        )
        wheels = tmp / "wheels"
        wheels.mkdir()
        built = subprocess.run(
            [
                sys.executable, "-m", "pip", "wheel",
                "--no-deps", "--no-build-isolation", "--no-index",
                "--wheel-dir", str(wheels), str(source),
            ],
            cwd=str(tmp), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=240,
        )
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        wheel_files = list(wheels.glob("issuelens-*.whl"))
        self.assertEqual(len(wheel_files), 1)
        wheel = wheel_files[0]
        with zipfile.ZipFile(wheel) as archive:
            names = set(archive.namelist())
        for resource in (
            "issuelens/resources/benchmarks/corpus.jsonl",
            "issuelens/resources/benchmarks/suite.jsonl",
            "issuelens/resources/benchmarks/gate_policy.json",
            "issuelens/resources/benchmarks/comparison_protocol.json",
        ):
            self.assertIn(resource, names)

        venv_dir = tmp / "venv"
        created = subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            cwd=str(tmp), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180,
        )
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        python = bin_dir / ("python.exe" if os.name == "nt" else "python")
        script = bin_dir / ("issuelens.exe" if os.name == "nt" else "issuelens")
        installed = subprocess.run(
            [str(python), "-m", "pip", "install", "--no-deps", "--no-index", str(wheel)],
            cwd=str(tmp), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180,
        )
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)

        workdir = tmp / "workdir"
        workdir.mkdir()
        run_env = _clean_env()
        protocol_check = subprocess.run(
            [
                str(python),
                "-c",
                (
                    "from issuelens import comparison, config; "
                    "path = config.PACKAGE_DIR / 'resources' / 'benchmarks' / 'comparison_protocol.json'; "
                    "protocol = comparison.load_protocol(path); "
                    "assert comparison.digest_json(protocol) == comparison.EXPECTED_PROTOCOL_SHA256"
                ),
            ],
            cwd=str(workdir), env=run_env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(
            protocol_check.returncode, 0, protocol_check.stdout + protocol_check.stderr
        )

        # 1) 安装版 gate 在无仓库 benchmarks/ 的空目录仍能使用 wheel 内夹具自检。
        gate_run = subprocess.run(
            [str(script), "gate"],
            cwd=str(workdir), env=run_env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=180,
        )
        self.assertEqual(gate_run.returncode, 0, gate_run.stdout + gate_run.stderr)
        gate_payload = json.loads(gate_run.stdout)
        self.assertTrue(gate_payload["passed"])
        self.assertTrue(gate_payload["regression_probe"]["blocked_by_pool_regression"])

        # 2) 没有 data/ 且未指定 --data-dir 时，给出明确指引而不是去包父目录碰运气。
        missing = subprocess.run(
            [str(script), "serve", "--port", "0"],
            cwd=str(workdir), env=run_env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(missing.returncode, 1)
        self.assertIn("未找到默认语料", missing.stderr)
        self.assertIn("--data-dir", missing.stderr)
        self.assertNotIn("Traceback", missing.stderr)

        # 3) 通过显式 --data-dir 在仓库外启动安装版服务，并验证 /health、/ready、/search。
        external_data = tmp / "external_data"
        (external_data / "processed").mkdir(parents=True)
        shutil.copyfile(
            root / "benchmarks" / "corpus.jsonl",
            external_data / "processed" / "reports.jsonl",
        )
        secret_title = "SECRET_INSTALL_TITLE_91ab"
        secret_body = "SECRET_INSTALL_BODY_72cd"
        process = subprocess.Popen(
            [
                str(script), "serve", "--host", "127.0.0.1", "--port", "0",
                "--data-dir", str(external_data),
            ],
            cwd=str(workdir), env=run_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        try:
            startup_line = process.stdout.readline()
            self.assertTrue(startup_line, "installed serve did not print startup JSON")
            startup = json.loads(startup_line)
            self.assertEqual(startup["status"], "serving")
            self.assertEqual(startup["retriever"], "qtf_char_tb_rrf_eq")
            self.assertEqual(startup["retrieval_config"]["candidate_sha256"], api.STAGE2_CANDIDATE_SHA256)
            port = int(startup["port"])
            base = f"http://127.0.0.1:{port}"

            with urllib.request.urlopen(base + "/health", timeout=15) as response:
                health = json.loads(response.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["reports"], 34)
            self.assertEqual(
                health["retrieval_config"]["dependencies"].keys(),
                {"issuelens/retrieval.py", "issuelens/replay.py", "issuelens/pipeline.py"},
            )
            with urllib.request.urlopen(base + "/ready", timeout=15) as response:
                ready = json.loads(response.read().decode("utf-8"))
            self.assertTrue(ready["ready"])

            search_body = json.dumps({
                "title": secret_title,
                "body": secret_body,
                "cutoff": "2021-05-02T00:00:00Z",
                "top_k": 3,
                "include_evidence": True,
            }).encode("utf-8")
            request = urllib.request.Request(
                base + "/search", data=search_body, method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                result = json.loads(response.read().decode("utf-8"))
            self.assertEqual(result["status"], "empty")
            self.assertEqual(result["empty_reason"], "no_matching_terms")
            serialized = json.dumps(result, ensure_ascii=False)
            self.assertNotIn(secret_title, serialized)
            self.assertNotIn(secret_body, serialized)
            self.assertNotIn("total_reports", result)

            with urllib.request.urlopen(base + "/query/900104?top_k=2&text=0", timeout=15) as response:
                replay = json.loads(response.read().decode("utf-8"))
            self.assertEqual(replay["results"][0]["id"], "900003")
        finally:
            process.terminate()
            try:
                _stdout, stderr = process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                _stdout, stderr = process.communicate(timeout=15)
        self.assertIn('"path":"/search"', stderr)
        self.assertIn('"path":"/query/<query_id>"', stderr)
        self.assertNotIn(secret_title, stderr)
        self.assertNotIn(secret_body, stderr)
        self.assertNotIn("900104", stderr)


if __name__ == "__main__":
    unittest.main()
