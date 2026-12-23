# IssueLens 第一版检索：基准、发布门禁与查询 API

2026-12-22 · Windows PowerShell · Python 3.13.3 · 仅标准库

第一版在 Stage 1 数据与时间回放之上交付三件事：可离线复跑的检索基准、发布门禁、本地只读查询 API。检索基线是确定性 BM25，不训练模型、不接外部服务、不读取 `data/private/`。真实快照上的数字只是基线观测，不代表最终模型效果。

## 1. 契约与边界

- **只用可见历史。** `TimeAwareBM25Index` 按共享语料表的 `(created_utc, stable id)` 顺序建立倒排索引，查询时只统计严格早于查询创建时刻的前缀：文档数、平均文档长度与每个词项的 `df` 都截断到该前缀。未来报告、同刻报告和查询自身不进入候选，也不影响更早查询的分数。
- **只读最小记录。** 检索层只拿 `ReplayRecord.id/title/body`；`retrieval.py` 与 `api.py` 不导入 `labels.py`，加载语料时 `replay.py` 会对规范化/resolve 后的路径做大小写无关检查，拒绝项目内外任何 `private` 目录（含符号链接目标与不同平台分隔符）。
- **标签只在评测处读取。** `benchmark.evaluate_real_snapshot` 才按分区读取 qrels，且只用 `direct_target_ids` 计算主指标；`related_ids` 不参与指标、特征或候选。
- **固定基准可脱离原始数据运行。** `benchmarks/corpus.jsonl`、`suite.jsonl`、`gate_policy.json` 随仓库提交，全部为虚构合成数据；`data/` 仍不进入 Git。

## 2. 固定基准覆盖

`benchmarks/suite.jsonl` 共 13 条用例、14 个预期目标，五类覆盖如下：

| 类别 | 用例数 | 覆盖内容 | 参考基线 recall@5 | 参考基线 MRR@5 |
| --- | ---: | --- | ---: | ---: |
| `rule_id` | 3 | 规则编号 `R-114` 与 `R-1140` 区分；错误码 `ERR_PROXY_114`、`NS_RENDER_404`、`ERR_SYNC_208` 与版本号 `123.0.4` 整体保留 | 1.0 | 1.0 |
| `paraphrase` | 3 | `gone/vanish/lost`、`sound/audio/silent`、`reopening/restart`、`signed out/login` 等同义改写 | 1.0 | 1.0 |
| `multi_evidence` | 2 | 一条查询同时命中两个独立历史目标；两个不同错误码各指向一个目标 | 1.0 | 0.75 |
| `access_boundary` | 3 | 自身、同刻、未来报告文本与目标相同也不可见；`+08:00` 与 `Z` 折算到同刻仍隐藏；最早时刻无更早候选时结果为空 | 1.0 | 1.0 |
| `pool_regression` | 2 | 目标位于可见池最新端；参考检索能命中，只保留最旧 3 条的回退版本必然漏掉 | 1.0 | 0.75 |
| **合计** | **13** | | **1.0** | **0.916667** |

用例加载时校验：预期目标必须严格可见，`forbidden_ids` 必须不可见；`top_k` 固定为 5；空预期用例与 `expect_empty` 一致。任一条返回自身、同刻或未来 ID 都记为 `access_leaks`，门禁要求为 0。

## 3. 发布门禁与失败版本拦截

`benchmarks/gate_policy.json` 中的覆盖、访问边界和指标下限只用于 13 条合成用例的契约回归。
门禁根据本地夹具核验语料与用例 SHA-256、逐例可见性、返回和汇总结果，并重跑报告所声明的合成变体。
默认 `py -m issuelens gate` 要求 `reference` 通过，且故意缩小候选池的 `shrunk_pool`
探针被拦截并命中 `category.pool_regression.*`。可用 `gate --variant shrunk_pool` 单独看到退出码 1。

`gate --real --no-probe` 附加验证集 BM25 快照核验，也允许指定 `--real-split train`。
`gate --report` 核验报告中附带的开发分区。真实分区只核对输入身份、结果重跑和零可见性违例。
门禁只打开 train 或 validation qrels，忽略旧报告中的 holdout 字段。
旧策略中的 `real` 阈值字段已废弃。开发集候选质量通过配对比较报告评估。

## 4. 查询 API

Python 入口：

```python
from issuelens.api import RetrievalService
service = RetrievalService.from_corpus_path("data/processed/reports.jsonl")
payload = service.query("1608435", top_k=5, include_text=True)
```

CLI 单次查询与 HTTP 服务：

```powershell
py -m issuelens query 1608435 --top-k 5
py -m issuelens query 1608435 --top-k 5 --no-text
py -m issuelens serve --host 127.0.0.1 --port 8765 --top-k 10
Invoke-RestMethod 'http://127.0.0.1:8765/health'
Invoke-RestMethod 'http://127.0.0.1:8765/query/1608435?top_k=5&text=0'
Invoke-RestMethod -Method Post -ContentType 'application/json' `
  -Body '{"query_id":"1608435","top_k":5}' 'http://127.0.0.1:8765/query'
```

HTTP 路由与约束：

| 路由 | 说明 |
| --- | --- |
| `GET /health` | liveness，返回 `status/service/version/reports/retriever/retrieval_version/retrieval_config`，不读工单文本 |
| `GET /ready` | readiness，语料非空且索引就绪时 200，否则 503，同样带 `retrieval_config` |
| `GET /query/<query_id>?top_k=10&text=1` | 返回 `query_id/created_utc/candidate_count/total_reports/top_k/retriever/retrieval_version/retrieval_sha256/candidate_sha256/results` |
| `POST /query` | JSON 体 `{"query_id": "...", "top_k": 10, "include_text": true}`，字段严格白名单 |
| `POST /search` | 新工单 triage：JSON 体 `{"title": "...", "body": "...", "cutoff": "ISO UTC", "top_k": 5, "include_evidence": false}`；响应不含全库总数 `total_reports` |

- `results` 按 `rank` 递增、分数降序、ID 升序打破平局；每项只含 `rank/id/score`，`include_text` 为真时附加清洗后的 `title/body`。不返回 `direct_target_ids`、`related_ids`、解决时间或状态。
- 未知 `query_id` 返回 404 `query_not_found`；参数错误、内容非 JSON、重复键、未知字段/查询参数返回 400；方法不支持返回 405；请求体超过 64 KiB 返回 413。
- 服务默认只绑定 `127.0.0.1`，只读、无鉴权、无 TLS，定位为本地回放/演示接口。`ReplayCorpus` 在加载时拒绝规范化/resolve 后任意 `private` 目录路径与多余字段。访问日志只记方法、固定路由模板与状态码，不记回放 ID、正文或标签。
- 索引在服务启动时一次性建立；首次启动需要读取全语料，查询本身复用该索引。
- 当前默认检索器已升级为 Stage 2 验证过的 `qtf_char_tb_rrf_eq`（可用 `--retriever bm25` 回退）；`retrieval_sha256` 绑定候选身份与 tokenizer/回放依赖源码哈希，`candidate_sha256` 为冻结候选身份。`POST /search` 的必填 `cutoff`（拒绝超微秒精度）、文本上限、状态字段、最小证据、日志安全、数据/夹具目录、容器与 `bench-api` 测量见 [triage API 与本地部署](triage-api.md)。

## 5. 真实快照比较协议

`benchmarks/comparison_protocol.json` 冻结 BM25 配置和实现身份、清洗后语料、
train/validation/holdout qrels 的 SHA-256。语料和 qrels 按实际文件字节校验，
源码使用 UTF-8 和 LF 规范化后校验。`compare` 使用冻结语料且只打开 validation qrels。
`bench --real` 可查看开发分区 BM25 聚合指标。旧版 `bench --real` 的召回率按目标计权，
当前按查询宏平均。旧报告应重新生成。

`load_protocol` 在解析后先以 canonical JSON 计算整个协议对象的 SHA-256，并与代码内可信锚点
`comparison.EXPECTED_PROTOCOL_SHA256` 做常量时间比较；仓库 `benchmarks/comparison_protocol.json`
与打包副本 `issuelens/resources/benchmarks/comparison_protocol.json` 必须字节一致并各自通过校验。
因此任何协议字段修改（包括 `bootstrap.seed`）或试图自报摘要都会被拒绝；自定义协议须通过
`load_protocol(..., expected_sha256=...)` 或 `compare(..., expected_protocol_sha256=...)`
显式提供可信摘要。

```powershell
py -m issuelens compare --output reports/comparison_validation.json
py -m issuelens compare --candidate-rankings reports/candidate_validation.json --output reports/comparison_candidate.json
```

第一条命令以 BM25 自比来验证协议。第二条读取候选生成的排序文件。排序文件形状如下，实际文件
需要覆盖 205 条验证查询，每条查询对应按排名排列的最多 20 个可见工单 ID，可返回空数组。
用 `data/processed/queries/validation.jsonl` 提供查询清单。生成候选排名时无需访问 qrels。

```json
{
  "schema": "issuelens-candidate-rankings/v1",
  "split": "validation",
  "top_k": 20,
  "corpus_sha256": "<comparison_protocol.json 中的 corpus_sha256>",
  "candidate_sha256": "<候选模型、实现、配置及排序策略清单的 SHA-256>",
  "rankings": {"1808546": ["1807984"]}
}
```

- 主指标是 macro Recall@20。对每条查询先计算命中直接目标数除以该查询的直接目标数，
  再对查询等权平均。以相同查询的候选分数减 BM25 分数，对配对差值有放回重采样。
  总体和各分层均报告两组均值、差值、样本数及 95% percentile CI。固定种子 20261222，
  每组重采样 10,000 次。零样本不报告点估计，单样本只报告点估计。
- exact-title 指查询标题经 Unicode casefold 和空白归一后与至少一个直接目标标题完全一致；
  空标题归入 no-exact-title。短文本以查询标题和正文合计不超过 20 个正则 `\w+` token 为准。
  错误码或版本使用大写下划线标识、数字错误码、十六进制值和点分版本的正则启发式。
  多目标指查询有两个以上（含两个）不同的直接目标。各维度分别分层，跨维度可重叠。
- 报告不输出工单 ID、文本、逐查询排名或 qrels 内容。报告内记录协议、输入、BM25 和候选排序的哈希。
  `result_sha256` 覆盖除此字段外的整个 JSON 对象。可用 `comparison.verify_report_digest` 检查内容，
  结合事先保留的哈希或可复跑的原始输入验证来源。
- qrels 是弱标签，未标注候选保持 unknown，`related_ids` 不参与计分。
  报告包含不同直接目标数、目标边数和最集中目标覆盖的查询数。
  CI 只反映对该快照查询的抽样波动。共享目标可能使查询相关，小分层和反复调参后的区间作描述性解读。
  合成夹具只用于契约回归。真实快照没有固定绝对涨幅验收线。

本地实跑 BM25 自比覆盖 205 条验证查询，macro Recall@20 为 0.426829，差值为 0，
95% CI 为 [0, 0]。exact-title / no-exact-title 分别为 24 / 181 条，短文本 3 条，
错误码或版本 138 条，多目标 1 条。206 条直接目标边覆盖 154 个不同目标，最集中目标对应 6 条查询。

### 最终留出评估

验证阶段结束后，先保存候选模型、代码、参数及排序策略清单及其 SHA-256，再生成 holdout 排序文件。
留出文件格式同上，将 `split` 改为 `holdout`，覆盖留出清单中的 453 条查询。
使用先前保存的清单哈希。命令会先核验该值与排序文件声明相同，然后读取留出 qrels。
哈希核对不证明清单的冻结时间，需在评估记录中保留选型结束及清单冻结的证据。

```powershell
py -m issuelens final-holdout --candidate-rankings reports/candidate_holdout.json --frozen-candidate-sha256 <清单哈希> --output reports/comparison_holdout.json
```

留出结果只用于最终报告。当前留出集曾用于旧门禁阈值，需在最终报告披露这段历史。
后续如需独立确认，应采用新的时间留出快照。这次未运行真实留出检索或计分。

## 6. 离线检查

```powershell
py -m scripts.check_retrieval
```

统一命令使用 Python 标准库，依次编译、运行完整测试及合成门禁自检。
缺少原始数据时只跳过依赖真实重建的历史验收项，比较和门禁回归使用测试夹具。
真实快照比较需本地存在冻结的处理后数据。项目目录当前未连接 Git 仓库，验证限本地执行，
无法核验 Git 基准提交、远端 CI 触发和运行结果。
