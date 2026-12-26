# IssueLens 查重工作台改版验证报告

## 结果概览

- 用户页首屏只保留一句任务说明：“输入工单标题和描述，查找可能重复或相似的历史工单。”；输入区支持标题/描述/参考时间、本机 live 的浏览器内文本导入和实际语言能力说明。
- 结果区只呈现候选标题与描述、可核对的匹配线索（命中片段、时间范围、标识/错误码）、复核选项与下一步；内部 `judgment`/`evidence` 字段保留在 `issuelens-product-result/v1` 契约中，不再作为用户页的判定标签、强弱分组或教程展示。
- 用户页与展示状态已移除面试/技术说明视图切换、About、架构图、评测/策略/原分数与教程式叙事。静态与实时范围用页面底部一句来源说明区分。
- 本机复核历史作为顶部“复核历史”任务入口按需打开：首次加载/静态回放不请求历史，点击后才调用 `GET /workbench/reviews`。
- 保留了原有未提交的复核历史能力与静态合成白名单，未提交或推送 commit。

## 可复查运行

```powershell
cd IssueLens
py -m issuelens workbench --host 127.0.0.1 --port 8765 --local-reviews
# 打开 http://127.0.0.1:8765/
# 本机静态回放预览：http://127.0.0.1:8765/?mode=static
```

已按启动器等价参数（`--host 127.0.0.1 --port 8765 --local-reviews`，隔离临时 `LOCALAPPDATA`）冒烟验证：

```json
{"html_has_search_form": true, "ready_service": "issuelens-query", "ready": true, "data_origin": "synthetic_fixture", "local_reviews": true, "reviews_route_status": "ok", "reviews_count": 0, "sqlite_created_only_on_save": true}
```

## 真实浏览器截图

截图由 `py scripts/capture_workbench_screenshots.py` 在临时回环端口启动 canonical 合成工作台（附带隔离临时 SQLite 复核库）后，通过 headless Edge 经 CDP 捕获；全部位于 `docs/screenshots/`：

| 文件 | 场景 | 视口/页面尺寸 |
| --- | --- | --- |
| [01-live-desktop-empty.png](screenshots/01-live-desktop-empty.png) | 本机实时首屏：任务说明、表单、来源与语言说明 | 1280 桌面 |
| [02-live-local-import.png](screenshots/02-live-local-import.png) | 本地文本导入填表并提示“仅在浏览器内读取，未上传” | 1280 桌面 |
| [03-live-results-review.png](screenshots/03-live-results-review.png) | 候选、匹配线索与复核完成摘要 | 1280 桌面 |
| [04-live-history.png](screenshots/04-live-history.png) | 保存后按需打开的复核历史（显示候选标题与判定） | 1280 桌面 |
| [05-static-desktop.png](screenshots/05-static-desktop.png) | 静态合成回放：固定 5 例只读结果 | 1280 桌面 |
| [06-static-low-confidence.png](screenshots/06-static-low-confidence.png) | 静态线索不足示例：只显示候选/线索，不显示判定控件 | 1280 桌面 |
| [07-live-mobile-320.png](screenshots/07-live-mobile-320.png) | 320px 窄屏实时检索结果，无横向溢出 | 320 窄屏 |

## 自动验证

| 命令 | 结果 |
| --- | --- |
| `py -m unittest tests.test_workbench -v` | 17 tests OK |
| `py -m unittest discover -s tests -v` | 177 tests OK（2 skipped：Windows 上 POSIX/fake-docker 专用用例） |
| `py -m scripts.build_demo_site --check` | 输出“工作台 demo_bundle 与静态发布清单校验通过” |
| `py -m compileall -q issuelens scripts tests` | 通过 |
| `py scripts/capture_workbench_screenshots.py` | 通过，生成 7 张截图 |

浏览器回归覆盖：首屏单句与桌面双栏、键盘 Tab 顺序（标题→描述→本地导入→时间范围→提交）、浏览器内本地导入（填表、16 KB 拒绝、不自动检索）、live 首次焦点、loading 清空与超时重试、响应体挂起超时、非回环来源探测超时/恢复、复核改判/清空重置确认、来源分级 fail closed、低置信/空结果不自动判定、静态完整性 global-error 阻断、按需历史（刷新后仍可见、候选标题解析、窄屏可读）和 1280/320px 无横向溢出。

## 后端实际增强

1. `GET /workbench/reviews` 现在为每条 `decisions` 在读取时附加 `candidate_title`：由 `RetrievalService.candidate_title(candidate_id)` 按当前语料解析并截断展示长度；SQLite 仍只保存候选 ID、序号与判定，不写入标题/正文。`LocalReviewHistoryTest` 断言缓存库字节不含候选标题且重启后读取可解析标题。
2. `RetrievalService.candidate_title` 在候选缺失或解析异常时返回 `None`，前端历史列表回退为“合成工单 <id>”，保持读取路径 fail-safe。
3. 现有本机 SQLite 复核历史（`issuelens/workbench_reviews.py`、`--local-reviews`、`GET/POST /workbench/reviews`）保留并接入新页面顶部“复核历史”按需入口；静态页面、自定义/真实语料不显示入口，也不发起历史请求。
4. `issuelens/workbench.py` 的固定场景页面标签与低置信 `display_request` 文案更新后，已重新生成 `data/demo_bundle.json` 与 `release_manifest.json`；静态文件白名单与 canonical 合成哈希门禁未放宽。

## 改动边界

- 仅修改 `IssueLens` 目录；未编辑工作区启动器，未修改 `.github`，未提交/推送，未访问付费服务。
- 语言能力按真实实现说明：仅支持英文（ASCII 词与字符 n-gram），暂不支持中文分词，中文输入可能无结果。
