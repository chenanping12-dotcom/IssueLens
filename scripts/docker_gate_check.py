"""IssueLens Linux CI Docker gate 的产物校验与日志脱敏摘要。

供 ``scripts/docker_gate.sh`` 在真实 Docker 构建/运行后调用，也可在无 Docker 环境
用单元测试验证其纯函数逻辑。本模块只读取合成夹具与构建/运行元数据，不读取
``data/private`` 或 holdout，也不输出请求正文、标签字段或密钥。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 与 Dockerfile / docs/ci-docker-gate.md 保持一致；改动需同步测试。
EXPECTED_BASE_IMAGE = (
    "python:3.13-slim@sha256:"
    "608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534"
)
EXPECTED_USER = "65532:65532"
EXPECTED_CMD = [
    "python",
    "-m",
    "issuelens",
    "serve",
    "--host",
    "0.0.0.0",
    "--port",
    "8765",
    "--data-dir",
    "/app/data",
]
EXPECTED_HEALTHCHECK_TEST = [
    "CMD",
    "python",
    "-c",
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/ready', timeout=4)",
]
HEALTHCHECK_INTERVAL_NS = 30_000_000_000
HEALTHCHECK_TIMEOUT_NS = 5_000_000_000
HEALTHCHECK_START_PERIOD_NS = 180_000_000_000
HEALTHCHECK_RETRIES = 3
EXPECTED_WORKDIR = "/app"
EXPECTED_PORT = "8765"
EXPECTED_SERVICE = "issuelens-query"
EXPECTED_REPORTS = 34
EXPECTED_CONTAINER_PORT_KEY = "8765/tcp"
EXPECTED_EXIT_CODE = 0
READONLY_PROBE_TOKEN = "EROFS"

# 成功运行日志只应含固定 schema 的启动横幅与访问日志；以下标记不得出现。
SENSITIVE_LOG_MARKERS = (
    "direct_target_ids",
    "related_ids",
    "leaks",
    "Authorization:",
    "Bearer ",
    "PRIVATE KEY",
)
ALLOWED_LOG_PATHS = {
    "/",
    "/health",
    "/ready",
    "/search",
    "/query",
    "/query/<query_id>",
    "<static>",
    "<unknown>",
}
# method/path/status 全部采用固定白名单；诊断消息不得回显原始值。
ALLOWED_LOG_METHODS = {"GET", "POST"}
ALLOWED_LOG_STATUSES = {200}
# 上传的日志摘要整份按固定结构白名单校验，不复制启动横幅的任意原值/子树/键名。
LOG_SUMMARY_STARTUP_KEYS = {"event", "status", "service", "endpoint_count"}
LOG_SUMMARY_HTTP_KEYS = {"event", "method", "path", "status"}
LOG_SUMMARY_STATS_KEYS = {
    "event",
    "total_lines",
    "json_lines",
    "redacted_other_lines",
    "access_events",
    "ready_200",
    "readiness_probe_observed",
    "startup_observed",
    "sigterm_evidence_observed",
}
SIGTERM_SHUTDOWN_EVENT = {
    "event": "shutdown_signal",
    "signal": "SIGTERM",
}


class GateCheckError(ValueError):
    """Docker gate 校验失败。"""


def _require(condition: Any, message: str) -> None:
    if not condition:
        raise GateCheckError(message)


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_utc_timestamp(value: Any, label: str) -> datetime:
    _require(isinstance(value, str) and value.strip(), f"{label} 缺少 UTC 时间字符串")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError as exc:
        raise GateCheckError(f"{label} 不是合法 ISO 8601 时间") from exc
    _require(parsed.tzinfo is not None, f"{label} 缺少时区")
    return parsed.astimezone(timezone.utc)


def _load_fixture_records(
    fixture_corpus: Path | str, expected_reports: int
) -> list[tuple[str, datetime]]:
    """读取固定合成夹具，返回 (id, created_utc) 列表；不接触真实 holdout。"""
    path = Path(fixture_corpus)
    records: list[tuple[str, datetime]] = []
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise GateCheckError(f"合成夹具第 {line_number} 行不是合法 JSON") from exc
        _require(isinstance(payload, dict), f"合成夹具第 {line_number} 行必须是对象")
        record_id = payload.get("id")
        _require(isinstance(record_id, str) and record_id, f"合成夹具第 {line_number} 行缺少字符串 id")
        created = _parse_utc_timestamp(
            payload.get("created_utc"), f"合成夹具第 {line_number} 行 created_utc"
        )
        records.append((record_id, created))
    _require(
        len(records) == expected_reports,
        f"合成夹具行数 {len(records)} 与 expected_reports {expected_reports} 不一致",
    )
    _require(
        len({record_id for record_id, _ in records}) == len(records),
        "合成夹具存在重复 id",
    )
    return records


def _parse_duration_ns(value: str) -> int:
    match = re.fullmatch(r"(\d+)(ms|s|m|h)", value.strip())
    _require(match is not None, f"无法解析 Docker 时长：{value!r}")
    amount = int(match.group(1))
    unit = match.group(2)
    scale = {"ms": 1_000_000, "s": 1_000_000_000, "m": 60_000_000_000, "h": 3_600_000_000_000}[unit]
    return amount * scale


def parse_dockerfile(text: str) -> dict[str, Any]:
    """解析当前最小 Dockerfile 的 FROM/LABEL/USER/EXPOSE/CMD/HEALTHCHECK。"""
    logical: list[str] = []
    buffer = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            buffer += line[:-1].rstrip() + " "
            continue
        logical.append((buffer + line).strip())
        buffer = ""
    _require(not buffer.strip(), "Dockerfile 存在未闭合的反斜杠续行")

    result: dict[str, Any] = {
        "from_images": [],
        "labels": {},
        "user": None,
        "expose": set(),
        "cmd": None,
        "healthcheck": None,
    }
    for line in logical:
        if line.startswith("FROM "):
            result["from_images"].append(line[5:].split()[0])
        elif line.startswith("LABEL "):
            for name, value in re.findall(r'([A-Za-z0-9_.-]+)="([^"]*)"', line[6:]):
                result["labels"][name] = value
        elif line.startswith("USER "):
            result["user"] = line[5:].strip()
        elif line.startswith("EXPOSE "):
            for token in line[7:].split():
                result["expose"].add(token.split("/")[0])
        elif line.startswith("CMD "):
            cmd = json.loads(line[4:].strip())
            _require(isinstance(cmd, list) and all(isinstance(x, str) for x in cmd), "CMD 必须是 exec JSON 数组")
            result["cmd"] = cmd
        elif line.startswith("HEALTHCHECK "):
            rest = line[len("HEALTHCHECK "):]
            _require(" CMD " in rest, "HEALTHCHECK 缺少 CMD")
            flags_text, cmd_text = rest.split(" CMD ", 1)
            flags = dict(re.findall(r"--([a-z-]+)=([0-9]+[a-z]*)", flags_text))
            _require(
                {"interval", "timeout", "start-period", "retries"} <= set(flags),
                "HEALTHCHECK 缺少必需参数",
            )
            test = json.loads(cmd_text.strip())
            _require(
                isinstance(test, list) and all(isinstance(x, str) for x in test),
                "HEALTHCHECK CMD 必须是 exec JSON 数组",
            )
            result["healthcheck"] = {
                "test": ["CMD", *test],
                "interval_ns": _parse_duration_ns(flags["interval"]),
                "timeout_ns": _parse_duration_ns(flags["timeout"]),
                "start_period_ns": _parse_duration_ns(flags["start-period"]),
                "retries": int(flags["retries"]),
            }
    return result


def _first_inspect(payload: Any, label: str) -> dict[str, Any]:
    if isinstance(payload, list):
        _require(len(payload) == 1, f"{label} 必须只包含一个对象")
        payload = payload[0]
    _require(isinstance(payload, dict), f"{label} 必须是 JSON 对象")
    return payload


def verify_image(
    image_inspect: Any,
    dockerfile_text: str,
    pyproject: dict[str, Any],
    identity: dict[str, Any],
) -> dict[str, Any]:
    """验证 Dockerfile 配置、镜像 Config 与运行时检索身份一致。"""
    image = _first_inspect(image_inspect, "image inspect")
    parsed = parse_dockerfile(dockerfile_text)

    _require(len(parsed["from_images"]) == 1, "Dockerfile 必须只有一个 FROM")
    _require(
        parsed["from_images"][0] == EXPECTED_BASE_IMAGE,
        f"基础镜像未锁定预期 digest：{parsed['from_images'][0]!r}",
    )
    _require(parsed["user"] == EXPECTED_USER, "Dockerfile USER 不一致")
    _require(parsed["cmd"] == EXPECTED_CMD, "Dockerfile CMD 不一致")
    _require(EXPECTED_PORT in parsed["expose"], "Dockerfile 未 EXPOSE 8765")
    healthcheck = parsed["healthcheck"]
    _require(healthcheck is not None, "Dockerfile 缺少 HEALTHCHECK")
    _require(healthcheck["test"] == EXPECTED_HEALTHCHECK_TEST, "HEALTHCHECK 命令不一致")
    _require(healthcheck["interval_ns"] == HEALTHCHECK_INTERVAL_NS, "HEALTHCHECK interval 不一致")
    _require(healthcheck["timeout_ns"] == HEALTHCHECK_TIMEOUT_NS, "HEALTHCHECK timeout 不一致")
    _require(
        healthcheck["start_period_ns"] == HEALTHCHECK_START_PERIOD_NS,
        "HEALTHCHECK start-period 不一致",
    )
    _require(healthcheck["retries"] == HEALTHCHECK_RETRIES, "HEALTHCHECK retries 不一致")

    project = pyproject["project"]
    expected_labels = {
        "org.opencontainers.image.title": str(project["name"]),
        "org.opencontainers.image.version": str(project["version"]),
        "issuelens.retrieval.default": str(identity["retriever"]),
        "issuelens.retrieval.version": str(identity["version"]),
        "issuelens.retrieval.sha256": str(identity["retrieval_sha256"]),
        "issuelens.retrieval.candidate.sha256": str(identity["candidate_sha256"]),
    }
    for name, expected in expected_labels.items():
        _require(
            parsed["labels"].get(name) == expected,
            f"Dockerfile LABEL {name} 与运行时身份不一致",
        )

    config = image.get("Config")
    _require(isinstance(config, dict), "image inspect 缺少 Config")
    labels = config.get("Labels") or {}
    _require(isinstance(labels, dict), "image Config.Labels 必须是对象")
    for name, expected in expected_labels.items():
        _require(labels.get(name) == expected, f"镜像 LABEL {name} 与运行时身份不一致")
    _require(config.get("User") == EXPECTED_USER, "镜像 User 不一致")
    _require(config.get("Cmd") == EXPECTED_CMD, "镜像 Cmd 不一致")
    _require(config.get("WorkingDir") == EXPECTED_WORKDIR, "镜像 WorkingDir 必须为 /app")
    _require(EXPECTED_CONTAINER_PORT_KEY in (config.get("ExposedPorts") or {}), "镜像未 EXPOSE 8765/tcp")
    runtime_health = config.get("Healthcheck") or {}
    _require(runtime_health.get("Test") == EXPECTED_HEALTHCHECK_TEST, "镜像 HEALTHCHECK Test 不一致")
    _require(runtime_health.get("Interval") == HEALTHCHECK_INTERVAL_NS, "镜像 HEALTHCHECK Interval 不一致")
    _require(runtime_health.get("Timeout") == HEALTHCHECK_TIMEOUT_NS, "镜像 HEALTHCHECK Timeout 不一致")
    _require(
        runtime_health.get("StartPeriod") == HEALTHCHECK_START_PERIOD_NS,
        "镜像 HEALTHCHECK StartPeriod 不一致",
    )
    _require(runtime_health.get("Retries") == HEALTHCHECK_RETRIES, "镜像 HEALTHCHECK Retries 不一致")
    image_id = image.get("Id")
    _require(isinstance(image_id, str) and image_id.startswith("sha256:"), "镜像缺少 sha256 Id")

    return {
        "image_id": image_id,
        "base_image": parsed["from_images"][0],
        "user": config["User"],
        "cmd": config["Cmd"],
        "working_dir": config["WorkingDir"],
        "exposed_ports": sorted(config.get("ExposedPorts") or {}),
        "healthcheck": {
            "test": runtime_health["Test"],
            "interval_ns": runtime_health["Interval"],
            "timeout_ns": runtime_health["Timeout"],
            "start_period_ns": runtime_health["StartPeriod"],
            "retries": runtime_health["Retries"],
        },
        "labels": expected_labels,
        "identity": {
            "retriever": identity["retriever"],
            "version": identity["version"],
            "retrieval_sha256": identity["retrieval_sha256"],
            "candidate_sha256": identity["candidate_sha256"],
        },
    }


def _validate_log_summary_text(text: str, label: str) -> int:
    """按固定结构白名单检查整份日志摘要；不复制或信任任意子树/原始键名。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    _require(bool(lines), f"{label}为空")
    startup_seen = False
    stats: dict[str, Any] | None = None
    markers = 0
    http_count = 0
    ready_200 = 0
    for index, line in enumerate(lines):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            raise GateCheckError(f"{label}含非法 JSON 行") from None
        _require(isinstance(payload, dict), f"{label}行必须是对象")
        event = payload.get("event")
        if event == "startup_summary":
            _require(not startup_seen and index == 0, f"{label}启动摘要重复或顺序非法")
            _require(set(payload) == LOG_SUMMARY_STARTUP_KEYS, f"{label}启动摘要字段非法")
            _require(
                payload.get("status") == "serving"
                and payload.get("service") == EXPECTED_SERVICE,
                f"{label}启动摘要状态非法",
            )
            endpoint_count = payload.get("endpoint_count")
            _require(
                isinstance(endpoint_count, int)
                and not isinstance(endpoint_count, bool)
                and endpoint_count >= 0,
                f"{label}启动摘要计数非法",
            )
            startup_seen = True
        elif event == "http_request":
            _require(
                startup_seen and stats is None and markers == 0,
                f"{label}访问事件顺序非法",
            )
            _require(set(payload) == LOG_SUMMARY_HTTP_KEYS, f"{label}访问事件字段非法")
            method = payload.get("method")
            path = payload.get("path")
            status = payload.get("status")
            _require(
                isinstance(method, str) and method in ALLOWED_LOG_METHODS,
                f"{label}访问事件 method 非法",
            )
            _require(
                isinstance(path, str) and path in ALLOWED_LOG_PATHS,
                f"{label}访问事件 path 非法",
            )
            _require(
                isinstance(status, int)
                and not isinstance(status, bool)
                and status in ALLOWED_LOG_STATUSES,
                f"{label}访问事件 status 非法",
            )
            http_count += 1
            if method == "GET" and path == "/ready" and status == 200:
                ready_200 += 1
        elif event == "shutdown_signal":
            _require(startup_seen and stats is None, f"{label}SIGTERM 标记顺序非法")
            _require(payload == SIGTERM_SHUTDOWN_EVENT, f"{label}含非法 SIGTERM 标记")
            _require(markers == 0, f"{label}含重复 SIGTERM 标记")
            markers += 1
        elif event == "log_summary":
            _require(
                startup_seen and stats is None and index == len(lines) - 1,
                f"{label}统计行顺序非法",
            )
            _require(set(payload) == LOG_SUMMARY_STATS_KEYS, f"{label}统计字段非法")
            for count_key in (
                "total_lines",
                "json_lines",
                "redacted_other_lines",
                "access_events",
                "ready_200",
            ):
                value = payload.get(count_key)
                _require(
                    isinstance(value, int)
                    and not isinstance(value, bool)
                    and value >= 0,
                    f"{label}统计计数非法",
                )
            _require(payload.get("redacted_other_lines") == 0, f"{label}统计含非预期行")
            _require(payload.get("readiness_probe_observed") is True, f"{label}统计 readiness 非法")
            _require(payload.get("startup_observed") is True, f"{label}统计 startup 非法")
            observed = payload.get("sigterm_evidence_observed")
            _require(isinstance(observed, bool), f"{label}SIGTERM 证据统计非法")
            _require(observed == (markers > 0), f"{label}SIGTERM 证据统计与标记不一致")
            _require(payload.get("access_events") == http_count, f"{label}统计访问事件数不一致")
            _require(payload.get("ready_200") == ready_200, f"{label}统计 ready 数不一致")
            expected_total = 1 + http_count + markers
            _require(
                payload.get("total_lines") == expected_total
                and payload.get("json_lines") == expected_total,
                f"{label}统计总行数不一致",
            )
            stats = payload
        else:
            raise GateCheckError(f"{label}含未知事件类型")
    _require(startup_seen and stats is not None, f"{label}缺少启动或统计摘要")
    return markers


def _log_summary_marker_count(path: Path, label: str) -> int:
    """读取上传日志摘要并整份结构校验，返回固定 SIGTERM 标记数。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise GateCheckError(f"{label}不可读") from None
    return _validate_log_summary_text(text, label)


def verify_runtime(
    raw_dir: Path | str,
    pyproject: dict[str, Any],
    identity: dict[str, Any],
    *,
    fixture_corpus: Path | str,
    expected_reports: int,
    expected_memory: int,
    expected_memory_swap: int,
    expected_nano_cpus: int,
    expected_pids_limit: int,
    expected_stop_timeout: int,
    max_stop_seconds: int,
    expected_host_port: str,
    log_summary: Path | str,
) -> dict[str, Any]:
    """验证真实容器运行原始证据：用户、限制、只读挂载、API、健康检查与退出。"""
    base = Path(raw_dir)
    container = _first_inspect(_load_json(base / "container-inspect.json"), "container inspect")
    health = _load_json(base / "health.json")
    ready = _load_json(base / "ready.json")
    request = _load_json(base / "search-request.json")
    response = _load_json(base / "search-response.json")
    health_status = (base / "health-status.txt").read_text(encoding="utf-8").strip()
    exec_user = (base / "exec-user.txt").read_text(encoding="utf-8").strip()
    readonly_write = (base / "readonly-write-test.txt").read_text(encoding="utf-8").strip()
    mount_before = (base / "mount-before.sha256").read_text(encoding="utf-8").strip()
    mount_after = (base / "mount-after.sha256").read_text(encoding="utf-8").strip()
    stop_result = (base / "stop-result.txt").read_text(encoding="utf-8").split()
    try:
        prestop_state = (base / "prestop-state.txt").read_text(encoding="utf-8").strip()
    except OSError:
        raise GateCheckError("缺少停止前容器状态证据") from None

    _require(health_status == "healthy", "Docker HEALTHCHECK 未达到 healthy")
    _require(exec_user == "65532 65532", "容器运行时 UID/GID 不是 65532")
    _require(readonly_write == READONLY_PROBE_TOKEN, "只读挂载探针必须确认 errno=EROFS")
    _require(bool(mount_before), "缺少挂载前快照")
    _require(mount_before == mount_after, "宿主挂载数据在容器运行/停止后发生变化")
    _require(len(stop_result) == 2, "docker stop 结果必须为 stop_rc 与耗时两列")
    _require(all(token.lstrip("-").isdigit() for token in stop_result), "docker stop 结果含非整数")
    stop_rc, stop_elapsed = int(stop_result[0]), int(stop_result[1])
    _require(stop_rc == 0, "docker stop 命令返回非零")
    _require(0 <= stop_elapsed <= max_stop_seconds, f"docker stop 优雅退出耗时 {stop_elapsed}s 超过 {max_stop_seconds}s 上限")
    _require(stop_elapsed < expected_stop_timeout, "docker stop 耗时未低于 stop timeout")

    # 仅检查 stop 前 running 不足以排除竞态：容器可能在此后自行退出 0，而 Docker
    # 对已停止容器执行 stop 仍可能返回 0。必须同时证明 SIGTERM 处理分支在 stop
    # 前未执行、在 stop 后真实执行过，再接受退出码 0。
    _require(prestop_state == "running true", "docker stop 前容器未处于 running 状态")
    prestop_markers = _log_summary_marker_count(
        base / "log-summary-prestop.txt", "停止前日志摘要"
    )
    poststop_markers = _log_summary_marker_count(
        Path(log_summary), "停止后日志摘要"
    )
    _require(prestop_markers == 0, "停止前日志已出现 SIGTERM 处理标记")
    _require(poststop_markers == 1, "停止后日志缺少唯一的真实 SIGTERM 处理标记")

    config = container.get("Config") or {}
    host = container.get("HostConfig") or {}
    state = container.get("State") or {}
    _require(config.get("User") == EXPECTED_USER, "容器 Config.User 不一致")
    _require(host.get("Memory") == expected_memory, "内存限制不一致")
    _require(host.get("MemorySwap") == expected_memory_swap, "memory-swap 不一致")
    _require(host.get("NanoCpus") == expected_nano_cpus, "CPU 限制不一致")
    _require(host.get("PidsLimit") == expected_pids_limit, "PID 限制不一致")

    bindings = (host.get("PortBindings") or {}).get(EXPECTED_CONTAINER_PORT_KEY)
    _require(isinstance(bindings, list) and len(bindings) == 1, "缺少 8765/tcp 端口绑定")
    binding = bindings[0]
    _require(binding.get("HostIp") == "127.0.0.1", "端口未只绑定回环")
    _require(str(binding.get("HostPort")) == str(expected_host_port), "端口绑定与预期不一致")

    mounts = container.get("Mounts") or []
    data_mounts = [
        item
        for item in mounts
        if isinstance(item, dict) and item.get("Destination") == "/app/data"
    ]
    _require(len(data_mounts) == 1, "缺少 /app/data 挂载")
    mount = data_mounts[0]
    _require(mount.get("Type") == "bind", "数据挂载不是 bind mount")
    _require(mount.get("RW") is False, "/app/data 不是只读挂载")

    _require(state.get("Running") is False, "docker stop 后容器仍在运行")
    _require(state.get("Status") == "exited", "docker stop 后状态异常")
    exit_code = state.get("ExitCode")
    _require(isinstance(exit_code, int), "容器缺少整数 ExitCode")
    # serve 显式处理 SIGTERM 并正常关闭后以 0 退出；137 表示超时被 SIGKILL，143 表示未捕获 SIGTERM。
    _require(
        exit_code == EXPECTED_EXIT_CODE,
        "SIGTERM/stop 后退出码必须为 0（137=超时被 SIGKILL，143=未捕获 SIGTERM）",
    )

    project = pyproject["project"]
    _require(health.get("status") == "ok", "GET /health 状态不是 ok")
    _require(health.get("service") == EXPECTED_SERVICE, "GET /health service 不一致")
    _require(health.get("version") == project["version"], "GET /health version 与 pyproject 不一致")
    _require(health.get("reports") == expected_reports, "GET /health reports 与挂载夹具行数不一致")
    _require(health.get("retriever") == identity["retriever"], "GET /health retriever 不一致")
    _require(health.get("retrieval_version") == identity["version"], "GET /health retrieval_version 不一致")
    metadata = health.get("retrieval_config") or {}
    _require(isinstance(metadata, dict), "GET /health 缺少 retrieval_config")
    _require(metadata.get("name") == identity["retriever"], "retrieval_config.name 不一致")
    _require(metadata.get("version") == identity["version"], "retrieval_config.version 不一致")
    _require(metadata.get("sha256") == identity["retrieval_sha256"], "retrieval_config.sha256 不一致")
    _require(
        metadata.get("candidate_sha256") == identity["candidate_sha256"],
        "retrieval_config.candidate_sha256 不一致",
    )
    _require(metadata.get("holdout_used") is False, "retrieval_config.holdout_used 必须为 false")

    _require(ready.get("ready") is True, "GET /ready ready 不为 true")
    _require(ready.get("status") == "ready", "GET /ready status 不是 ready")
    _require(ready.get("reports") == expected_reports, "GET /ready reports 不一致")
    _require(ready.get("indexed_docs") == expected_reports, "GET /ready indexed_docs 不一致")
    _require(ready.get("retriever") == identity["retriever"], "GET /ready retriever 不一致")
    _require(ready.get("retrieval_version") == identity["version"], "GET /ready retrieval_version 不一致")

    request_title = request.get("title")
    request_body = request.get("body")
    cutoff = request.get("cutoff")
    top_k = request.get("top_k")
    _require(isinstance(request_title, str) and request_title, "合成搜索请求缺少 title")
    _require(isinstance(request_body, str), "合成搜索请求缺少 body")
    _require(isinstance(cutoff, str) and cutoff.endswith("Z"), "合成搜索请求缺少 UTC 显式 cutoff")
    _require(isinstance(top_k, int) and not isinstance(top_k, bool) and top_k > 0, "top_k 非法")
    _require(request.get("include_evidence") is False, "CI 搜索请求不应要求 evidence")

    _require(response.get("status") == "ok", "POST /search status 异常")
    _require(response.get("cutoff_utc") == cutoff, "POST /search cutoff_utc 与显式 cutoff 不一致")
    _require(response.get("retriever") == identity["retriever"], "POST /search retriever 不一致")
    _require(response.get("retrieval_version") == identity["version"], "POST /search retrieval_version 不一致")
    _require(response.get("retrieval_sha256") == identity["retrieval_sha256"], "POST /search sha256 不一致")
    _require(response.get("candidate_sha256") == identity["candidate_sha256"], "POST /search candidate 不一致")
    _require(response.get("top_k") == top_k, "POST /search top_k 不一致")
    _require("total_reports" not in response, "POST /search 不应返回 total_reports")
    results = response.get("results")
    _require(isinstance(results, list) and len(results) == top_k, "POST /search 结果数量与 top_k 不一致")
    for index, item in enumerate(results, start=1):
        _require(isinstance(item, dict), "POST /search 结果项必须是对象")
        _require(set(item) == {"rank", "id", "score"}, "POST /search 结果字段不符")
        _require(item["rank"] == index, "POST /search rank 不连续")
        _require(isinstance(item["id"], str), "POST /search id 必须是字符串")
        _require(isinstance(item["score"], (int, float)) and not isinstance(item["score"], bool), "score 非法")
    serialized = json.dumps(response, ensure_ascii=False)
    _require(request_title not in serialized, "POST /search 响应回显了请求标题")
    _require(request_body not in serialized, "POST /search 响应回显了请求正文")
    candidate_count = response.get("candidate_count")
    _require(
        isinstance(candidate_count, int) and not isinstance(candidate_count, bool),
        "POST /search candidate_count 必须是整数",
    )
    fixture_records = _load_fixture_records(fixture_corpus, expected_reports)
    cutoff_dt = _parse_utc_timestamp(cutoff, "合成搜索请求 cutoff")
    visible_ids = {record_id for record_id, created in fixture_records if created < cutoff_dt}
    _require(
        0 < len(visible_ids) < len(fixture_records),
        "固定合成夹具的 cutoff 未形成非空严格历史前缀",
    )
    _require(
        candidate_count == len(visible_ids),
        "POST /search candidate_count 与夹具 cutoff 前数量不一致",
    )
    returned_ids = [item["id"] for item in results]
    _require(len(set(returned_ids)) == len(returned_ids), "POST /search 返回了重复 ID")
    for result_id in returned_ids:
        # 固定诊断：非法 ID 原值不得进入控制台或可上传摘要。
        _require(result_id in visible_ids, "POST /search 返回了不在截止时刻前夹具集合中的 ID")

    snapshot_digest = hashlib.sha256(mount_before.encode("utf-8")).hexdigest()
    return {
        "container_id": container.get("Id"),
        "user": config.get("User"),
        "exec_uid_gid": exec_user,
        "limits": {
            "memory_bytes": host.get("Memory"),
            "memory_swap_bytes": host.get("MemorySwap"),
            "nano_cpus": host.get("NanoCpus"),
            "pids_limit": host.get("PidsLimit"),
        },
        "port": {
            "container_port": EXPECTED_CONTAINER_PORT_KEY,
            "host_ip": binding.get("HostIp"),
            "host_port": str(binding.get("HostPort")),
        },
        "mount": {
            "destination": "/app/data",
            "type": mount.get("Type"),
            "inspect_rw": mount.get("RW"),
            "read_only": True,
            "unchanged": True,
            "snapshot_sha256": snapshot_digest,
        },
        "health": {
            "docker_health": health_status,
            "reports": health.get("reports"),
            "retriever": health.get("retriever"),
            "retrieval_version": health.get("retrieval_version"),
            "retrieval_sha256": metadata.get("sha256"),
            "holdout_used": metadata.get("holdout_used"),
        },
        "ready": {
            "ready": ready.get("ready"),
            "indexed_docs": ready.get("indexed_docs"),
        },
        "search": {
            "status": response.get("status"),
            "cutoff_utc": response.get("cutoff_utc"),
            "candidate_count": candidate_count,
            "fixture_records": len(fixture_records),
            "fixture_candidates_before_cutoff": len(visible_ids),
            "returned_ids": returned_ids,
            "returned_ids_all_before_cutoff": True,
            "top_k": top_k,
            "result_count": len(results),
            "result_keys": ["id", "rank", "score"],
            "include_evidence": False,
        },
        "readonly_write_test": readonly_write,
        "stop": {
            "command_ok": True,
            "prestop_running": True,
            "sigterm_evidence": {
                "prestop_marker_observed": False,
                "poststop_marker_observed": True,
                "marker": "shutdown_signal:SIGTERM",
            },
            "elapsed_seconds": stop_elapsed,
            "max_seconds": max_stop_seconds,
            "stop_timeout_seconds": expected_stop_timeout,
            "exit_code": exit_code,
        },
    }


def summarize_logs(
    raw_text: str,
    request: dict[str, Any],
    *,
    require_sigterm_marker: bool = False,
    forbid_sigterm_marker: bool = False,
) -> tuple[str, dict[str, Any]]:
    """检查日志不含请求正文/标签/密钥，并生成只含固定 schema 的脱敏摘要。"""
    _require(
        not (require_sigterm_marker and forbid_sigterm_marker),
        "日志摘要不能同时要求出现和禁止 SIGTERM 标记",
    )
    title = request.get("title")
    body = request.get("body")
    _require(isinstance(title, str) and title, "日志摘要需要合成请求 title")
    _require(isinstance(body, str), "日志摘要需要合成请求 body")
    _require(title not in raw_text, "镜像日志泄露了请求标题")
    if body:
        _require(body not in raw_text, "镜像日志泄露了请求正文")
    for marker in SENSITIVE_LOG_MARKERS:
        _require(marker not in raw_text, f"镜像日志包含敏感标记：{marker!r}")

    startup: dict[str, Any] | None = None
    events: list[dict[str, Any]] = []
    shutdown_events: list[dict[str, Any]] = []
    other_lines = 0
    json_lines = 0
    total_lines = 0
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        total_lines += 1
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            other_lines += 1
            continue
        if not isinstance(payload, dict):
            other_lines += 1
            continue
        json_lines += 1
        if payload.get("event") == "http_request":
            _require(
                set(payload) == {"event", "method", "path", "status"},
                "访问日志字段不在固定白名单内",
            )
            method = payload.get("method")
            path = payload.get("path")
            status = payload.get("status")
            # 固定白名单校验，诊断消息不回显原始 method/path/status。
            _require(
                isinstance(method, str) and method in ALLOWED_LOG_METHODS,
                "访问日志 method 不在固定白名单内",
            )
            _require(
                isinstance(path, str) and path in ALLOWED_LOG_PATHS,
                "访问日志 path 不在固定模板内",
            )
            _require(
                isinstance(status, int)
                and not isinstance(status, bool)
                and status in ALLOWED_LOG_STATUSES,
                "访问日志 status 不在固定白名单内",
            )
            events.append(
                {"event": "http_request", "method": method, "path": path, "status": status}
            )
        elif payload.get("event") == "shutdown_signal":
            _require(payload == SIGTERM_SHUTDOWN_EVENT, "日志包含非法 SIGTERM 处理标记")
            _require(not shutdown_events, "日志包含重复 SIGTERM 处理标记")
            shutdown_events.append(dict(SIGTERM_SHUTDOWN_EVENT))
        elif payload.get("status") == "serving" and payload.get("service") == EXPECTED_SERVICE:
            # 启动横幅的身份字段（host/port/reports/retriever/retrieval_* /
            # retrieval_config.holdout_used 等）只在本地读取用于识别横幅，绝不复制到
            # 可上传摘要；身份验收由 verify_runtime 对 /health、/ready、/search 完成。
            raw_endpoints = payload.get("endpoints")
            _require(
                isinstance(raw_endpoints, list)
                and all(isinstance(item, str) for item in raw_endpoints),
                "日志启动横幅 endpoints 结构非法",
            )
            startup = {
                "event": "startup_summary",
                "status": "serving",
                "service": EXPECTED_SERVICE,
                "endpoint_count": len(raw_endpoints),
            }
        else:
            other_lines += 1
    _require(startup is not None, "日志摘要缺少 serve 启动横幅")
    _require(other_lines == 0, f"日志包含 {other_lines} 行非预期内容，已拒绝生成摘要")
    sigterm_observed = bool(shutdown_events)
    _require(
        not forbid_sigterm_marker or not sigterm_observed,
        "停止前日志已出现 SIGTERM 处理标记",
    )
    _require(
        not require_sigterm_marker or sigterm_observed,
        "停止后日志缺少真实 SIGTERM 处理标记",
    )

    def _count(method: str, path: str, status: int = 200) -> int:
        return sum(
            1
            for event in events
            if event["method"] == method and event["path"] == path and event["status"] == status
        )

    ready_200 = _count("GET", "/ready", 200)
    _require(_count("GET", "/health", 200) >= 1, "日志缺少 GET /health 200")
    _require(ready_200 >= 1, "日志缺少 GET /ready 200")
    _require(_count("POST", "/search", 200) >= 1, "日志缺少 POST /search 200")
    _require(ready_200 >= 2, "日志未见显式 /ready 与 Docker HEALTHCHECK 两次探测")
    stats = {
        "event": "log_summary",
        "total_lines": total_lines,
        "json_lines": json_lines,
        "redacted_other_lines": other_lines,
        "access_events": len(events),
        "ready_200": ready_200,
        "readiness_probe_observed": True,
        "startup_observed": True,
        "sigterm_evidence_observed": sigterm_observed,
    }
    lines = [
        json.dumps(startup, ensure_ascii=True, sort_keys=True),
        *(json.dumps(event, ensure_ascii=True, sort_keys=True) for event in events),
        *(json.dumps(event, ensure_ascii=True, sort_keys=True) for event in shutdown_events),
        json.dumps(stats, ensure_ascii=True, sort_keys=True),
    ]
    summary_text = "\n".join(lines) + "\n"
    _validate_log_summary_text(summary_text, "日志摘要")
    return summary_text, stats


def _write_output(text: str, output: Path | None) -> None:
    if output is not None:
        output.write_text(text, encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IssueLens Docker CI gate artifact checks")
    sub = parser.add_subparsers(dest="command", required=True)

    image_cmd = sub.add_parser("verify-image", help="校验镜像 Config/LABEL 与 Dockerfile 一致")
    image_cmd.add_argument("--inspect", type=Path, required=True)
    image_cmd.add_argument("--dockerfile", type=Path, required=True)
    image_cmd.add_argument("--pyproject", type=Path, required=True)
    image_cmd.add_argument("--output", type=Path, default=None)

    runtime_cmd = sub.add_parser("verify-runtime", help="校验容器运行/接口/退出原始证据")
    runtime_cmd.add_argument("--raw-dir", type=Path, required=True)
    runtime_cmd.add_argument("--pyproject", type=Path, required=True)
    runtime_cmd.add_argument("--fixture-corpus", type=Path, required=True)
    runtime_cmd.add_argument("--expected-reports", type=int, required=True)
    runtime_cmd.add_argument("--expected-memory", type=int, required=True)
    runtime_cmd.add_argument("--expected-memory-swap", type=int, required=True)
    runtime_cmd.add_argument("--expected-nano-cpus", type=int, required=True)
    runtime_cmd.add_argument("--expected-pids-limit", type=int, required=True)
    runtime_cmd.add_argument("--expected-stop-timeout", type=int, required=True)
    runtime_cmd.add_argument("--max-stop-seconds", type=int, required=True)
    runtime_cmd.add_argument("--expected-host-port", required=True)
    runtime_cmd.add_argument("--log-summary", type=Path, required=True)
    runtime_cmd.add_argument("--output", type=Path, default=None)

    logs_cmd = sub.add_parser("summarize-logs", help="校验日志隐私并写入脱敏摘要")
    logs_cmd.add_argument("--raw", type=Path, required=True)
    logs_cmd.add_argument("--request", type=Path, required=True)
    logs_cmd.add_argument("--output", type=Path, required=True)
    marker_group = logs_cmd.add_mutually_exclusive_group()
    marker_group.add_argument(
        "--require-sigterm-marker",
        action="store_true",
        help="要求日志中出现固定真实 SIGTERM 处理标记（停止后检查）",
    )
    marker_group.add_argument(
        "--forbid-sigterm-marker",
        action="store_true",
        help="要求日志中尚未出现 SIGTERM 处理标记（停止前检查）",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "verify-image":
            from issuelens import api

            pyproject = tomllib.loads(args.pyproject.read_text(encoding="utf-8"))
            identity = api.retrieval_identity("stage2")
            summary = verify_image(
                _load_json(args.inspect),
                args.dockerfile.read_text(encoding="utf-8"),
                pyproject,
                identity,
            )
            text = json.dumps(summary, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
            _write_output(text, args.output)
            print(json.dumps({
                "status": "ok",
                "check": "image",
                "image_id": summary["image_id"],
                "base_image": summary["base_image"],
                "user": summary["user"],
                "healthcheck": "present",
            }, ensure_ascii=True, sort_keys=True))
        elif args.command == "verify-runtime":
            from issuelens import api

            pyproject = tomllib.loads(args.pyproject.read_text(encoding="utf-8"))
            identity = api.retrieval_identity("stage2")
            summary = verify_runtime(
                args.raw_dir,
                pyproject,
                identity,
                fixture_corpus=args.fixture_corpus,
                expected_reports=args.expected_reports,
                expected_memory=args.expected_memory,
                expected_memory_swap=args.expected_memory_swap,
                expected_nano_cpus=args.expected_nano_cpus,
                expected_pids_limit=args.expected_pids_limit,
                expected_stop_timeout=args.expected_stop_timeout,
                max_stop_seconds=args.max_stop_seconds,
                expected_host_port=args.expected_host_port,
                log_summary=args.log_summary,
            )
            text = json.dumps(summary, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
            _write_output(text, args.output)
            print(json.dumps({
                "status": "ok",
                "check": "runtime",
                "exit_code": summary["stop"]["exit_code"],
                "stop_elapsed_seconds": summary["stop"]["elapsed_seconds"],
                "candidate_count": summary["search"]["candidate_count"],
                "fixture_candidates_before_cutoff": summary["search"]["fixture_candidates_before_cutoff"],
                "returned_ids_all_before_cutoff": summary["search"]["returned_ids_all_before_cutoff"],
                "readonly_probe": summary["readonly_write_test"],
                "mount_unchanged": summary["mount"]["unchanged"],
                "prestop_running": summary["stop"]["prestop_running"],
                "sigterm_evidence": summary["stop"]["sigterm_evidence"],
            }, ensure_ascii=True, sort_keys=True))
        elif args.command == "summarize-logs":
            raw_text = args.raw.read_text(encoding="utf-8", errors="replace")
            request = _load_json(args.request)
            summary, stats = summarize_logs(
                raw_text,
                request,
                require_sigterm_marker=args.require_sigterm_marker,
                forbid_sigterm_marker=args.forbid_sigterm_marker,
            )
            _write_output(summary, args.output)
            print(json.dumps(stats, ensure_ascii=False, sort_keys=True))
        else:
            raise GateCheckError(f"未知子命令：{args.command}")
    except (GateCheckError, OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"Docker gate check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
