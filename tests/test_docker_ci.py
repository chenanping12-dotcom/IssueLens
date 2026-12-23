"""Linux CI Docker gate 的静态契约、校验器单元测试与失败清理回归（不访问真实 holdout）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from issuelens import api, config
from scripts import docker_gate_check as gate

SYNTHETIC_CORPUS = config.PROJECT_ROOT / "benchmarks" / "corpus.jsonl"
SYNTHETIC_REQUEST = {
    "title": "SYNTHETIC_CI_SMOKE_TITLE_2026: browser tabs disappear after restart",
    "body": (
        "SYNTHETIC_CI_SMOKE_BODY_2026: synthetic CI smoke-test text only, "
        "no real report text. Pinned tabs are lost after the browser is restarted."
    ),
    "cutoff": "2021-05-02T00:00:00Z",
    "top_k": 3,
    "include_evidence": False,
}


def _pyproject() -> dict:
    return tomllib.loads((config.PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _image_inspect_for(parsed: dict) -> dict:
    health = parsed["healthcheck"]
    return {
        "Id": "sha256:" + "a" * 64,
        "Config": {
            "User": parsed["user"],
            "Cmd": parsed["cmd"],
            "WorkingDir": "/app",
            "ExposedPorts": {"8765/tcp": {}},
            "Healthcheck": {
                "Test": health["test"],
                "Interval": health["interval_ns"],
                "Timeout": health["timeout_ns"],
                "StartPeriod": health["start_period_ns"],
                "Retries": health["retries"],
            },
            "Labels": dict(parsed["labels"]),
        },
    }


def _valid_api_payloads(pyproject: dict, identity: dict, request: dict) -> tuple[dict, dict, dict]:
    health = {
        "status": "ok",
        "service": "issuelens-query",
        "version": pyproject["project"]["version"],
        "reports": 34,
        "retriever": identity["retriever"],
        "retrieval_version": identity["version"],
        "retrieval_config": {
            "name": identity["retriever"],
            "version": identity["version"],
            "sha256": identity["retrieval_sha256"],
            "candidate_sha256": identity["candidate_sha256"],
            "holdout_used": False,
        },
    }
    ready = {
        "status": "ready",
        "ready": True,
        "reports": 34,
        "indexed_docs": 34,
        "retriever": identity["retriever"],
        "retrieval_version": identity["version"],
    }
    response = {
        "status": "ok",
        "low_confidence": False,
        "retriever": identity["retriever"],
        "retrieval_version": identity["version"],
        "retrieval_sha256": identity["retrieval_sha256"],
        "candidate_sha256": identity["candidate_sha256"],
        "cutoff_utc": request["cutoff"],
        "candidate_count": 26,
        "top_k": 3,
        "results": [
            {"rank": 1, "id": "900109", "score": 0.032787},
            {"rank": 2, "id": "900110", "score": 0.032258},
            {"rank": 3, "id": "900002", "score": 0.031498},
        ],
    }
    return health, ready, response


def _valid_container_inspect() -> dict:
    return {
        "Id": "sha256:" + "b" * 64,
        "Config": {"User": "65532:65532"},
        "HostConfig": {
            "Memory": 536870912,
            "MemorySwap": 536870912,
            "NanoCpus": 1000000000,
            "PidsLimit": 128,
            "PortBindings": {
                "8765/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8765"}]
            },
        },
        "Mounts": [{"Type": "bind", "Destination": "/app/data", "RW": False}],
        "State": {"Running": False, "Status": "exited", "ExitCode": 0},
    }


def _startup_log_payload(identity: dict) -> dict:
    return {
        "status": "serving",
        "service": "issuelens-query",
        "version": "1.0.0",
        "host": "0.0.0.0",
        "port": 8765,
        "reports": 34,
        "retriever": identity["retriever"],
        "retrieval_version": identity["version"],
        "retrieval_sha256": identity["retrieval_sha256"],
        "retrieval_config": {
            "params": {"should_not_appear": "internal-param-value"},
            "holdout_used": False,
        },
        "endpoints": ["GET /health", "GET /ready", "POST /search"],
    }


def _log_events() -> list[dict]:
    return [
        {"event": "http_request", "method": "GET", "path": "/health", "status": 200},
        {"event": "http_request", "method": "GET", "path": "/ready", "status": 200},
        {"event": "http_request", "method": "POST", "path": "/search", "status": 200},
        {"event": "http_request", "method": "GET", "path": "/ready", "status": 200},
    ]


def _raw_log(identity: dict, *, marker: bool = False, extra_events: list[dict] | None = None) -> str:
    items = [_startup_log_payload(identity), *_log_events(), *(extra_events or [])]
    if marker:
        items.append(dict(gate.SIGTERM_SHUTDOWN_EVENT))
    return "\n".join(json.dumps(item) for item in items) + "\n"


def _log_summary_text(identity: dict, *, marker: bool) -> str:
    summary, _ = gate.summarize_logs(
        _raw_log(identity, marker=marker),
        SYNTHETIC_REQUEST,
        require_sigterm_marker=marker,
        forbid_sigterm_marker=not marker,
    )
    return summary


def _marker_line() -> str:
    return json.dumps(gate.SIGTERM_SHUTDOWN_EVENT, ensure_ascii=True, sort_keys=True)


def _log_summary_duplicate_marker(identity: dict) -> str:
    lines = _log_summary_text(identity, marker=True).splitlines()
    return "\n".join([*lines[:-1], _marker_line(), lines[-1]]) + "\n"


def _log_summary_bad_marker(identity: dict, payload: dict) -> str:
    bad_line = json.dumps(payload, ensure_ascii=True, sort_keys=True)
    lines = _log_summary_text(identity, marker=True).splitlines()
    return "\n".join(bad_line if line == _marker_line() else line for line in lines) + "\n"


def _capture_gate_main(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = gate.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _find_bash() -> str | None:
    candidate = os.environ.get("ISSUELENS_TEST_BASH") or shutil.which("bash")
    if not candidate:
        return None
    try:
        probe = subprocess.run(
            [candidate, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return candidate if probe.returncode == 0 else None


class DockerfileConsistencyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dockerfile = (config.PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.parsed = gate.parse_dockerfile(self.dockerfile)
        self.pyproject = _pyproject()
        self.identity = api.retrieval_identity("stage2")

    def _image_inspect(self) -> dict:
        return _image_inspect_for(self.parsed)

    def test_dockerfile_pins_base_and_matches_runtime_identity(self) -> None:
        self.assertEqual(self.parsed["from_images"], [gate.EXPECTED_BASE_IMAGE])
        self.assertIn("@sha256:", gate.EXPECTED_BASE_IMAGE)
        self.assertEqual(self.parsed["user"], "65532:65532")
        self.assertEqual(
            self.parsed["cmd"],
            [
                "python", "-m", "issuelens", "serve",
                "--host", "0.0.0.0", "--port", "8765", "--data-dir", "/app/data",
            ],
        )
        self.assertIn("8765", self.parsed["expose"])
        expected_labels = {
            "org.opencontainers.image.title": self.pyproject["project"]["name"],
            "org.opencontainers.image.version": self.pyproject["project"]["version"],
            "issuelens.retrieval.default": self.identity["retriever"],
            "issuelens.retrieval.version": self.identity["version"],
            "issuelens.retrieval.sha256": self.identity["retrieval_sha256"],
            "issuelens.retrieval.candidate.sha256": self.identity["candidate_sha256"],
        }
        for name, value in expected_labels.items():
            with self.subTest(label=name):
                self.assertEqual(self.parsed["labels"].get(name), value)

        summary = gate.verify_image(
            [self._image_inspect()], self.dockerfile, self.pyproject, self.identity
        )
        self.assertEqual(summary["base_image"], gate.EXPECTED_BASE_IMAGE)
        self.assertEqual(summary["user"], "65532:65532")
        self.assertEqual(summary["labels"], expected_labels)

    def test_tampered_image_label_or_unpinned_base_is_rejected(self) -> None:
        image = self._image_inspect()
        image["Config"]["Labels"]["issuelens.retrieval.sha256"] = "0" * 64
        with self.assertRaises(gate.GateCheckError):
            gate.verify_image(image, self.dockerfile, self.pyproject, self.identity)
        unpinned = self.dockerfile.replace(gate.EXPECTED_BASE_IMAGE, "python:3.13-slim")
        with self.assertRaises(gate.GateCheckError):
            gate.verify_image(
                [self._image_inspect()], unpinned, self.pyproject, self.identity
            )

    def test_healthcheck_matches_cmd_port_and_readiness_contract(self) -> None:
        health = self.parsed["healthcheck"]
        self.assertEqual(health["test"], gate.EXPECTED_HEALTHCHECK_TEST)
        self.assertEqual(health["interval_ns"], 30_000_000_000)
        self.assertEqual(health["timeout_ns"], 5_000_000_000)
        self.assertEqual(health["start_period_ns"], 180_000_000_000)
        self.assertEqual(health["retries"], 3)
        self.assertEqual(health["test"][:2], ["CMD", "python"])
        self.assertIn("http://127.0.0.1:8765/ready", health["test"][3])
        self.assertIn("timeout=4", health["test"][3])
        cmd = self.parsed["cmd"]
        self.assertEqual(cmd[cmd.index("--port") + 1], "8765")
        self.assertEqual(cmd[cmd.index("--data-dir") + 1], "/app/data")
        self.assertEqual(cmd[cmd.index("--host") + 1], "0.0.0.0")


class WorkflowContractTest(unittest.TestCase):
    def test_workflow_triggers_and_runs_required_checks(self) -> None:
        workflow = (
            config.PROJECT_ROOT / ".github" / "workflows" / "docker-gate.yml"
        ).read_text(encoding="utf-8")
        self.assertRegex(workflow, r"(?m)^on:\s*$")
        for trigger in ("push", "pull_request", "workflow_dispatch"):
            self.assertRegex(workflow, rf"(?m)^  {trigger}:\s*$")
        self.assertRegex(workflow, r"(?m)^permissions:\n  contents: read\s*$")
        self.assertIn("runs-on: ubuntu-latest", workflow)
        self.assertIn("actions/checkout@v4", workflow)
        self.assertIn("actions/setup-python@v5", workflow)
        self.assertIn('python-version: "3.13"', workflow)
        for command in (
            "python -m compileall -q issuelens tests scripts",
            "python -m unittest discover -s tests -v",
            "python -m scripts.check_retrieval",
            "bash scripts/docker_gate.sh",
        ):
            with self.subTest(command=command):
                self.assertIn(command, workflow)
        self.assertIn("actions/upload-artifact@v4", workflow)
        self.assertIn("if: always()", workflow)
        self.assertIn("path: docker-gate-artifacts/", workflow)
        for forbidden in ("pull_request_target", "continue-on-error", "secrets.", "data/private", "holdout"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, workflow)

    def test_shell_gate_contains_required_runtime_guardrails(self) -> None:
        script = (config.PROJECT_ROOT / "scripts" / "docker_gate.sh").read_text(encoding="utf-8")
        for token in (
            "set -euo pipefail",
            "docker build --pull",
            "docker run --detach",
            "docker image inspect",
            "--memory \"$MEMORY\"",
            "--memory-swap \"$MEMORY\"",
            "--cpus \"$CPUS\"",
            "--pids-limit \"$PIDS_LIMIT\"",
            "/app/data:ro",
            "State.Health.Status",
            "healthy",
            "/health",
            "/ready",
            "/search",
            '"cutoff": "2021-05-02T00:00:00Z"',
            "id -u",
            "id -g",
            "65532",
            "STOP_MAX_SECONDS=\"5\"",
            "docker stop --time",
            "docker logs",
            "errno.EROFS",
            "RO_RC",
            "CONTAINER_ATTEMPTED=\"1\"",
            'docker container inspect "$CONTAINER"',
            'docker rm --force "$CONTAINER"',
            "verify-image",
            "verify-runtime",
            "summarize-logs",
            '--raw-dir "$WORK_DIR"',
            '--log-summary "$ARTIFACT_DIR/log-summary.txt"',
            "--fixture-corpus benchmarks/corpus.jsonl",
            '--expected-stop-timeout "$STOP_TIMEOUT"',
            '--max-stop-seconds "$STOP_MAX_SECONDS"',
            "--forbid-sigterm-marker",
            "--require-sigterm-marker",
            "State.Running",
            "prestop-state.txt",
            "mount-before.sha256",
            "mount-after.sha256",
        ):
            with self.subTest(token=token):
                self.assertIn(token, script)
        self.assertNotIn("data/private", script)
        self.assertNotIn("holdout", script)
        # 允许容器内挂载路径 /app/data/processed，但不得引用仓库数据目录 data/processed。
        self.assertIsNone(re.search(r"(?<![/A-Za-z0-9_-])data/processed", script))
        self.assertNotIn("docker logs --tail", script)
        self.assertNotIn("touch /app/data", script)
        stop_index = script.index("docker stop --time")
        self.assertLess(script.index("State.Running"), stop_index)
        self.assertLess(script.index("--forbid-sigterm-marker"), stop_index)
        self.assertGreater(script.index("--require-sigterm-marker"), stop_index)

        artifact_outputs = set(re.findall(r'"\$ARTIFACT_DIR/([A-Za-z0-9._-]+)"', script))
        self.assertEqual(
            artifact_outputs,
            {
                "gate-status.json",
                "image-summary.json",
                "log-summary.txt",
                "runtime-summary.json",
            },
        )
        for raw_name in (
            "health.json",
            "ready.json",
            "search-request.json",
            "search-response.json",
            "container-inspect.json",
            "image-inspect.json",
            "mount-before.sha256",
            "mount-after.sha256",
            "health-status.txt",
            "exec-user.txt",
            "readonly-write-test.txt",
            "stop-result.txt",
            "container-prestop.log",
            "container-poststop.log",
            "prestop-state.txt",
            "log-summary-prestop.txt",
        ):
            with self.subTest(raw_in_work_dir=raw_name):
                self.assertIn(f'"$WORK_DIR/{raw_name}"', script)
                self.assertNotIn(f'"$ARTIFACT_DIR/{raw_name}"', script)

        cleanup_block = script.split("cleanup() {", 1)[1].split("\n}\n", 1)[0]
        self.assertNotIn("docker logs", cleanup_block)
        self.assertLess(
            script.index('CONTAINER_ATTEMPTED="1"'),
            script.index("docker run --detach"),
        )


class GateCheckUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.pyproject = _pyproject()
        self.identity = api.retrieval_identity("stage2")
        self.request = dict(SYNTHETIC_REQUEST)

    def _valid_artifacts(self) -> dict[str, object]:
        health, ready, response = _valid_api_payloads(
            self.pyproject, self.identity, self.request
        )
        return {
            "health.json": health,
            "ready.json": ready,
            "search-request.json": self.request,
            "search-response.json": response,
            "container-inspect.json": [_valid_container_inspect()],
            "health-status.txt": "healthy\n",
            "exec-user.txt": "65532 65532\n",
            "readonly-write-test.txt": "EROFS\n",
            "mount-before.sha256": "snapshot\n",
            "mount-after.sha256": "snapshot\n",
            "stop-result.txt": "0 1\n",
            "prestop-state.txt": "running true\n",
            "log-summary-prestop.txt": _log_summary_text(self.identity, marker=False),
            "log-summary.txt": _log_summary_text(self.identity, marker=True),
        }

    def _write_artifacts(self, root: Path, artifacts: dict[str, object]) -> None:
        for name, value in artifacts.items():
            path = root / name
            if isinstance(value, str):
                path.write_text(value, encoding="utf-8")
            else:
                path.write_text(json.dumps(value), encoding="utf-8")

    def _verify(self, root: Path, fixture: Path = SYNTHETIC_CORPUS) -> dict:
        return gate.verify_runtime(
            root,
            self.pyproject,
            self.identity,
            fixture_corpus=fixture,
            expected_reports=34,
            expected_memory=536870912,
            expected_memory_swap=536870912,
            expected_nano_cpus=1000000000,
            expected_pids_limit=128,
            expected_stop_timeout=10,
            max_stop_seconds=5,
            expected_host_port="8765",
            log_summary=root / "log-summary.txt",
        )

    def _summarize_startup(self, startup: dict) -> tuple[str, dict]:
        raw = "\n".join(json.dumps(item) for item in [startup, *_log_events()]) + "\n"
        return gate.summarize_logs(raw, self.request)

    def test_verify_runtime_accepts_valid_artifacts_and_rejects_tampering(self) -> None:
        records = gate._load_fixture_records(SYNTHETIC_CORPUS, 34)
        cutoff = gate._parse_utc_timestamp(self.request["cutoff"], "cutoff")
        visible_ids = {rid for rid, created in records if created < cutoff}
        future_ids = [rid for rid, created in records if created >= cutoff]
        self.assertEqual(len(records), 34)
        self.assertEqual(len(visible_ids), 26)
        self.assertTrue(future_ids)
        future_id = next(rid for rid in future_ids if rid not in {"900109", "900110", "900002"})

        with tempfile.TemporaryDirectory(prefix="issuelens-docker-ci-test-") as raw_tmp:
            root = Path(raw_tmp)
            artifacts = self._valid_artifacts()
            self._write_artifacts(root, artifacts)
            summary = self._verify(root)
            self.assertEqual(summary["user"], "65532:65532")
            self.assertEqual(summary["stop"]["exit_code"], 0)
            self.assertEqual(summary["stop"]["elapsed_seconds"], 1)
            self.assertEqual(summary["stop"]["max_seconds"], 5)
            self.assertEqual(summary["stop"]["stop_timeout_seconds"], 10)
            self.assertTrue(summary["stop"]["prestop_running"])
            self.assertEqual(
                summary["stop"]["sigterm_evidence"],
                {
                    "prestop_marker_observed": False,
                    "poststop_marker_observed": True,
                    "marker": "shutdown_signal:SIGTERM",
                },
            )
            self.assertIs(summary["mount"]["inspect_rw"], False)
            self.assertTrue(summary["mount"]["read_only"])
            self.assertEqual(summary["readonly_write_test"], "EROFS")
            self.assertEqual(summary["search"]["candidate_count"], 26)
            self.assertEqual(summary["search"]["fixture_candidates_before_cutoff"], 26)
            self.assertEqual(summary["search"]["fixture_records"], 34)
            self.assertEqual(summary["search"]["returned_ids"], ["900109", "900110", "900002"])
            self.assertTrue(summary["search"]["returned_ids_all_before_cutoff"])
            serialized_summary = json.dumps(summary, ensure_ascii=False)
            self.assertNotIn(self.request["title"], serialized_summary)
            self.assertNotIn(self.request["body"], serialized_summary)

            def _early_exit_zero(artifacts: dict) -> None:
                artifacts["prestop-state.txt"] = "exited false\n"
                artifacts["container-inspect.json"][0]["State"]["ExitCode"] = 0
                artifacts["stop-result.txt"] = "0 0\n"
                artifacts["log-summary.txt"] = _log_summary_text(
                    self.identity, marker=False
                )

            def _no_sigterm_exited_zero(artifacts: dict) -> None:
                # 竞态等价场景：stop 前 running，随后容器自行退出 0；stop 返回 0、退出码 0，
                # 但日志没有真实 SIGTERM 处理标记，仍必须拒绝。
                artifacts["prestop-state.txt"] = "running true\n"
                artifacts["container-inspect.json"][0]["State"]["ExitCode"] = 0
                artifacts["stop-result.txt"] = "0 0\n"
                artifacts["log-summary.txt"] = _log_summary_text(
                    self.identity, marker=False
                )

            mutations = {
                "memory": lambda a: a["container-inspect.json"][0]["HostConfig"].__setitem__("Memory", 1073741824),
                "writable_mount": lambda a: a["container-inspect.json"][0]["Mounts"][0].__setitem__("RW", True),
                "sigterm_unhandled_143": lambda a: a["container-inspect.json"][0]["State"].__setitem__("ExitCode", 143),
                "sigkill_exit_137": lambda a: a["container-inspect.json"][0]["State"].__setitem__("ExitCode", 137),
                "nonzero_exit": lambda a: a["container-inspect.json"][0]["State"].__setitem__("ExitCode", 1),
                "stop_rc_nonzero": lambda a: a.__setitem__("stop-result.txt", "1 1\n"),
                "stop_timeout_exceeded": lambda a: a.__setitem__("stop-result.txt", "0 6\n"),
                "stop_elapsed_at_timeout": lambda a: a.__setitem__("stop-result.txt", "0 10\n"),
                "stop_result_missing_elapsed": lambda a: a.__setitem__("stop-result.txt", "0\n"),
                "early_exit_zero_without_sigterm": _early_exit_zero,
                "no_sigterm_exited_zero": _no_sigterm_exited_zero,
                "prestop_not_running": lambda a: a.__setitem__("prestop-state.txt", "exited false\n"),
                "prestop_running_false": lambda a: a.__setitem__("prestop-state.txt", "running false\n"),
                "prestop_marker_already_present": lambda a: a.__setitem__(
                    "log-summary-prestop.txt", _log_summary_text(self.identity, marker=True)
                ),
                "poststop_marker_missing": lambda a: a.__setitem__(
                    "log-summary.txt", _log_summary_text(self.identity, marker=False)
                ),
                "poststop_marker_duplicate": lambda a: a.__setitem__(
                    "log-summary.txt", _log_summary_duplicate_marker(self.identity)
                ),
                "poststop_marker_wrong_signal": lambda a: a.__setitem__(
                    "log-summary.txt",
                    _log_summary_bad_marker(
                        self.identity,
                        {"event": "shutdown_signal", "signal": "SIGKILL"},
                    ),
                ),
                "poststop_marker_extra_field": lambda a: a.__setitem__(
                    "log-summary.txt",
                    _log_summary_bad_marker(
                        self.identity,
                        {
                            "event": "shutdown_signal",
                            "signal": "SIGTERM",
                            "detail": "extra",
                        },
                    ),
                ),
                "readonly_probe_other_errno": lambda a: a.__setitem__("readonly-write-test.txt", "NON_EROFS\n"),
                "readonly_probe_write_allowed": lambda a: a.__setitem__("readonly-write-test.txt", "WRITE_SUCCEEDED\n"),
                "readonly_probe_legacy_blocked": lambda a: a.__setitem__("readonly-write-test.txt", "blocked\n"),
                "cutoff_mismatch": lambda a: a["search-response.json"].__setitem__("cutoff_utc", "2022-01-01T00:00:00Z"),
                "result_evidence": lambda a: a["search-response.json"]["results"][0].__setitem__("evidence", {}),
                "total_reports": lambda a: a["search-response.json"].__setitem__("total_reports", 34),
                "candidate_count_under": lambda a: a["search-response.json"].__setitem__("candidate_count", 25),
                "candidate_count_over": lambda a: a["search-response.json"].__setitem__("candidate_count", 27),
                "returned_future_id": lambda a: a["search-response.json"]["results"][0].__setitem__("id", future_id),
                "returned_unknown_id": lambda a: a["search-response.json"]["results"][0].__setitem__("id", "999999"),
                "duplicate_result_id": lambda a: a["search-response.json"]["results"][1].__setitem__("id", "900109"),
                "mount_changed": lambda a: a.__setitem__("mount-after.sha256", "changed\n"),
                "uid_mismatch": lambda a: a.__setitem__("exec-user.txt", "0 0\n"),
            }
            for name, mutate in mutations.items():
                with self.subTest(mutation=name):
                    mutated = json.loads(json.dumps(artifacts))
                    mutate(mutated)
                    with tempfile.TemporaryDirectory(prefix="issuelens-docker-ci-mut-") as tmp:
                        self._write_artifacts(Path(tmp), mutated)
                        with self.assertRaises(gate.GateCheckError):
                            self._verify(Path(tmp))

    def test_fixture_cutoff_source_is_checked_from_fixed_corpus(self) -> None:
        with self.assertRaises(gate.GateCheckError):
            gate._load_fixture_records(SYNTHETIC_CORPUS, 33)

        lines = SYNTHETIC_CORPUS.read_text(encoding="utf-8").splitlines()
        records = [json.loads(line) for line in lines]
        cutoff = self.request["cutoff"]
        for record in records:
            if record["created_utc"] >= cutoff:
                record["created_utc"] = "2020-01-01T00:00:00Z"
                break
        with tempfile.TemporaryDirectory(prefix="issuelens-fixture-mut-") as tmp:
            root = Path(tmp)
            fixture = root / "corpus.jsonl"
            fixture.write_text(
                "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
                encoding="utf-8",
            )
            self._write_artifacts(root, self._valid_artifacts())
            with self.assertRaises(gate.GateCheckError):
                self._verify(root, fixture=fixture)

    def test_summarize_logs_redacts_and_rejects_leaks(self) -> None:
        startup = {
            "status": "serving",
            "service": "issuelens-query",
            "version": "1.0.0",
            "host": "0.0.0.0",
            "port": 8765,
            "reports": 34,
            "retriever": self.identity["retriever"],
            "retrieval_version": self.identity["version"],
            "retrieval_sha256": self.identity["retrieval_sha256"],
            "retrieval_config": {
                "params": {"should_not_appear": "internal-param-value"},
                "holdout_used": False,
            },
            "endpoints": ["GET /health", "GET /ready", "POST /search"],
        }
        events = [
            {"event": "http_request", "method": "GET", "path": "/health", "status": 200},
            {"event": "http_request", "method": "GET", "path": "/ready", "status": 200},
            {"event": "http_request", "method": "POST", "path": "/search", "status": 200},
            {"event": "http_request", "method": "GET", "path": "/ready", "status": 200},
        ]
        raw = "\n".join(json.dumps(item) for item in [startup, *events]) + "\n"
        summary, stats = gate.summarize_logs(raw, self.request)
        self.assertEqual(stats["ready_200"], 2)
        self.assertTrue(stats["readiness_probe_observed"])
        self.assertEqual(stats["redacted_other_lines"], 0)
        self.assertIs(stats["sigterm_evidence_observed"], False)
        self.assertIn('"event": "startup_summary"', summary)
        self.assertIn('"path": "/search"', summary)
        self.assertNotIn("should_not_appear", summary)
        self.assertNotIn(self.request["title"], summary)
        self.assertNotIn(self.request["body"], summary)
        for line in summary.splitlines():
            payload = json.loads(line)
            if payload.get("event") == "http_request":
                self.assertIn(payload["method"], gate.ALLOWED_LOG_METHODS)
                self.assertIn(payload["path"], gate.ALLOWED_LOG_PATHS)
                self.assertIn(payload["status"], gate.ALLOWED_LOG_STATUSES)

        leak_cases = {
            "title": raw + json.dumps({"event": "http_request", "detail": self.request["title"]}) + "\n",
            "body": raw + json.dumps({"event": "http_request", "detail": self.request["body"]}) + "\n",
            "labels": raw + json.dumps({"event": "http_request", "detail": "direct_target_ids"}) + "\n",
            "unexpected_plaintext": raw + "Traceback: unexpected raw line\n",
            "unknown_json_event": raw + json.dumps({"event": "unexpected", "value": 1}) + "\n",
        }
        for name, bad_raw in leak_cases.items():
            with self.subTest(leak=name):
                with self.assertRaises(gate.GateCheckError):
                    gate.summarize_logs(bad_raw, self.request)

    def test_summarize_logs_never_copies_nested_host_subtree(self) -> None:
        startup = _startup_log_payload(self.identity)
        startup["host"] = {"nested_host_key": {"host_leaf_key": "LEAK_HOST_VALUE_42"}}
        startup["arbitrary_root_key"] = {"arbitrary_child_key": ["LEAK_HOST_EXTRA_42"]}
        summary, stats = self._summarize_startup(startup)
        payloads = [json.loads(line) for line in summary.splitlines()]
        self.assertEqual(
            payloads[0],
            {
                "event": "startup_summary",
                "status": "serving",
                "service": "issuelens-query",
                "endpoint_count": 3,
            },
        )
        for token in (
            "LEAK_HOST_VALUE_42",
            "nested_host_key",
            "host_leaf_key",
            "arbitrary_root_key",
            "arbitrary_child_key",
            "LEAK_HOST_EXTRA_42",
            '"host"',
        ):
            self.assertNotIn(token, summary)
        self.assertNotIn("host", payloads[0])
        self.assertIs(stats["sigterm_evidence_observed"], False)

    def test_summarize_logs_never_copies_nested_retriever_subtree(self) -> None:
        startup = _startup_log_payload(self.identity)
        startup["retriever"] = {"nested_retriever_key": ["LEAK_RETRIEVER_VALUE_42"]}
        startup["retrieval_version"] = {"nested_version_key": "LEAK_VERSION_VALUE_42"}
        startup["retrieval_sha256"] = {"nested_sha_key": "LEAK_SHA_VALUE_42"}
        summary, stats = self._summarize_startup(startup)
        payloads = [json.loads(line) for line in summary.splitlines()]
        self.assertEqual(
            payloads[0],
            {
                "event": "startup_summary",
                "status": "serving",
                "service": "issuelens-query",
                "endpoint_count": 3,
            },
        )
        for token in (
            "LEAK_RETRIEVER_VALUE_42",
            "nested_retriever_key",
            "LEAK_VERSION_VALUE_42",
            "nested_version_key",
            "LEAK_SHA_VALUE_42",
            "nested_sha_key",
            '"retriever"',
            '"retrieval_version"',
            '"retrieval_sha256"',
        ):
            self.assertNotIn(token, summary)
        for key in ("retriever", "retrieval_version", "retrieval_sha256"):
            self.assertNotIn(key, payloads[0])
        self.assertIs(stats["sigterm_evidence_observed"], False)

    def test_summarize_logs_never_copies_nested_holdout_used_subtree(self) -> None:
        startup = _startup_log_payload(self.identity)
        startup["retrieval_config"] = {
            "params": {"nested_param_key": "LEAK_PARAM_VALUE_42"},
            "holdout_used": {
                "nested_holdout_key": {"holdout_leaf_key": "LEAK_HOLDOUT_VALUE_42"}
            },
        }
        summary, stats = self._summarize_startup(startup)
        payloads = [json.loads(line) for line in summary.splitlines()]
        self.assertEqual(
            payloads[0],
            {
                "event": "startup_summary",
                "status": "serving",
                "service": "issuelens-query",
                "endpoint_count": 3,
            },
        )
        for token in (
            "LEAK_PARAM_VALUE_42",
            "nested_param_key",
            "LEAK_HOLDOUT_VALUE_42",
            "nested_holdout_key",
            "holdout_leaf_key",
            '"retrieval_config"',
            '"holdout_used"',
        ):
            self.assertNotIn(token, summary)
        for key in ("retrieval_config", "holdout_used"):
            self.assertNotIn(key, payloads[0])
        self.assertIs(stats["sigterm_evidence_observed"], False)

    def test_summarize_logs_normal_summary_has_fixed_structure(self) -> None:
        raw = _raw_log(self.identity)
        summary, stats = gate.summarize_logs(
            raw, self.request, forbid_sigterm_marker=True
        )
        expected_events = _log_events()
        expected_stats = {
            "event": "log_summary",
            "total_lines": 5,
            "json_lines": 5,
            "redacted_other_lines": 0,
            "access_events": 4,
            "ready_200": 2,
            "readiness_probe_observed": True,
            "startup_observed": True,
            "sigterm_evidence_observed": False,
        }
        self.assertEqual(stats, expected_stats)
        payloads = [json.loads(line) for line in summary.splitlines()]
        self.assertEqual(
            payloads,
            [
                {
                    "event": "startup_summary",
                    "status": "serving",
                    "service": "issuelens-query",
                    "endpoint_count": 3,
                },
                *expected_events,
                expected_stats,
            ],
        )
        for token in (
            "0.0.0.0",
            "8765",
            "1.0.0",
            self.identity["retriever"],
            self.identity["version"],
            self.identity["retrieval_sha256"],
            "should_not_appear",
            "internal-param-value",
            '"host"',
            '"port"',
            '"reports"',
            '"retriever"',
            '"retrieval_version"',
            '"retrieval_sha256"',
            '"holdout_used"',
            '"retrieval_config"',
            '"version"',
        ):
            self.assertNotIn(token, summary)
        with tempfile.TemporaryDirectory(prefix="issuelens-log-cli-") as tmp:
            root = Path(tmp)
            raw_path = root / "raw.log"
            request_path = root / "request.json"
            output_path = root / "log-summary.txt"
            raw_path.write_text(raw, encoding="utf-8")
            request_path.write_text(json.dumps(self.request), encoding="utf-8")
            rc, out, err = _capture_gate_main(
                [
                    "summarize-logs",
                    "--raw",
                    str(raw_path),
                    "--request",
                    str(request_path),
                    "--forbid-sigterm-marker",
                    "--output",
                    str(output_path),
                ]
            )
            self.assertEqual(rc, 0, out + err)
            written = output_path.read_text(encoding="utf-8")
            self.assertEqual(written, summary)
            console = out + err
            for token in (
                "0.0.0.0",
                self.identity["retriever"],
                self.identity["version"],
                self.identity["retrieval_sha256"],
                "should_not_appear",
                "internal-param-value",
            ):
                self.assertNotIn(token, written)
                self.assertNotIn(token, console)
        startup_payload = json.loads(summary.splitlines()[0])
        startup_payload["nested_host_key"] = {"host_leaf_key": "LEAK_VALIDATOR_VALUE_93"}
        tampered = (
            "\n".join(
                [json.dumps(startup_payload), *summary.splitlines()[1:]]
            )
            + "\n"
        )
        with self.assertRaises(gate.GateCheckError) as ctx:
            gate._validate_log_summary_text(tampered, "日志摘要")
        self.assertNotIn("LEAK_VALIDATOR_VALUE_93", str(ctx.exception))
        self.assertNotIn("nested_host_key", str(ctx.exception))
        malformed = _startup_log_payload(self.identity)
        malformed["endpoints"] = {"nested_endpoint_key": "LEAK_ENDPOINT_VALUE_93"}
        with self.assertRaises(gate.GateCheckError) as ctx:
            self._summarize_startup(malformed)
        self.assertEqual(str(ctx.exception), "日志启动横幅 endpoints 结构非法")
        self.assertNotIn("LEAK_ENDPOINT_VALUE_93", str(ctx.exception))

    def test_summarize_logs_sigterm_marker_flags_and_fixed_schema(self) -> None:
        raw_without = _raw_log(self.identity)
        raw_with = _raw_log(self.identity, marker=True)
        pre_summary, pre_stats = gate.summarize_logs(
            raw_without, self.request, forbid_sigterm_marker=True
        )
        self.assertIs(pre_stats["sigterm_evidence_observed"], False)
        self.assertNotIn("shutdown_signal", pre_summary)

        post_summary, post_stats = gate.summarize_logs(
            raw_with, self.request, require_sigterm_marker=True
        )
        self.assertIs(post_stats["sigterm_evidence_observed"], True)
        markers = [
            json.loads(line)
            for line in post_summary.splitlines()
            if json.loads(line).get("event") == "shutdown_signal"
        ]
        self.assertEqual(markers, [gate.SIGTERM_SHUTDOWN_EVENT])

        bad_cases = {
            "missing_required": lambda: gate.summarize_logs(
                raw_without, self.request, require_sigterm_marker=True
            ),
            "present_forbidden": lambda: gate.summarize_logs(
                raw_with, self.request, forbid_sigterm_marker=True
            ),
            "duplicate": lambda: gate.summarize_logs(
                raw_with + _marker_line() + "\n",
                self.request,
                require_sigterm_marker=True,
            ),
            "extra_field": lambda: gate.summarize_logs(
                raw_without
                + json.dumps(
                    {"event": "shutdown_signal", "signal": "SIGTERM", "detail": "LEAK"}
                )
                + "\n",
                self.request,
                require_sigterm_marker=True,
            ),
            "both_flags": lambda: gate.summarize_logs(
                raw_without,
                self.request,
                require_sigterm_marker=True,
                forbid_sigterm_marker=True,
            ),
        }
        for name, call in bad_cases.items():
            with self.subTest(case=name):
                with self.assertRaises(gate.GateCheckError) as ctx:
                    call()
                self.assertNotIn("LEAK", str(ctx.exception))

    def test_log_method_path_status_strict_whitelist_and_diagnostics_hide_raw_values(self) -> None:
        base_raw = _raw_log(self.identity)
        bad_cases = [
            (
                "method",
                {"event": "http_request", "method": "LEAK_METHOD_42", "path": "/health", "status": 200},
                "访问日志 method 不在固定白名单内",
                "LEAK_METHOD_42",
            ),
            (
                "path",
                {"event": "http_request", "method": "GET", "path": "/LEAK_PATH_42", "status": 200},
                "访问日志 path 不在固定模板内",
                "/LEAK_PATH_42",
            ),
            (
                "status",
                {"event": "http_request", "method": "GET", "path": "/health", "status": 599},
                "访问日志 status 不在固定白名单内",
                "599",
            ),
            (
                "extra_field",
                {
                    "event": "http_request",
                    "method": "GET",
                    "path": "/health",
                    "status": 200,
                    "detail": "LEAK_DETAIL_42",
                },
                "访问日志字段不在固定白名单内",
                "LEAK_DETAIL_42",
            ),
            (
                "lowercase_method",
                {"event": "http_request", "method": "get", "path": "/health", "status": 200},
                "访问日志 method 不在固定白名单内",
                None,
            ),
            (
                "status_201",
                {"event": "http_request", "method": "GET", "path": "/health", "status": 201},
                "访问日志 status 不在固定白名单内",
                None,
            ),
        ]
        for name, bad_event, fixed_message, raw_token in bad_cases:
            with self.subTest(direct=name):
                bad_raw = base_raw + json.dumps(bad_event) + "\n"
                with self.assertRaises(gate.GateCheckError) as ctx:
                    gate.summarize_logs(bad_raw, self.request)
                self.assertEqual(str(ctx.exception), fixed_message)
                if raw_token is not None:
                    self.assertNotIn(raw_token, str(ctx.exception))

        with tempfile.TemporaryDirectory(prefix="issuelens-log-private-") as tmp:
            root = Path(tmp)
            request_path = root / "request.json"
            request_path.write_text(json.dumps(self.request), encoding="utf-8")
            for name, bad_event, _, raw_token in bad_cases:
                if raw_token is None:
                    continue
                with self.subTest(cli=name):
                    raw_path = root / f"{name}.log"
                    raw_path.write_text(
                        base_raw + json.dumps(bad_event) + "\n", encoding="utf-8"
                    )
                    output_path = root / f"{name}-summary.txt"
                    rc, out, err = _capture_gate_main(
                        [
                            "summarize-logs",
                            "--raw",
                            str(raw_path),
                            "--request",
                            str(request_path),
                            "--output",
                            str(output_path),
                        ]
                    )
                    self.assertEqual(rc, 1, out + err)
                    self.assertNotIn(raw_token, out + err)
                    self.assertFalse(output_path.exists(), output_path)

    def test_cli_diagnostics_do_not_echo_illegal_search_id(self) -> None:
        leak_id = "LEAK_SEARCH_ID_42"
        with tempfile.TemporaryDirectory(prefix="issuelens-search-id-private-") as tmp:
            root = Path(tmp)
            artifacts = self._valid_artifacts()
            artifacts["search-response.json"]["results"][0]["id"] = leak_id
            self._write_artifacts(root, artifacts)
            output_path = root / "runtime-output.json"
            rc, out, err = _capture_gate_main(
                [
                    "verify-runtime",
                    "--raw-dir",
                    str(root),
                    "--pyproject",
                    str(config.PROJECT_ROOT / "pyproject.toml"),
                    "--fixture-corpus",
                    str(SYNTHETIC_CORPUS),
                    "--expected-reports",
                    "34",
                    "--expected-memory",
                    "536870912",
                    "--expected-memory-swap",
                    "536870912",
                    "--expected-nano-cpus",
                    "1000000000",
                    "--expected-pids-limit",
                    "128",
                    "--expected-stop-timeout",
                    "10",
                    "--max-stop-seconds",
                    "5",
                    "--expected-host-port",
                    "8765",
                    "--log-summary",
                    str(root / "log-summary.txt"),
                    "--output",
                    str(output_path),
                ]
            )
            self.assertEqual(rc, 1, out + err)
            self.assertNotIn(leak_id, out + err)
            self.assertIn("不在截止时刻前夹具集合中的 ID", err)
            self.assertFalse(output_path.exists(), output_path)
            with self.assertRaises(gate.GateCheckError) as ctx:
                self._verify(root)
            self.assertNotIn(leak_id, str(ctx.exception))


@unittest.skipIf(os.name == "nt", "POSIX fake-docker integration harness runs on Linux CI")
class DockerGateRunFailureCleanupTest(unittest.TestCase):
    def test_failed_docker_run_cleans_created_container_and_hides_raw_output(self) -> None:
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash unavailable")
        if subprocess.run([bash, "--version"], capture_output=True).returncode != 0:
            self.skipTest("bash is not executable in this environment")

        dockerfile = (config.PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        parsed = gate.parse_dockerfile(dockerfile)
        pyproject = _pyproject()
        identity = api.retrieval_identity("stage2")
        image_inspect = [_image_inspect_for(parsed)]
        gate.verify_image(image_inspect, dockerfile, pyproject, identity)

        with tempfile.TemporaryDirectory(prefix="issuelens-gate-fail-test-") as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            (state / "image-inspect.json").write_text(
                json.dumps(image_inspect), encoding="utf-8", newline="\n"
            )
            fake_bin = root / "bin"
            fake_bin.mkdir()
            docker = fake_bin / "docker"
            docker.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_DOCKER_STATE:?}"
cmd="${1:-}"
case "$cmd" in
  info)
    exit 0
    ;;
  build)
    echo "RAW_BUILD_SECRET"
    exit 0
    ;;
  image)
    if [ "${2:-}" = "inspect" ]; then
      cat "$state/image-inspect.json"
      exit 0
    fi
    exit 1
    ;;
  run)
    shift
    name=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --name)
          name="${2:-}"
          shift 2
          ;;
        *)
          shift
          ;;
      esac
    done
    printf '%s\\n' "$name" > "$state/created-container"
    echo "RAW_RUN_SECRET" >&2
    exit 1
    ;;
  container)
    if [ "${2:-}" = "inspect" ]; then
      name="${3:-}"
      if [ -f "$state/created-container" ] && [ "$(cat "$state/created-container")" = "$name" ]; then
        exit 0
      fi
      exit 1
    fi
    exit 1
    ;;
  rm)
    name="${@: -1}"
    if [ -f "$state/created-container" ] && [ "$(cat "$state/created-container")" = "$name" ]; then
      printf '%s\\n' "$name" > "$state/removed-container"
      rm -f "$state/created-container"
    fi
    exit 0
    ;;
esac
exit 1
""",
                encoding="utf-8",
                newline="\n",
            )
            docker.chmod(0o755)
            curl = fake_bin / "curl"
            curl.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8", newline="\n")
            curl.chmod(0o755)
            artifact_dir = root / "artifacts"
            env = os.environ.copy()
            env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
            env["ISSUELENS_CI_ARTIFACT_DIR"] = str(artifact_dir)
            env["FAKE_DOCKER_STATE"] = str(state)
            env["TMPDIR"] = str(root)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [bash, "scripts/docker_gate.sh"],
                cwd=str(config.PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            output = proc.stdout + proc.stderr
            self.assertEqual(proc.returncode, 1, output)
            self.assertTrue((state / "removed-container").is_file(), output)
            container_name = (state / "removed-container").read_text(encoding="utf-8").strip()
            self.assertTrue(container_name.startswith("issuelens-ci-gate-"))
            self.assertNotIn("RAW_BUILD_SECRET", output)
            self.assertNotIn("RAW_RUN_SECRET", output)
            status = json.loads((artifact_dir / "gate-status.json").read_text(encoding="utf-8"))
            self.assertEqual(
                status,
                {
                    "status": "failed",
                    "stage": "run",
                    "reason": "run_failed",
                    "exit_code": 1,
                },
            )
            self.assertEqual(
                {item.name for item in artifact_dir.iterdir()},
                {"gate-status.json", "image-summary.json"},
            )
            self.assertEqual(list(root.glob("issuelens-docker-gate.*")), [])


class DockerGateStopScenarioTest(unittest.TestCase):
    """Bash 模拟门禁：覆盖 running 与真实 SIGTERM 标记的早退/未收到/正常路径。"""

    def test_stop_scenarios_require_running_and_real_sigterm_marker(self) -> None:
        bash = _find_bash()
        if bash is None:
            self.skipTest("bash unavailable")

        dockerfile = (config.PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        parsed = gate.parse_dockerfile(dockerfile)
        pyproject = _pyproject()
        identity = api.retrieval_identity("stage2")
        image_inspect = [_image_inspect_for(parsed)]
        gate.verify_image(image_inspect, dockerfile, pyproject, identity)
        health, ready, response = _valid_api_payloads(
            pyproject, identity, SYNTHETIC_REQUEST
        )

        fake_docker = r"""#!/usr/bin/env bash
set -u
state="${FAKE_STATE:?}"
scenario="${FAKE_SCENARIO:-normal}"
cmd="${1:-}"
if [ "$#" -gt 0 ]; then shift; fi
case "$cmd" in
  info)
    exit 0
    ;;
  build)
    exit 0
    ;;
  image)
    if [ "${1:-}" = "inspect" ]; then
      cat "$state/image-inspect.json"
      exit 0
    fi
    exit 1
    ;;
  run)
    touch "$state/container-exists"
    exit 0
    ;;
  inspect)
    format=""
    args=("$@")
    i=0
    while [ "$i" -lt "${#args[@]}" ]; do
      if [ "${args[$i]}" = "--format" ]; then
        j=$((i + 1))
        format="${args[$j]:-}"
      fi
      i=$((i + 1))
    done
    if [ -n "$format" ]; then
      case "$format" in
        *State.Health*)
          echo "healthy"
          exit 0
          ;;
        *State.Status*)
          if [ "$scenario" = "early_exit" ] && [ -f "$state/logs-captured" ]; then
            echo "exited"
            exit 0
          fi
          if [ -f "$state/stopped" ]; then
            echo "exited"
            exit 0
          fi
          echo "running"
          exit 0
          ;;
        *State.Running*)
          if [ "$scenario" = "early_exit" ] && [ -f "$state/logs-captured" ]; then
            echo "false"
            exit 0
          fi
          if [ -f "$state/stopped" ]; then
            echo "false"
            exit 0
          fi
          echo "true"
          exit 0
          ;;
      esac
      exit 1
    fi
    cat "$state/container-inspect.json"
    exit 0
    ;;
  exec)
    container="${1:-}"
    shift || true
    what="${1:-}"
    case "$what" in
      id)
        shift || true
        if [ "${1:-}" = "-u" ] || [ "${1:-}" = "-g" ]; then
          echo "65532"
          exit 0
        fi
        exit 1
        ;;
      python)
        joined="$*"
        case "$joined" in
          *errno.EROFS*)
            echo "EROFS"
            exit 0
            ;;
        esac
        echo "NON_EROFS"
        exit 2
        ;;
    esac
    exit 1
    ;;
  logs)
    cat "$state/container.log"
    touch "$state/logs-captured"
    exit 0
    ;;
  stop)
    touch "$state/stopped"
    touch "$state/stop-called"
    if [ "$scenario" = "normal" ]; then
      printf '%s\n' '{"event":"shutdown_signal","signal":"SIGTERM"}' >> "$state/container.log"
    fi
    exit 0
    ;;
  container)
    if [ "${1:-}" = "inspect" ]; then
      if [ -f "$state/container-exists" ]; then
        exit 0
      fi
      exit 1
    fi
    exit 1
    ;;
  rm)
    rm -f "$state/container-exists"
    exit 0
    ;;
esac
exit 1
"""
        fake_curl = r"""#!/usr/bin/env bash
set -u
state="${FAKE_STATE:?}"
out=""
url=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o)
      out="${2:-}"
      shift 2 || true
      ;;
    http://127.0.0.1:8765/*)
      url="$1"
      shift
      ;;
    *)
      shift
      ;;
  esac
done
case "$url" in
  */health)
    cp "$state/health.json" "$out"
    ;;
  */ready)
    cp "$state/ready.json" "$out"
    ;;
  */search)
    cp "$state/search-response.json" "$out"
    ;;
  *)
    exit 1
    ;;
esac
"""
        scenarios = {
            "normal": {
                "code": 0,
                "status": ("succeeded", "done", "ok", 0),
                "artifacts": {
                    "gate-status.json",
                    "image-summary.json",
                    "log-summary.txt",
                    "runtime-summary.json",
                },
                "stop_called": True,
            },
            "early_exit": {
                "code": 1,
                "status": ("failed", "prestop", "container_not_running_before_stop", 1),
                "artifacts": {"gate-status.json", "image-summary.json"},
                "stop_called": False,
            },
            "no_sigterm": {
                "code": 1,
                "status": ("failed", "logs_poststop", "stop_sigterm_evidence_failed", 1),
                "artifacts": {"gate-status.json", "image-summary.json"},
                "stop_called": True,
            },
            "preexisting_marker": {
                "code": 1,
                "status": ("failed", "logs_prestop", "prestop_log_check_failed", 1),
                "artifacts": {"gate-status.json", "image-summary.json"},
                "stop_called": False,
            },
        }

        for scenario, expected in scenarios.items():
            with self.subTest(scenario=scenario):
                with tempfile.TemporaryDirectory(
                    prefix=f"issuelens-gate-stop-{scenario}-"
                ) as tmp:
                    root = Path(tmp)
                    state = root / "state"
                    state.mkdir()
                    fake_bin = root / "bin"
                    fake_bin.mkdir()
                    (state / "image-inspect.json").write_text(
                        json.dumps(image_inspect), encoding="utf-8", newline="\n"
                    )
                    (state / "health.json").write_text(
                        json.dumps(health), encoding="utf-8", newline="\n"
                    )
                    (state / "ready.json").write_text(
                        json.dumps(ready), encoding="utf-8", newline="\n"
                    )
                    (state / "search-response.json").write_text(
                        json.dumps(response), encoding="utf-8", newline="\n"
                    )
                    (state / "container-inspect.json").write_text(
                        json.dumps([_valid_container_inspect()]),
                        encoding="utf-8",
                        newline="\n",
                    )
                    (state / "container.log").write_text(
                        _raw_log(identity, marker=(scenario == "preexisting_marker")),
                        encoding="utf-8",
                        newline="\n",
                    )
                    docker = fake_bin / "docker"
                    docker.write_text(fake_docker, encoding="utf-8", newline="\n")
                    docker.chmod(0o755)
                    curl = fake_bin / "curl"
                    curl.write_text(fake_curl, encoding="utf-8", newline="\n")
                    curl.chmod(0o755)
                    artifact_dir = root / "artifacts"
                    bash_env = root / "bash_env.sh"
                    bash_env.write_text(
                        """if [ -n "${FAKE_BIN_DIR:-}" ]; then
  FAKE_BIN_POSIX="$(cd "$FAKE_BIN_DIR" && pwd)"
  PATH="$FAKE_BIN_POSIX:$PATH"
  export PATH
fi
""",
                        encoding="utf-8",
                        newline="\n",
                    )
                    env = os.environ.copy()
                    env["PATH"] = os.pathsep.join(
                        [
                            str(fake_bin),
                            str(Path(sys.executable).parent),
                            env.get("PATH", ""),
                        ]
                    )
                    env["BASH_ENV"] = (
                        bash_env.as_posix() if os.name == "nt" else str(bash_env)
                    )
                    env["FAKE_BIN_DIR"] = str(fake_bin)
                    env["ISSUELENS_CI_ARTIFACT_DIR"] = (
                        artifact_dir.as_posix() if os.name == "nt" else str(artifact_dir)
                    )
                    env["FAKE_STATE"] = (
                        state.as_posix() if os.name == "nt" else str(state)
                    )
                    env["FAKE_SCENARIO"] = scenario
                    env["PYTHONDONTWRITEBYTECODE"] = "1"
                    if os.name != "nt":
                        env["TMPDIR"] = str(root)
                    proc = subprocess.run(
                        [bash, "scripts/docker_gate.sh"],
                        cwd=str(config.PROJECT_ROOT),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    output = proc.stdout + proc.stderr
                    self.assertEqual(proc.returncode, expected["code"], output)
                    status = json.loads(
                        (artifact_dir / "gate-status.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(
                        status,
                        {
                            "status": expected["status"][0],
                            "stage": expected["status"][1],
                            "reason": expected["status"][2],
                            "exit_code": expected["status"][3],
                        },
                    )
                    self.assertEqual(
                        {item.name for item in artifact_dir.iterdir()},
                        expected["artifacts"],
                    )
                    self.assertEqual(
                        (state / "stop-called").is_file(), expected["stop_called"]
                    )
                    self.assertFalse(
                        (state / "container-exists").exists(),
                        f"container was not cleaned up in {scenario}: {output}",
                    )
                    if scenario == "normal":
                        runtime = json.loads(
                            (artifact_dir / "runtime-summary.json").read_text(
                                encoding="utf-8"
                            )
                        )
                        self.assertTrue(runtime["stop"]["prestop_running"])
                        self.assertEqual(
                            runtime["stop"]["sigterm_evidence"],
                            {
                                "prestop_marker_observed": False,
                                "poststop_marker_observed": True,
                                "marker": "shutdown_signal:SIGTERM",
                            },
                        )
                        log_summary = (artifact_dir / "log-summary.txt").read_text(
                            encoding="utf-8"
                        )
                        self.assertIn('"event": "shutdown_signal"', log_summary)
                        self.assertIn('"sigterm_evidence_observed": true', log_summary)
                    else:
                        self.assertFalse(
                            (artifact_dir / "log-summary.txt").exists(),
                            f"failed scenario {scenario} must not upload log summary",
                        )
                    if os.name != "nt":
                        self.assertEqual(
                            list(root.glob("issuelens-docker-gate.*")), []
                        )


if __name__ == "__main__":
    unittest.main()
