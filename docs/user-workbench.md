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
| 本机同源 live | `py -m issuelens workbench` 打开 `http://127.0.0.1:8765/` | 自由输入标题/描述（可选参考时间） | 同源 `POST /search`，默认 canonical 合成夹具；支持自定义/本地真实语料并显示非合成来源标识 |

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
`lib/contract.js` 的 adapter 之后：原始响应里的检索分数、哈希、候选规模与合成编号
不会进入产品结果对象，也不会出现在普通用户界面；未来接入统一版本 API 或云端 API
时只需替换 transport/adapter 输入，保持产品 schema 与页面状态一致。静态回放与 live
请求的原始响应逐字段相同，因此同一场景显示相同的 `status`、`evidence`、`judgment`
与候选匹配线索。当前版本不含账号、云端存储、上传、导出或真实数据接入；未来云端
部署所需的鉴权、脱敏与审计不在本阶段范围内，页面不宣称已具备这些云端能力。

### 静态回放 5 个固定场景

| 场景 id | 标题 | 实际契约结果 |
| --- | --- | --- |
| `error-code-match` | 错误码匹配 | `ok`，首条命中 `ERR_PROXY_114` |
| `paraphrase` | 同义改写 | `ok`，首条命中固定标签页丢失 |
| `time-cutoff` | 时间截止（排除自身、同刻与未来） | `ok`，不包含 `900109/900110/900111` |
| `low-confidence` | 低置信（普通 UI 使用中性演示文案；内部请求保留固定 stopword 夹具） | `low_confidence`，证据不足、保持未知 |
| `no-history` | 无历史结果 | `empty`，`empty_reason=no_candidates_before_cutoff` |

所有场景在生成时直接调用本机 `RetrievalService.search`，并再次逐字段校验；人工复核
契约夹具中的 `900116` 实时输出为 `ok`，因此没有用它充当低置信示例。

## 2. 普通用户界面与复核

- 主界面只展示：标题/描述输入（live）、相似工单的标题与描述、可由可见标题/描述
  核对的简短匹配线索、证据充分/不足、初步判定（重复/相似/无关/未知）与下一步。
- 初次打开 live 工作台时焦点位于标题输入框（表单首个控件），不跳到空结果标题；提交
  搜索后焦点移到结果标题并将加载状态滚入视野，保持键盘顺序自然。
- 检索开始时立即清空旧候选、旧复核选择与旧下一步按钮，禁用提交/清空操作并显示加载
  状态；失败时只显示错误产品结果与重试，不保留旧结果冒充本次结果，也不会在 live
  失败时静默切回静态回放。
- 工程机制、聚合评测边界、合成与真实数据区别放在页面底部默认折叠的 About 区域；
  顶部提供“普通用户 / 技术说明 / 面试演示”双视图切换：默认“普通用户”保持精简的
  B2B 工单分诊界面；切换到“技术说明 / 面试演示”后展开可解释检索取舍、分层架构图、
  3 分钟演示脚本与项目价值介绍（公开静态包仍只包含合成夹具，不含真实文本或标签）。
  `release_manifest.json` 的 `evaluation_metrics` 默认为 `unbound`；仅当构建时显式传入
  `--comparison-report` 且通过 schema、`result_sha256`、当前 `protocol_sha256`、
  基线与候选 `candidate_sha256`（拒绝自比与 `holdout`）全部核验时才写入
  `verified_bound`，否则 fail closed 拒绝绑定且页面不硬编码验证集提升数字。
  `train` 早期时间窗口聚合（非 holdout）与本地延迟均标注为离线开发快照参考；
  3 分钟演示脚本与简历介绍文案另见 [demo-script.md](demo-script.md)。
- 首屏 Hero 明确“提交问题 → 找可能重复项 → 核对短证据 → 人工决定关联”四步辅助
  分诊流程并提供主开工按钮；live 模式另附 4 个可一键预填的合成示例按钮（代理错误码、
  标签页改写、信息不足、无历史窗口）。结果区按强/相关线索与弱线索分层呈现，并展示
  可核对短证据、严格时间线索与标识/版本线索。About 明确解释常见泛词重合只表示字面接近，不构成重复证据，并说明当前无云端账号/
  存储/上传/导出能力。页首页面标识与 About 首段由当前来源分级动态生成：只有
  canonical 合成夹具或已验签的静态回放显示合成标识，自定义/真实/未知 live 来源
  不显示合成 badge。
- 页内复核匿名、仅保存在当前页面内存中：不写浏览器存储、不上传、不导出，刷新或
  切换示例即清空。复核区仅在 `ok` 且存在真实候选时显示，所有单选项默认不选；用户
  至少选择一条后才能完成本轮复核，确认信息会列出未选数量。完成后再改判会原子重置
  `reviewCompleted` 并隐藏/清空旧确认摘要，摘要计数与确认文本始终由当前复核状态和
  场景派生；清空、重新检索或切换示例同样重置复核与确认。empty 与 low-confidence
  不显示复核判定控件，明确保持“未知/证据不足”；复核区不再重复提供“重新开始”按钮，
  下一步区保持唯一的下一步/重开入口。
- 静态清单/哈希完整性校验失败时，`global-error` 警告持久可见，静态示例面板、场景
  按钮与候选内容全部不展示，来源 badge 回落为不可用/未知，且不会渲染任何不可信
  demo 数据；只保留安全的重新加载并重新校验入口。
- 低置信固定例的内部 `request` 仍保留原 stopword 夹具用于 live/静态逐字段复现，但
  bundle 另带 `display_request`（中性可理解的演示工单标题与描述）：静态查询卡片与
  普通 UI 只渲染 `display_request`，不显示原查询 `the and of`、内部 ID 或词表/stopword
  清单；静态数据源会校核 `display_request` 不含原始查询或内部 id。
- 低置信结果统一保持“未知/证据不足”，不自动给出重复、相似或无关结论；空结果
  （无历史或 `no_matching_terms`）同样保持未知，并给出调整时间、补充更具体词/标识等
  下一步。

## 3. 状态与错误映射

| 情况 | 服务/客户端信号 | 工作台显示 |
| --- | --- | --- |
| `ok` | `/search` 200 | 按可见线索给出初步判定与复核选项 |
| `low_confidence` | `/search` 200 | 低置信提示、证据不足、未知 |
| `empty/no_candidates_before_cutoff` | `/search` 200 | 参考时间前无历史、未知、可调整时间 |
| `empty/no_matching_terms` | `/search` 200 | 无可核对匹配、未知、可补充关键词 |
| 服务未就绪 | `/ready` 503 或 `/search` 503 | “本机检索服务尚未准备就绪”，重试 |
| 网络中断 | fetch 失败 | “无法连接本机检索服务”，重试；不回退静态 |
| 超时 | 客户端 12 秒超时（覆盖 fetch、响应头与响应体流读取）；非回环 `/health` 探测为 1.5 秒全生命周期超时 | “本机检索服务响应超时”，重试；响应头已到但 body 卡住也会超时；来源探测超时显示明确超时提示并允许重新加载/重试，来源 fail closed 为未知 |
| 参数错误 | 400 `invalid_request` | 输入不符合要求，修改标题/描述/时间 |
| 请求过大 | 413 `payload_too_large` | 内容过长，精简后重试 |
| 其他 HTTP 错误 | 5xx/4xx | 安全的服务暂不可用提示与重试 |
| 响应格式不符 | adapter 契约校验失败 | 不展示结果，提示无法识别 |
| 静态清单/哈希不符 | 浏览器 SHA-256 校验失败 | 持久显示全局完整性错误，隐藏静态示例面板与任何回放内容，仅提供重新加载并重新校验 |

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

```powershell
py -m issuelens workbench --host 127.0.0.1 --port 8765
py -m issuelens workbench --fixtures-dir benchmarks --retriever bm25
py -m scripts.build_demo_site                  # 重新生成包内 demo_bundle 与清单
py -m scripts.build_demo_site --check          # 校验已提交 bundle 与 live 逐字段一致
py -m scripts.build_demo_site --output-dir dist/pages
py -m unittest tests.test_workbench -v
```

`workbench` 与现有 `serve` 不同：它不读取 `--data-dir`/`ISSUELENS_DATA_DIR`，默认从
canonical 合成夹具目录读取 `corpus.jsonl`；显式 `--fixtures-dir` 可指向自定义语料
用于本机 live 验证，但会被来源分级标记为非合成，且 `scripts.build_demo_site` 只接受
canonical 合成夹具（自定义目录构建/校验会失败并提示 hash 不符）。现有 `serve` 的
默认行为、`/search`、`/query`（GET 与 POST）和 Docker CI 门禁保持不变；
`serve`/`workbench` 新增同源 `GET /` 与固定白名单静态资源，`GET /query/<query_id>`
与 `POST /query` 继续兼容；本机静态响应含 `frame-ancestors` 响应头，但 GitHub Pages
产物不含该响应头（见上节）。`/health`、`/ready` 与启动横幅的
`data_origin/synthetic/public_demo_eligible` 与 UI 使用同一分级。

## 6. 可访问性与响应式

- 语义结构：`header/main/footer`、唯一 `h1`、带 `label` 的表单控件、`fieldset/legend`
  复核选项、原生 `button type`、跳过链接与折叠 About `<details><summary>`。
- 屏幕阅读器：动态结果统一由单一 `role="status" aria-live="polite"` 播报区（`status-announcer`）
  播报，复核摘要/确认不再各挂 aria-live；校验错误 `form-error` 与完整性错误
  `global-error` 使用 `role="alert"` 且不再重复调用播报；结果区域维护 `aria-busy`。
- 表单校验失败会设置 `aria-invalid="true"` 并聚焦对应控件，输入时清除；错误提示为中文。
- 触控热区：按钮、输入框、时间范围 summary 与复核单选项标签至少 44px（`2.75rem`）高。
- 键盘与焦点：所有控件可 Tab 到达，`:focus-visible` 高对比轮廓，下一步按钮会移动焦点。
- 320px：媒体查询、流式布局、`min-width: 0`、`overflow-wrap: anywhere`、按钮全宽，
  无超过视口的固定像素宽度。

## 7. 测试与校验

```powershell
py -m unittest tests.test_workbench -v
py -m scripts.check_retrieval
py -m unittest discover -s tests -v
```

`tests/test_workbench.py` 覆盖：demo bundle 与 live `RetrievalService` 逐字段相等、
五场景真实状态与 `900116` 非低置信约束、低置信中性 `display_request` 与原始夹具隔离、
canonical 合成夹具构建门禁（自定义语料与伪造 provenance/哈希均拒绝）、live
来源分级（canonical 合成/自定义/本地真实/未知 fail closed）、静态发布清单白名单/
敏感片段排除/篡改拒绝、静态资源 HTTP 行为与既有 `/search` `/query` 兼容、HTTP
400/413/405/503 错误、CLI 默认只挂合成夹具、无障碍标记与隐私约束；存在 Node.js 时
`tests/workbench_js_test.mjs` 还会执行 JS adapter、来源分级 fail-closed 矩阵、静态
哈希与 canonical provenance 校验、live 错误映射、`onSource`/`health()` 来源回调、
超时/网络不回退静态、fetch 响应头到达后 body 永不 resolve 的超时与重试恢复，以及
静态回放与真实 HTTP `/search` 的产品结果一致性。若本机存在 Node.js 与 Chromium/Edge，
`tests/workbench_browser_test.mjs` 会以无头浏览器回归：live 首次焦点、loading 清理与
重试、timeout-json-hang、非回环 hostname 的 `/health` 头到但 body 挂起的全生命周期
超时/明确提示/重试恢复、复核完成后重复改判与清空重置确认摘要、自定义/矛盾来源 badge
与 fail-closed、低置信中性查询文案、静态完整性 global-error 持久化与不可信示例阻断、
复核默认不选/仅 `ok` 候选启用/empty 与 low-confidence 保持未知，以及 320px 无横向溢出。
