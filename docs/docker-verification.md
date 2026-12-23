# Docker 构建/容器冒烟验证记录（Docker 不可用环境）

验证日期：2026-12-22。环境：Windows 11 家庭版（10.0.26200）、PowerShell、
Python 3.13.3（`<python-executable>`）。

> 2026-12-23 更新：GitHub hosted Linux runner 的真实 Docker CI 已通过
> （[`docker-gate` run 51308251376](https://github.com/chenanping12-dotcom/IssueLens/actions/runs/51308251376)，
> 镜像/容器/stop/日志真实证据见 [Linux CI Docker 门禁](ci-docker-gate.md) 第 6.1 节）。
> 本文保留本机 Windows 无 Docker 环境下的精确阻塞探测与替代验证记录；第 7 节已同步
> 标注哪些项目后来由 runner 验证、哪些仍是部署限制。

## 1. 结论摘要

- **本机真实 Docker 构建与容器冒烟未执行**：本机没有可用的 `docker` CLI 或 daemon，
  也没有 Podman、nerdctl 或已安装的 WSL 发行版。`docker version`、`docker info`、
  `docker build`、`docker run`、`docker inspect` 在本机均无法运行；2026-12-23 已由
  GitHub hosted Linux runner 真实执行并通过，镜像 ID、容器运行、`HEALTHCHECK`、API、
  只读探针与 `docker stop`/SIGTERM 证据见
  [Linux CI Docker 门禁](ci-docker-gate.md) 第 6.1 节。
- **已完成可执行的替代验证**：按 `Dockerfile` 的 `COPY` 结果重建镜像根目录（不含
  `data/`、`reports/`、`benchmarks/`、`tests/`、`scripts/`、`docs/`，仅保留包内脱敏夹具），
  在干净环境变量下以 `python -m issuelens serve` 分别运行完整快照（默认 Stage 2）与
  内置合成夹具（BM25，`--retriever bm25`），验证了 `/health`、`/ready`、`POST /search`、
  回放接口、日志、只读挂载、HEALTHCHECK 命令与退出码。
- **发现并修复 1 个真实配置问题**：`.dockerignore` 中的 `__pycache__/` 与 `*.py[cod]`
  按 Docker/BuildKit 语义只匹配构建上下文根层，无法排除 `issuelens/__pycache__/` 等嵌套
  缓存。修复前模拟构建上下文会把 19 个本机 `.pyc` 一并发送并由 `COPY issuelens` 写入镜像；
  已改为 `**/__pycache__/` 与 `**/*.py[cod]`，并补充了按 `moby/patternmatcher`
  语义检查 `.dockerignore` 的测试。
- **静态检查、修复后替代验证与测试均通过**（51/51 项替代检查通过；`tests.test_api`
  23 项通过；`tests.test_install_smoke` 1 项通过；`compileall` 退出码 0）。
- **资源观测**：完整快照 Stage 2 索引启动 38.61 秒，进程工作集/峰值 629.8/629.8 MiB，
  页文件使用 619.8 MiB。仓库未给容器配置内存/CPU/PID 限制；建议实际部署时为 Stage 2
  预留至少 1 GiB 内存余量并显式设置 `--memory`、`--cpus`、`--pids-limit`（见第 6 节）。

## 2. Docker CLI/daemon 不可用的精确证据

| 检查命令 | 实际输出/结果 | 说明 |
| --- | --- | --- |
| `docker version` | `docker : 无法将“docker”项识别为 cmdlet、函数、脚本文件或可运行程序的名称... CommandNotFoundException` | 命令未进入 Docker CLI；没有守护进程可连接 |
| `docker info` | 同上（`CommandNotFoundException`） | 同上 |
| `Get-Command docker,docker.exe,docker-compose,podman,nerdctl,dockerd,wsl` | 仅找到 `wsl`（`C:\Windows\system32\wsl.exe`）；其余均 `(not found)` | 无 Docker 替代容器运行时 |
| `Test-Path 'C:\Program Files\Docker\Docker\Docker Desktop.exe'` | `False` | Docker Desktop 程序目录不存在 |
| `Get-ChildItem 'C:\ProgramData\DockerDesktop'` | 仅剩 `install-log-admin*.txt`、`install-cli-log-admin*.txt` 5 个安装/卸载日志 | 无运行组件 |
| `Select-String 'C:\ProgramData\DockerDesktop\install-cli-log-admin.txt'` | `Removing Windows daemon service`、`Uninstalling...`、`Cleaning up application files and folders`（2025-12-19T12:30Z） | 日志显示 Docker Desktop 4.55.0 已卸载 |
| 卸载注册表项（HKLM/HKCU，64/32 位视图）匹配 `Docker|Podman|Rancher` | 无 Docker/Podman/Rancher 项（仅 NVIDIA/NI 的 Container 项） | 无已安装的容器运行时 |
| `Get-Process *docker*,*com.docker*` / `Get-Service *docker*` / 命名管道匹配 `docker` | 均为 0 | 无 daemon 进程、服务或 `dockerDesktopLinuxEngine` 管道 |
| `%USERPROFILE%\.docker\contexts\meta\...\meta.json` | `Host: npipe:////./pipe/dockerDesktopLinuxEngine` | 仅残留的上下文元数据；对应管道不存在 |
| `wsl.exe -l -v` | “适用于 Linux 的 Windows 子系统没有已安装的分发。”，退出码 `-1` | 无法借助 WSL 发行版运行 Linux 引擎 |
| `Get-ChildItem 'C:\Program Files','%LOCALAPPDATA%' -Filter docker.exe -Recurse -Depth 5`（及 `Test-Path` 检查常见安装路径） | 未找到 `docker.exe`；`C:\Program Files\Docker`、`C:\Program Files\Docker\Docker\Docker Desktop.exe` 均不存在 | PATH 之外常见安装位置也无可用 CLI（未完成无深度限制的全盘递归，但已由无进程/服务/管道、WSL 无发行版交叉确认） |

结论：本机缺少 Docker CLI 与 daemon，也没有可用的 Linux 容器运行时；无法执行真实
`docker build` / `docker run`。以下 Docker 命令**未执行**，仅作为 Docker 可用后的标准步骤：

```powershell
docker build -t issuelens:local .
docker run --rm -p 127.0.0.1:8765:8765 `
  -v "${PWD}/data/processed:/app/data/processed:ro" `
  issuelens:local
docker inspect --format '{{.State.Health.Status}}' <container>
```

## 3. Dockerfile 与构建上下文静态检查

检查对象：`Dockerfile`（UTF-8 无 BOM、LF）、`.dockerignore`、`pyproject.toml` 与
`issuelens/` 实际文件。替代验证脚本按 `moby/patternmatcher` 的
`MatchesOrParentMatches` 语义模拟 `.dockerignore`（模式相对上下文根，并检查父目录前缀），
而非按 Git 的“任意层级 basename”语义，因此能暴露真实的 Docker 忽略规则问题。

通过的静态检查项：

| 项目 | 结果 |
| --- | --- |
| 基础镜像 | 单个 `FROM python:3.13-slim`；无 `RUN`/`ADD`，构建期不联网、不装第三方依赖；`pyproject.toml` 运行依赖为 `[]`，`requires-python >= 3.11` |
| 构建环境 | `PYTHONDONTWRITEBYTECODE=1`、`PYTHONUNBUFFERED=1`、`WORKDIR /app` |
| 运行用户 | `USER 65532:65532`（非 root 数字 UID/GID） |
| 端口 | `EXPOSE 8765`，与 `CMD` 的 `--port 8765` 一致 |
| 启动命令 | exec 形式 `["python","-m","issuelens","serve","--host","0.0.0.0","--port","8765","--data-dir","/app/data"]` |
| 健康检查 | exec 形式 `python -c "...urlopen('http://127.0.0.1:8765/ready', timeout=4)"`；`--interval=30s --timeout=5s --start-period=180s --retries=3`；目标 `/ready` 而非 `/health` |
| COPY 输入 | `issuelens/`、`pyproject.toml`、`README.md` 均存在且未被 `.dockerignore` 排除；未复制 `data/`、`reports/`、`tests/`、`scripts/`、`docs/` 或任何 `private` 路径 |
| 镜像内夹具 | `issuelens/resources/benchmarks/{corpus.jsonl,suite.jsonl,gate_policy.json,comparison_protocol.json}` 随包进入镜像，供无宿主数据时自检 |
| LABEL 与 API 身份 | `issuelens.retrieval.default="qtf_char_tb_rrf_eq"`、`version="issuelens-stage2-qtf_char_tb_rrf_eq/v1"`、`sha256="bc56d8fd5fe0f488e0f9f28aaa5c73e1d4b9a7d43dab61a15f49611aa6d5f583"`、`candidate.sha256="ea72b7a4524a5949325ca8e48033a3b89216be963fc45fea9f7f3a632c953538"`，与运行时 `/health` 的 `retrieval_config` 完全一致 |
| 镜像标签 | `org.opencontainers.image.title="issuelens"`、`version="1.0.0"`，与 `pyproject.toml` 一致 |

### 3.1 发现并修复的 `.dockerignore` 问题

Docker/BuildKit 的 `.dockerignore` 模式（经 `filepath.Clean` 后）相对构建上下文根匹配，
不带 `**/` 的 `__pycache__/`、`*.py[cod]` 不会匹配嵌套目录。修复前本仓库的
`.dockerignore` 使用：

```text
__pycache__/
*.py[cod]
```

按 Docker 语义模拟的实际后果：

- 构建上下文为 45 个文件 / 580,990 B，包含 `issuelens/__pycache__/*.pyc` 与
  `issuelens/resources/__pycache__/*.pyc` 共 19 个本机 Python 字节码缓存（308,057 B）；
- `COPY issuelens ./issuelens` 会把它们写入镜像（预期镜像层 44 个文件 / 580,848 B，而修复后干净镜像层为 25 个文件 / 272,791 B）；
- 这些 `.pyc` 由本机 Windows Python 生成，属于不应进入镜像的宿主构建残留，也会影响
  镜像可复现性与体积。

同一轮模拟也确认：顶层 `benchmarks/` 模式**不会**误伤
`issuelens/resources/benchmarks/`（该目录继续随包进入镜像），因此不能把
`benchmarks/` 改成 `**/benchmarks/`，否则镜像内夹具会被排除并导致 `gate` 失败。

修复后的 `.dockerignore` 相关行：

```text
# Docker/BuildKit 的 .dockerignore 仅按上下文根相对路径匹配；用 **/ 递归排除嵌套缓存。
**/__pycache__/
**/*.py[cod]
```

修复后复测结果：

- 构建上下文 26 个文件 / 272,933 B（25 个镜像文件 + 未被 COPY 的 `.gitignore`），
  已无任何 `__pycache__` 或 `.pyc/.pyo/.pyd`；
- 按 `COPY` 重建的镜像层为 25 个文件 / 272,791 B，与静态预期完全一致；
- 顶层 `data/`、`reports/`、`benchmarks/`、`tests/`、`scripts/`、`docs/`、`.venv/`、
  `.git/`、`Dockerfile`、`.dockerignore` 均不进上下文；
- 新增测试 `tests/test_api.py::PackagingConfigTest::test_dockerignore_excludes_nested_python_caches_but_keeps_bundled_fixtures`，覆盖嵌套缓存排除、包内夹具保留与顶层目录排除。

## 4. 替代可执行验证

### 4.1 方法

1. 在临时目录重建“镜像根”：仅复制 `Dockerfile` 的 `COPY` 输入——`issuelens/`
   （排除 `__pycache__`/`*.py[cod]`）、`pyproject.toml`、`README.md`，与修复后的镜像层
   25 个文件逐项一致；镜像根内**没有** `data/`、`reports/`、`benchmarks/`、`tests/`、
   `scripts/`、`docs/`。
2. 将完整快照 `data/processed/reports.jsonl` 复制到独立“只读挂载”目录并设置只读属性，
   同时记录 SHA-256、mtime 与文件列表；镜像根与挂载目录分离，模拟
   `-v data/processed:/app/data/processed:ro`。
3. 以干净环境变量（仅 `PATH`、`SystemRoot`、`WINDIR`、`TEMP`、`TMP`、
   `PYTHONDONTWRITEBYTECODE=1`、`PYTHONUNBUFFERED=1`）从镜像根启动
   `python -m issuelens serve`，等价于容器内 `python`（非隔离模式、无 `PYTHONPATH`）。
4. 通过本地回环 HTTP 验证接口、日志与 HEALTHCHECK 命令；结束后强制终止进程并复核
   挂载数据与镜像根未被写入。

### 4.2 模式 A：完整快照 + 默认 Stage 2（对应 Dockerfile 默认 CMD）

核心启动命令（在临时镜像根目录执行，`--data-dir` 指向只读挂载副本）：

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONUNBUFFERED = '1'
python -m issuelens serve --host 0.0.0.0 --port 8765 --data-dir <mount_data>
```

实际执行使用 Python 3.13.3 解释器（`<python-executable>`），
镜像根为临时目录中的 `image`。

结果：

| 检查 | 结果 |
| --- | --- |
| 启动 | 38.61 秒完成加载与 Stage 2 建索引；启动横幅 `status=serving`、`reports=24758`、`retriever=qtf_char_tb_rrf_eq`、`retrieval_version=issuelens-stage2-qtf_char_tb_rrf_eq/v1`，含无鉴权/TLS 警告 |
| `GET /health` | HTTP 200，`status=ok`，`service=issuelens-query`，`version=1.0.0`，`reports=24758`，`retrieval_config` 含 `candidate_sha256`/`sha256`/`dependencies`/`evidence_splits`/`holdout_used` 等，`sha256` 与启动横幅及 Dockerfile LABEL 一致 |
| `GET /ready` | HTTP 200，`status=ready`，`ready=true`，`reports=24758`，`indexed_docs=24758` |
| `POST /search`（安全合成输入，显式截止时刻） | HTTP 200，`status=ok`，`low_confidence=false`，`cutoff_utc=2024-01-01T00:00:00Z`，`candidate_count=19522`（与独立统计 `created_utc < 2024-01-01T00:00:00Z` 的 19,522 条一致），`top_k=3`，返回 3 条，结果键严格为 `rank/id/score`，无 `total_reports`、无 `evidence`，响应不回显请求标题/正文 |
| 截止时刻早于全部历史 | `cutoff=2015-01-01T00:00:00Z` → HTTP 200，`status=empty`，`empty_reason=no_candidates_before_cutoff`，`candidate_count=0`，`results=[]` |
| 非 UTC 偏移截止时刻 | `cutoff=2024-01-01T00:00:00+08:00` → HTTP 400，`error=invalid_request`（不静默截断） |
| 回放接口 | `GET /query/1608435?top_k=2&text=0` → HTTP 200，`candidate_count=115`，返回 2 条（保留既有回放契约） |
| Dockerfile HEALTHCHECK 命令 | 在镜像根目录执行 `python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/ready', timeout=4)"`，退出码 0 |
| 日志 | stdout 仅 1 行启动 JSON；stderr 7 行访问日志，每行严格为 `{"event":"http_request","method":...,"path":...,"status":...}`，路径只有 `/health`、`/ready`、`/search`、`/query/<query_id>` 模板；不含请求标题/正文、`cutoff`、回放 ID（`1608435`）或标签字段 |
| 访问日志序列 | `GET /health 200` → `GET /ready 200` → `POST /search 200` → `POST /search 200` → `POST /search 400` → `GET /query/<query_id> 200` → `GET /ready 200`（末条来自 HEALTHCHECK 命令） |
| 只读与无写入 | 挂载的 `reports.jsonl` SHA-256 与 mtime 前后不变，挂载目录无新增文件；镜像根文件列表前后不变，未生成 `__pycache__` |
| 内存 | 进程工作集 629.8 MiB、峰值 629.8 MiB、页文件使用 619.8 MiB（Windows host；请求后采样） |
| 退出状态 | 本次替代运行用 Windows `subprocess.terminate()` 强制终止返回码 1，不等价于 Linux 容器退出码；后续已在正常 `serve` 路径显式处理 `SIGTERM`（并写入固定无输入标记）并通过本地子进程回归确认退出码 0（`tests/test_api.py::ServeTerminationTest`），**真实容器 `docker stop` 退出状态与真实日志标记仍待 Docker runner 验证** |

`POST /search` 实际请求体（安全合成文本，不回显真实工单）：

```json
{
  "title": "SYNTHETIC SMOKE 2026: browser tabs disappear after restart",
  "body": "Synthetic smoke-test body only, no real report text. Pinned tabs are lost after the browser is restarted.",
  "cutoff": "2024-01-01T00:00:00Z",
  "top_k": 3,
  "include_evidence": false
}
```

### 4.3 模式 B：无宿主数据挂载 / 镜像内置合成夹具（BM25）

| 检查 | 结果 |
| --- | --- |
| 镜像默认启动且无数据挂载 | 在镜像根执行 `python -m issuelens serve --host 127.0.0.1 --port 0`（无 `data/`）→ 退出码 1，stderr 明确提示“未找到默认语料；请使用 --data-dir…或 --corpus…”，无 traceback |
| 内置合成夹具 + BM25 | `python -m issuelens serve --host 0.0.0.0 --port 0 --corpus <image>/issuelens/resources/benchmarks/corpus.jsonl --retriever bm25` → `/health` 200（34 条）、`/ready` 200 ready、`retriever=bm25` |
| `POST /search`（夹具示例） | 标题 `Pinned tabs lost after restart`、正文 `All pinned tabs are lost when the browser is restarted.`、`cutoff=2021-05-02T00:00:00Z`、`top_k=5` → HTTP 200，`status=ok`，`candidate_count=26`，返回 5 条，结果键仅 `rank/id/score`，无 `total_reports`/`evidence` |
| 日志 | 3 行固定 schema 访问日志（`GET /health 200`、`GET /ready 200`、`POST /search 200`），不含标题/正文/标签 |
| 内置夹具门禁 | `python -m issuelens gate`（镜像根、无仓库级 `benchmarks/`）→ 退出码 0，`passed=true`，回退探针 `blocked_by_pool_regression=true` |
| 退出状态 | 同模式 A，Windows 强制终止返回码 1；容器退出状态未验证 |

### 4.4 现有测试与校验

| 命令 | 结果 |
| --- | --- |
| `py -3.13 -m compileall -q issuelens tests scripts` | 退出码 0 |
| `py -3.13 -m unittest tests.test_api -v` | 23 项通过（含新增 `.dockerignore` 语义测试），3.947 秒 |
| `py -3.13 -m unittest tests.test_install_smoke -v` | 1 项通过，50.081 秒（干净源码 → wheel → 全新 venv → 安装版 gate/serve 冒烟） |

说明：`tests.test_install_smoke` 覆盖的是干净源码/wheel 安装路径，不替代真实
`docker build`；它证明 `.dockerignore` 修复未破坏打包与安装版运行。

## 5. 完整命令清单

### 5.1 已执行的 Docker 探测命令（均未进入 Docker）

```powershell
docker version
docker info
Get-Command docker,docker.exe,docker-compose,podman,nerdctl,dockerd,wsl
Test-Path 'C:\Program Files\Docker\Docker\Docker Desktop.exe'
Get-ChildItem 'C:\ProgramData\DockerDesktop' -Force
Select-String 'C:\ProgramData\DockerDesktop\install-cli-log-admin.txt' `
  -Pattern 'Uninstalling|Removing Windows daemon service|Cleaning up application files'
Get-Process *docker*,*com.docker*
Get-Service *docker*
Get-ChildItem '\\.\pipe\' | Where-Object { $_.Name -match 'docker' }
wsl.exe -l -v
Get-Content '%USERPROFILE%\.docker\contexts\meta\<context-id>\meta.json'
```

### 5.2 本机未执行的真实 Docker 命令（真实 CI 运行见 ci-docker-gate.md）

```powershell
docker build -t issuelens:local .
docker run --rm -p 127.0.0.1:8765:8765 `
  -v "${PWD}/data/processed:/app/data/processed:ro" `
  issuelens:local
docker run --rm -p 127.0.0.1:8765:8765 `
  -v "${PWD}/benchmarks:/app/benchmarks:ro" `
  issuelens:local python -m issuelens serve --host 0.0.0.0 --port 8765 `
  --corpus /app/benchmarks/corpus.jsonl --retriever bm25
docker inspect --format '{{.State.Health.Status}}' <container>
docker logs <container>
docker stop <container>
```

### 5.3 已执行的替代验证核心命令

镜像根由临时 Python harness 创建并驱动；等价的进程级命令与请求如下：

```powershell
# 测试与静态校验
py -3.13 -m compileall -q issuelens tests scripts
py -3.13 -m unittest tests.test_api -v
py -3.13 -m unittest tests.test_install_smoke -v

# 完整快照 + 默认 Stage 2（在仅含 Dockerfile COPY 输入的临时镜像根中执行）
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONUNBUFFERED = '1'
python -m issuelens serve --host 0.0.0.0 --port 8765 --data-dir <只读的 reports.jsonl 挂载副本>

# HTTP 验证（等价命令）
Invoke-WebRequest 'http://127.0.0.1:8765/health'
Invoke-WebRequest 'http://127.0.0.1:8765/ready'
Invoke-RestMethod -Method Post -ContentType 'application/json' -Body (@{
  title = 'SYNTHETIC SMOKE 2026: browser tabs disappear after restart'
  body  = 'Synthetic smoke-test body only, no real report text. Pinned tabs are lost after the browser is restarted.'
  cutoff = '2024-01-01T00:00:00Z'
  top_k = 3
  include_evidence = $false
} | ConvertTo-Json) 'http://127.0.0.1:8765/search'
Invoke-WebRequest 'http://127.0.0.1:8765/query/1608435?top_k=2&text=0'

# 逐字执行 Dockerfile HEALTHCHECK 中的 Python 探测命令
python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/ready', timeout=4)"

# 无数据挂载与内置夹具模式
python -m issuelens serve --host 127.0.0.1 --port 0
python -m issuelens serve --host 0.0.0.0 --port 0 `
  --corpus <image>\issuelens\resources\benchmarks\corpus.jsonl --retriever bm25
python -m issuelens gate
```

## 6. 资源限制

| 项目 | 现状/实测 |
| --- | --- |
| 镜像构建 | 无 `RUN`/包安装步骤；修复后构建上下文 26 文件 / 272,933 B；镜像层 25 文件 / 272,791 B；基础镜像 `python:3.13-slim` 实际拉取体积因无 Docker 未测得 |
| 容器运行用户 | `USER 65532:65532`（非 root）；未显式 `--cap-drop`、`--read-only` 或 `--security-opt` |
| 端口暴露 | `EXPOSE 8765`；文档命令只发布到 `127.0.0.1:8765:8765`，容器内绑定 `0.0.0.0` 仅用于端口转发 |
| HEALTHCHECK 资源边界 | `--interval=30s --timeout=5s --start-period=180s --retries=3`；探测命令 `timeout=4` 秒，请求 `/ready` |
| 内存/CPU/PID 限制 | 仓库中**未配置**任何容器级内存、CPU 或 PID 限制；`Dockerfile` 本身无法表达此类运行时限制 |
| 完整快照 Stage 2 实测（替代运行，非容器） | 启动（含索引构建）38.61 秒；工作集 629.8 MiB、峰值 629.8 MiB、页文件使用 619.8 MiB（Windows 11 / Python 3.13.3） |
| 建议 | 实际运行完整快照时显式设置资源上限并为 Stage 2 留足内存余量，例如先以 `--memory=1g --cpus=1 --pids-limit=256` 在目标 Linux 宿主验证；内存限制过低可能在首次启动建索引时被 OOM kill。仅用合成夹具可改用 `--retriever bm25` 降低内存。CI 已用 34 条合成夹具验证 `--memory=512m --cpus=1 --pids-limit=128`；上述完整快照建议限制参数**未在真实 Docker 中验证** |

## 7. 已知限制与后续事项

- **本机真实 Docker 构建/运行未执行（已由 GitHub Linux runner 验证）**：本机无 Docker
  CLI/daemon，本文前面的阻塞探测与替代运行记录仍是真实的本机历史证据。2026-12-23 的
  `docker-gate` run `51308251376` 已在 GitHub hosted Linux runner 真实完成
  `docker build --pull`、容器运行、`HEALTHCHECK`、UID/只读挂载、API、日志与 `docker stop`；
  真实 `image_id=sha256:5d2c9132637a1e6d834469f1b45794c7cfdd70eeca9fe71e65098fcbe0f28580`，
  完整证据见 [ci-docker-gate.md](ci-docker-gate.md) 第 6.1 节。
- **容器内 SIGTERM/退出**：`serve` 正常启动路径已在主线程显式处理 `SIGTERM`
  （信号处理分支向 stderr 写入固定无输入标记 `{"event":"shutdown_signal","signal":"SIGTERM"}`，
  主线程信号处理器抛出异常中断 `serve_forever`，`finally` 关闭监听并退出 **0**，不在
  服务线程调用会自锁的 `shutdown()`）。本地子进程回归已验证退出码 0 与标记只出现一次；
  真实 Linux runner 的 artifact 已确认 `docker stop` 后 `ExitCode=0`、
  `elapsed_seconds=0`、停止前 `prestop_running=true`、停止前无标记/停止后恰一次标记
  （见 [ci-docker-gate.md](ci-docker-gate.md) 第 6.1 节）。Windows 替代运行的强制终止
  返回码 1 不可用于推断容器退出状态。
- **基础镜像 digest 锁定（真实拉取/构建已由 runner 验证）**：`Dockerfile` 已改为
  `FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534`，
  digest 经 Docker Hub Registry API 核验；本机无 Docker，未在本机执行真实
  `docker build --pull`，GitHub Linux runner 已用 `--pull` 成功构建并产出上述真实镜像 ID
  （见 [ci-docker-gate.md](ci-docker-gate.md) 第 6.1 节）。
- **原生 Linux 绑定挂载权限**：容器以 UID/GID 65532 运行，Linux 宿主上的
  `data/processed/reports.jsonl` 需对该 UID 可读（例如 world-readable 或匹配属主/ACL）。
  GitHub Linux runner 已用合成夹具验证只读 bind mount 与 UID 65532 读取/写入拒绝
  （`EROFS`）；实际完整快照的宿主文件权限仍需部署时确认，Windows Docker Desktop 本机未实测。
- **内存与启动时间**：完整快照 Stage 2 约 630 MiB 工作集，首次启动约 38.6 秒（本机）；
  资源受限宿主可能更慢，`HEALTHCHECK` 的 `start-period=180s` 需按实际宿主复核。
- **服务安全边界**：无鉴权、无 TLS、无速率限制，只应通过 `-p 127.0.0.1:8765:8765`
  在本机使用；不要发布到 `0.0.0.0` 或公网。容器内默认无数据卷时会快速失败（已替代验证）。
- **未测多架构/离线构建**：`python:3.13-slim` 在无网络环境无法拉取；多架构 manifest
  与构建平台参数未验证。
