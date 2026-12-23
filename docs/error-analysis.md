# IssueLens 错误分析与运维证据（后续第二阶段）

本文记录 IssueLens 后续第二阶段的离线错误分析、统一低置信阈值、刷新后的 API 运维基准
证据与路径防护合并说明。全程保持 Stage 1 冻结评测协议（`EXPECTED_PROTOCOL_SHA256` =
`20ed4e9227bd595462b254738bb9aac0f27882b57f141c6223c8bf6f9bee64f8`）、人工复核 schema
（`issuelens-human-review/v1`）与默认检索器 `qtf_char_tb_rrf_eq`（`candidate_sha256` =
`ea72b7a4524a5949325ca8e48033a3b89216be963fc45fea9f7f3a632c953538`，运行时
`retrieval_sha256` = `bc56d8fd5fe0f488e0f9f28aaa5c73e1d4b9a7d43dab61a15f49611aa6d5f583`）不变。

## 1. 数据真实性与不可用项声明

| 类别 | 数据/证据 | 状态 |
| --- | --- | --- |
| **真实本地快照（聚合）** | `data/processed/reports.jsonl`（24,758 条）、`validation`（205 条查询）、`train`（1,074 条查询）上的错误分析与 `bench-api` 测量 | 真实本地实测；原始数据与 `reports/` 受 `.gitignore` 排除 |
| **合成契约夹具** | `benchmarks/corpus.jsonl`、`suite.jsonl`、`human_review_fixture.jsonl`、`tests/fixtures/stage2_evidence.json` | 仅用于契约、门禁与回归测试，**不是**真实标注或质量证据 |
| **不可用：真实人工 review** | 无真实人工标注与双人复核数据 | 明确标注为 `unavailable`（`no_real_human_review_data` / `only_synthetic_contract_fixture_available`） |
| **不可用：未污染 holdout** | `holdout` 曾参与旧门禁阈值标定，存在历史污染 | **未读取、未访问、未运行**（`holdout_accessed: false`） |
| **不可用：本机 Docker** | 本机无 Docker CLI/daemon（见 [docker-verification.md](docker-verification.md)） | 未执行镜像构建或容器运行 |

## 2. 低置信阈值统一（`0.02` vs `0.0164`）

单一真源：`issuelens.api.LOW_CONFIDENCE_THRESHOLD_SPECS` 与派生的
`issuelens.api.LOW_CONFIDENCE_THRESHOLDS`。API、`retrieval_identity()`、`retrieval_metadata()`、
`/health`、`/ready`、`tests/fixtures/stage2_evidence.json`、`error-analysis` 报告、
`bench-api` 元数据及 [triage-api.md](triage-api.md) / [human-review.md](human-review.md) 全部同步。

- **`qtf_char_tb_rrf_eq`**（`rrf_k = 60.0`，双路等权 `1.0 / 1.0`）：
  - 单路第 1 名上限：`1 / (60 + 1) = 0.016393`（四位小数约 `0.0164`）
  - 双路第 1 名上限：`2 / (60 + 1) = 0.032787`
  - **统一阈值：`0.02`**（等价于双路均排第 40 名 `2 / (60 + 40) = 0.02`），严格高于单路第 1 名上限，
    保证仅单路命中的结果标为 `low_confidence`，同时保持默认服务行为兼容。
- **`bm25`**：统一阈值 `1.0`（原始 BM25 分数启发式下界）。
- 性质：属 `api.py` 中的 `TODO(HUMAN)` 启发式配置，**不是校准概率**，不影响排序顺序。
- 实测观测：在 `validation`（205 条）与 `train`（1,074 条）全部 1,279 条有目标查询上，
  `top1_score` 均 `>= 0.024383`（0 条低于 `0.02` 或 `0.0164`），说明 RRF 绝对分无法单独区分
  命中与 top-20 漏检；阈值差异仅在仅单路命中或弱停用词查询（如合成夹具 `"the and of"` 最高分
  `0.016393`）时触发。

## 3. 离线错误分析命令与实测结果（真实本地快照聚合）

新增纯标准库只读命令 `py -m issuelens error-analysis`（实现：[issuelens/error_analysis.py](../issuelens/error_analysis.py)），
硬拒绝 `holdout` 与任何非冻结分区；无条件加载并单次读取校验冻结协议（`EXPECTED_PROTOCOL_SHA256`）；
在解析别名前先通过 [config.py](../issuelens/config.py) 的 `reject_private_path` 与 `reject_reparse_ancestors`
对语料、`private/qrels`、排序工件、人工复核输入及其全部祖先目录逐段执行 symlink/Windows junction/reparse point 与
`..` 逃逸拦截，并允许合法独立 `--data-dir` 定位同一冻结协议许可的 `private/qrels`；所有输入文件采用
`config.read_regular_file_bytes` **安全单句柄读取 bytes**（Windows 下核验 `GetFinalPathNameByHandleW` 与
`GetFileInformationByHandle` 无 reparse 属性且 `samestat` 一致，POSIX 使用 `O_NOFOLLOW`），在同一份 bytes 上计算 SHA-256
并解析（同一字节缓冲绑定哈希校验与解析，消除二次读取差异，兼容 LF/CRLF），通用 I/O 错误与缺语料/复核错误不回显绝对路径。**安全边界声明**：Windows 句柄后验与 POSIX `O_NOFOLLOW` 只保护最终打开对象与打开前词法检查，不声称能够内核级原子阻止具备特权的并发本地攻击者替换祖先目录；因此本工具明确限定于可信本地目录并主动拒绝可疑别名/重解析点/逃逸。
合成复核夹具按原始与规范化记录哈希（`SYNTHETIC_FIXTURE_CANONICAL_SHA256`）双重识别，CRLF 换行或空格重排不会将其误标为外部真实证据。
使用 `--rankings` 时严格要求完整白名单的顶层与嵌套 `config` 字段（类型严格相等，阻止 `bool` 伪装数值），
统一每个检索器只接受单一可信 `candidate_sha256`（`stage2`: `ea72b7a4...`，`bm25`: `ef82e1bf...`），
拒绝重复 JSON 键并用所选检索器逐查询重跑核对候选排名列表一致；人工复核与 `review-eval` 均单次读取 bytes 并绑定
`canonical_sha256` / `review_input_sha256` / `review_report_sha256`（无 review 时为 `null`）；`comparison.py` 亦已改为同字节哈希与解析；
不输出工单正文、标题、原始目标/关联标签列表或敏感本地路径。

```powershell
# 实时打分（包含 top-1 原始分、低置信状态与 rank_21_100 miss 深度诊断）
py -m issuelens error-analysis --split both --retriever stage2 `
  --output reports/error_analysis_stage2.json `
  --markdown reports/error_analysis_stage2.md

# 快速核对冻结排序 artifact（无原始分，score_source 标注 unavailable_from_rankings_artifact）
py -m issuelens error-analysis --split validation --retriever stage2 `
  --rankings reports/experiments/validation_qtf_char_tb_rrf_eq_rankings.json
# BM25 排序工件已用当前 retrieval_identity("bm25") 重生并附带完整 config 元数据
py -m issuelens error-analysis --split validation --retriever bm25 `
  --rankings reports/experiments/validation_bm25_rankings.json
```

确定性摘要：`result_sha256 = f25477813359c74365d4d9fd84645b2b897bcddc69c40dc5b7defdc54c04381d`
（`validation + train`，`diagnostic_depth=100`，`corpus_sha256 = 0b624542e3ca80735d40619bca12c7c4361ab5804a4b4c12470152f4e4d284aa`；
`review_input_sha256=null`、`review_report_sha256=null`；实时运行 `rankings_reproduced=null`，
冻结 Stage 2 与重生 BM25 rankings 校验运行均为 `rankings_reproduced=true`）。
泄漏校验：`validation`（205×100）与 `train`（1,074×100）均为 `self=0`、`future=0`、`same_time=0`、`unknown=0`。

### 3.1 总览与排名/失败类型分布

> 口径说明：`train`（`n=1,074`）为同一冻结快照内的**早期训练窗口聚合（非 holdout，非完全独立未见测试集）**；下表为单次实时错误分析观测值，不构成对 BM25 的当前协议配对 uplift 证明。

| 指标 | Validation (`n=205`) | Train (`n=1,074`) |
| --- | ---: | ---: |
| Recall@20 | **0.5707** | **0.6713** |
| Hit@5 | 0.4439 | 0.4963 |
| MRR@5 | 0.3432 | 0.3507 |
| `hit_rank_1_5` | 91 (44.4%) | 533 (49.6%) |
| `ranked_6_20` | 26 (12.7%) | 188 (17.5%) |
| `missed_top_20` | 88 (42.9%) | 353 (32.9%) |
| 其中 `rank_21_100` | 49 (23.9%) | 187 (17.4%) |
| 其中 `not_in_top_100` | 39 (19.0%) | 166 (15.5%) |
| `no_candidates_before_cutoff` / `no_results` / `low_confidence_*` | 0 / 0 / 0 | 0 / 0 / 0 |
| `top1_score` min / P50 / P95 / max | 0.0244 / 0.0325 / 0.0328 / 0.0328 | 0.0255 / 0.0325 / 0.0328 / 0.0328 |
| 真实人工 review | `unavailable` | `unavailable` |

### 3.2 分层指标（Slices）

| Slice | Val `n` | Val R@20 | Val H@5 | Val MRR@5 | Train `n` | Train R@20 | Train H@5 | Train MRR@5 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `exact_title` | 24 | 1.0000 | 0.9167 | 0.8958 | 57 | 0.9474 | 0.9298 | 0.8830 |
| `no_exact_title` | 181 | 0.5138 | 0.3812 | 0.2699 | 1,017 | 0.6559 | 0.4720 | 0.3209 |
| `short_text`¹ | 3 | 0.0000 | 0.0000 | 0.0000 | 11 | 0.5455 | 0.3636 | 0.2727 |
| `longer_text` | 202 | 0.5792 | 0.4505 | 0.3483 | 1,063 | 0.6726 | 0.4976 | 0.3515 |
| `error_code_or_version` | 138 | 0.5652 | 0.4493 | 0.3512 | 793 | 0.6633 | 0.4817 | 0.3334 |
| `no_error_code_or_version` | 67 | 0.5821 | 0.4328 | 0.3266 | 281 | 0.6939 | 0.5374 | 0.3994 |
| `multi_target`¹ | 1 | 1.0000 | 1.0000 | 1.0000 | 7 | 0.7143 | 0.5714 | 0.5000 |
| `single_target` | 204 | 0.5686 | 0.4412 | 0.3400 | 1,067 | 0.6710 | 0.4958 | 0.3497 |
| `status_ok` | 205 | 0.5707 | 0.4439 | 0.3432 | 1,074 | 0.6713 | 0.4963 | 0.3507 |

¹ `short_text` 与 `multi_target` 样本极小，仅作描述性记录。

主要诊断结论：
- `exact_title` 基本饱和（Validation R@20=1.0000，Train=0.9474），误差几乎全部集中在 `no_exact_title`（改写、词汇鸿沟或上下文缺失）。
- 未进 top-20 的查询中有一半以上实际已进入 top-100（Validation 49/88、Train 187/353），加之 `ranked_6_20`（26 / 188 条），后续若获批准引入重排或语义召回，可优先验证排序层收益。

## 4. 运维基准证据与 Stale Metadata 修正

`api.run_api_benchmark()` 与本地 `reports/api_bench_*.json` 已统一补齐：
`measured_at_utc`、`retrieval_version`、`retrieval_sha256`、`candidate_sha256`、
`corpus_sha256`、`qrels_sha256`（API 压测固定 `null`、`qrels_used=false`）、`holdout_used=false`、
`data_scope`、`config`（含参数、`low_confidence_threshold` 与 `spec`）、
`corpus_load_seconds`、`index_build_seconds`、`startup_seconds`、P50/P95/P99、吞吐与 RSS 快照。

旧版 `reports/api_bench_*.json` 曾错误写入 `candidate_sha256` 或旧 BM25 哈希作为
`retrieval_sha256`，且缺少启动/构建时间、语料哈希与配置快照；现已全部重跑刷新（Windows 11 /
Python 3.13.3 / 24 核 / 24,758 条本地快照，`errors=0`）：

| 本地报告文件 | 检索器 | `retrieval_sha256`（前 12 位） | 启动/建索引 s | P50 / P95 ms | 吞吐 rps | 构建增量 / 请求后 RSS MB |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `api_bench_stage2_search_c1.json` | `qtf_char_tb_rrf_eq` (50/c1) | `bc56d8fd5fe0` | 20.00 / 19.51 | 98.627 / 241.345 | 8.882 | 593.31 / 624.12 |
| `api_bench_stage2_search_c4.json` | `qtf_char_tb_rrf_eq` (100/c4) | `bc56d8fd5fe0` | 20.94 / 20.51 | 332.899 / 980.412 | 9.827 | 592.51 / 640.59 |
| `api_bench_bm25_search_c1.json` | `bm25` (100/c1) | `5a7f830fba81` | 8.33 / 7.90 | 30.791 / 61.284 | 32.149 | 182.00 / 223.32 |

## 5. Private-Path Guard 合并说明

此前 `issuelens/config.py` 与 `issuelens/replay.py` 各自维护了一套 `_normalized_path_text` /
`_has_private_component` / `reject_private_path`。由于 `issuelens/replay.py` 被冻结在 Stage 1
比较协议（`EXPECTED_PROTOCOL_SHA256`）与运行时身份哈希（`retrieval_sha256`）中，直接修改
`replay.py` 会使历史协议、合成复核夹具与容器 LABEL 哈希全部漂移。

因此本阶段保持 `issuelens/replay.py` 字节不变，删除 `issuelens/config.py` 中的重复实现，
改为在 `config.reject_private_path()` 中懒加载并委托 `replay._reject_private_path` 与
`replay._normalized_path_text` / `replay._PRIVATE_MESSAGE`，仅额外覆盖动态解析的
`resolve_data_dir() / "private"`（含 `--data-dir` 与 `ISSUELENS_DATA_DIR` 指向无 `private`
字样目标目录的符号链接）。相关回归测试见 `tests/test_error_analysis.py`。
