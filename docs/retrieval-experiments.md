# IssueLens 离线 CPU 检索候选对比实验报告

2026-12-22 · Windows 11 · Python 3.13.3 · 24 CPU 核 · CUDA 不可用（`torch.cuda.is_available() == False`）· 纯标准库检索实现

本次实验在 Stage 1 当时冻结评测协议（`benchmarks/comparison_protocol.json`，`macro_recall_at_20`，`10,000` 次 query-paired percentile bootstrap，种子 `20261222`）下，离线实现并比较可复跑的 CPU 时间感知检索候选。全程**未修改**任何 Stage 1 冻结文件（`issuelens/retrieval.py`、`replay.py`、`pipeline.py`、`comparison.py`、`gate.py`、`config.RETRIEVAL_RULES`、`benchmarks/*`），**未读取或访问** `holdout`（查询清单或 qrels），**未依赖** GPU、外网或在线模型；GPU 分支因本机无 CUDA 跳过。

> **历史实验档案声明（LEGACY · 当前冻结协议 hash 不匹配）**：本报告全部配对对比与 uplift 数字均运行于旧 `protocol_sha256=982fd136…` 与旧 BM25 基线身份 `7146763a…` 下；当前冻结协议已更新为 `20ed4e92…`，当前 BM25 身份为 `ef82e1bf…`，根目录 `reports/comparison_validation.json` 仅为 BM25 自比（`delta=0`）。因此下述 `validation` 提升与 CI 数字**属于历史实验，当前冻结协议 hash 不匹配，非当前版本验证，不得用于面试证明当前提升**。如需宣称当前版本提升，必须在当前协议下重跑并通过 `scripts.build_demo_site --comparison-report` 校验绑定。

## 1. 实现与安全契约

新增模块：[issuelens/retrieval_candidates.py](../issuelens/retrieval_candidates.py)，测试：[tests/test_retrieval_candidates.py](../tests/test_retrieval_candidates.py)，实验脚本：[scripts/run_retrieval_experiments.py](../scripts/run_retrieval_experiments.py) 与 [scripts/run_phase_b_ablation.py](../scripts/run_phase_b_ablation.py)。

全部候选均保留与 `TimeAwareBM25Index` 相同的时间前缀契约，且不导入 `issuelens.labels`、不接触 `data/private/`：

1. **`TimeAwareBM25FIndex`**：`title`/`body` 双字段 BM25F，分别维护字段长度与倒排表；查询时以 `visible = corpus.candidate_count(query_id)` 截断，`avgdl_title`、`avgdl_body`、`N_vis` 与通过双指针合并计算的联合 `df_vis` 均严格来自可见前缀。支持可选次线性查询词频 `1 + log(tf_q)`。
2. **`TimeAwareCharNgramTFIDFIndex`**：词边界字符 n-gram（小写片段首尾补 `<` / `>`）TF-IDF 余弦检索。文档侧按 `tf_sub = 1 + log(tf)` 做**文档自身** L2 归一化（不含全局 IDF，不按全局 df 裁剪）；查询侧 `idf_vis = log((N_vis + 1) / (df_vis + 1)) + 1` 与可选 `max_df_ratio` 仅使用可见前缀。
3. **`TimeAwareFusionIndex`**：对多个严格时间前缀检索器的可见候选做 RRF（`sum w_i / (k + rank_i)`）或查询内最大分归一化线性融合。

## 2. 环境与数据口径

- 语料：`data/processed/reports.jsonl`（24,758 条，SHA-256 `0b624542e3ca80735d40619bca12c7c4361ab5804a4b4c12470152f4e4d284aa`）
- 实验时冻结协议 SHA-256：`982fd136c97e1d92177701268b4b8aee6afcf7669b917b09d8c641da96c0fefd`（后续 P2 安全加固只强化 `issuelens/replay.py` 的 private 目录拒绝并刷新协议中该文件的源码哈希，以及由 `comparison.py` 以代码内可信锚点 `EXPECTED_PROTOCOL_SHA256` 校验协议整体摘要；当前协议摘要与锚点均为 `20ed4e9227bd595462b254738bb9aac0f27882b57f141c6223c8bf6f9bee64f8`，BM25 规则、语料/qrels 哈希与候选身份未变）
- Validation：205 条查询，206 条直接目标边，154 个不同目标，最集中目标对应 6 条查询（与基线报告一致）
- GPU 分支：跳过（本机 `CUDA=False`）
- 依赖：检索与评测均为 Python 标准库；实验脚本可选使用 `psutil` 采集单进程 RSS 与 `peak_wset`

## 3. Phase A：预注册 8 候选 Validation 配对比较

每个候选在独立子进程中建索引（无 `tracemalloc` 干扰），先仅用 `data/processed/queries/validation.jsonl` 生成排序文件，执行 `--verify-repro` 校验两次排序 `rankings SHA-256` 完全一致，再调用冻结的 `comparison.compare()`。

| 候选 | R@20 | Δ vs BM25 | 95% CI | Build (s) | dRSS (MB) | P50 (ms) | P95 (ms) | 合成门禁 | 泄漏 |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | :---: | ---: |
| `bm25_baseline` | 0.4268 | +0.0000 | `[+0.0000, +0.0000]` | 14.34 | 102.5 | 92.8 | 157.7 | PASS | 0 |
| `bm25f_t2_b05` | 0.4268 | +0.0000 | `[+0.0000, +0.0000]` | 14.71 | 110.8 | 120.3 | 194.8 | PASS | 0 |
| `bm25f_t3_b05` | 0.4317 | +0.0049 | `[+0.0000, +0.0146]` | 14.67 | 110.6 | 122.0 | 196.5 | PASS | 0 |
| `bm25f_t2_qtf` | 0.5073 | +0.0805 | `[+0.0415, +0.1244]` | 14.66 | 110.3 | 121.5 | 198.9 | PASS | 0 |
| `char_tfidf_title` | 0.4927 | +0.0659 | `[-0.0146, +0.1439]` | 3.93 | 77.8 | 50.5 | 95.9 | FAIL | 0 |
| `char_tfidf_tb` | **0.6244** | **+0.1976** | **`[+0.1366, +0.2610]`** | 25.14 | 348.3 | 346.8 | 468.5 | FAIL¹ | 0 |
| `bm25_char_title_rrf` | 0.5463 | +0.1195 | `[+0.0659, +0.1756]` | 21.21 | 116.0 | 133.0 | 218.9 | FAIL | 0 |
| `bm25_char_title_norm` | 0.5122 | +0.0854 | `[+0.0415, +0.1317]` | 19.85 | 116.4 | 137.7 | 230.9 | PASS | 0 |
| `bm25f_char_tb_rrf` | 0.4976 | +0.0707 | `[+0.0390, +0.1073]` | 41.10 | 454.5 | 404.1 | 560.1 | PASS | 0 |

¹ `char_tfidf_tb` 在 13 条合成夹具上 `Recall@5=1.0`、`Hit@5=1.0`、`0` 泄漏、`0` 禁止命中，仅因 `access-offset-same-instant` 上两条相似合成工单（`900011` 与 `900006`）名次 1/2 互换导致 `access_boundary` `MRR@5=0.75 < 0.80`。`bm25f_char_tb_rrf` 低于 `char_tfidf_tb` 单路是因为其词路是未加查询 TF 的弱基线 `bm25f_t2_b05`（0.4268）且权重更高（1.0 vs 0.8）。

## 4. Phase B：后续消融与早期训练窗口（train 2020–2022，非 holdout）复核

为避免把 Phase A 观察到的波动局限在单一开发切片，单独补充 Phase B（明确区分于 Phase A 预注册实验；注：`train` 与 `validation` 来自同一冻结快照的较早时间窗口，**不是**完全独立未见测试集）：

1. 隔离查询侧次线性 TF 效应（`bm25f_t1_qtf`，等权 `w_t=1.0, w_b=1.0, b=0.75`）；
2. 无调参等权融合两条强正交链路：`bm25f_t2_qtf` + `char_tfidf_tb`；
3. 在同源冻结快照的早期训练窗口 `train`（非 holdout，1,074 条查询）复核是否同向变化。

### 4.1 Validation 消融（历史实验 · 旧协议，非当前版本验证）

| 候选（legacy） | R@20 | Δ vs BM25（旧协议） | 95% CI（旧协议） | Build (s) | dRSS (MB) | P50 (ms) | P95 (ms) | 合成门禁 | 泄漏 |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | :---: | ---: |
| `bm25f_t1_qtf` | 0.4927 | +0.0659 | `[+0.0268, +0.1073]` | 12.27 | 111.0 | 109.7 | 185.9 | PASS | 0 |
| `qtf_char_tb_norm_50` | 0.5707 | +0.1439 | `[+0.0951, +0.1951]` | 36.26 | 514.6 | 389.8 | 585.0 | PASS | 0 |
| `qtf_char_tb_rrf_eq` | 0.5707 | +0.1439 | `[+0.0951, +0.1951]` | 35.69 | 514.1 | 377.5 | 567.6 | PASS | 0 |

### 4.2 `train` 早期训练窗口复核（2020–2022，非 holdout，n=1,074；历史实验）

| 模型 | Train R@20 | Δ vs BM25 | 95% CI | Build (s) | Query (s) | 泄漏 |
| --- | ---: | ---: | --- | ---: | ---: | ---: |
| `bm25` | 0.5480 | +0.0000 | `[+0.0000, +0.0000]` | 12.49 | 37.98 | 0 |
| `bm25f_t1_qtf` | 0.5940 | +0.0461 | `[+0.0279, +0.0647]` | 13.11 | 52.30 | 0 |
| `bm25f_t2_qtf` | 0.6127 | +0.0647 | `[+0.0461, +0.0843]` | 15.10 | 50.34 | 0 |
| `char_tfidf_tb` | 0.6657 | +0.1178 | `[+0.0903, +0.1453]` | 22.21 | 102.09 | 0 |
| `qtf_char_tb_norm_50` | **0.6685** | **+0.1206** | **`[+0.0987, +0.1434]`** | 38.10 | 129.12 | 0 |

两类发现（**查询侧次线性 TF** 与 **标题+正文字符 4–5 gram TF-IDF**）在该历史实验（旧协议）的 2020–2022 早期训练窗口（非 holdout）与 2023 开发验证切分上均高于当时基线；但二者来自同一冻结快照且协议 hash 已过期，不据此宣称“无过拟合”或当前版本已确认提升。

## 5. 分层指标（Validation，代表模型 vs 冻结 BM25）

| 分层（n） | BM25 | `bm25f_t2_qtf` (Δ) | `char_tfidf_tb` (Δ) | `qtf_char_tb_norm_50` (Δ) | `qtf_char_tb_rrf_eq` (Δ) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `exact_title` (24) | 0.8958 | 0.9167 (+0.0208) | 1.0000 (+0.1042) | 0.9583 (+0.0625) | 1.0000 (+0.1042) |
| `no_exact_title` (181) | 0.3646 | 0.4530 (+0.0884) | 0.5746 (+0.2099) | 0.5193 (+0.1547) | 0.5138 (+0.1492) |
| `short_text` (3) | 0.0000 | 0.0000 (+0.0000) | 0.3333 (+0.3333) | 0.0000 (+0.0000) | 0.0000 (+0.0000) |
| `longer_text` (202) | 0.4332 | 0.5149 (+0.0817) | 0.6287 (+0.1955) | 0.5792 (+0.1460) | 0.5792 (+0.1460) |
| `error_code_or_version` (138) | 0.4275 | 0.5145 (+0.0870) | 0.6159 (+0.1884) | 0.5725 (+0.1449) | 0.5652 (+0.1377) |
| `no_error_code_or_version` (67) | 0.4254 | 0.4925 (+0.0672) | 0.6418 (+0.2164) | 0.5672 (+0.1418) | 0.5821 (+0.1567) |
| `multi_target` (1) | 0.5000 | 1.0000 (+0.5000) | 1.0000 (+0.5000) | 1.0000 (+0.5000) | 1.0000 (+0.5000) |
| `single_target` (204) | 0.4265 | 0.5049 (+0.0784) | 0.6225 (+0.1961) | 0.5686 (+0.1422) | 0.5686 (+0.1422) |

`short_text`（n=3）与 `multi_target`（n=1）样本极小，仅作描述性记录。四个模型在全部 8 个分层上均**无负点估计回退**。

## 6. 结论、核验与默认模型提议

1. **当前不擅自修改冻结默认 BM25**：`issuelens/retrieval.py` 与 `config.RETRIEVAL_RULES` 保持原样以维持 Stage 1 冻结协议哈希与门禁完整。
2. **当时历史实验（旧协议 `982fd136…`，非当前版本验证）的候选记录**：
   - **均衡/契约完整首选（legacy 档案）**：`qtf_char_tb_rrf_eq` 或 `qtf_char_tb_norm_50`（历史实验·旧协议 Validation `0.5707`, `+0.1439`, 95% CI `[+0.0951, +0.1951]`；`train` 早期训练窗口非 holdout `0.6685`, `+0.1206`；13/13 合成契约门禁通过；0 泄漏——**当前冻结协议 hash 不匹配，不得用于面试证明当前提升**）。代价是建索引 ~36s、增量内存 ~514 MB、P95 查询 ~568–585 ms。
   - **低成本轻量首选**：`bm25f_t2_qtf`（Validation `0.5073`, `+0.0805`, 95% CI `[+0.0415, +0.1244]`；Train `0.6127`, `+0.0647`；13/13 合成门禁通过；仅 +0.3s 建索引、+7.8 MB 增量 RSS、P95 198.9 ms）。
   - **最高点估计但合成 MRR 未达阈值**：`char_tfidf_tb`（Validation `0.6244`, `+0.1976`, 95% CI `[+0.1366, +0.2610]`；0 泄漏；唯一未过项为合成 `access_boundary` MRR `0.75 < 0.80`）。
3. **关键摘要与复核命令**：
   - CLI `py -m issuelens compare --candidate-rankings` 独立复核 `result_sha256` 完全一致：`bm25f_t2_qtf`（`430863baacf61e71...`）、`char_tfidf_tb`（`bf3e01e991d55ab8...`）、`bm25_char_title_norm`（`9eb9f4f9fe2d1eda...`）；`qtf_char_tb_norm_50`（`40173b52bcf9ce76...`）、`qtf_char_tb_rrf_eq`（`daf8e1bdf1be01fb...`）。
   - 所有排序文件均独立通过 4,100 个返回位置（205×20）可见性校验，`0` self/future/same-time 泄漏。
   - 完整测试与离线检查见 `py -m scripts.check_retrieval`。
4. **限制披露**：
   - 验证集仅 205 条查询且部分目标被多条查询共享（最大 6 条），CI 仅反映查询抽样波动。
   - Phase B 在看到 Phase A 结果后发起，后续**不应**再对 `validation` 反复调参；应在人工拍板选定单一冻结候选并保存其 `candidate_sha256` 后，再按协议决定是否执行一次性的 `final-holdout`（本轮未执行）。
