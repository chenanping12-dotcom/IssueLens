# IssueLens · 时间回放数据、检索基准与 triage 查询 API

一张 Firefox 缺陷单刚提交时，哪些历史工单可以作为查重候选？IssueLens 按创建时间回放工单流，
将清洗后的快照文本与重复关系分开保存。Stage 1 交付数据校验、清洗、时间回放和审计；
Stage 2 交付可复跑检索候选实验；本地服务把通过检验的检索器接到新工单 triage 流程，
同时保留 Stage 1 的 `query_id` 回放 API。

默认快照有 **24,758 张可回放工单**，其中 **1,732 张**有可评测的直接目标。
[Stage 1 验收记录](docs/stage1-review.md) 说明了多目标关联的计数差异、逐查询核对结果和业务取舍；
[第一版检索说明](docs/retrieval-benchmark.md) 记录基准类别、门禁拦截证据、真实快照基线与限制；
[Stage 2 实验报告](docs/retrieval-experiments.md) 记录 CPU 离线候选对比；
[triage API 与本地部署](docs/triage-api.md) 说明新接口、安全边界、容器与测量命令；
本机无 Docker 时的精确阻塞探测、静态核对与替代可执行验证见
[Docker 验证记录](docs/docker-verification.md)；
Linux CI 真实 Docker 构建/运行门禁（workflow、资源限制、日志脱敏与真实 GitHub runner 证据）见
[Linux CI Docker 门禁](docs/ci-docker-gate.md)；
[人工复核与可信评测闭环](docs/human-review.md) 定义脱敏复核 JSONL schema、导入校验、
合成契约夹具与只读离线评估指标；
[错误分析与运维证据](docs/error-analysis.md) 记录统一低置信阈值（`0.02`）、离线
`error-analysis` 分层结果、刷新后的 API 运维基准元数据与路径防护合并说明；
[第一阶段用户工作台](docs/user-workbench.md) 记录零依赖静态合成回放（GitHub Pages）
与同源 live `POST /search` 双模式、产品结果契约、5 个固定场景、本机可选的 SQLite 复核历史、live
来源分级与 fail-closed、canonical 合成夹具哈希门禁和静态发布清单边界；查重页改版的
可复查运行、真实浏览器截图与验证记录见[改版验证报告](docs/workbench-redesign-report.md)；
小团队自有工单数据集导入、复核绑定与重启验证见
[本机自有工单数据集验证报告](docs/local-dataset-workbench-report.md)；
候选核对字段、无效截止时间指引与首屏/保存状态回归见
[候选核对与表单指引验证报告](docs/candidate-verification-report.md)。
当前默认检索器是 `qtf_char_tb_rrf_eq`（BM25F + 标题/正文字符 n-gram
TF-IDF 等权 RRF），可用 `--retriever bm25` 回退到 Stage 1 BM25；尚未训练排序或向量模型。
默认检索器身份与已受历史污染的 holdout 隔离状态均未改变；历史冻结 validation 实验记录
使用旧 `protocol_sha256`（与当前冻结协议 hash 不匹配，且根目录
`reports/comparison_validation.json` 仅为 BM25 自比 `delta=0`），**非当前版本验证，
不得用于面试或对外证明当前提升**（档案见 [Stage 2 历史实验记录](docs/retrieval-experiments.md)）。
`train` 早期训练窗口聚合（非 holdout，同源冻结快照，非完全独立未见测试集）仅作本地开发
快照观测；人工复核夹具为合成契约数据，不是真实标注。

## 环境与命令

需要 Python 3.11+，只用标准库。以下命令已在 Windows PowerShell 和 Python 3.13.3 上验证。
从项目根目录运行。已有两份原始文件时可跳过首次下载，直接从离线校验开始。

```powershell
py -m compileall -q issuelens tests scripts
py -m issuelens fetch --download       # 首次获取缺失的原始文件并校验（仅缺失时联网）
py -m issuelens fetch                  # 之后仅离线校验本地 data/raw
py -m issuelens build                  # 离线重建 data/processed、data/private 与 reports
py -m issuelens replay 1608435 --check 1608036 1608435 1608473
py -m issuelens bench                  # 固定合成检索基准（无需原始数据，可离线复跑）
py -m issuelens gate                   # 发布门禁自检：参考版本通过，缩小候选池版本被拦截
py -m issuelens gate --variant shrunk_pool   # 单独评估故障版本，预期返回 1
py -m issuelens bench --real            # 可选：附加本地快照验证集基线（需先 build）
py -m issuelens gate --real --no-probe  # 可选：核验本地开发分区身份、复跑与可见性
py -m issuelens review-validate      # 校验合成人工复核夹具的脱敏 schema/哈希/可见性
py -m issuelens review-eval          # 只读评估合成复核夹具并输出分层指标与结果哈希
py -m issuelens error-analysis --split both --retriever stage2 --output reports/error_analysis_stage2.json --markdown reports/error_analysis_stage2.md
py -m issuelens compare --output reports/comparison_validation.json # BM25 自比
py -m scripts.check_retrieval        # 编译、完整测试、合成门禁自检
py -m issuelens query 1608435 --top-k 5 # 对处理后的语料执行一次时间回放检索
py -m issuelens search --title "Pinned tabs lost after restart" --cutoff 2024-01-01T00:00:00Z --top-k 5 --include-evidence
py -m issuelens serve --host 127.0.0.1 --port 8765   # 本地只读回放 + 新工单 triage 检索 API
py -m issuelens workbench --host 127.0.0.1 --port 8765  # 第一阶段用户工作台（默认只挂合成夹具，打开 http://127.0.0.1:8765/）
py -m issuelens workbench --host 127.0.0.1 --port 8765 --local-reviews  # 本机工作台可保存复核
py -m issuelens workbench --host 127.0.0.1 --port 8765 --local-reviews --dataset examples/team_tickets.jsonl  # 导入并检索自己的小团队工单
py -m issuelens workbench --host 127.0.0.1 --port 8765 --dataset examples/team_tickets.jsonl  # 仅加载数据集，不保存复核
py scripts/capture_workbench_screenshots.py   # 重新生成 docs/screenshots/ 真实浏览器截图
py -m scripts.build_demo_site          # 用当前 RetrievalService 重新生成合成回放 bundle 与静态发布清单
py -m scripts.build_demo_site --check  # 校验已提交 bundle 与 live 检索逐字段一致
py -m scripts.build_demo_site --output-dir dist/pages  # 生成仅含白名单合成资源的 Pages 产物
py -m issuelens bench-api --mode search --requests 200 --warmup 20 --concurrency 1 --top-k 5
py -m unittest tests.test_api -v       # 独立 API 测试（新工单 /search、错误码、并发、日志、元数据）
py -m unittest tests.test_workbench -v # 工作台：bundle 逐字段相等、敏感文件排除、HTTP 错误、无障碍标记、兼容性
py -m unittest tests.test_install_smoke -v  # 干净源码 build wheel、全新 venv 安装、已安装 gate/serve 冒烟
py -m unittest discover -s tests -v    # 没有原始文件时仍可运行合成测试
py -m scripts.verify_stage1            # 重建后，按默认策略逐个复核查询与候选
```

干净环境安装路径（仅标准库，无运行依赖）、数据/夹具目录与容器用法见
[triage API 与本地部署](docs/triage-api.md#5-干净环境安装启动路径与数据目录)。`py -m issuelens ...`
在仓库根目录可直接运行；`py -m pip install .` 会按 `pyproject.toml` 安装 `issuelens`
命令行入口，`Dockerfile` 提供不打包 `data/` 的最小镜像。数据不在当前目录时用
`--data-dir <含 processed/reports.jsonl 的目录>` 或 `ISSUELENS_DATA_DIR`；`--fixtures-dir`
或 `ISSUELENS_FIXTURES_DIR` 可显式指定合成夹具目录，安装版 `gate` 在没有仓库
`benchmarks/` 时使用 wheel 内打包的脱敏夹具。

- 示例中候选数应为 115。仅 `1608036` 可见，查询自身和稍后提交的 `1608473` 均不可见。
- `fetch` 默认离线，校验字节数与 SHA-256，不符时停止且不覆盖现有文件。可给 `fetch` 和 `build` 传入 `--raw-dir` 指定本地目录。
- `build` 先校验与计算，再写暂存目录并逐文件替换。常规发布失败会尝试回滚。请避免多个进程同时构建。
- `replay` 默认读取 `data/processed/reports.jsonl`，输出 ASCII 转义的 JSON，便于 PowerShell 解析。
  在 Windows PowerShell 5.1 里若中文帮助或错误信息乱码，先执行
  `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8`。
- 主命令成功返回 0，处理失败返回 1，参数用法错误返回 2。请同时查看 `build` 的 `reference_mismatches`。
- `gate` 通过返回 0，拦截返回 1；默认同时运行参考版本和故意缩小候选池的回退探针。
  `--output` 可把 `bench`/`gate` 的 JSON 结果落盘，重复运行内容逐字节一致（无时间戳）。
- `review-validate`（别名 `review-import`）只读校验人工复核 JSONL：拒绝重复键、未知判定、
  敏感正文/标签字段、版本哈希不匹配、未来/同刻/自引用候选；`review-eval` 输出正例候选
  覆盖、误报率、unknown/拒答率、证据充分率、按场景分层、样本数、agreement 与
  `result_sha256`。两命令默认使用合成夹具 `benchmarks/human_review_fixture.jsonl` 与
  `benchmarks/corpus.jsonl`，可用 `--input`/`--corpus`/`--retriever`/`--output` 覆盖；
  合成夹具不是真实人工标注，默认 agreement 明确为 `unavailable`，不构成质量结论。
- `bench --real` 默认只测验证集，可用 `--real-split train|validation` 切换；真实快照
  数据缺失时会明确报错并返回 1。没有 `data/` 的干净环境只需运行默认合成基准即可复验。
- `query` 默认读取 `data/processed/reports.jsonl`，输出严格时间可见的排序 JSON；`--no-text`
  只返回 `rank/id/score`；`search` 对新工单 `title/body` 与必填 UTC `cutoff` 执行一次
  严格早于截止时刻的检索。`serve` 默认绑定 `127.0.0.1:8765`，提供 `GET /health`、
  `GET /ready`、`GET /query/<query_id>`、`POST /query` 与 `POST /search`，并新增
  `GET /` 与白名单静态工作台资源，不读取也不返回
  任何标签字段；默认 `stage2` 检索器可用 `--retriever bm25` 回退。`bench-api` 在本地
  回环测量 P50/P95/吞吐与进程内存并记录环境，不预设硬件数字。`/health`、`/ready` 与
  `serve` 启动横幅通过 `retrieval_version/retrieval_sha256/candidate_sha256/retrieval_config`
  暴露检索配置版本：`retrieval_sha256` 绑定候选身份与 tokenizer/回放依赖源码哈希，
  `candidate_sha256` 是冻结候选身份；`Dockerfile` 以 LABEL 写入同一构建元数据。
  `/health`、`/ready` 与启动横幅还返回 `data_origin/synthetic/public_demo_eligible`：
  只有语料字节哈希等于固定 canonical 合成夹具 SHA-256 才标记为
  `synthetic_fixture`；本地真实语料与自定义语料标记为非合成，未知/矛盾来源继承
  fail closed 为非合成。
  `POST /search` 不返回 `total_reports`，访问日志只记录固定路由模板，超微秒进度的
  `cutoff`、重复 JSON 键与未知查询参数均返回 400。请求示例与限制见
  [triage API 与本地部署](docs/triage-api.md)。
- `workbench` 默认绑定 `127.0.0.1:8765`，是第一阶段用户查重工作台：首屏一句“输入工单
  标题和描述，查找可能重复或相似的历史工单。”，用户页面只显示候选标题/描述、业务工单
  编号/来源/创建时间及其与参考截止时间的核对、可核对的匹配线索、复核选项与下一步；
  内部判定/证据字段保留在产品契约中但不作为标签展示，原始分数/哈希/内部诊断键与固定
  场景内部查询编号不渲染；页面不包含面试/技术说明/评测视图、About、架构图或教程式叙事。
  主操作紧接描述字段，桌面与 320/390px 手机窄屏首屏可达“查找相似工单”；无效截止时间
  在字段旁 inline 提示、展开时间范围并聚焦实际字段，保存成功后按钮/摘要/确认统一指向
  可操作的“复核历史”，同一回执同时进入读屏播报区，打开历史后首条详情自动滚动到视口
  内。本机 live 提供浏览器内
  本地文本导入（`.txt`/`.md`/`.text`，第一行标题、其余描述，最大 16 KB，不上传、不自动
  检索）并明确说明当前仅支持英文检索、暂不支持中文分词。默认挂载 canonical 合成夹具，
  不读取 `data/processed`、`data/private`、qrels 或真实报告；live UI 按 `/health` 与
  `/ready` 的来源分级显示标识，自定义语料/本地真实数据/未知来源不显示合成标识；
  同源 live 调用 `POST /search`，失败时（未就绪/中断/超时/400/413 等）明确报错且绝不
  静默回放静态成功。非回环来源的 `/health` 探测与 live 请求共用覆盖响应头、响应体流
  全生命周期的超时，头到后 body 挂住也会结束 loading、给出明确超时提示并可重试。
  静态回放由 `scripts.build_demo_site` 用真实 `RetrievalService` 生成
  `data/demo_bundle.json` + `release_manifest.json` 并由浏览器校验 SHA-256；构建与
  浏览器都只接受字节哈希等于 canonical 合成夹具 SHA-256 的数据，自定义/真实语料
  即使重算清单哈希也会被拒绝；5 个固定场景（错误码、同义改写、时间截止、线索不足、
  无历史记录）见[第一阶段用户工作台](docs/user-workbench.md)。重新检索会
  立即清理旧候选/复核并显示加载状态，live 首次焦点位于标题输入框，复核默认不选且仅对
  `ok` 候选启用，复核确认由当前状态推导、改判/清空/切换示例会原子重置；empty/
  low-confidence 不自动判定且不显示重复 CTA，低置信普通界面只显示中性演示文案与候选
  线索，不显示原 stopword 查询或内部 ID/词表；静态完整性失败会持久显示全局错误并隐藏
  不可信示例。显式启用 `--local-reviews` 后，顶部出现按需打开的“复核历史”入口，可保存
  当前数据集的判定并在刷新或重启后查看同一回执，候选标题与创建时间由
  `GET /workbench/reviews` 读取时按当前语料解析而不写入 SQLite。
- 小团队自有工单路线：启用本机复核后，工作台显示“当前数据集”卡片与“导入或切换数据集”
  面板，可复制内置 JSONL 示例（`examples/team_tickets.jsonl` 同内容），或导入
  `.jsonl`/`.json`/`.csv`（最多 2000 条、2 MB，字段限 `id/created_utc/title/body`）；
  也可用 `--dataset examples/team_tickets.jsonl --local-reviews` 启动。导入文件保存在本机
  应用数据目录并按内容 SHA-256 绑定 `dataset_id`，复核历史按当前数据集过滤：切换/重选
  会清空旧结果并只在所属数据集显示原回执，跨数据集旧复核编号返回 409，重复保存或超时
  重试只落一条记录；SQLite 不保存工单标题、描述或证据正文。数据集只在本机回环且显式
  启用复核时提供接口（`GET /workbench/datasets`、`POST /workbench/dataset`、
  `POST /workbench/dataset/select`），导入校验失败保留当前数据集与表单输入并给出具体
  字段/大小/时间/重复 ID 反馈。公开静态页仍只渲染固定 5 个只读合成示例，不提供自由
  输入、数据集导入/切换或保存复核，也不会加载本机数据集/历史。可复跑验证与产品负责人
  `Proxy failure with ERR_PROXY_114` 验收流程见
  [本机自有工单数据集验证报告](docs/local-dataset-workbench-report.md)。
  历史保存在当前操作系统账户的本机 SQLite 文件，独立于离线评测。GitHub Pages 由
  `.github/workflows/pages.yml` 仅发布白名单合成资源到 `dist/pages`，静态复核留在
  页内且不请求历史。
  GitHub Pages 不提供自定义响应 CSP 头，因此 Pages 站点不提供
  `frame-ancestors`/`X-Frame-Options`，meta CSP 中也不写会被规范忽略的
  `frame-ancestors`；防嵌入边界与自托管 `TODO(server-header)` 见用户工作台文档。

## 目录与隔离边界

| 路径 | 作用 |
| --- | --- |
| `data/raw/` | 固定提交的原始文件，只校验、不修改 |
| `data/processed/reports.jsonl` | 仅限本地回放的清洗后语料（仅 `id/created_utc/title/body`） |
| `data/processed/queries/` | 各分区查询 ID 与创建时间（不含标签） |
| `data/private/qrels/` | 每条标签包含 `query_id`、`direct_target_ids` 与诊断用 `related_ids` |
| `data/private/exclusions.jsonl` | 每条被排除报告/边的唯一主原因 |
| `reports/audit.md` | 聚合审计摘要 |
| `reports/manifest.json` | 配置快照、来源校验、独立对照项与全部输出指纹 |
| `benchmarks/` | 随仓库提交的合成基准语料、五类用例、门禁策略与合成人工复核夹具（不含真实工单文本） |
| `benchmarks/human_review_fixture.jsonl` | 仅用于人工复核契约演示的合成 6 场景夹具，不是真实人工标注 |
| `issuelens/resources/benchmarks/` | wheel 内打包的同一组合成夹具副本（含复核夹具），供安装版 `gate`/`review-eval` 等离线使用 |
| `issuelens/resources/web/` | 零依赖工作台前端资源与 hash-bound 合成回放数据/清单（仅此白名单发布 Pages） |
| `issuelens/webapp.py` / `issuelens/workbench.py` | 静态资源白名单/路由映射、合成 bundle 生成与逐字段校验、发布清单与发布目录构建 |
| `scripts/build_demo_site.py` | 用真实 `RetrievalService` 生成/校验 demo bundle 与静态清单，或输出 Pages 目录 |
| `.github/workflows/pages.yml` | 运行工作台测试并仅把白名单合成资源部署到 GitHub Pages |
| `tests/fixtures/stage2_evidence.json` | Phase B 报告的小型脱敏证据夹具，避免测试依赖被忽略的 `reports/` |
| `issuelens/retrieval.py` | 时间感知 BM25 基线：只用 `id/title/body`，统计量按可见前缀截断 |
| `issuelens/benchmark.py` | 基准执行、报告哈希、真实快照分区聚合评测与数据身份绑定 |
| `issuelens/gate.py` | 发布门禁：报告夹具/真实快照重跑核验、阈值、访问边界与回退探针 |
| `issuelens/review.py` | 人工复核 schema/导入校验、cutoff 与可见性核对、只读离线评估与结果哈希 |
| `issuelens/api.py` | 回放/新工单检索服务、标准库 HTTP 服务、`GET /` 白名单静态资源、readiness 与本地性能测量 |
| `tests/test_human_review.py` | 人工复核夹具、指标、协议校验、拒绝用例、agreement 与只读回归测试 |
| `tests/test_api.py` | 独立 API 测试：`/search`、错误码、文本上限、cutoff 边界、并发、日志与元数据 |
| `tests/test_workbench.py` | 工作台契约测试：bundle 与 live 逐字段相等、清单白名单、HTTP/错误、无障碍与兼容性 |
| `tests/test_install_smoke.py` | 隔离 build/install 冒烟：干净源码构建 wheel、全新 venv 安装并运行 gate/serve |
| `docs/triage-api.md` | triage API 契约、Stage 2 选择依据、本机安全边界、安装/容器与测量命令 |
| `docs/user-workbench.md` | 第一阶段工作台双模式、产品结果契约、5 个场景、静态发布边界与未来云 API 演进 |
| `docs/human-review.md` | 人工复核 JSONL schema、导入校验、指标定义、合成夹具边界与只读命令 |
| `pyproject.toml` / `Dockerfile` | 无第三方依赖的本地安装入口、包内夹具资源配置与最小容器镜像 |

`issuelens/replay.py` 默认读取 `reports.jsonl`，在加载时用规范化/resolve 后的大小写无关路径段拒绝项目内外任何 `private` 目录（含符号链接目标与不同平台分隔符）和额外字段。
候选迭代器只返回创建时间严格早于查询的记录。打分时使用 `scoring_fields()` 取得标题和正文。
完整语料遍历接口 `iter_all()` 用于模拟自然流量。训练通过 `TrainingLabelReader` 仅获取训练集直接目标。
离线验收脚本另行读取三份标签核对一致性。不要将原始或派生工单文本上传至 Git 或外部模型。

## 关键规则

- **关联拆分与去重**。先解析 CSV，再按逗号拆分 `Duplicate id`。空项或非数字项记为 `id_invalid`，
  同一对 ID 重复出现记为 `duplicate_edge`。每条展开的边只能有一个去向。
- **直接目标**必须早于查询。查询终态须为 `DUPLICATE`。按查询的 UTC 创建时间分区。
  训练和验证要求 `Created <= Resolved < 下一分区起点`。晚到标签只记入排除记录。
  留出按快照末状态计分，要求 `Resolved >= Created`。
- **清洗**对所有报告统一处理，清除 Bugzilla 链接、工单编号引用和重复标记行，遮盖邮箱及本地用户名。
  测试样例 `Bug 123.0.4` 和 `see 404` 会保留。清洗后仍命中明确引用规则的工单整条隔离。
  裸数字与目标 ID 的重合只做统计，不改文本或候选。
- **未标注候选**保持 `unknown`，不作为负例。主指标仅用 `direct_target_ids`。
  `related_ids` 在直接目标上补入指向相同目标、且解决时间严格早于当前查询创建时间的合格旧单。
  只扩展一步，仅供离线诊断。业务取舍见 `issuelens/config.py` 中的 `TODO(HUMAN)`。

## 第一版检索：基准、门禁与查询 API

- **可复跑基准**。`py -m issuelens bench` 在 `benchmarks/` 的固定合成语料上运行 13 条用例、
  14 个预期目标，五类覆盖：规则编号（`rule_id`）、同义改写（`paraphrase`）、多证据
  （`multi_evidence`）、访问边界（`access_boundary`）和故意缩小候选池的回退用例
  （`pool_regression`）。检索基线是时间感知 BM25：只读取清洗后的标题与正文，文档数、
  平均长度与 `df` 只统计查询时刻之前可见的前缀，绝不使用全库未来统计量。
  参考基线 `recall@5=1.0`、`hit@5=1.0`、`MRR@5=0.916667`，访问泄漏、禁止命中与空结果违例均为 0。
- **发布门禁**。`py -m issuelens gate` 按 `benchmarks/gate_policy.json` 检查 schema、报告中的
  语料/用例哈希与实际 `benchmarks/` 夹具文件是否一致，并按真实 corpus/suite 校验逐例对应关系、
  返回 ID 在查询时刻的可见性及 leaks（`report.fixture_cases`），再按报告变体重跑基准逐例比对
  （`report.reproduced`），随后检查报告哈希与逐用例重算一致性、五类覆盖、访问边界不变量与
  合成夹具契约阈值；若报告含开发分区 `real` 字段，还要求其绑定本地快照 `corpus_sha256` 与分区
  `qrels_sha256`，并用本地快照确定性重跑逐分区核验（`real.verified`），伪造或不可验证的
  真实指标会被拒绝，缺本地数据时失败关闭；默认同时运行回退探针
  `shrunk_pool`（只保留最旧 3 条可见候选），要求它被拦截且失败项包含 `category.pool_regression.*`。
  故障版本 `recall@5=0.285714`、pool_regression 类别 `recall@5=0.0`，共 16 项检查失败。
  `gate --variant shrunk_pool` 或 `gate --report <故障报告>` 均返回 1，证明门禁能拦截失败版本。
- **查询 API**。`py -m issuelens query <id>` 输出单次排序 JSON；`py -m issuelens serve` 启动
  标准库只读 HTTP 服务，提供 `GET /health`、`GET /ready`、`GET /query/<query_id>?top_k=10&text=1`、
  `POST /query` 与 `POST /search`。返回项只有 `rank/id/score`、可选清洗后最小证据或回放
  `title/body`，不暴露标签字段；未知 ID 为 404，非法参数为 400，方法不支持为 405，请求体
  超过 64 KiB 为 413。`issuelens/retrieval.py` 与 `api.py` 不导入 `labels.py`，
  加载语料时会规范化/resolve 路径并大小写无关地拒绝任何 `private` 目录（含项目外路径、符号链接与跨平台分隔符）。
- **真实快照比较**。`py -m issuelens compare` 默认对 205 条验证查询运行冻结 BM25 自比，
  可通过 `--candidate-rankings` 读入候选排序。报告 macro Recall@20 的查询级配对差值、
  95% CI 和切片样本数。453 条留出查询只用于冻结候选后执行 `final-holdout`；但该留出集
  曾参与旧门禁阈值标定，存在历史污染，本次没有运行或据其调参。
  协议整体摘要由代码内可信锚点校验，源与打包副本同步且任何字段（含 `bootstrap.seed`）被修改都会拒绝。
  排序文件及冻结流程见[比较协议](docs/retrieval-benchmark.md#5-真实快照比较协议)。

## 已知限制

原始快照含双向关系，直接目标只是弱标签。快照文本可能经过后续编辑，`Resolved` 只能近似标签
到达时间。清洗后仍可能残留未识别线索，文本仅限本地使用。完整限制见 `reports/audit.md` 与
`reports/manifest.json` 的 `limitations` 字段。

第一版检索的附加限制：合成基准规模小、为英文虚构文本，用于验证契约与门禁拦截，不代表真实
数据效果；BM25 只做词项匹配和手工同义词扩展，轻量词干为启发式规则，未训练排序/向量模型，
也不支持中文分词；真实快照数据不随仓库分发，`--real` 和 `compare` 需要本地冻结快照。
带开发分区 `real` 的报告需要用本地快照重跑核验。HTTP API 无鉴权、无 TLS，只应监听回环地址；
新工单 `/search` 默认 Stage 2 融合检索器在完整快照上建索引需数十秒、额外数百 MB 内存
（本机实测约 41 秒、增量 RSS 约 584–593 MB），文本上限为标题 512 / 正文 8192 字符，
超限返回 400，低置信状态只是启发式提示。**holdout 曾参与旧门禁阈值标定，存在历史污染，
不再作为未见测试集；默认检索器选择与报告只基于 validation 与 train rolling window**，
`char_tfidf_tb` 单模型因合成 `access_boundary` MRR 未达标未单独提升，本次未运行或调节
holdout。安装版默认不再从包父目录推测仓库数据，数据不在当前目录时需显式
`--data-dir`/`--corpus`/`ISSUELENS_DATA_DIR`；`tests/test_api.py` 使用提交的脱敏证据夹具
`tests/fixtures/stage2_evidence.json`，不依赖被忽略的 Phase B 报告。人工复核夹具是
合成的契约演示数据，不是真实人工标注；导入校验拒绝与场景矛盾的判定组合，
`reviewer_id` 只校验脱敏格式、不能证明真实身份；默认 agreement 在缺少多评审者条目时
明确返回 `unavailable`，`unknown` 不计入误报分母；已加入 `.github/workflows/docker-gate.yml`
与 `scripts/docker_gate.sh` 的最小 Linux CI 真实 Docker 门禁，并已在公开仓库
`chenanping12-dotcom/IssueLens` 的 GitHub hosted Linux runner 上通过
（[run 51308251376](https://github.com/chenanping12-dotcom/IssueLens/actions/runs/51308251376)；
见[Linux CI Docker 门禁](docs/ci-docker-gate.md)），第一阶段用户工作台已实现静态合成
回放与同源 live 双模式（见 [docs/user-workbench.md](docs/user-workbench.md)）；尚未实现
learned ranker、账号/云端持久化复核或写回训练集与生产数据。详见
[docs/retrieval-benchmark.md](docs/retrieval-benchmark.md)、
[docs/triage-api.md](docs/triage-api.md)、
[docs/user-workbench.md](docs/user-workbench.md) 与
[docs/human-review.md](docs/human-review.md)。
