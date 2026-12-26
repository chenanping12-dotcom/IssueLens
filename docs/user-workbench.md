# 第一阶段用户工作台：静态合成回放与本机 live

第一阶段用户工作台是一套零依赖的 HTML/CSS/ES Modules 界面，放在
`issuelens/resources/web/`，由本机 `workbench` 服务与 GitHub Pages 静态站点共用。
静态公开产物只包含公开只读合成演示，不包含真实工单、真实标签、qrels、`data/private`
或旧查询 API 路由。本机 live 模式可通过 `serve` 或 `workbench --fixtures-dir`
读取其他语料，但 UI 必须按来源分级明确标识，且非 canonical 来源不能生成公开静态包。

## 1. 两种模式与共同契约

| 模式 | 入口 | 输入 | 数据来源 |
| --- | --- | --- | --- |
| 静态 hash-bound 合成回放 | GitHub Pages（`pages` workflow 发布） | 固定 5 例、只读、无自定义输入 | `data/demo_bundle.json` + `release_manifest.json`，仅 canonical 合成夹具 |
| 本机同源 live | `py -m issuelens workbench` 打开 `http://127.0.0.1:8765/` | 自由输入标题/描述（可选参考时间） | 同源 `POST /search`，默认 canonical 合成夹具；合成工作台可加 `--local-reviews` 保存复核 |

### live 来源分级与 fail closed

`RetrievalService` 在 `/health` 与 `/ready` 中返回 `data_origin`、`synthetic` 与
`public_demo_eligible`：只有语料字节 SHA-256 等于固定 canonical 合成夹具哈希
（`19eff4be8473d4c7665472fd33ef71209d00b5918af5106f5aea2493649384d4`）时才是
`synthetic_fixture`；`data/processed/reports.jsonl` 识别为 `local_real`，其他非
canonical 文件识别为 `custom_corpus`；没有路径/内存语料/未知或字段矛盾的 payload
一律按 `unknown` fail closed。前端 `classifyDataSource` 只接受完整且一致的来源字段，
任何不一致（如声称 synthetic 但 `synthetic=false`、缺少 `public_demo_eligible` 或
服务名不符）都按 `unknown` 处理，绝不显示合成标识。

`unknown`、`custom_corpus` 与 `local_real` 在 live UI 中不显示合成 badge，也不能进入
公开静态构建。`POST /search` 仍可使用这些本机语料，但页面标识和来源说明始终反映真实
分级。

两种模式共用同一套产品结果契约 `issuelens-product-result/v1`，实现在前端
`lib/contract.js` 的 adapter 之后：原始响应里的检索分数、内部哈希、候选规模、固定场景
内部查询编号不会进入产品结果对象，也不会出现在普通用户界面；adapter 只把候选的业务
工单编号（`id`）、来源标签（`evidence.source`）与创建时间（`evidence.created_utc`）
复制为 `match.ticketId`、`match.source`、`match.createdUtc` 供核对。未来接入统一版本 API
或云端 API 时只需替换 transport/adapter 输入，保持产品 schema 与页面状态一致。静态回放
与 live 请求的原始响应逐字段相同，因此同一场景得到相同的 `status`、`evidence`、
`judgment` 与候选匹配线索；这些字段保留在契约对象中供内部判断和测试使用，用户界面
只呈现候选、可核对的匹配线索、复核选项与下一步。启用历史的本机请求另带保存用的临时
`review_id`，产品结果契约和公开静态回放沿用原有字段。

### 静态回放 5 个固定场景

| 场景 id | 页面标签 | 实际契约结果 |
| --- | --- | --- |
| `error-code-match` | 错误码 | `ok`，首条命中 `ERR_PROXY_114` |
| `paraphrase` | 同义改写 | `ok`，首条命中固定标签页丢失 |
| `time-cutoff` | 时间截止（排除自身、同刻与未来） | `ok`，不包含 `900109/900110/900111` |
| `low-confidence` | 线索不足（普通 UI 使用中性演示文案；内部请求保留固定 stopword 夹具） | `low_confidence`，内部保持证据不足/未知，页面只显示候选与线索 |
| `no-history` | 无历史记录 | `empty`，`empty_reason=no_candidates_before_cutoff` |

所有场景在生成时直接调用本机 `RetrievalService.search`，并再次逐字段校验；人工复核
契约夹具中的 `900116` 实时输出为 `ok`，因此没有用它充当低置信示例。

## 2. 用户查重页面与复核

- 首屏 `h1`“工单查重工作台”与一句说明“输入工单标题和描述，查找可能重复或相似的历史
  工单。”直接交代任务；页面不再包含面试/技术说明/评测视图切换、About、架构图、
  教程式说明或原分数展示。结果区只呈现候选标题与描述、可核对的业务工单编号/来源/
  创建时间（UTC）、创建时间早于参考截止时间的核对结果、匹配线索（命中片段、时间范围、
  标识/错误码）以及下一步；证据充分度、初步判定等字段保留在产品结果对象中，但不作为
  判定标签或分组标题显示在用户页面。纯内部诊断键（`rank`/`score`/哈希/候选池等）与
  静态固定场景的内部查询编号不展示；复核历史在读取时同样显示候选业务编号与创建时间。
- 工作区包含标题（最多 512 字符）、描述（最多 8192 字符）、“查找相似工单”/“清空”
  主操作、可折叠的参考时间（UTC）与本地文本导入。主操作紧接描述字段，桌面与 320px
  手机首屏均可直接触达“查找相似工单”；窄屏下数据集卡片与示例保持完整信息但压缩间距，
  示例切换条可横向滚动。初次打开 live 工作台时焦点位于标题输入框；提交搜索后焦点
  移到结果标题并将加载状态滚入视野。校验失败会设置 `aria-invalid` 并聚焦对应字段。
- 参考截止时间在提交前由前端按与后端一致的主要边界校验（必填、UTC `Z`/`+00:00`、
  合法日期与时分秒、最多 6 位小数秒）；无效时不发起请求，在字段旁显示 inline 错误，
  自动展开“时间范围”，聚焦实际截止时间输入框并设置 `aria-invalid`，输入时清除错误。
  若服务端仍返回截止时间无效，前端错误页回退到同一字段提示与焦点，不静默回退静态。
- 保存复核成功后不再提示“可点击保存”：按钮变为禁用的“已保存到本机”，摘要与确认
  文案统一指向顶部仍可操作的“复核历史”任务入口，显示同一回执；保存失败/上下文失效
  时隐藏不可用保存动作并提示本轮未保存，不保留过期的可点击指引。
- 本机 live 模式提供“从本地文件填入”入口：浏览器内读取 `.txt` / `.md` / `.text`
  纯文本（最大 16 KB），第一行非空文本作为标题、其余作为描述，去掉 BOM、统一换行，
  超限时截断并提示；文件只在浏览器内读取，不会上传，也不会自动触发检索。静态回放
  不提供导入入口。语言说明按实际能力展示：当前仅支持英文工单检索（ASCII 词与字符
  n-gram），暂不支持中文分词，中文输入可能找不到结果。
- 使用自己有权处理的历史工单时，本机 live 表单上方显示“当前数据集”卡片（名称、
  历史工单数、时间边界、来源分级与“复核与当前数据集绑定”）。启用本机复核后点
  “导入或切换数据集”展开面板：可复制内置 3 条 JSONL 示例，或选择本地
  `.jsonl` / `.ndjson` / `.json` / `.csv` 文件（最多 2000 条、2 MB；字段仅
  `id`（数字）、`created_utc`（带时区 ISO 时间）、`title`、`body`），导入后立即
  切换为当前数据集；也可从已保存数据集列表切回初始合成数据或之前导入的数据。文件
  内容只发送到本机工作台并保存在本机应用数据目录，不进入公开静态包；扩展名、大小、
  字段、时间或重复 ID 错误会保留当前数据集和表单输入，并显示具体可修正反馈。该入口
  用于切换整个历史语料，与只把文本填入表单、不上传的 `.txt` 入口不同。
- 检索开始时立即清空旧候选、旧复核选择与旧下一步按钮，禁用提交/清空/导入操作并显示
  加载状态；失败时只显示错误产品结果与重试，不保留旧结果冒充本次结果，也不会在 live
  失败时静默切回静态回放。空结果、低置信与错误状态均提供可恢复的下一步（换示例、
  补充描述、调整时间、重试或重新开始）。
- 本机确认使用 canonical 合成夹具后显示 5 个预填示例（错误码、同义改写、时间截止、
  线索不足、无历史窗口）；选择示例即重置上一轮结果和复核，再由用户提交检索。静态
  模式固定 5 个只读示例，通过场景按钮选择。自定义语料、本地真实语料和未知来源保留
  自由输入且不显示合成标识。来源说明以一句话写明实时语料的来源分级与静态演示范围。
- 尚未保存的复核只留在当前页面，刷新或切换示例即清空。复核区仅在 `ok` 且存在候选时
  显示，所有单选项默认不选。至少选择一条后才能完成本轮复核，确认信息会列出未选数量。
  完成后再改判会原子重置 `reviewCompleted` 并隐藏/清空旧确认摘要，摘要计数与确认文本
  始终由当前复核状态和场景派生；清空、重新检索或切换示例同样重置复核与确认。
  empty 与 low-confidence 不显示复核判定控件，不自动给出结论；复核区不重复提供
  “重新开始”按钮，下一步区保持唯一的下一步/重开入口。
- 静态清单/哈希完整性校验失败时，`global-error` 警告持久可见，静态示例面板、场景
  按钮与候选内容全部不展示，来源 badge 回落为不可用/未知，且不会渲染任何不可信
  demo 数据；只保留安全的重新加载并重新校验入口。
- 低置信固定例的内部 `request` 仍保留原 stopword 夹具用于 live/静态逐字段复现，但
  bundle 另带 `display_request`（中性可理解的演示工单标题与描述）：静态查询卡片与
  用户界面只渲染 `display_request`，不显示原查询 `the and of`、内部 ID 或词表/stopword
  清单；静态数据源会校核 `display_request` 不含原始查询或内部 id。低置信结果只显示
  “匹配线索较少”及候选、线索，不展示内部证据判定标签；空结果（无历史或
  `no_matching_terms`）同样说明当前无法判断，并给出调整时间、补充更具体词/标识等下一步。
  `release_manifest.json` 的 `evaluation_metrics` 默认为 `unbound`；仅当构建时显式传入
  `--comparison-report` 且通过 schema、`result_sha256`、当前 `protocol_sha256`、
  基线与候选 `candidate_sha256`（拒绝自比与 `holdout`）全部核验时才写入
  `verified_bound`，否则 fail closed 拒绝绑定且页面不硬编码验证集提升数字。

### 本机数据集导入、切换与复核历史

通过工作区启动器选 1，或加 `--local-reviews` 启动，并在回环地址访问。检索后选择至少一个候选的判定，点“完成本轮复核”和“保存到本机”。保存回执显示复核编号，顶部出现“复核历史”任务入口；点击后按需请求 `GET /workbench/reviews`，按保存顺序查看最近 25 轮，可刷新或收起。刷新浏览器或停掉服务重启后仍可查看同一回执。数据集工具与复核历史只在显式启用本机复核时出现；公开静态回放不显示这些入口，也不会请求 `/workbench/datasets`、`/workbench/dataset` 或 `/workbench/reviews`。

当前数据集由规范化 JSONL 的内容 SHA-256 标识：相同工单集合即使文件行顺序或文件名不同，也得到同一 `dataset_id`（名称仅作展示）。复核记录绑定所属 `dataset_id`，`GET /workbench/reviews` 只返回当前数据集下最近 25 条；切换数据集会清空旧结果并隐藏其他数据集的历史，切回后同一回执重新可见。切换到其他数据集后，旧数据集的未保存 `review_id` 保存返回 `409 review_expired`；同一轮相同判定可重复保存或超时重试，只保留一条记录，返回原回执；同一轮不同判定返回 `409 review_conflict`。canonical 合成夹具的旧记录没有 `dataset_id` 时按 `corpus_sha256` 兼容匹配。

SQLite 存在当前操作系统账户的应用数据目录。Windows 为 `%LOCALAPPDATA%/IssueLens/workbench-reviews.sqlite3`，其余环境及 Windows 未设置 LocalAppData 时为 `~/.issuelens/workbench-reviews.sqlite3`。首次保存才建库，每轮保存一条记录，包含数据集 ID/名称/来源、UTC 截止与保存时间、候选 ID 与序号、判定、语料和检索身份。工单标题、描述、证据原文和账号不入库。`GET /workbench/reviews` 在读取时按当前数据集把候选 ID 解析为 `candidate_title` 与 `candidate_created_utc` 供历史列表核对，不写回 SQLite；历史保留在本机，清理时先停止服务再移除该 SQLite 文件。

数据集工具需要本机回环 Host 与同源请求，并显式启用本机复核；接口为 `GET /workbench/datasets`（当前/初始/已保存列表）、`POST /workbench/dataset`（`filename` + `content`，支持 `.jsonl`/`.ndjson`/`.json`/`.csv`，最多 2000 条、2 MB）和 `POST /workbench/dataset/select`（`dataset_id`）。导入先完整校验并规范化，再以原子写入保存到 `datasets/<dataset_id>/tickets.jsonl` 与 `meta.json`（Windows 默认 `%LOCALAPPDATA%/IssueLens/datasets/`，设置 `--local-reviews` 时为复核库同级的 `datasets/`），随后加载为当前检索语料并标记 `data_origin=custom_corpus`。也可以 `py -m issuelens workbench --dataset <文件> --local-reviews` 启动时直接导入并加载，启动横幅会列出当前数据集与数据集接口；`--dataset` 不能与 `--fixtures-dir` 同时使用。导入/切换失败不修改当前数据集，返回 `400 invalid_dataset`（附可修正字段/大小/时间错误）、`503 dataset_unavailable` 或 `404 dataset_not_found`。

公开静态回放和普通只读服务不使用此本机路径。后端启用复核历史只要求监听 `127.0.0.1` 且当前语料来源确定（canonical 合成、自定义或本地真实），自定义/真实语料仍不显示合成标识、不生成公开静态包。历史使用独立应用数据文件和工作台记录结构，离线评测读取其原有 JSONL 契约夹具。服务重启或最近 256 轮本机可复核检索的内存上下文被替换后，未保存的候选需要重新检索；已保存回执继续可查。

## 3. 状态与错误映射

| 情况 | 服务/客户端信号 | 工作台显示 |
| --- | --- | --- |
| `ok` | `/search` 200 | 候选数量与参考时间、候选标题/描述/业务编号/来源/创建时间与截止核对、匹配线索、复核选项与下一步（内部判定/诊断字段不展示） |
| `low_confidence` | `/search` 200 | “匹配线索较少，不能据此判定”与候选/线索，不显示复核判定控件 |
| `empty/no_candidates_before_cutoff` | `/search` 200 | “参考时间之前没有历史工单，当前无法判断”，可调整参考时间 |
| `empty/no_matching_terms` | `/search` 200 | “没有找到匹配的历史工单，当前无法判断”，可补充更具体的词或标识 |
| 服务未就绪 | `/ready` 503 或 `/search` 503 | “本机检索服务尚未准备就绪”，重试 |
| 网络中断 | fetch 失败 | “无法连接本机检索服务”，重试；不回退静态 |
| 超时 | 客户端 12 秒超时（覆盖 fetch、响应头与响应体流读取）；非回环 `/health` 探测为 1.5 秒全生命周期超时 | “本机检索服务响应超时”，重试；响应头已到但 body 卡住也会超时；来源探测超时显示明确超时提示并允许重新加载/重试，来源 fail closed 为未知 |
| 参数错误 | 400 `invalid_request` | 输入不符合要求，修改标题/描述/时间；无效截止时间在字段旁 inline 提示、展开时间范围并聚焦截止时间字段 |
| 请求过大 | 413 `payload_too_large` | 内容过长，精简后重试 |
| 其他 HTTP 错误 | 5xx/4xx | 安全的服务暂不可用提示与重试 |
| 响应格式不符 | adapter 契约校验失败 | 不展示结果，提示无法识别 |
| 静态清单/哈希不符 | 浏览器 SHA-256 校验失败 | 持久显示全局完整性错误，隐藏静态示例面板与任何回放内容，仅提供重新加载并重新校验 |
| 复核上下文过期或已保存不同判定 | 保存返回 409 | 分别提示重新检索或查看历史 |
| 复核存储不可用，或未收到保存回执 | 保存返回 503 或连接失败 | 保留当前选择，提示重试。同一判定成功重试仍只落一条记录 |
| 数据集文件校验失败 | 导入返回 400 `invalid_dataset` 与 `detail` | 保留当前数据集和表单输入，面板显示具体扩展名/大小/字段/时间/重复 ID 原因 |
| 数据集不可用或找不到 | 返回 503 `dataset_unavailable` / 404 `dataset_not_found` | 保留当前界面，提示稍后重试或重新选择数据集 |
| 导入或切换数据集成功 | `POST /workbench/dataset` 201 / `select` 200 | 更新当前数据集卡片、来源与时间边界，清空旧结果和未保存复核，并聚焦标题输入框 |

## 4. 静态发布与数据边界

`release_manifest.json` 采用固定白名单：只列 UI 资源（`index.html`、`styles.css`、
`app.js`、`lib/*.js`）与 `data/demo_bundle.json`，并记录每个文件的 SHA-256、
`corpus_sha256`、`retrieval_sha256`、`candidate_sha256`、场景数、`data_origin` 与
`public_data_policy`。静态页面加载时用零依赖的纯 JS SHA-256（`lib/sha256.js`）校验
bundle 哈希与清单身份，并强制要求清单/bundle 都声明 `synthetic_only`/
`data_origin=synthetic_fixture` 且 `corpus_sha256` 等于固定 canonical 合成夹具哈希；
不匹配或不一致时不渲染回放结果。`scripts.build_demo_site` 与 `build_release_dir` 在
读取语料前即拒绝 `data/` 真实路径，并在核验 canonical 字节哈希后才生成 bundle/清单，
因此自定义语料即使伪造 `synthetic=true` 或重算全部文件哈希也无法生成/通过公开包。
`data/private`、qrels、真实报告、真实工单语料与旧查询路由均不在发布目录或内容中。
用户导入的本机数据集保存到应用数据目录，不会写入 `issuelens/resources/web/`，也不会
进入 `release_manifest.json`、demo bundle 或 Pages 产物；公开静态页只渲染固定 5 个
只读合成示例，不提供自由输入、数据集导入/切换或保存复核。静态页的“公开静态回放
（只读）”说明与 live 面板在 HTML 中分离，静态模式不加载任何本机数据集或历史接口。

### 静态托管与防嵌入边界

- `index.html` 的 `<meta http-equiv="Content-Security-Policy">` 只声明可通过 meta 生效的
  指令（`default-src`、`script-src`、`style-src`、`connect-src`、`img-src`、`base-uri`、
  `form-action`）。按 CSP 规范，`frame-ancestors` 在 meta 中会被忽略，因此**没有**把它
  写进 meta，避免造成“静态页面已防嵌入”的误解。
- GitHub Pages 静态托管不提供为产物设置自定义响应头的配置，因此 Pages 站点**不提供**
  `frame-ancestors` 或 `X-Frame-Options` 响应头。公开 Pages 回放只包含公开只读合成
  演示，不含敏感数据，也不宣称具备 anti-framing 防护。
- 本机 `workbench`/`serve` 由 `issuelens/api.py` 发送响应头
  `Content-Security-Policy: ...; frame-ancestors 'none'` 与 `X-Frame-Options: DENY`；
  这仅覆盖该本机/自托管 HTTP 服务，不覆盖 GitHub Pages。
- `TODO(server-header)`：未来若将静态站点改为自托管或放在反向代理/CDN 后，需在服务器
  响应头层配置 `Content-Security-Policy: ...; frame-ancestors 'none'` 与
  `X-Frame-Options: DENY`；在完成并验证该配置前，自托管部署同样不能宣称防嵌入生效。

GitHub Pages 工作流 `.github/workflows/pages.yml` 运行工作台测试后执行：

```powershell
py -m scripts.build_demo_site --output dist/pages
```

脚本只复制白名单静态资源并重新用当前 `RetrievalService` 生成合成 bundle 与清单，
通过 `verify_release` 后上传 Pages 产物。需要仓库在 GitHub 设置中启用 GitHub Actions
作为 Pages 来源；本任务按约定不创建或推送 commit。

本机静态预览（不启动 API）可运行任意静态文件服务器并显式加 `?mode=static`，例如：

```powershell
py -m http.server 8000 --directory issuelens/resources/web
# 打开 http://127.0.0.1:8000/?mode=static
```

## 5. 本机命令

在简历工作区可双击根目录「启动项目演示.bat」，选 1 打开本机工作台。仅检出 IssueLens 仓库时使用以下命令。

```powershell
py -m issuelens workbench --host 127.0.0.1 --port 8765
py -m issuelens workbench --host 127.0.0.1 --port 8765 --local-reviews
py -m issuelens workbench --host 127.0.0.1 --port 8765 --local-reviews --dataset examples/team_tickets.jsonl
py -m issuelens workbench --fixtures-dir benchmarks --retriever bm25
py -m scripts.build_demo_site                  # 重新生成包内 demo_bundle 与清单
py -m scripts.build_demo_site --check          # 校验已提交 bundle 与 live 逐字段一致
py -m scripts.build_demo_site --output-dir dist/pages
py -m unittest tests.test_workbench -v
```

`examples/team_tickets.jsonl` 是与页面内置示例一致的 3 条合成小数据集，可直接用于
本机导入：打开 http://127.0.0.1:8765/ 后展开“导入或切换数据集”，复制页面 JSONL
示例保存为 `.jsonl` 导入，或直接使用 `--dataset`。标题输入
`Proxy failure with ERR_PROXY_114`、描述填复现步骤；参考时间填
`2024-01-06T00:00:00Z` 时仅 1 月 5 日的代理工单可见，填
`2024-02-10T14:30:00Z` 时同刻的固定标签页工单仍被排除，填
`2024-03-01T00:00:00Z` 时同刻的登录 502 工单仍被排除；可据此核对候选原文、错误码
与时间范围。保存后重复提交/重试或重启都会返回同一保存回执。无效文件（缺少字段、
错误时区、重复 ID、超过 2 MB 或 2000 条）会返回具体错误且不改动当前数据集。

`workbench` 与现有 `serve` 不同：它不读取 `--data-dir`/`ISSUELENS_DATA_DIR`，默认从
canonical 合成夹具目录读取 `corpus.jsonl`；显式 `--fixtures-dir` 可指向自定义语料
用于本机 live 验证，但会被来源分级标记为非合成，且 `scripts.build_demo_site` 只接受
canonical 合成夹具（自定义目录构建/校验会失败并提示 hash 不符）。`--dataset` 会把
文件校验后保存到按内容哈希命名的本机数据集目录并作为当前语料加载，不能与
`--fixtures-dir` 同时使用；单独使用 `--dataset` 可检索但不启用导入/复核历史，需要
保存复核时同时加 `--local-reviews`。现有 `serve` 的
默认行为、`/search`、`/query`（GET 与 POST）和 Docker CI 门禁保持不变；
`serve`/`workbench` 新增同源 `GET /` 与固定白名单静态资源，`GET /query/<query_id>`
与 `POST /query` 继续兼容；本机静态响应含 `frame-ancestors` 响应头，但 GitHub Pages
产物不含该响应头（见上节）。`/health`、`/ready` 与启动横幅的
`data_origin/synthetic/public_demo_eligible`、`dataset` 与 UI 使用同一分级。

## 6. 可访问性与响应式

- 语义结构：`header/main/footer`、唯一 `h1`、带 `label` 的表单控件、`fieldset/legend`
  复核选项、原生 `button type`、跳过链接、可折叠的参考时间 `<details><summary>` 与按需
  展开的复核历史区域。
- 屏幕阅读器：动态结果统一由单一 `role="status" aria-live="polite"` 播报区（`status-announcer`）
  播报，复核摘要/确认不再各挂 aria-live；校验错误 `form-error` 与完整性错误
  `global-error` 使用 `role="alert"` 且不再重复调用播报；结果区域维护 `aria-busy`。
  保存中、保存成功（含回执与复核历史入口）和保存失败都会更新同一播报区，成功提示不再
  残留“可保存到本机”的旧指令。
- 表单校验失败会设置 `aria-invalid="true"` 并聚焦对应控件，输入时清除；错误提示为中文。
- 触控热区：按钮、输入框、时间范围 summary 与复核单选项标签至少 44px（`2.75rem`）高。
- 键盘与焦点：所有控件可 Tab 到达（标题 → 描述 → 查找相似工单 → 清空 → 时间范围 →
  本地导入），主操作紧随输入字段且桌面/320–390px 手机首屏可达；`:focus-visible` 高对比
  轮廓，下一步按钮会移动焦点，无效截止时间聚焦实际字段并展开时间范围。
- 响应式：820px 以下切为单列；320–390px 媒体查询、流式布局、`min-width: 0`、
  `overflow-wrap: anywhere`、按钮全宽，无超过视口的固定像素宽度。已保存数据集的标签与
  选择框在窄屏保持同行同宽、标签紧邻选择框上方；打开复核历史后，历史条目渲染完成会将
  首条详情带入视口，390×844 下主操作与保存按钮不裁切。

## 7. 测试与校验

```powershell
py -m unittest tests.test_workbench -v
py scripts/capture_workbench_screenshots.py   # 重新生成 docs/screenshots/ 下的真实浏览器截图
py -m scripts.check_retrieval
py -m unittest discover -s tests -v
```

截图脚本在临时回环端口启动 canonical 合成工作台并附带隔离的临时 SQLite 复核库，
通过 headless Edge/Chrome 捕获桌面首屏、本地导入、候选与复核（含业务编号/来源/创建
时间核对）、按需复核历史、静态回放、低置信状态和 320px 窄屏，产出
`docs/screenshots/01-live-desktop-empty.png` 至 `07-live-mobile-320.png`。截图只包含
公开的 5 个合成示例与测试复核记录，不携带真实工单或用户本机历史数据库。

`tests/test_workbench.py` 覆盖：demo bundle 与 live `RetrievalService` 逐字段相等、
五场景真实状态与 `900116` 非低置信约束、低置信中性 `display_request` 与原始夹具隔离、
canonical 合成夹具构建门禁（自定义语料与伪造 provenance/哈希均拒绝）、live
来源分级（canonical 合成/自定义/本地真实/未知 fail closed）、静态发布清单白名单/
敏感片段排除/篡改拒绝、静态资源 HTTP 行为与既有 `/search` `/query` 兼容、HTTP
400/413/405/503 错误、CLI 默认只挂合成夹具、无障碍标记与隐私约束；本机数据集部分
额外覆盖 JSONL/JSON/CSV 解析与 canonical 身份、字段/大小/行数/重复 ID 拒绝、导入
HTTP 校验与错误不回显本机路径、严格时间边界、数据集切换隔离历史、跨数据集旧复核
过期、并发保存与超时重试幂等、SQLite 不存工单正文、重启/CLI `--dataset` 后同一回执
可查、无效 `--dataset` 文件可操作报错，以及产品负责人
`Proxy failure with ERR_PROXY_114` 检索—核对—保存—重启验收流程。存在 Node.js 时
`tests/workbench_js_test.mjs` 还会执行 JS adapter、来源分级 fail-closed 矩阵、静态
哈希与 canonical provenance 校验、live 错误映射、`onSource`/`health()` 来源回调、
数据集端点/错误码映射、超时/网络不回退静态、fetch 响应头到达后 body 永不 resolve 的
超时与重试恢复，以及静态回放与真实 HTTP `/search` 的产品结果一致性。若本机存在
Node.js 与 Chromium/Edge，`tests/workbench_browser_test.mjs` 会以无头浏览器回归：
首屏单句与桌面双栏布局、900px/1280px 桌面与 320/390px 手机首屏“查找相似工单”可达性、
键盘 Tab 顺序（标题→描述→提交→清空→时间范围→本地导入）、浏览器内本地文本导入
（填表/大小限制/不自动检索）、390×844 下搜索/复核/保存/历史主操作不裁切、保存成功
读屏播报与失效文案清理、320/390px 历史首条详情滚动可见、窄屏已保存数据集标签/选择框
配对、静态低置信 390px 按钮与候选核对、live 首次焦点、loading 清理与重试、timeout-json-hang、
非回环 hostname 的 `/health` 头到但 body 挂起的全生命周期超时/明确提示/重试恢复与
输入保留、候选业务编号/来源/创建时间与严格截止核对、无效截止时间 inline 提示/展开
时间范围/聚焦实际字段/不发请求、保存前确认与保存成功后按钮/摘要/确认/历史入口状态
一致、复核完成后重复改判与清空重置确认摘要、自定义/矛盾来源 badge 与 fail-closed、
低置信中性文案、空结果、表单校验、静态完整性 global-error 持久化与不可信示例阻断、
复核默认不选/仅 `ok` 候选启用/empty 与 low-confidence 不自动判定、按需打开的复核
历史（刷新后仍可见且窄屏可读）、当前数据集卡片与可复制 JSONL 示例、扩展名/大小/
服务端校验错误反馈、数据集导入/切换/重选后同一回执重新可见、历史按数据集标注与
过滤、重载后状态保持，以及 1280px 桌面与 320px 无横向溢出。可复跑证据与命令见
[本机自有工单数据集验证报告](local-dataset-workbench-report.md) 与
[候选核对与表单指引验证报告](candidate-verification-report.md)。
