# IssueLens 新工单 triage 检索 API 与本地部署

本文说明如何把通过 Stage 1/2 检验的检索器接到新工单 triage 流程，以及本地服务的
契约、验证命令、测量方法与限制。检索实现改动集中在 `issuelens/api.py` 与 CLI 入口，
另补充了数据/夹具目录解析、wheel 内夹具资源、隔离安装冒烟测试与部署文档；Stage 1
评测门禁逻辑与 Stage 2 算法/候选定义保持原样，未重新选择或调整模型。

## 1. 默认检索器与选择依据

默认检索器是 Stage 2 预注册与复核过的 **`qtf_char_tb_rrf_eq`**：
BM25F（标题权重 2.0、正文权重 1.0、`b_title=0.5`、`b_body=0.75`，查询侧次线性词频）
与标题+正文字符 4–5 gram TF-IDF（前 1500 字符、前缀 IDF、`max_df_ratio=0.85`）
做等权 RRF 融合（`k=60`、`depth=100`）。

> **历史实验档案声明（非当前版本验证）**：下表数字源自历史本地
> `reports/experiments/phase_b_summary.json`（运行于旧 `protocol_sha256=982fd136…` 与
> 旧 BM25 基线身份 `7146763a…`；当前冻结协议已更新为 `20ed4e92…`，当前 BM25 身份为
> `ef82e1bf…`，根目录 `reports/comparison_validation.json` 仅为 BM25 自比 `delta=0`）。
> 下列 `validation` uplift 与 CI 仅作历史档案保留，**当前冻结协议 hash 不匹配，
> 非当前版本验证，不得用于面试证明当前提升**；如需对外或向静态工作台宣称提升，需在
> 当前协议下重跑并通过 `scripts.build_demo_site --comparison-report` 哈希与身份校验
> 绑定。交付仓库提交的 `tests/fixtures/stage2_evidence.json` 亦仅为该历史摘要的脱敏
> 夹具，不读取 holdout。

| 历史实验记录（旧协议，非当前验证） | BM25 | `qtf_char_tb_rrf_eq` | 配对差值 / 95% CI（旧协议） |
| --- | ---: | ---: | --- |
| Validation（205 条查询，legacy）macro Recall@20 | 0.4268 | 0.5707 | +0.1439 `[+0.0951, +0.1951]` |
| 合成夹具契约门禁（13 条用例） | 通过 | 通过（`Recall@5=1.0`、`MRR@5=0.916667`、0 泄漏） | — |
| `train` 早期训练窗口（非 holdout，同源冻结快照，1,074 条查询，`qtf_char_tb_norm_50` 历史记录） | 0.5480 | 0.6685 | +0.1206 `[+0.0987, +0.1434]` |

`qtf_char_tb_norm_50` 与 `qtf_char_tb_rrf_eq` 在该历史 Validation 记录上分数相同（0.5707），
Phase B 的 `train` 早期训练窗口记录了前者；`qtf_char_tb_rrf_eq` 具名候选在 Phase B 通过了
合成夹具门禁。API 启动时把 `STAGE2_SPEC.candidate_sha256()` 与第一阶段实验记录的
候选身份 `ea72b7a4524a5949325ca8e48033a3b89216be963fc45fea9f7f3a632c953538`
绑定（暴露为 `candidate_sha256`）；若参数或 `retrieval_candidates.py` 变化，测试会失败
而不是悄悄替换模型。运行时身份 `retrieval_sha256` 还在 `issuelens-retrieval-runtime/v1`
下进一步绑定 `issuelens/retrieval.py`（tokenizer/BM25F/字符 n-gram）、
`issuelens/replay.py`（严格时间回放）与 `issuelens/pipeline.py` 的源码哈希，
避免只改 tokenizer 或回放依赖却沿用旧模型身份。

**证据边界（历史污染披露）**：`holdout` 在更早版本中曾参与旧门禁阈值标定，已受到
历史污染，不能再当作未见测试集。本次默认检索器选择、API 元数据与报告**只基于
validation 与 train rolling window**，没有运行、读取或调节 holdout；`char_tfidf_tb`
单模型因合成 `access_boundary` `MRR@5=0.75 < 0.80` 未达标，未被单独提升。
上述边界同时写入 API 的 `retrieval_config`（`evidence_splits`、`holdout_used: false`）。

回退：`--retriever bm25` 使用 Stage 1 冻结 BM25 基线。Stage 2 与 BM25 都不读取标签，
都不导入 `issuelens.labels`，任何 `private` 目录（含项目外 `data/private/`、大小写变体、
符号链接目标与不同平台分隔符）在加载语料时被规范化/resolve 后拒绝。

## 2. 新工单检索契约 `POST /search`

请求体必须是 UTF-8 JSON 对象，字段严格白名单：

```json
{
  "title": "Pinned tabs lost after restart",
  "body": "All pinned tabs are lost when the browser is restarted.",
  "cutoff": "2021-05-02T00:00:00Z",
  "top_k": 5,
  "include_evidence": false
}
```

| 字段 | 必填 | 约束 |
| --- | --- | --- |
| `title` | 是 | 非空字符串，最多 512 个 Unicode 字符 |
| `body` | 否 | 字符串，默认空串，最多 8192 个 Unicode 字符 |
| `cutoff` | 是 | ISO 8601 UTC 时间，必须显式带 `Z` 或 `+00:00`；无时区、非零偏移（如 `+08:00`）或超过 6 位小数秒（微秒）返回 400，不静默截断 |
| `top_k` | 否 | 1 到 50 的整数（JSON 布尔/字符串/浮点/null 均拒绝），默认 10 |
| `include_evidence` | 否 | 布尔值，默认 `false` |

响应示例：

```json
{
  "status": "ok",
  "low_confidence": false,
  "empty_reason": null,
  "retriever": "qtf_char_tb_rrf_eq",
  "retrieval_version": "issuelens-stage2-qtf_char_tb_rrf_eq/v1",
  "retrieval_sha256": "bc56d8fd5fe0f488e0f9f28aaa5c73e1d4b9a7d43dab61a15f49611aa6d5f583",
  "candidate_sha256": "ea72b7a4524a5949325ca8e48033a3b89216be963fc45fea9f7f3a632c953538",
  "cutoff_utc": "2021-05-02T00:00:00Z",
  "candidate_count": 26,
  "top_k": 5,
  "results": [
    {
      "rank": 1,
      "id": "900002",
      "score": 0.032787,
      "evidence": {
        "title": "Pinned tabs vanish after restart",
        "snippet": "All pinned tabs are lost when the browser is restarted. ...",
        "created_utc": "2020-02-01T00:00:00Z",
        "source": "合成演示夹具"
      }
    }
  ]
}
```

- **严格时间截断**。候选只能来自 `created_utc < cutoff` 的语料记录；同刻、未来记录
  不会进入候选。`candidate_count` 是截止时刻严格之前的语料条数，空历史时为 0。
  新工单本身不在语料中，因此不会出现“自身”候选；若用已有工单文本和其创建时刻查询，
  结果与 `GET /query/<id>` 的严格回放逐项一致（独立测试覆盖全部合成夹具查询）。
- **检索版本**。`retrieval_version` 标识检索器版本；`retrieval_sha256` 绑定候选身份
  与 tokenizer/回放/流水线依赖源码哈希；`candidate_sha256` 给出冻结候选身份；
  `retriever` 给出规范名称。`/search` 不返回 `total_reports` 等全库总数字段；
  `candidate_count` 只表示截止时刻前可见历史条数。
- **最小证据**。`include_evidence=true` 时每项附加 `evidence.title`（最多 200 字符）、
  `evidence.snippet`（正文空白归一后最多 240 字符，超长以 `…` 结尾）、
  `evidence.created_utc`（该候选在语料中的创建时间，用于与截止时间核对）与
  `evidence.source`（可展示的数据集/来源标签，最多 160 字符：canonical 为“合成演示夹具”，
  导入/本机数据集为清洗后的文件名，不含本机路径）；不含完整正文、解决时间、状态或任何
  标签字段，也不含 `rank`/`score`/内部哈希等诊断键。默认关闭；`include_evidence=false`
  时 `results` 仍严格只有 `rank/id/score`。
- **状态字段**。`status` 取值：
  - `ok`：有结果且最高分不低于低置信阈值；
  - `low_confidence`：有结果但最高分低于阈值（单一真源：`issuelens.api.LOW_CONFIDENCE_THRESHOLDS`，
    当前 `qtf_char_tb_rrf_eq` 统一为 `0.02` = `2.0 / (rrf_k + 40)`，严格高于单路第 1 名上限
    `1 / (60 + 1) = 0.016393`（四位小数约 `0.0164`），因此仅单路命中会标为 `low_confidence`；
    回退 `bm25` 为 `1.0`），排序本身不做阈值过滤；该阈值同步写入 `retrieval_config`、
    `tests/fixtures/stage2_evidence.json`、`error-analysis` 报告与 `bench-api` 元数据，
    属 `api.py` 中的 `TODO(HUMAN)` 启发式参数，不是校准概率；
  - `empty`：无结果；`empty_reason` 为 `no_candidates_before_cutoff`（截止前没有历史）
    或 `no_matching_terms`（有历史但没有词项/字符片段命中）。
- **错误码**：参数/JSON/文本超限/未知字段返回 400 `invalid_request`；JSON 对象内重复键、
  GET 的未知/重复查询参数、POST 携带查询参数同样返回 400；未知路径或回放
  未知 `query_id` 返回 404；不支持的方法（包括 `GET /search`、`POST /health`、
  `POST /ready`、`PUT/DELETE/PATCH/OPTIONS`）返回 405 `method_not_allowed`；
  请求体超过 64 KiB 返回 413 `payload_too_large`（不读取也不回显正文）。

## 3. 保留的回放 API 与健康检查

| 路由 | 说明 |
| --- | --- |
| `GET /` | 第一阶段用户工作台首页（`?mode=static|live` 可显式覆盖模式；其他查询参数 400） |
| `GET /styles.css`、`GET /app.js`、`GET /lib/*.js`、`GET /data/demo_bundle.json`、`GET /release_manifest.json` | 固定白名单静态工作台资源；仅 GET、无参数，不按请求路径拼接读取文件 |
| `GET /health` | liveness：进程可响应即 200，返回 `status/service/version/reports/retriever/retrieval_version/retrieval_config` 与来源分级 `data_origin/synthetic/public_demo_eligible`，不读工单文本 |
| `GET /ready` | readiness：语料非空且索引文档数等于语料条数时 200 `ready`，否则 503 `not_ready`（例如空语料），同样附带 `retrieval_config` 与来源分级字段 |
| `GET /query/<query_id>?top_k=10&text=1` | 保留的 query_id 回放 API |
| `POST /query` | JSON `{"query_id": "...", "top_k": 10, "include_text": true}`，字段严格白名单 |
| `POST /search` | 新工单 triage 检索，见上节 |
| `GET /workbench/reviews` | 已启用本机历史且当前数据集可绑定的工作台返回最近 25 轮保存记录。JSON 外层字段为 `reviews`；每条 `decisions` 在读取时按当前语料附加 `candidate_title` 与 `candidate_created_utc`（不写回 SQLite，不返回正文）。 |
| `POST /workbench/reviews` | 使用当轮 `review_id` 保存候选序号与判定。首次保存返回 201，重试同一判定返回 200。JSON 外层字段为 `review`。 |

静态工作台与 `serve` 的既有 API 共用同一服务，`POST` 静态路由返回 405。
`workbench` 子命令默认挂载 canonical 合成夹具，用于打开本机同源 live 工作台；显式
`--fixtures-dir` 自定义语料仍可服务本机检索，但 `/health`、`/ready` 与启动横幅会标记
`data_origin=custom_corpus`、`synthetic=false`、`public_demo_eligible=false`，UI 不显示
合成标识。只有语料字节哈希等于固定 canonical 合成夹具 SHA-256 才标记
`synthetic_fixture`；本地真实语料（`data/processed/reports.jsonl`）标记为
`local_real`；无路径/内存语料或未知/矛盾来源继承 fail closed 为 `unknown/false/false`。
普通用户界面经前端 adapter 只展示候选、可核对的业务工单编号/来源/创建时间、匹配线索、
复核选项与下一步，不渲染原始分数、哈希、候选池、内部诊断键或固定场景内部查询编号。
本机 live 的本地文本导入完全在浏览器内读取 `.txt`/`.md`/`.text` 文件并填入表单，
不新增上传路由，也不会自动发起检索；服务端只看到用户随后提交的普通 `POST /search`。
启用本机历史且当前数据集可绑定的工作台在顶部提供“复核历史”入口，按需请求
`GET /workbench/reviews`；静态回放不显示入口，静态页面不会请求历史路由。当前界面与
静态发布均无账号、云端存储、上传或导出能力，未来云部署需另行设计鉴权、脱敏与审计。
静态 GitHub Pages 回放只使用
`scripts/build_demo_site.py` 用真实
`RetrievalService` 生成的合成 bundle 与白名单清单，且构建与浏览器都强制核验 canonical
合成夹具哈希与来源字段，自定义/真实语料不能生成或通过公开静态包（详见
[第一阶段用户工作台](user-workbench.md)）。本机/自托管
HTTP 服务的静态响应会发送含 `frame-ancestors 'none'` 的 CSP 与 `X-Frame-Options: DENY`；
GitHub Pages 不提供自定义响应头，因此 Pages 站点没有 `frame-ancestors` 响应头，且
meta CSP 中的 `frame-ancestors` 按规范会被忽略（已从 meta 移除）。未来自托管部署需按
`TODO(server-header)` 在服务器/反向代理层配置该响应头。

`/query` 响应在原有 `query_id/created_utc/candidate_count/total_reports/top_k/results`
基础上附加 `retriever/retrieval_version/retrieval_sha256/candidate_sha256`；保留
`total_reports` 是为兼容既有 Stage 1 回放契约。`results` 每项仍只有 `rank/id/score`，
`include_text=true` 时附加清洗后 `title/body`，不返回任何标签字段。
`/health` 与 `/ready` 的 `retrieval_config` 包含
`name/version/sha256/candidate_sha256/runtime_hash_schema/dependencies/family/params/low_confidence_threshold/low_confidence_threshold_spec` 及
选型证据边界 `evidence_splits=["validation","train"]`、`holdout_used=false`；
另外返回 `data_origin`、`synthetic`、`public_demo_eligible` 供本地 UI 来源分级，
`serve` 启动横幅同样输出 `retrieval_version/retrieval_sha256/retrieval_config` 与来源
分级字段，容器
`Dockerfile` 用 OCI/自定义 LABEL 写入同一默认检索器名称、版本、运行时哈希与候选哈希，
作为构建元数据。

通过 `workbench --local-reviews` 启用本机历史时，`/health` 和 `/ready` 额外返回
`local_reviews: true`。带 `include_evidence: true` 且状态为 `ok` 的 `/search` 响应
会获得 `review_id`。保存 JSON 例如
`{"review_id":"当轮搜索返回的编号","decisions":[{"rank":1,"verdict":"similar"}]}`。
允许 `duplicate`、`similar`、`irrelevant`、`unknown`。后端按本轮服务端的序号对应关系
记录候选 ID，拒绝未返回的序号与重复序号。历史记录携带语料和检索身份及两个 UTC 时间。

保存冲突或未保存的检索上下文失效返回 409，存储不可用返回 503。本机复核仅对本机
`Host`、同源 `Origin` 且带有可识别数据集 ID（canonical 合成夹具或本机工单数据集）的
工作台开放；没有 `Origin` 的本机命令行请求可直接调用。复核按 `dataset_id` 绑定，
切换数据集后旧回执不会混入新数据集。
更详细的存储位置和操作步骤见[本机复核历史](user-workbench.md#本机复核历史)。

## 4. 本机安全边界与日志

- 服务默认只绑定 `127.0.0.1`，检索保持只读；可选的本机复核路由只写应用历史数据库。服务**无鉴权、无 TLS**，不具备公网安全能力。
  只能在本机回环或隔离的受信环境使用，不要发布到公网或不可信网络。
- `serve` 默认向 stderr 输出 JSON 行访问日志，字段只有
  `event/method/path/status`；不记录请求标题、正文、query 参数或标签。
  `path` 只写固定路由模板（`/`、`<static>`、`/health`、`/ready`、`/search`、`/query`、
  `/query/<query_id>` 或 `<unknown>`），回放 ID、静态查询串与未知路径原文不会进入日志。
  `--no-access-log` 可关闭。
  请求日志与响应都不包含 `direct_target_ids/related_ids/leaks`。
- `/search` 响应不披露全库总数 `total_reports`；`/health` 与保留的 `/query` 回放仍按
  运维/兼容契约返回语料条数，若部署方认为该计数敏感，应限制本机访问或加前置代理。
- 启动横幅会明确打印 `warning` 提示无鉴权/TLS；CLI 允许显式 `--host` 但不会把它描述为安全。
- 容器内绑定 `0.0.0.0` 仅用于 Docker 端口转发；运行时必须只发布到宿主机回环：
  `-p 127.0.0.1:8765:8765`。不要把该端口暴露到 `0.0.0.0` 或公网。

## 5. 干净环境安装/启动路径与数据目录

无需第三方运行依赖（Python 3.11+，仅标准库）。在仓库根目录：

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
# 路径 A：不安装，直接以模块运行（只需仓库代码）
python -m issuelens serve --host 127.0.0.1 --port 8765 --retriever stage2
# 路径 B：安装为本地命令（pyproject 无运行依赖）
python -m pip install .
# 在仓库根目录可直接用当前目录下的 data/processed/reports.jsonl：
issuelens serve --host 127.0.0.1 --port 8765 --retriever stage2
# 在仓库外运行、或数据不在当前目录时，显式指定数据目录（包含 processed/reports.jsonl）：
issuelens serve --host 127.0.0.1 --port 8765 --data-dir D:\issuelens-data
```

路径解析不再假定包的父目录一定是源码仓库：

- 数据目录优先级：`--data-dir` > `ISSUELENS_DATA_DIR` > 当前目录 `data/` >
  源码仓库根 `data/`；都找不到语料时启动失败并提示使用 `--data-dir`/`--corpus`，
  不会静默加载别的目录。
- 夹具目录优先级：`--fixtures-dir` > `ISSUELENS_FIXTURES_DIR` > 当前目录
  `benchmarks/` > 源码仓库根 `benchmarks/` > wheel 内打包的
  `issuelens/resources/benchmarks/`。`gate`、`bench`、`compare` 都使用该目录；
  `query`/`search`/`serve`/`bench-api` 在提供 `--fixtures-dir` 且未给 `--corpus`
  时可用 `<fixtures-dir>/corpus.jsonl` 作为合成输入。
- 安装版 `issuelens gate` 无需仓库内 `benchmarks/`，使用 wheel 内脱敏夹具自检；
  也可用 `issuelens gate --fixtures-dir <benchmarks-dir>` 指定外部夹具。
- `private` 目录拒绝规则位于 `ReplayCorpus` 加载入口：同时检查规范化绝对路径与
  `resolve()` 后的真实路径，按大小写无关的路径段识别任何 `private` 目录（覆盖项目外
  `data/private/`、源码仓库、解析出的数据目录、符号链接目标及不同平台分隔符），
  公共合法语料不受影响。

首次启动会读取 `data/processed/reports.jsonl` 并构建 Stage 2 索引；完整快照的构建
时间与内存占用见第 6 节实测。可用 `--retriever bm25` 回退到更轻的 Stage 1 基线。

模拟数据快速验证可直接指向随仓库提交的合成夹具（不含真实工单文本）：

```powershell
python -m issuelens serve --host 127.0.0.1 --port 8765 --fixtures-dir benchmarks
# 等价写法：--corpus benchmarks/corpus.jsonl
Invoke-RestMethod 'http://127.0.0.1:8765/health'
Invoke-RestMethod 'http://127.0.0.1:8765/ready'
Invoke-RestMethod -Method Post -ContentType 'application/json' -Body (@{
  title = 'Pinned tabs lost after restart'
  body  = 'All pinned tabs are lost when the browser is restarted.'
  cutoff = '2021-05-02T00:00:00Z'
  top_k = 5
  include_evidence = $true
} | ConvertTo-Json) 'http://127.0.0.1:8765/search'
```

隔离 build/install 冒烟测试（不读取被忽略的 `data/`、`reports/`）：

```powershell
py -m unittest tests.test_install_smoke -v
```

该测试把已提交源码复制到临时目录（显式排除 `data/`、`reports/` 等），用
`pip wheel --no-deps --no-build-isolation --no-index` 构建 wheel，在全新 venv 中离线安装，
再从与仓库无关的空目录运行安装版 `issuelens gate` 与 `issuelens serve --data-dir ...`，
验证 wheel 内夹具、`/health`、`/ready`、`/search`、回放接口、日志脱敏与缺数据报错。

### 轻量容器

`Dockerfile` 基于 `python:3.13-slim`，不装任何第三方包，也不把 `data/`、`reports/`
打进镜像；语料通过只读卷挂载到 `/app/data/processed`，容器启动命令显式传
`--data-dir /app/data`。构建上下文很小（见 `.dockerignore`）；`issuelens` 包目录内
已包含 gate 所需的脱敏夹具资源。

```powershell
docker build -t issuelens:local .
docker run --rm -p 127.0.0.1:8765:8765 `
  -v "${PWD}/data/processed:/app/data/processed:ro" `
  issuelens:local
# 只验证接口与合成夹具时（不挂载真实数据）：
docker run --rm -p 127.0.0.1:8765:8765 `
  -v "${PWD}/benchmarks:/app/benchmarks:ro" `
  issuelens:local python -m issuelens serve --host 0.0.0.0 --port 8765 `
  --corpus /app/benchmarks/corpus.jsonl --retriever bm25
```

容器 `HEALTHCHECK` 请求 `/ready`；因为 Stage 2 索引在启动时构建，`start-period`
设为 180 秒。容器内进程以数字 UID 65532 运行。镜像不包含 `data/`/`reports/`；
不挂载数据直接启动默认 `CMD` 会以退出码 1 明确提示缺少语料（可用包内合成夹具与
`--corpus ... --retriever bm25` 自检）。

本机验证状态（2026-12-22）：`docker` CLI/daemon 不可用（Docker Desktop 已卸载，
无 Podman/nerdctl，WSL 无发行版），因此本机**没有实际执行** `docker build`/`docker run`，
镜像构建、容器内 `HEALTHCHECK` 调度与 `docker stop` 退出状态仍未实测；首次使用仍以
真实 `docker build` 输出与 `docker inspect --format '{{.State.Health.Status}}'` 为准。
已完成 Dockerfile/.dockerignore 静态核对与按 `COPY` 结果重建镜像根的替代运行，
完整快照 Stage 2 与内置合成夹具 BM25 两种模式的 `/health`、`/ready`、`POST /search`、
日志、只读挂载与 HEALTHCHECK 命令均通过，并修复了 `.dockerignore` 不排除嵌套
`issuelens/__pycache__` 的问题（`**/__pycache__/`、`**/*.py[cod]`）。精确阻塞证据、
完整命令、资源实测与已知限制见 [Docker 验证记录](docker-verification.md)。

Linux CI 真实 Docker 门禁已实现于 `.github/workflows/docker-gate.yml` 与
`scripts/docker_gate.sh`（合成夹具、只读挂载、`--memory=512m`/`--cpus=1`/`--pids-limit=128`、
HEALTHCHECK 等待、UID 65532、停止前 `running` 与真实 SIGTERM 处理标记的前后日志校验、
预期退出码 0 与日志脱敏校验，产物仅 4 个白名单摘要；访问日志 `method/path/status`
严格白名单，非法搜索 ID 与日志原值不回显），并已在公开仓库
`chenanping12-dotcom/IssueLens` 的 GitHub hosted Linux runner 上通过
（[run 51308251376](https://github.com/chenanping12-dotcom/IssueLens/actions/runs/51308251376)；
真实 Docker 构建/运行证据见[Linux CI Docker 门禁](ci-docker-gate.md)）。该 512 MiB 限制仅用于 34 条合成夹具冒烟，
完整快照仍需按下方实测另留余量。运行时未在仓库中配置容器内存/CPU/PID 限制；完整快照 Stage 2 的替代运行工作集约
630 MiB、启动约 38.6 秒（Windows 11 / Python 3.13.3），建议实际容器至少预留 1 GiB
内存余量并显式设置 `--memory`/`--cpus`/`--pids-limit`（完整快照限制未在真实 Docker 中验证）。
容器以 UID/GID 65532 运行，Linux 原生绑定挂载需保证数据文件对该 UID 可读；仍只能用
`-p 127.0.0.1:8765:8765` 发布到回环地址。

## 6. 可复跑本地性能测量

不预设硬件数字。以下命令在本地回环启动临时 HTTP 服务，按固定等距采样负载循环发送
请求，输出端到端延迟（min/mean/P50/P95/P99/max，nearest-rank）、吞吐（requests/wall
seconds）与进程内存快照（索引构建前/构建后/请求后 RSS、峰值工作集与构建增量；Windows
用 PSAPI working set，Linux 用 `/proc/self/status`，其它平台回退 `resource.ru_maxrss`），
并记录 Python 版本、平台与 CPU 逻辑核数；不输出工单正文或标签，也不写入任何硬件假设。
延迟包含 TCP 连接建立、请求发送与完整响应读取（服务为 HTTP/1.0，每个请求新建连接）。

```powershell
# 新工单 triage /search 端到端（默认 stage2，完整快照启动时先建索引）
py -m issuelens bench-api --retriever stage2 --mode search --requests 200 --warmup 20 --concurrency 1 --top-k 5

# 并发与回放接口测量；可写入 JSON 以便对比先后改动
py -m issuelens bench-api --retriever stage2 --mode search --requests 500 --warmup 20 --concurrency 4 --top-k 10 --output reports/api_bench_search_c4.json
py -m issuelens bench-api --retriever bm25 --mode query --requests 500 --warmup 20 --concurrency 4 --top-k 10 --output reports/api_bench_query_bm25_c4.json

# 小夹具快速复跑（不依赖真实快照）
py -m issuelens bench-api --corpus benchmarks/corpus.jsonl --retriever bm25 --mode mixed --requests 50 --warmup 5 --concurrency 2
```

结果随机器、语料、并发和是否附加证据而变化，请在同一环境对比改动前后，不要引用固定
数字作为承诺。本次交付在 Windows 11、Python 3.13.3、24 逻辑核、完整快照（24,758 条，SHA-256
`0b624542e3ca80735d40619bca12c7c4361ab5804a4b4c12470152f4e4d284aa`）上刷新后的**一次实测记录**
如下（仅记录，不作为预设阈值；全部 `api_bench_*.json` 已补齐 `measured_at_utc`、
`retrieval_sha256`、`candidate_sha256`、`corpus_sha256`、`qrels_sha256=null`、`config`、
`corpus_load_seconds`、`index_build_seconds`、`startup_seconds` 与 RSS）：

| 命令参数 | 请求数/并发 | 运行时 `retrieval_sha256`（前 12 位） | 启动/建索引 s | P50 ms | P95 ms | 吞吐 req/s | 索引构建增量 RSS / 请求后 RSS MB |
| --- | ---: | --- | ---: | ---: | ---: | ---: | --- |
| `--retriever stage2 --mode search --top-k 5` | 50 / 1 | `bc56d8fd5fe0` | 20.00 / 19.51 | 98.627 | 241.345 | 8.882 | 593.31 / 624.12 |
| `--retriever stage2 --mode search --top-k 5` | 100 / 4 | `bc56d8fd5fe0` | 20.94 / 20.51 | 332.899 | 980.412 | 9.827 | 592.51 / 640.59 |
| `--retriever bm25 --mode search --top-k 5` | 100 / 1 | `5a7f830fba81` | 8.33 / 7.90 | 30.791 | 61.284 | 32.149 | 182.00 / 223.32 |

三组进程启动基线 RSS 约 26.7–27.5 MB（Windows PSAPI working set）；Stage 2 建索引后
RSS 约 619–621 MB、请求后 624–641 MB（峰值 633–647 MB），BM25 建索引后约 209 MB、
请求后约 223 MB（峰值 226 MB）；`errors=0`、`qrels_used=false`、`holdout_used=false`。
旧版 `api_bench_*.json` 曾把 `candidate_sha256`（`ea72b7a4...`）或旧 BM25 哈希误写入
`retrieval_sha256` 且缺少构建/启动时间、语料哈希与配置快照，现已全部重跑修正。

在 Python 标准库线程服务下，并发 4 对 Stage 2 尾延迟明显上升（P95 约 4.1×，受 GIL 与
单请求 CPU 打分限制），吞吐仅从 8.88 升至 9.83 req/s。原始输出保存在本地
`reports/api_bench_*.json`（`reports/` 被 `.gitignore` 忽略，不随仓库分发）。本轮刷新中
Stage 2 完整快照建索引约 19.5–20.5 秒（更早一次冷启动测量约 41.4 秒），因此 `serve`
启动与容器 `start-period`（180 秒）需留足等待时间。Stage 2 文档中的历史实验延迟是检索器
单次打分统计，不等价于这里的 HTTP 端到端数字。

## 7. 验证命令

```powershell
py -m unittest tests.test_api -v            # 独立 API 测试（400/404/405/413、上限、cutoff、并发、日志、元数据）
py -m unittest tests.test_install_smoke -v  # 干净源码 -> wheel -> 全新 venv -> 已安装 gate/serve 冒烟
py -m unittest discover -s tests -v         # 完整测试（含 Stage 1、Stage 2 与安装冒烟）
py -m scripts.check_retrieval               # 编译 + 完整测试 + 合成门禁自检
py -m issuelens gate                        # Stage 1 发布门禁自检（门禁逻辑未修改）
```

## 8. 已知限制

- 默认 Stage 2 融合检索器在完整快照上构建索引需要数十秒与数百 MB 额外内存，单请求
  延迟也高于 BM25；高并发下 Python 标准库线程与 GIL 会限制吞吐。需要轻量部署时用
  `--retriever bm25`，但会失去 Stage 2 的召回增益。
- holdout 曾参与旧门禁阈值标定，存在历史污染，本次未运行或据其调参；Stage 2 增益证据
  只来自 validation 与 train rolling window 两个时间窗口及合成契约门禁，标签是弱标签，
  CI 只反映查询抽样波动。`char_tfidf_tb` 单模型因合成 `access_boundary` MRR 未达标未被
  单独提升。
- 低置信阈值是启发式 TODO(HUMAN)，不是校准概率；`empty` 只表示截止前历史中没有
  命中，不表示工单一定不重复。
- 安装版默认不再从包父目录寻找仓库数据；数据不在当前目录时需显式传
  `--data-dir`/`--corpus` 或设置 `ISSUELENS_DATA_DIR`。`--fixtures-dir` 可显式使用
  外部合成夹具；wheel/Docker 内置夹具只含脱敏合成数据，不回退到本地真实快照。
- 服务无鉴权、无 TLS、无速率限制；访问日志已改为路由模板且不记正文/标签/回放 ID，
  但请求方仍可枚举回放 ID；`/health` 与 `/query` 为兼容保留语料总数。只能本机使用。
- 文本上限为固定字符数；超长正文会被 400 拒绝而不是截断。检索只做标题/正文词项与
  字符片段匹配，不做中文分词，也不理解语义。
- 容器镜像未在本机实际构建运行（本机 Docker 不可用，见 [Docker 验证记录](docker-verification.md)）；
  Linux CI 真实 Docker 门禁与基础镜像 digest 锁定已加入（`python:3.13-slim@sha256:608ead...`），
  并已在公开仓库 `chenanping12-dotcom/IssueLens` 的 GitHub hosted Linux runner 上通过
  （[run 51308251376](https://github.com/chenanping12-dotcom/IssueLens/actions/runs/51308251376)，
  见 [Linux CI Docker 门禁](ci-docker-gate.md)）。容器以 UID 65532 运行而要求 Linux 绑定挂载数据对该 UID 可读；
  仓库未配置运行级内存/CPU/PID 限制，CI 只用 512 MiB/1 CPU/128 PID 冒烟合成夹具，
  完整快照部署仍需显式按实测设置。
