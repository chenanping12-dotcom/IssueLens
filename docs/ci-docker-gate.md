# Linux CI 真实 Docker 构建/运行门禁

验证日期：2026-12-23。目标：在 GitHub Actions 的 Linux hosted runner 上对
IssueLens 镜像执行**真实** `docker build`、启动容器、等待 Docker `HEALTHCHECK`
达到 `healthy`，并检查 API、非 root 用户、只读挂载、资源限制、SIGTERM/stop 退出与
宿主挂载数据不变；只使用合成夹具，不读取或哈希真实 holdout。

## 1. 当前状态（先说结论）

- **已完成实现**：最小 GitHub Actions workflow、真实 Docker 门禁脚本、产物校验器、
  单元测试与文档均已加入仓库；`serve` 正常启动路径已显式处理 `SIGTERM` 并优雅退出。
- **真实 GitHub Linux runner 已通过（2026-12-23）**：owner 授权后已创建公开仓库
  [`chenanping12-dotcom/IssueLens`](https://github.com/chenanping12-dotcom/IssueLens)，
  初始提交 `27a77ca730d1d863b8bd3d55bfaf18f13a48c4b8` 自动触发的
  [`docker-gate` run 51308251376](https://github.com/chenanping12-dotcom/IssueLens/actions/runs/51308251376)
  全部步骤成功（job 约 1m8s）。真实 `docker build --pull`、容器启动/HEALTHCHECK/UID/只读
  探针/API/真实 `docker stop` 与停止前后日志标记均通过，镜像 ID、容器 ID、摘要与
  artifact digest 见第 6.1 节。
- **本机无 Docker/Linux runner**：`Get-Command docker,podman,nerdctl` 无结果，
  `wsl.exe -l -v` 明确提示没有已安装的 Linux 发行版（既有详细探测见
  [docker-verification.md](docker-verification.md)），因此未在本机执行真实
  `docker build`/`docker run`。
- **已完成替代验证**：workflow 静态契约测试、Dockerfile/.dockerignore/标签/healthcheck/CMD
  一致性校验、门禁校验器单元测试、完整 `check_retrieval` 测试；补充了 `serve` 收到
  `SIGTERM` 后退出码 0 的进程级回归、只读探针 `errno.EROFS` 判定、固定合成夹具候选数与
  返回 ID 截止时刻校验、`docker run` 启动失败清理与产物白名单回归；本轮新增 stop 前
  `running` 核验与真实信号处理标记的停止前缺席/停止后出现校验（`serve` 的 `SIGTERM`
  处理器写入固定无输入标记，校验器同时核对 pre/post 摘要与统计），覆盖容器提前自行退出
  0、未收到 `SIGTERM`、标记预先存在和真实信号正常路径；日志摘要仅允许固定结构 schema 与
  `method/path/status` 白名单，启动横幅只输出固定 `status/service/endpoint_count`，不复制
  `host/port/reports/retriever/retrieval_version/retrieval_sha256/retrieval_config.holdout_used`
  等任意原值（含嵌套子树）或原始键名；整份上传摘要按结构白名单复核，非法搜索 ID 与日志原始
  `method/path/status` 不再回显到控制台或可上传摘要。另在本机 Git Bash 以**假 Docker/curl**
  运行 `scripts/docker_gate.sh` 的 normal/early_exit/no_sigterm/preexisting_marker 场景（仅验证
  脚本编排与校验逻辑，**不是**真实 Docker 证据）。
- **真实与替代证据分开记录**：第 6.1 节来自真实 GitHub hosted Linux runner 的
  `docker-gate-evidence` artifact 与 job log；第 6.2 节是此前本机 Windows 无 Docker 时的
  替代验证（含 Bash 假 Docker/curl 模拟），明确标注不是真实容器证据。

## 2. 新增/修改文件

| 文件 | 作用 |
| --- | --- |
| `.github/workflows/docker-gate.yml` | push / pull_request / workflow_dispatch 触发；compile → test → check_retrieval → 真实 Docker gate；仅上传白名单摘要 artifact |
| `issuelens/__main__.py` | `serve` 主线程安装 `SIGTERM` 处理器，信号处理分支用 `os.write` 向 stderr 写入固定无输入标记 `{"event":"shutdown_signal","signal":"SIGTERM"}`，再通过异常中断 `serve_forever` 后在 `finally` 关闭监听并以 0 退出；不在服务线程调用会自锁的 `shutdown()` |
| `scripts/docker_gate.sh` | Linux 上执行真实 `docker build` / `docker run` / health 等待 / 端点检查 / UID / `errno.EROFS` 只读探针 / stop 前 `State.Status=running` 与 `State.Running=true` 核验 / 停止前日志无 SIGTERM 标记 / `docker stop` 时限 / 停止后日志恰有一次 SIGTERM 标记 / 宿主快照对比；原始日志与 inspect 仅写临时目录，产物只写白名单摘要，失败也清理本次容器 |
| `scripts/docker_gate_check.py` | 校验镜像 inspect、容器运行原始证据、固定合成夹具 cutoff 候选数/返回 ID、stop 前 running 状态与 stop 前后日志摘要的固定 SIGTERM 标记、退出码 0 与 stop 时限、日志摘要；启动摘要只构造固定状态/计数，整份上传摘要按固定结构白名单复核，`method/path/status` 严格白名单且诊断固定不回显原值；只生成白名单摘要 |
| `tests/test_docker_ci.py` | Dockerfile/workflow/脚本静态契约、校验器正反例、夹具候选/ID、stop 证据（提前退出 0/无 SIGTERM/正常信号/标记重复或非法）、日志白名单与原值不泄露 CLI 回归、启动横幅嵌套 host/retriever/holdout_used 不进入摘要的三处回归与正常摘要结构检查、产物白名单、Linux 失败清理与 Bash 假 Docker/curl 四场景回归 |
| `Dockerfile` | 基础镜像由浮动 tag 改为锁定 OCI index digest，其余 labels/CMD/HEALTHCHECK 未改 |
| `.dockerignore` / `.gitignore` | 排除 `data/`、`reports/`、`.github/`、`docker-gate-artifacts/`、`.env*`、密钥/令牌/日志/临时文件与构建缓存；保留包内合成夹具 |
| `tests/test_api.py` | `.dockerignore` 用例补充 `.github` 与 CI 产物目录排除断言；新增 `serve` `SIGTERM` 处理器固定标记、退出码 0 与无信号（`SIGINT`）不产生标记的进程级回归 |
| `README.md` / `docs/triage-api.md` / `docs/docker-verification.md` | 指向本文并更新验证状态 |

## 3. CI workflow 与执行步骤

`.github/workflows/docker-gate.yml` 在 `push`、`pull_request`、`workflow_dispatch`
上运行，`permissions: contents: read`，`runs-on: ubuntu-latest`，`timeout-minutes: 20`：

1. `actions/checkout@v4`
2. `actions/setup-python@v5`（Python `3.13`，与 Dockerfile 基础镜像一致）
3. 安装构建工具 `setuptools>=68`（仅用于 `test_install_smoke` 的离线 wheel 构建，
   项目运行依赖仍为 `[]`）
4. `python -m compileall -q issuelens tests scripts`
5. `python -m unittest discover -s tests -v`
6. `python -m scripts.check_retrieval`
7. `bash scripts/docker_gate.sh`（真实 build/runtime gate，见下节）
8. `actions/upload-artifact@v4`：`if: always()` 上传 `docker-gate-artifacts/`（仅脚本写入的
   4 个白名单摘要，原始日志/HTTP/inspect 不入 artifact），保留 7 天。

`scripts/docker_gate.sh` 只使用仓库合成夹具 `benchmarks/corpus.jsonl`：复制到临时宿主
目录的 `data/processed/reports.jsonl`，以只读 bind mount 挂到容器 `/app/data`。
不访问 `data/private`、`data/processed`、`benchmarks/suite.jsonl` 或任何标签/留出数据。

## 4. 真实 Docker gate 的检查项与资源限制

| 项目 | 实际配置/检查 |
| --- | --- |
| 镜像构建 | `docker build --pull --tag issuelens:ci .`；校验镜像 `Config` 的 User/Cmd/WorkingDir/ExposedPorts/Healthcheck/Labels 与 Dockerfile、`pyproject.toml`、`api.retrieval_identity("stage2")` 一致 |
| 启动 | `docker run --detach --name issuelens-ci-gate-<run>-<pid>-<random>`，发布 `127.0.0.1:8765:8765`（仅回环）；创建前登记本次尝试，启动失败也按唯一名称 `docker container inspect` + `docker rm --force` 清理 |
| 挂载 | `--volume <临时夹具目录>:/app/data:ro`；容器内 Python 探针必须捕获 `OSError.errno == errno.EROFS` 才通过，权限错误、其他 errno、写入成功或 `docker exec` 失败均拒绝；同时保留从 `container inspect` 验证 `Mounts[].RW is False`；stop 前后计算宿主挂载目录文件 SHA-256/权限/大小快照并要求完全一致 |
| 非 root | 镜像 `USER 65532:65532`；`docker exec ... id -u` 与 `id -g` 均必须为 `65532` |
| 内存 | `--memory=512m --memory-swap=512m`（512 MiB，禁 swap） |
| CPU | `--cpus=1`（NanoCpus `1000000000`） |
| PID | `--pids-limit=128` |
| 安全加固 | `--cap-drop ALL --security-opt no-new-privileges:true` |
| Docker HEALTHCHECK | 不覆盖镜像健康检查配置；轮询 `docker inspect --format '{{.State.Health.Status}}'`，最多等 300 秒，要求 `healthy`（`unhealthy`/`none`/提前退出均失败） |
| 端点 | `GET /health`（HTTP 200、`status=ok`、`reports=34`、检索身份一致）；`GET /ready`（`ready=true`、`indexed_docs=34`）；`POST /search` 合成安全输入 + 显式 UTC `cutoff=2021-05-02T00:00:00Z`、`top_k=3`、`include_evidence=false` |
| 搜索契约 | 返回 `status=ok`、`cutoff_utc` 与请求精确一致；校验器读取固定合成夹具 `benchmarks/corpus.jsonl`（34 行），按解析后的 UTC 时间计算 `created_utc < cutoff` 的候选集（26 条），要求 `candidate_count=26` 且每条返回 ID 均属于该截止时刻前集合（未来/同刻/未知 ID 或重复 ID 均拒绝）；非法返回 ID 仅输出固定错误消息，不回显该 ID 原值；结果 3 条且每项字段严格为 `rank/id/score`、无 `total_reports`/`evidence`、响应不回显合成标题/正文 |
| 停止前与停止后证据 | `docker stop` 前核验容器 `State.Status=running` 且 `State.Running=true`；停止前 `docker logs` 经 `summarize-logs --forbid-sigterm-marker` 校验必须**尚无** SIGTERM 标记；`docker stop --time 10` 后再次 `docker logs`，经 `--require-sigterm-marker` 校验**恰有一次**固定标记 `{"event":"shutdown_signal","signal":"SIGTERM"}`。标记仅由真实 `serve` 的 `SIGTERM` 处理分支以 `os.write(2, ...)` 写入（固定、无输入），普通退出/提前自行退出 0/未收到信号不会产生。`docker stop` 必须返回 0、在 `<=5` 秒且 `<10` 秒超时上限内停止、状态 `exited`、`Running=false`、`ExitCode=0`；**137**（超时被 SIGKILL）和 **143**（未捕获 SIGTERM）均拒绝。校验器还会复核 `prestop-state.txt == "running true"`、停止前摘要无标记且统计为 false、停止后摘要恰有一个标记且统计为 true |
| 日志 | 停止前、停止后分别将 `docker logs` 原始输出只保存在临时目录；校验不含合成标题/正文、`direct_target_ids`/`related_ids`/`leaks`/`Authorization:`/`Bearer `/`PRIVATE KEY`。访问事件必须字段严格为 `event/method/path/status`，`method` 仅 `GET/POST`、`path` 仅固定模板、`status` 仅 `200`；诊断消息固定，不回显非法 method/path/status。最终只把启动横幅固定 `status=serving`/`service=issuelens-query`/`endpoint_count` + 固定 schema 访问事件 + 固定 SIGTERM 标记 + 固定统计写入 `docker-gate-artifacts/log-summary.txt`；启动横幅的 `host/port/reports/retriever/retrieval_version/retrieval_sha256/retrieval_config.holdout_used` 等原值、任意嵌套子树和键名不会复制到摘要。整份摘要（启动、访问事件、标记、统计的顺序、字段、类型与计数一致性）按固定结构白名单复核；并验证显式 `/ready` 与 Docker HEALTHCHECK 共至少两次 `GET /ready 200` |
| 证据 artifact | 白名单压缩摘要仅 4 个：`gate-status.json`（成功/失败阶段、原因码、退出码）、`image-summary.json`、`log-summary.txt`、`runtime-summary.json`。原始日志、HTTP 响应、inspect JSON、挂载快照、UID/探针/stop 原始文件只写入临时 `WORK_DIR`，校验后随临时目录删除，**不上传**；失败时控制台只打印阶段/原因码/退出码，不打印原始日志、HTTP 或 inspect |

退出行为依据 Docker 官方文档：[`docker container stop`](https://docs.docker.com/reference/cli/docker/container/stop/)
说明默认先向容器主进程发送 `SIGTERM`，宽限期结束后发送 `SIGKILL`；Linux 容器默认宽限期为
10 秒；[`docker container run`](https://docs.docker.com/reference/cli/docker/container/run/)
提供 `--init` 用于注入转发信号的 init，而本实现直接让正常启动的 `serve` 显式处理
`SIGTERM`（无需给 smoke 或用户命令额外加 `--init`），从而覆盖 Dockerfile 默认 CMD 的
运行方式。Linux 上 PID 1 会忽略未安装处理器的信号，因此若服务不显式处理 `SIGTERM`，
`docker stop` 只能等到宽限期后由 `SIGKILL` 终止（退出码 137）；门禁拒绝该结果。

停止判定不能只检查“stop 前 running + stop 返回 0 + ExitCode=0”：Docker 对已停止容器执行
`docker stop` 仍可能返回 0，若容器在检查后自行退出 0，仅靠前置 running 会产生竞态误判。
因此门禁要求停止前日志**没有** SIGTERM 处理标记、停止后日志**恰有**一次由真实 `serve`
信号处理分支写入的固定无输入标记，并由校验器同时复核停止前状态文件、两份日志摘要的
标记数/统计、stop 返回码与耗时；提前退出 0、未收到 SIGTERM、停止前已出现标记都会被拒绝。

说明：512 MiB 限制仅用于 34 条合成夹具的 CI 冒烟；完整 24,758 条快照的 Stage 2
启动实测约需 630 MiB 工作集、38.6 秒（Windows 替代运行，见
[docker-verification.md](docker-verification.md)），生产运行应另设至少 1 GiB 内存余量，
不能直接照搬 CI 的 512 MiB。服务正常启动路径已在 `issuelens/__main__.py` 中显式处理
`SIGTERM` 并优雅关闭，Linux 容器收到 `docker stop` 的 `SIGTERM` 后预期以 **0** 退出；
校验器只接受 0，并拒绝 137（SIGKILL/超时）与 143（未捕获 SIGTERM）。本地已用子进程
`signal.raise_signal(signal.SIGTERM)` 回归验证退出码 0 与固定标记只出现一次，
`SIGINT` 路径不产生该标记；真实容器内 `docker stop` 证据仍需 runner 补录。该实现不在
`serve_forever` 所在线程调用 `server.shutdown()`，而是由主线程信号处理器抛出异常中断
循环后在 `finally` 关闭监听，避免自锁。

## 5. 基础镜像 digest 锁定

`Dockerfile` 已由 `FROM python:3.13-slim` 改为：

```dockerfile
FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534
```

获取与核验方式（2026-12-22，直接查询 Docker Hub 官方 Registry API）：

1. 从 `https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/python:pull`
   获取匿名拉取 token；
2. `HEAD/GET https://registry-1.docker.io/v2/library/python/manifests/3.13-slim`，
   带 OCI/Docker manifest/index `Accept` 头；
3. 响应 `Content-Type: application/vnd.oci.image.index.v1+json`，`Docker-Content-Digest`
   为 `sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534`，
   对响应正文字节重新计算 SHA-256 与 header 完全一致；
4. 该多架构 index 覆盖 `linux/amd64` 等平台（其中 `linux/amd64` manifest 为
   `sha256:493c6c74ffc9a9c235ac232846b1fef2820e08dcdf3ac3218b31a9ca074ff66d`）。

因此已锁定 digest，不再依赖浮动 tag；`docker build --pull` 仍会校验该 digest 可拉取。
后续安全更新需人工重新获取并同步修改 `Dockerfile`、`scripts/docker_gate_check.py` 与
`tests/test_docker_ci.py`。如果未来网络无法访问 Docker Hub，构建会失败关闭，不会
静默退回浮动 tag。

## 6. 已执行的验证结果

### 6.1 真实 GitHub Linux runner（2026-12-23）

- 仓库：`https://github.com/chenanping12-dotcom/IssueLens`（public，默认分支 `main`）。
- 提交：`27a77ca730d1d863b8bd3d55bfaf18f13a48c4b8`（`Initial IssueLens project import`），由
  `push` 自动触发。
- Workflow run：[`51308251376`](https://github.com/chenanping12-dotcom/IssueLens/actions/runs/51308251376)，
  `status=completed`、`conclusion=success`；job
  [`158500390291`](https://github.com/chenanping12-dotcom/IssueLens/actions/runs/51308251376/job/158500390291)
  起止 `2026-12-23T10:21:54Z`–`10:23:02Z`，总耗时约 1m8s；其中真实 Docker 步骤
  `Real Docker build and container runtime gate` 于 `10:22:44Z`–`10:22:58Z` 成功，
  `Compile`、`Unit tests`、`Retrieval gate self-check`、`Upload Docker gate evidence`
  等全部步骤均为 `success`。首次运行即通过，未发生需要修复后重试的 CI 失败。
- Artifact：`docker-gate-evidence`（artifact ID `17652785876`，2306 bytes，digest
  `sha256:5c655f139c73936d0a2076bd604f501d67f94bcf4c033aab74456d36c0b9fc64`，上传 4 个
  白名单摘要文件；下载链接
  `https://github.com/chenanping12-dotcom/IssueLens/actions/runs/51308251376/artifacts/17652785876`）。
- 真实容器运行结果（artifact 内摘要原文核对）：

| 证据 | 真实 Linux runner 结果 |
| --- | --- |
| `gate-status.json` | `{"exit_code": 0, "reason": "ok", "stage": "done", "status": "succeeded"}` |
| 镜像构建 | `docker build --pull` 成功；真实 `image_id=sha256:5d2c9132637a1e6d834469f1b45794c7cfdd70eeca9fe71e65098fcbe0f28580`；基础镜像 `python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534`；`user=65532:65532`、`working_dir=/app`、`healthcheck=present`（`interval=30s`/`timeout=5s`/`start-period=180s`/`retries=3`） |
| 容器启动/健康 | 容器 ID `6dd3c996d143b971ab29b4aa7c4ae662f1d6b1ed4f5521f115289203afde3f73`；`docker_health=healthy`；`reports=34`、`holdout_used=false`、`retriever=qtf_char_tb_rrf_eq`、`retrieval_version=issuelens-stage2-qtf_char_tb_rrf_eq/v1`、`retrieval_sha256=bc56d8fd...`；`/ready` 返回 `ready=true, indexed_docs=34` |
| 非 root/限制 | `exec_uid_gid=65532 65532`；`memory=536870912`、`memory_swap=536870912`、`nano_cpus=1000000000`、`pids_limit=128`；端口仅发布 `127.0.0.1:8765` → `8765/tcp` |
| 只读挂载/安全 | `/app/data` 为只读 bind mount（`inspect_rw=false`、`read_only=true`），容器内写探针实际返回 `EROFS`；宿主挂载快照 `d1df7c2d...` 在运行/停止前后 `unchanged=true` |
| 真实 `/search` | `status=ok`、`candidate_count=26`（等于固定夹具截止时刻前集合 26/34）、`returned_ids=[900109, 900002, 900110]`、`returned_ids_all_before_cutoff=true`、`result_count=3`、`result_keys=[id,rank,score]` |
| 真实停止/SIGTERM | `stop.command_ok=true`、`ExitCode=0`、`elapsed_seconds=0`（上限 5s、timeout 10s）；`prestop_running=true`；`sigterm_evidence`: 停止前标记 `false`、停止后标记 `true`（`shutdown_signal:SIGTERM`），证明真实 `docker stop` 触发了应用信号处理分支而非对已退出容器的空操作 |
| 真实日志摘要 | `log-summary.txt` 仅含固定启动摘要（`status=serving`、`service=issuelens-query`、`endpoint_count=5`）、4 条白名单访问事件（`GET /health`、`GET /ready`、`POST /search`、`GET /ready`，均 200）、1 条固定 `shutdown_signal` 标记与统计行（`total_lines=6`、`json_lines=6`、`redacted_other_lines=0`、`ready_200=2`、`sigterm_evidence_observed=true`）；不含任何启动原值/子树/键名 |
| CI 测试/gate 步骤 | `Compile` 成功；`Unit tests`：`Ran 160 tests in 20.665s`；`Retrieval gate self-check`：`Ran 160 tests in 19.437s`、`Synthetic contract gate passed: True`、`Candidate-pool regression blocked: True` |

### 6.2 本地替代验证（非真实 Docker）

环境：Windows 11、Python 3.13.3（`py -3.13`）、Git for Windows bash；无 Docker。

| 命令/检查 | 实际结果 |
| --- | --- |
| `py -3.13 -m scripts.check_retrieval` | 退出码 0；`Ran 160 tests in 139.835s`，`OK (skipped=2)`（Windows 默认跳过：仅 Linux 的 fake-docker 失败清理回归与本轮 Bash stop 场景回归；后者随后以 Git Bash 单独执行通过）；`Synthetic contract gate passed: True`；`Candidate-pool regression blocked: True` |
| `py -3.13 -m unittest tests.test_docker_ci tests.test_api` | 退出码 0；`Ran 43 tests in 11.134s`，`OK (skipped=2)`（17 项 Docker CI 契约/校验器/夹具/失败清理/日志摘要结构回归/Bash 场景 + 26 项 API/打包/信号测试；含 `ServeTerminationTest` 3 项通过） |
| `ISSUELENS_TEST_BASH='C:\Program Files\Git\bin\bash.exe' py -3.13 -m unittest tests.test_docker_ci.DockerGateStopScenarioTest -v` | 退出码 0；`Ran 1 test in 43.118s`，`OK`；4 个 `subTest` 场景 normal/early_exit/no_sigterm/preexisting_marker 全部通过（假 Docker/curl，真实执行 `scripts/docker_gate.sh` 与校验器） |
| `py -3.13 -m unittest tests.test_api.ServeTerminationTest -v` | 退出码 0；`Ran 3 tests in 4.048s`，`OK`：信号处理器仅向 fd 2 写固定标记并抛异常；真实 `serve` 子进程收到 `SIGTERM` 退出 0 且 stderr 恰有一次标记；收到 `SIGINT` 退出 0 且无该标记 |
| `py -3.13 -m compileall -q issuelens tests scripts` | 退出码 0 |
| `bash -n scripts/docker_gate.sh` | 退出码 0 |
| PyYAML 解析 `.github/workflows/docker-gate.yml` | 语法通过；顶层 keys `name/on/permissions/jobs`，triggers `push/pull_request/workflow_dispatch`，1 个 job、8 个 steps |
| 静态一致性检查 | Dockerfile `FROM` digest、6 个 LABEL 与 `api.retrieval_identity("stage2")`、`pyproject.toml` 一致；`USER 65532:65532`、`EXPOSE 8765`、CMD `--port 8765`/`--data-dir /app/data`、HEALTHCHECK `/ready` + `timeout=4` < 5s、`interval=30s`、`start-period=180s`、`retries=3` 全部通过 |
| Bash 假 Docker/curl 四场景模拟（`DockerGateStopScenarioTest`，本机 Git Bash） | **非真实 Docker**：normal 退出 0，产物恰好 4 个摘要，`runtime-summary.stop.prestop_running=true`、`sigterm_evidence` 为停止前 absent/停止后 present、`log-summary.txt` 含固定 `shutdown_signal` 标记与 `sigterm_evidence_observed=true`；early_exit 在 stop 前已 `exited`，退出 1、`stage=prestop reason=container_not_running_before_stop`、不调用 stop、清理容器；no_sigterm 中 stop 前 `running=true`、假 stop 返回 0 且容器 ExitCode=0，但停止后日志无标记，退出 1、`stage=logs_poststop reason=stop_sigterm_evidence_failed`、清理容器；preexisting_marker 在停止前日志已有标记，退出 1、`stage=logs_prestop reason=prestop_log_check_failed`、不调用 stop、清理容器；失败场景均不上传 `log-summary.txt` |
| 假 Docker 启动失败清理联调（未入库临时 harness，本机 Git Bash） | 模拟 `docker run` 创建容器后返回 1：门禁退出码 1，控制台只打印 `stage=run reason=run_failed exit_code=1`，未泄露模拟原始构建/启动输出；随后 `docker container inspect` 命中并以 `docker rm --force` 删除本次唯一容器；产物仅 `gate-status.json` 与已通过校验的 `image-summary.json` |

校验器单测覆盖的拒绝场景：镜像 LABEL 篡改、基础镜像未锁 digest、内存限制被改、
挂载变可写、只读探针返回 `NON_EROFS`/`WRITE_SUCCEEDED`/旧 `blocked` 标记、退出码
`143`/`137`/其他非零值、stop 命令失败或缺少耗时、stop 耗时超过 5 秒或达到 10 秒超时、
stop 前状态非 `running true`、停止前摘要已出现标记、停止后摘要缺少/重复/非法信号/夹带
额外字段的标记、提前退出 0 且无标记、未收到 SIGTERM 但 stop 返回 0 且 ExitCode=0、
`cutoff` 响应不一致、`candidate_count` 与固定夹具 cutoff 前数量不符、返回未来/未知/
重复 ID、结果夹带 `evidence`、响应出现 `total_reports`、宿主挂载快照变化、容器
UID/GID 非 65532、固定夹具行数或时间戳篡改、日志含合成标题/正文/标签字段/密钥标记/
非预期行、访问日志 `method/path/status` 或额外字段不在固定白名单、非法搜索 ID 或日志
原值不出现在异常/控制台/可上传摘要、启动横幅 `host`/`retriever`/`retrieval_config.holdout_used`
为任意嵌套对象或夹带任意键名时不进入摘要、正常摘要的精确固定结构与统计一致性、被篡改的
上传摘要因结构字段/计数不在白名单而被固定错误消息拒绝（错误不回显原键/原值）。
服务侧覆盖 `SIGTERM` 处理器固定标记、子进程退出码 0 与无 `SIGTERM` 路径不产生标记。

## 7. 真实运行复核与持续注意事项

1. 公开仓库、初始提交、workflow run、artifact ID/digest 与真实容器摘要见第 6.1 节；
   复跑可由 push/PR 自动触发或 `workflow_dispatch` 手动触发。可用以下命令复核日志与 artifact：
   `gh run view 51308251376 --repo chenanping12-dotcom/IssueLens --log`；
   `gh run download 51308251376 --repo chenanping12-dotcom/IssueLens --name docker-gate-evidence --dir <dir>`
   （artifact 保留 7 天；关键证据已记录在本文）。
2. 真实 runner 已确认：锁定 digest 的 `docker build --pull`、容器 UID 65532、只读 bind mount
   与 `EROFS`、HEALTHCHECK 达到 `healthy`、`/health`/`/ready`/`POST /search` 真实 HTTP 行为、
   内存/CPU/PID 限制配置、真实 `docker stop` 的 `ExitCode=0` 与 `elapsed_seconds=0`、停止前
   `running`、停止前无标记/停止后恰一次真实 SIGTERM 标记、宿主挂载快照不变、合成夹具
   `candidate_count=26` 与返回 ID 截止时刻校验、固定结构日志摘要，以及 Actions
   `checkout@v4`/`setup-python@v5`/`upload-artifact@v4` 的实际运行。首次 `healthy` 的精确等待
   秒数未单独写入 artifact（整个真实 Docker 步骤耗时约 14 秒）。
3. 未主动注入的真实故障/扩展场景保持未验证：真实 `docker run` 启动失败清理（已有 Linux
   fake-docker 单测与 Bash 假 Docker/curl 回归）、断网/离线构建、多架构或非 `linux/amd64`
   构建、以及完整 24,758 条快照在 512 MiB 容器中的运行（CI 仅使用 34 条合成夹具；完整
   Stage 2 快照需要至少 1 GiB 内存余量）。这些不阻塞当前合成夹具门禁；若后续修改 Dockerfile、
   workflow、依赖或校验器，应重新触发并更新真实 run 证据。

## 8. 安全与数据边界

- CI 只挂载 34 条合成夹具（`benchmarks/corpus.jsonl`）到 `/app/data:ro`，不挂载、
  不读取、不哈希真实 `data/private` 或 holdout；相关命令与脚本中不出现真实数据路径。
  公开仓库提交前已审核 63 个文件并确认 `/data/`（含 raw/processed/private）、`/reports/`、
  密钥/令牌/`.env*`/日志/临时文件均被 `.gitignore` 排除且未进入初始提交；公开内容仅保留
  合成夹具、脱敏证据与项目文档，文档中的本机用户绝对路径已改为占位符。
- 门禁不会保存或上传容器原始日志、HTTP 响应或 inspect；artifact 仅含 4 个白名单摘要
  （`gate-status.json`、`image-summary.json`、`log-summary.txt`、`runtime-summary.json`），
  不含真实工单正文、标签字段或密钥。日志摘要只接受固定事件 schema 与
  `method/path/status` 白名单（`GET/POST`、固定 path 模板、status 仅 `200`），启动横幅
  仅由固定 `status/service/endpoint_count` 构造，不复制任何原始身份值、嵌套子树或键名；
  整份摘要按固定结构白名单复核，非法搜索 ID 与日志字段原值只触发固定错误消息，不进入
  控制台或任何可上传摘要。
- 若门禁失败，脚本只在控制台打印阶段、原因码与退出码（如
  `stage=run reason=run_failed exit_code=1`），不打印容器日志、HTTP 或 inspect 原始内容；
  `gate-status.json` 同样只含固定白名单字段。原始日志/HTTP/inspect 位于临时目录并在
  退出时删除，不进入 artifact。
- 服务仍无鉴权/无 TLS，端口只发布到 `127.0.0.1`，仅用于 CI 本机冒烟与受信环境。
