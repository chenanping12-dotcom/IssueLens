#!/usr/bin/env bash
# IssueLens Linux CI 真实 Docker 镜像构建/运行门禁。
# 仅使用合成夹具 benchmarks/corpus.jsonl（挂载到 /app/data 只读），不读取或哈希
# 仓库私有数据/真实留出集。控制台与上传产物只包含白名单压缩摘要；原始 HTTP/
# inspect/容器日志仅写入临时目录并在退出时删除。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

IMAGE="issuelens:ci"
CONTAINER="issuelens-ci-gate-${GITHUB_RUN_ID:-local}-$$-${RANDOM}"
PORT="8765"
MEMORY="512m"
MEMORY_BYTES="536870912"
CPUS="1"
NANO_CPUS="1000000000"
PIDS_LIMIT="128"
STOP_TIMEOUT="10"
STOP_MAX_SECONDS="5"
HEALTH_WAIT="300"
ARTIFACT_DIR="${ISSUELENS_CI_ARTIFACT_DIR:-docker-gate-artifacts}"
HOST_DIR=""
WORK_DIR=""
STAGE="preflight"
FAIL_REASON="command_failed"
CONTAINER_ATTEMPTED="0"

write_gate_status() {
  local rc="$1"
  local status="failed"
  local reason="$FAIL_REASON"
  local stage="$STAGE"
  if [ "$rc" -eq 0 ]; then
    status="succeeded"
    reason="ok"
    stage="done"
  fi
  mkdir -p "$ARTIFACT_DIR" 2>/dev/null || return 0
  python - "$ARTIFACT_DIR/gate-status.json" "$status" "$stage" "$reason" "$rc" <<'PY' 2>/dev/null || true
import json
import sys

path, status, stage, reason, rc = sys.argv[1:6]
payload = {
    "status": status,
    "stage": stage,
    "reason": reason,
    "exit_code": int(rc),
}
with open(path, "w", encoding="utf-8", newline="\n") as handle:
    handle.write(json.dumps(payload, ensure_ascii=True, sort_keys=True) + "\n")
PY
}

cleanup() {
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: Docker gate failed (stage=$STAGE exit_code=$rc reason=$FAIL_REASON); raw diagnostics were not printed or uploaded." >&2
  fi
  write_gate_status "$rc"
  if [ "$CONTAINER_ATTEMPTED" = "1" ]; then
    # docker run 可能在创建容器后于启动阶段失败；按本次唯一名称检查并删除。
    if docker container inspect "$CONTAINER" >/dev/null 2>&1; then
      docker rm --force "$CONTAINER" >/dev/null 2>&1 || true
    fi
  fi
  if [ -n "$HOST_DIR" ]; then
    rm -rf "$HOST_DIR" 2>/dev/null || true
  fi
  exit "$rc"
}
trap cleanup EXIT

fail() {
  FAIL_REASON="$1"
  shift
  echo "ERROR: $*" >&2
  exit 1
}

if ! command -v docker >/dev/null 2>&1; then
  fail "docker_missing" "docker CLI not found; a real Linux Docker runner is required."
fi
if ! docker info >/dev/null 2>&1; then
  fail "docker_unavailable" "Docker daemon is not reachable; a real Linux Docker runner is required."
fi
if ! command -v curl >/dev/null 2>&1; then
  fail "curl_missing" "curl is required for HTTP gate checks."
fi
if ! command -v python >/dev/null 2>&1; then
  fail "python_missing" "python is required for gate verification."
fi

STAGE="fixture"
FAIL_REASON="command_failed"
mkdir -p "$ARTIFACT_DIR"
HOST_DIR="$(mktemp -d "${TMPDIR:-/tmp}/issuelens-docker-gate.XXXXXX")"
WORK_DIR="$HOST_DIR/work"
MOUNT_DIR="$HOST_DIR/data"
PRESTOP_LOG="$WORK_DIR/container-prestop.log"
POSTSTOP_LOG="$WORK_DIR/container-poststop.log"
mkdir -p "$WORK_DIR" "$MOUNT_DIR/processed"
cp benchmarks/corpus.jsonl "$MOUNT_DIR/processed/reports.jsonl"
# 容器以 UID/GID 65532 运行；Linux bind mount 需允许该 UID 遍历与只读打开。
chmod 755 "$HOST_DIR" "$MOUNT_DIR" "$MOUNT_DIR/processed"
chmod 644 "$MOUNT_DIR/processed/reports.jsonl"
EXPECTED_REPORTS="$(wc -l < "$MOUNT_DIR/processed/reports.jsonl" | tr -d '[:space:]')"

snapshot_mount() {
  (
    cd "$MOUNT_DIR"
    find . -type f -print0 | sort -z | xargs -0 sha256sum
    find . -printf '%y %P %m %s\n' | sort
  )
}

SNAPSHOT_BEFORE="$(snapshot_mount)"
printf '%s\n' "$SNAPSHOT_BEFORE" > "$WORK_DIR/mount-before.sha256"

STAGE="build"
FAIL_REASON="build_failed"
echo "==> docker build $IMAGE"
docker build --pull --tag "$IMAGE" . > "$WORK_DIR/build.log" 2>&1
FAIL_REASON="image_inspect_failed"
docker image inspect "$IMAGE" > "$WORK_DIR/image-inspect.json" 2>"$WORK_DIR/inspect-image.log"
FAIL_REASON="image_config_invalid"
python scripts/docker_gate_check.py verify-image \
  --inspect "$WORK_DIR/image-inspect.json" \
  --dockerfile Dockerfile \
  --pyproject pyproject.toml \
  --output "$ARTIFACT_DIR/image-summary.json"

STAGE="run"
FAIL_REASON="run_failed"
echo "==> docker run (memory=$MEMORY cpus=$CPUS pids=$PIDS_LIMIT, ro mount /app/data)"
CONTAINER_ATTEMPTED="1"
if ! docker run --detach \
  --name "$CONTAINER" \
  --publish "127.0.0.1:${PORT}:8765" \
  --volume "$MOUNT_DIR:/app/data:ro" \
  --memory "$MEMORY" \
  --memory-swap "$MEMORY" \
  --cpus "$CPUS" \
  --pids-limit "$PIDS_LIMIT" \
  --cap-drop ALL \
  --security-opt no-new-privileges:true \
  "$IMAGE" > "$WORK_DIR/run.log" 2>&1; then
  fail "run_failed" "docker run failed; this run's container, if created, was cleaned up without printing raw logs."
fi

STAGE="healthcheck"
FAIL_REASON="healthcheck_failed"
echo "==> waiting for Docker HEALTHCHECK healthy (timeout ${HEALTH_WAIT}s)"
deadline=$((SECONDS + HEALTH_WAIT))
while true; do
  state="$(docker inspect --format '{{.State.Status}}' "$CONTAINER" 2>"$WORK_DIR/inspect-state.log")"
  if [ "$state" = "exited" ] || [ "$state" = "dead" ]; then
    fail "container_exited_before_healthy" "container exited before becoming healthy (state=$state)."
  fi
  health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER" 2>"$WORK_DIR/inspect-health.log")"
  case "$health" in
    healthy)
      break
      ;;
    unhealthy)
      fail "container_unhealthy" "container became unhealthy."
      ;;
    none)
      fail "healthcheck_missing" "container has no Docker HEALTHCHECK."
      ;;
  esac
  if [ "$SECONDS" -ge "$deadline" ]; then
    fail "healthcheck_timeout" "timed out waiting for Docker HEALTHCHECK healthy (last=$health)."
  fi
  sleep 2
done
printf '%s\n' "$health" > "$WORK_DIR/health-status.txt"

STAGE="identity"
FAIL_REASON="identity_check_failed"
echo "==> checking non-root UID/GID 65532"
UID_OUT="$(docker exec "$CONTAINER" id -u 2>"$WORK_DIR/exec-uid.log")"
GID_OUT="$(docker exec "$CONTAINER" id -g 2>"$WORK_DIR/exec-gid.log")"
printf '%s %s\n' "$UID_OUT" "$GID_OUT" > "$WORK_DIR/exec-user.txt"
if [ "$UID_OUT" != "65532" ] || [ "$GID_OUT" != "65532" ]; then
  fail "non_root_identity_invalid" "container process UID/GID is not 65532:65532."
fi

STAGE="readonly_probe"
FAIL_REASON="readonly_probe_failed"
echo "==> checking /app/data read-only mount (inspect RW=false + in-container errno.EROFS)"
RO_OUT=""
RO_RC=0
if RO_OUT="$(docker exec "$CONTAINER" python -c '
import errno
import sys

try:
    with open("/app/data/processed/.ci-write-test", "wb") as handle:
        handle.write(b"x")
except OSError as exc:
    if exc.errno == errno.EROFS:
        print("EROFS")
        sys.exit(0)
    print("NON_EROFS")
    sys.exit(2)
print("WRITE_SUCCEEDED")
sys.exit(3)
' 2>"$WORK_DIR/readonly-probe.log")"; then
  RO_RC=0
else
  RO_RC=$?
fi
if [ "$RO_RC" -ne 0 ] || [ "$RO_OUT" != "EROFS" ]; then
  if [ "$RO_RC" -eq 0 ] && [ "$RO_OUT" = "WRITE_SUCCEEDED" ]; then
    fail "readonly_probe_failed" "container write probe unexpectedly succeeded; /app/data is not read-only."
  fi
  fail "readonly_probe_failed" "in-container write probe did not confirm errno.EROFS (exec_rc=$RO_RC); permission errors, other errno and docker exec failures are rejected."
fi
printf '%s\n' "$RO_OUT" > "$WORK_DIR/readonly-write-test.txt"

STAGE="api"
FAIL_REASON="http_check_failed"
echo "==> checking /health, /ready, POST /search (synthetic input + explicit cutoff)"
BASE_URL="http://127.0.0.1:${PORT}"
curl --silent --show-error --fail --max-time 10 "$BASE_URL/health" -o "$WORK_DIR/health.json" 2>"$WORK_DIR/curl-health.log"
curl --silent --show-error --fail --max-time 10 "$BASE_URL/ready" -o "$WORK_DIR/ready.json" 2>"$WORK_DIR/curl-ready.log"
cat > "$WORK_DIR/search-request.json" <<'JSON'
{
  "title": "SYNTHETIC_CI_SMOKE_TITLE_2026: browser tabs disappear after restart",
  "body": "SYNTHETIC_CI_SMOKE_BODY_2026: synthetic CI smoke-test text only, no real report text. Pinned tabs are lost after the browser is restarted.",
  "cutoff": "2021-05-02T00:00:00Z",
  "top_k": 3,
  "include_evidence": false
}
JSON
curl --silent --show-error --fail --max-time 10 \
  -H 'Content-Type: application/json' \
  --data-binary @"$WORK_DIR/search-request.json" \
  "$BASE_URL/search" -o "$WORK_DIR/search-response.json" 2>"$WORK_DIR/curl-search.log"

STAGE="logs_prestop"
FAIL_REASON="prestop_log_check_failed"
echo "==> checking pre-stop logs: sanitized schema, no SIGTERM marker yet"
docker logs "$CONTAINER" > "$PRESTOP_LOG" 2>&1
python scripts/docker_gate_check.py summarize-logs \
  --raw "$PRESTOP_LOG" \
  --request "$WORK_DIR/search-request.json" \
  --forbid-sigterm-marker \
  --output "$WORK_DIR/log-summary-prestop.txt"

STAGE="prestop"
FAIL_REASON="container_not_running_before_stop"
echo "==> verifying container is running immediately before docker stop"
PRE_STATUS="$(docker inspect --format '{{.State.Status}}' "$CONTAINER" 2>"$WORK_DIR/inspect-prestop-status.log")"
PRE_RUNNING="$(docker inspect --format '{{.State.Running}}' "$CONTAINER" 2>"$WORK_DIR/inspect-prestop-running.log")"
printf '%s %s\n' "$PRE_STATUS" "$PRE_RUNNING" > "$WORK_DIR/prestop-state.txt"
if [ "$PRE_STATUS" != "running" ] || [ "$PRE_RUNNING" != "true" ]; then
  fail "container_not_running_before_stop" "container must be running immediately before docker stop."
fi

STAGE="stop"
FAIL_REASON="docker_stop_failed"
echo "==> docker stop (SIGTERM, timeout ${STOP_TIMEOUT}s; require exit 0 and graceful stop <= ${STOP_MAX_SECONDS}s)"
STOP_BEGIN=$SECONDS
set +e
docker stop --time "$STOP_TIMEOUT" "$CONTAINER" >/dev/null 2>"$WORK_DIR/stop.log"
STOP_RC=$?
set -e
STOP_ELAPSED=$((SECONDS - STOP_BEGIN))
printf '%s %s\n' "$STOP_RC" "$STOP_ELAPSED" > "$WORK_DIR/stop-result.txt"

STAGE="logs_poststop"
FAIL_REASON="stop_sigterm_evidence_failed"
echo "==> checking post-stop logs for real SIGTERM marker and sanitized summary"
docker logs "$CONTAINER" > "$POSTSTOP_LOG" 2>&1
python scripts/docker_gate_check.py summarize-logs \
  --raw "$POSTSTOP_LOG" \
  --request "$WORK_DIR/search-request.json" \
  --require-sigterm-marker \
  --output "$ARTIFACT_DIR/log-summary.txt"

STAGE="verify"
FAIL_REASON="runtime_verification_failed"
SNAPSHOT_AFTER="$(snapshot_mount)"
printf '%s\n' "$SNAPSHOT_AFTER" > "$WORK_DIR/mount-after.sha256"
docker inspect "$CONTAINER" > "$WORK_DIR/container-inspect.json" 2>"$WORK_DIR/inspect-container.log"
python scripts/docker_gate_check.py verify-runtime \
  --raw-dir "$WORK_DIR" \
  --pyproject pyproject.toml \
  --fixture-corpus benchmarks/corpus.jsonl \
  --expected-reports "$EXPECTED_REPORTS" \
  --expected-memory "$MEMORY_BYTES" \
  --expected-memory-swap "$MEMORY_BYTES" \
  --expected-nano-cpus "$NANO_CPUS" \
  --expected-pids-limit "$PIDS_LIMIT" \
  --expected-stop-timeout "$STOP_TIMEOUT" \
  --max-stop-seconds "$STOP_MAX_SECONDS" \
  --expected-host-port "$PORT" \
  --log-summary "$ARTIFACT_DIR/log-summary.txt" \
  --output "$ARTIFACT_DIR/runtime-summary.json"

echo "==> Docker gate passed; sanitized summaries in $ARTIFACT_DIR"
