# 本机自有工单数据集验证报告

本轮把工作台从“只读合成回放”推进到小团队可实际使用的本机查重流程：用户可以在
本机导入了自己有权处理的历史工单，切换当前数据集，用新工单实时查重、核对候选原文与
线索、做人工判定并显式保存，重启或刷新后查看同一回执；公开静态入口仍然只提供固定
5 个只读合成示例。验证没有引入聊天模型、在线服务或真实用户数据；所有测试使用仓库内
合成夹具、临时 SQLite 与临时应用数据目录。

## 1. 实际使用路线

### 1.1 页面导入（推荐）

```powershell
py -m issuelens workbench --host 127.0.0.1 --port 8765 --local-reviews
```

1. 打开 http://127.0.0.1:8765/，确认顶部“当前数据集”显示初始合成夹具（34 条历史工单、
   时间边界 `2020-01-01T00:00:00Z` 至 `2021-07-02T00:00:00Z`、合成演示数据）。
2. 点“导入或切换数据集”，可复制内置 3 条 JSONL 示例保存为 `.jsonl` 文件，或直接选择
   仓库内同内容的 [`examples/team_tickets.jsonl`](../examples/team_tickets.jsonl)。
3. 导入成功后卡片更新为 `team_tickets.jsonl`（3 条、来源“自定义本地工单”、时间边界
   `2024-01-05T09:00:00Z` 至 `2024-03-01T08:15:00Z`、复核与当前数据集绑定），旧结果
   被清空，焦点回到标题输入框。
4. 标题填 `Proxy failure with ERR_PROXY_114`，描述填复现步骤（例如“After enabling the
   local proxy, every request fails with ERR_PROXY_114. Repro: 1) start dev server
   2) open proxy settings 3) request /api/health.”）。参考时间填
   `2024-01-06T00:00:00Z` 时只有 1 月 5 日的代理工单可见；填
   `2024-02-10T14:30:00Z` 时同刻的固定标签页工单仍被排除；填
   `2024-03-01T00:00:00Z` 时同刻的登录 502 工单仍被排除。
5. 搜索结果展示候选标题、原始正文片段和 `ERR_PROXY_114` 线索；选择“重复”，点“完成
   本轮复核”和“保存到本机”，记录保存回执中的复核编号。
6. 再点一次保存或模拟超时后重试，只保留一条记录并返回同一回执；刷新页面、重启服务
   后点“复核历史”，同一编号仍在且标注“数据集 team_upload.jsonl”/当前数据集名称。
7. 切换到初始合成数据集，复核历史只显示初始数据集的记录（该自定义记录隐藏）；切回
   保存过的自定义数据集后同一回执重新可见。切到其他数据集后，旧数据集的未保存复核
   编号保存返回 `409 review_expired`。

### 1.2 启动时直接加载文件

```powershell
py -m issuelens workbench --host 127.0.0.1 --port 8765 --local-reviews --dataset examples/team_tickets.jsonl
```

`--dataset` 会先按导入规则校验并保存到本机应用数据目录（按内容哈希命名），再作为当前
语料加载；启动横幅会给出 `dataset`、`data_origin=custom_corpus`、`local_reviews=true`
和数据集接口。只加 `--dataset` 不加 `--local-reviews` 时仍可检索但不能保存复核/使用
页面导入。`--dataset` 与 `--fixtures-dir` 互斥。无效文件（缺字段、错误时区、重复 ID、
超 2 MB/2000 条）退出非零，stderr 给出可修正原因且不含本机绝对路径或 traceback。

## 2. 数据、来源与边界

- **数据集身份**：`.jsonl`/`.ndjson`/`.json`/`.csv` 经严格校验后规范化为 `id`、
  `created_utc`、`title`、`body` 四字段并按 `(created_utc, id)` 排序；`dataset_id` 是
  规范化 JSONL 的 SHA-256。行顺序或文件名不同的同一集合得到同一身份，名称只作展示。
- **导入约束**：最多 2000 条、2 MB；`id` 仅数字且最长 32 字符、标题非空且最长 512、
  正文最长 8192、`created_utc` 必须带时区；拒绝重复 ID、未知字段、缺少字段、NUL、
  空文件和不支持的扩展名。CSV 表头须为这四个字段，支持 UTF-8 BOM。
- **本机保存**：文件保存在应用数据目录的 `datasets/<dataset_id>/tickets.jsonl` 与
  `meta.json`（Windows 默认 `%LOCALAPPDATA%/IssueLens/datasets/`，可由
  `--local-reviews` 的复核库同级目录推导）；SQLite 仍为本机应用数据目录的
  `workbench-reviews.sqlite3`，只有显式保存才建库。
- **复核绑定**：SQLite 记录保存 `dataset_id`（及兼容用 `corpus_sha256`）、数据集名称、
  来源、截止/保存时间、候选 ID/序号、判定与检索身份；不保存标题、描述、证据正文或
  账号。`GET /workbench/reviews` 只返回当前数据集最近 25 条，候选标题读取时按当前
  语料解析，不写回数据库。旧 canonical 合成记录缺 `dataset_id` 时按
  `corpus_sha256` 兼容。
- **严格时间边界**：候选必须严格早于参考截止时间，同刻和未来记录均不可见；数据集
  元数据公开其最小/最大时间，搜索返回实际 `cutoff_utc`。
- **来源分级**：导入数据集标记 `custom_corpus`、`synthetic=false`、
  `public_demo_eligible=false`，不显示合成徽标；只有字节哈希等于 canonical 合成夹具
  才标记 `synthetic_fixture`。`/health`、`/ready`、启动横幅和页面卡片共用同一身份。
- **本机接口边界**：`GET /workbench/datasets`、`POST /workbench/dataset`、
  `POST /workbench/dataset/select` 需要回环 Host、同源/缺省 Origin 且显式启用本机
  复核；不满足返回 404，错误请求不会创建数据集或修改当前数据集。访问日志只记录固定
  路由模板，不记录工单正文、文件名、标题、复核编号或本机路径。
- **公开静态边界**：`issuelens/resources/web/` 仍只包含白名单 UI 资源和 canonical
  合成 bundle/清单。自定义数据集保存在应用数据目录，不会进入 bundle、清单或 Pages
  产物；静态页不渲染数据集卡片/导入面板/复核历史，也不请求 `/workbench/*`，只提供
  固定 5 个只读合成示例。`scripts.build_demo_site` 仍只接受 canonical 合成夹具。
- **现有用户数据**：默认行为不变；测试全部在临时目录运行，CLI 子进程隔离
  `LOCALAPPDATA`；未读取 `data/processed`、`data/private`、真实 qrels 或现有用户复核库。

## 3. 实测内容与结果

### 3.1 产品负责人代理故障场景（canonical 合成夹具）

`tests.test_workbench.ProductOwnerProxyAcceptanceTest` 在本机回环真实服务上完成：

- `/health` 报告 34 条历史、时间范围 `2020-01-01T00:00:00Z` 至
  `2021-07-02T00:00:00Z`、`synthetic_fixture`。
- 新工单标题 `Proxy failure with ERR_PROXY_114` 加复现描述、截止
  `2021-07-01T00:00:00Z` 搜索得到 `ok`；首选候选 `900104`（原标题同名，正文片段含
  `Requests fail with ERR_PROXY_114`），候选 `900003` 的正文片段也含 `ERR_PROXY_114`；
  所有候选创建时间严格早于截止。
- 截止改为 `2021-03-01T00:00:00Z` 时，同刻的 `900104` 不再出现，所有候选严格早于该
  时刻；截止 `2020-01-01T00:00:00Z` 时返回 `empty/no_candidates_before_cutoff`、
  0 条结果且不签发 `review_id`。
- 弱证据查询 `the and of` 返回 `low_confidence`、有候选但不签发 `review_id`，不提供
  人工复核入口。
- 选择候选 `900104` 为 `duplicate` 保存：`201`，回执绑定复核编号、数据集 ID/名称、
  截止与候选数；3 个并发相同重试全部 `200` 且回执逐字段相同；历史仅 1 条，读取时
  解析候选标题。
- 重启服务（同一 SQLite 文件）后历史仍为同一条、`reviewed_at` 相同；再次重试仍
  `200` 且不追加；不同判定 `409 review_conflict`。SQLite 字节中不含
  `ERR_PROXY_114` 或复现文本，访问日志不含查询正文、复核编号。
- `/data/demo_bundle.json` 不含本机复核字段或复核库引用，公开静态包边界未改变。

### 3.2 新建小型工单数据集（`examples/team_tickets.jsonl`）

`LocalDatasetParserTest` 与 `LocalDatasetWorkflowTest` 使用 3 条新建合成小数据集及 4 条
带同刻/未来边界的测试集验证：

- JSONL、重排行序的 JSONL、CSV、JSON 数组、JSON 对象（`tickets`）解析得到同一
  `dataset_id`；仓库内示例文件与页面可复制示例逐行一致。
- 拒绝未知/缺失字段、超长标题/正文、非数字 ID、空标题、无时区时间、重复 ID、坏 JSON、
  超 2 MB、超 2000 条、不支持扩展名、NUL/空内容；错误为中文、可操作、不回显绝对路径。
- HTTP 导入成功返回 `201` 和来源 `custom_corpus`、4 条、最小/最大时间、绑定字段；
  `/health`、`/ready` 的 `dataset` 与 `local_reviews=true` 同步更新。
- 截止 `2024-02-01T09:00:00Z` 时仅 `101` 可见（同刻 `103` 与未来 `104` 均被排除），
  证据含标题、正文片段与 `ERR_UPLOAD_500`。
- 并发保存/重复保存只落一条；切换回初始合成数据集后历史为空、旧复核编号
  `409 review_expired`；重选保存过的自定义数据集后同一回执恢复；不同判定
  `409 review_conflict`。SQLite 不含标题、正文、错误码文本。
- 导入失败（扩展名、字段、时区、ID、JSON、空文件、超限）均返回 `400 invalid_dataset`
  和具体原因，当前数据集、已保存列表、SQLite 均保持不变；跨源请求返回 404。
- 用仓库内 `examples/team_tickets.jsonl` 本身导入后，以标题
  `Proxy failure with ERR_PROXY_114` 和复现描述在截止 `2024-01-06T00:00:00Z` 检索得到
  `ok` 且唯一候选 `1001`（标题/正文片段含错误码与 `Repro:`）；截止
  `2024-02-10T14:30:00Z` 时同刻的 `1002` 被排除，改为 `2024-02-10T14:30:01Z` 后
  `1002` 成为首选；保存后重复提交返回同一回执、历史仍为 1 条。
- 重启后重新从同一数据集文件与 SQLite 启动，历史为同一回执；重复 POST 返回 `200`
  且 `reviewed_at` 不变。
- CLI `--dataset` 子进程在隔离 `LOCALAPPDATA` 下启动，横幅/健康检查/搜索/落盘数据集
  路径正确；坏文件返回非零且 stderr 有“字段不符”且无 traceback、无临时绝对路径；
  `--dataset` 与 `--fixtures-dir` 冲突返回非零并提示冲突。

### 3.3 浏览器回归（335 条断言）

`tests/workbench_browser_test.mjs` 在真实无头 Chromium/Edge 中验证；本机复核部分对接
真实 Python 服务，数据集 UI 部分对接独立本机 mock 服务：

- 静态公开视图明确显示“公开静态回放（只读）”和“不支持自由输入、导入数据集或保存
  复核”，隐藏 live 面板/数据集工具/历史，不请求 `/workbench/reviews`。
- 数据集卡片初始显示名称、条数、时间边界、来源与绑定；展开面板可复制 3 行 JSONL
  示例；不支持扩展名（`.txt`）、超 2 MB、服务端校验失败分别显示错误，保留当前数据集
  与表单输入，面板保持打开。
- 导入示例文件后卡片/徽标/来源说明切换为自定义数据集，成功提示命名当前数据集，面板
  关闭并聚焦标题输入框。
- 自定义数据集检索候选标题与错误码、选择重复/完成/保存、历史显示所属数据集和同一
  回执编号；切回初始数据集清空旧结果且历史为空；重选自定义数据集恢复同一回执；重载
  页面后当前数据集与回执保持一致。
- 320px 窄屏下数据集面板与示例、历史列表、表单/结果均无横向溢出。
- 保留既有回归：本地文本导入（填表/16 KB 限制/不自动检索）、loading 清理、12 秒
  timeout-json-hang 后重试、非回环 hostname 的 `/health` 全生命周期超时恢复、输入
  保留、表单校验 `aria-invalid` 与焦点、低置信/空结果中性文案、复核默认不选/改判
  原子重置、完整性 global-error 阻断。

### 3.4 JS 单元与契约测试（294 条断言）

`tests/workbench_js_test.mjs` 新增覆盖 `listDatasets()`、`importDataset(filename,
content)`、`selectDataset(datasetId)` 的路径/请求体/返回，以及 `invalid_dataset`、
`dataset_unavailable`、`dataset_not_found` 的 `LiveRequestError` 错误码、状态与
`detail` 保留；原有静态回放/live 一致性、fail-closed、超时与错误映射继续通过。

## 4. 可复跑命令与观察结果

在仓库根目录执行（Windows PowerShell 先设 `$env:PYTHONUTF8=1` 便于中文输出）：

```powershell
# 1. 静态发布包与 live 逐字段一致
py -m scripts.build_demo_site --check
# 观察：工作台 demo_bundle 与静态发布清单校验通过

# 2. 工作台全部 Python 测试（含真实无头浏览器与真实 SQLite 重启）
py -m unittest tests.test_workbench -v
# 观察：Ran 27 tests in ~36s, OK

# 3. 只跑本轮关键验收类
py -m unittest tests.test_workbench.LocalDatasetParserTest tests.test_workbench.LocalDatasetWorkflowTest tests.test_workbench.ProductOwnerProxyAcceptanceTest -v
# 观察：10 tests OK

# 4. JS 单元/契约测试
node tests/workbench_js_test.mjs
# 观察：workbench JS tests passed (294 assertions)

# 5. 全量测试（含 Stage 1/2、API、安装冒烟等）
py -m unittest discover -s tests -v
# 观察：Ran 187 tests in ~136s, OK (skipped=2)

# 6. 可选：重新生成真实浏览器截图
py scripts/capture_workbench_screenshots.py
# 观察：7 张截图写入 docs/screenshots/（canonical 合成夹具 + 临时 SQLite）
```

本轮实际执行记录：

- `py -m scripts.build_demo_site` 与 `--check`：通过。
- `py -m unittest tests.test_workbench -v`：27 项通过（约 36 秒）。
- `py -m unittest discover -s tests -v`：187 项通过、2 项跳过（约 136 秒）。
- `node tests/workbench_js_test.mjs`：294 条断言通过。
- 无头浏览器脚本直接运行（真实 Python 复核服务 + mock 数据集服务）：
  `workbench browser tests passed (335 assertions)`。
- 截图脚本重新生成 `docs/screenshots/01-live-desktop-empty.png` 至
  `07-live-mobile-320.png`。

## 5. 主要改动与限制

- 新增 `issuelens/local_datasets.py`（解析、校验、规范化、哈希身份、原子存取）；
  `issuelens/api.py` 增加本机数据集接口、数据集/来源元数据与复核门禁调整；
  `issuelens/workbench_reviews.py` 增加 `dataset_id` 绑定与按数据集过滤历史；
  `issuelens/__main__.py` 增加 `--dataset` 启动入口与错误反馈；前端增加当前数据集卡片、
  导入/切换面板、示例复制、错误反馈与数据集标注的历史；新增示例文件
  `examples/team_tickets.jsonl` 与测试/文档。
- 限制：仍只支持英文检索（无中文分词/学习排序）；导入数据集仅本机回环同源、无账号/
  TLS/云同步；文件保存在本机应用数据目录，删除前先停服务并移除对应目录与 SQLite；
  同一内容即使以不同文件名导入仍共享同一 `dataset_id` 与复核历史，名称仅作展示；
  公开静态入口保持只读合成回放，不支持自由输入、数据集导入或保存复核。
