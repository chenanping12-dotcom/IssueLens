# IssueLens 人工复核与可信评测闭环（第一阶段）

本阶段只补齐“人工复核数据契约 → 导入校验 → 只读离线评估”的闭环，不训练排序模型、
不实现复核 UI、不改动 Docker/CI，也不重新选择或调参检索器（注：后续第一阶段工作台
另行增加了页内匿名、不持久化、不导出的复核交互，见
[第一阶段用户工作台](user-workbench.md)，本文件仍记录离线契约与评估工具）。默认检索器保持为
`qtf_char_tb_rrf_eq`（`candidate_sha256`
`ea72b7a4524a5949325ca8e48033a3b89216be963fc45fea9f7f3a632c953538`），
其身份通过 `retrieval_sha256` 绑定到 `issuelens/retrieval.py`、`replay.py`、
`pipeline.py` 与候选定义源码。历史冻结 validation 实验记录使用旧 `protocol_sha256`
（与当前冻结协议 hash 不匹配，且根目录 `reports/comparison_validation.json` 仅为
BM25 自比 `delta=0`），**非当前版本验证，不得用于面试证明当前提升**；**holdout
曾参与旧门禁阈值标定，存在历史污染，本阶段没有读取、运行或使用 holdout 调参**。

**重要边界**：仓库中的 `benchmarks/human_review_fixture.jsonl` 是**合成的契约夹具**，
不是真实人工标注，不能用于得出任何真实检索质量、标注质量或线上效果结论。本阶段也
不包含真实双人标注，因此夹具报告中的 agreement 明确为 `unavailable`。

## 1. 版本化脱敏复核 schema

每行一个 JSON 对象，`schema` 固定为 `issuelens-human-review/v1`。字段严格白名单，
不接受任何工单正文、标题、标签、自由文本备注或真实身份信息。

| 字段 | 类型 | 约束 |
| --- | --- | --- |
| `schema` | string | 固定 `issuelens-human-review/v1` |
| `query_id` | string | 规范化十进制查询 ID，必须存在于校验语料 |
| `candidate_id` | string/null | 规范化十进制候选 ID；`response_status=empty` 时为 `null`，否则必填 |
| `cutoff_utc` | string | ISO 8601 UTC（`Z` 或 `+00:00`，小数秒最多 6 位）；与 `/search` 使用同一严格解析规则 |
| `scenario` | string | `true_duplicate` / `similar_non_duplicate` / `irrelevant` / `insufficient_evidence` / `no_result` / `low_confidence` |
| `response_status` | string | `ok` / `low_confidence` / `empty`，与 `/search` 的 `status` 对齐 |
| `verdict` | string | `duplicate` / `similar` / `irrelevant` / `unknown` |
| `evidence_sufficient` | boolean | 现有证据是否足以支持判定 |
| `reason_code` | string | `same_root_cause` / `similar_distinct_root_cause` / `unrelated` / `insufficient_evidence` / `no_candidates_before_cutoff` / `no_matching_terms` / `low_confidence_threshold` |
| `reviewer_id` | string | 脱敏标识（字母数字、下划线、连字符、点，不含 `@`）；禁止真实姓名或邮箱；只校验格式，不能证明真实身份 |
| `reviewed_at` | string | ISO 8601 UTC 判定时间 |
| `corpus_sha256` | string | 校验语料文件 SHA-256（64 位小写十六进制），即数据版本哈希 |
| `retrieval_sha256` | string | 当前检索器运行时身份 SHA-256，即检索版本哈希 |

示例（合成）：

```json
{"schema":"issuelens-human-review/v1","query_id":"900109","candidate_id":"900002","cutoff_utc":"2021-05-01T00:00:00Z","scenario":"true_duplicate","response_status":"ok","verdict":"duplicate","evidence_sufficient":true,"reason_code":"same_root_cause","reviewer_id":"synthetic_reviewer_a","reviewed_at":"2024-01-01T00:00:00Z","corpus_sha256":"19eff4be8473d4c7665472fd33ef71209d00b5918af5106f5aea2493649384d4","retrieval_sha256":"bc56d8fd5fe0f488e0f9f28aaa5c73e1d4b9a7d43dab61a15f49611aa6d5f583"}
```

每个 `scenario` 强制绑定唯一自洽的 `response_status` / `verdict` /
`evidence_sufficient` / `reason_code` 组合，语义矛盾记录在导入时被拒绝：

| `scenario` | `response_status` | `verdict` | `evidence_sufficient` | `reason_code` |
| --- | --- | --- | --- | --- |
| `true_duplicate` | `ok` | `duplicate` | `true` | `same_root_cause` |
| `similar_non_duplicate` | `ok` | `similar` | `true` | `similar_distinct_root_cause` |
| `irrelevant` | `ok` | `irrelevant` | `true` | `unrelated` |
| `insufficient_evidence` | `ok` | `unknown` | `false` | `insufficient_evidence` |
| `no_result` | `empty` | `unknown` | `false` | `no_candidates_before_cutoff` 或 `no_matching_terms` |
| `low_confidence` | `low_confidence` | `unknown` | `false` | `low_confidence_threshold` |

因此 `low_confidence` + `irrelevant`、`no_result` + `duplicate` 等组合会在导入阶段
被拒绝，不会污染 unknown/拒答率或误报率分母。`low_confidence_threshold` 对应
`issuelens.api.LOW_CONFIDENCE_THRESHOLDS` 单一真源（当前默认 `qtf_char_tb_rrf_eq`
统一为 `0.02`，即 `2/(rrf_k+40)`，严格高于单路第 1 名上限 `1/(60+1)=0.016393`
≈ `0.0164`；回退 `bm25` 为 `1.0`；非校准概率）。`empty` 响应必须无候选，其余响应必须
带候选；同一查询与 `cutoff_utc` 的所有记录必须具有相同 `response_status`。
`reviewer_id` 只是脱敏标签：工具只校验其格式，无法验证它是否对应真实自然人、是否
独立或是否愿意，不能据此证明真实双人标注。

## 2. 导入校验（只读）

`py -m issuelens review-validate`（别名 `review-import`）加载并校验复核文件，
不写回任何训练集、qrels、`data/processed` 或生产数据。校验会拒绝：

- JSON 行内重复键，以及同一 `(reviewer_id, query_id, candidate_id)` 的重复记录；
- 缺少字段、未知字段、错误类型、未知 `verdict` / `scenario` / `response_status` /
  `reason_code`；
- 敏感正文/标签字段（如 `title`、`body`、`text`、`tags`、`labels`、
  `direct_target_ids`、`duplicate_of`、`comment` 等）以及任何未列入白名单的字段；
- `reviewer_id` 不是脱敏标识（例如含 `@` 或空白）；格式合法也不证明真实身份；
- `scenario` 与 `response_status` / `verdict` / `evidence_sufficient` / `reason_code`
  组合矛盾（如上表之外的 `low_confidence` + `irrelevant`、`no_result` + `duplicate`）；
- 非 UTC/无时区/超精度时间与非法 ID；
- `corpus_sha256` 或 `retrieval_sha256` 与当前校验语料/检索器身份不匹配；
- 查询不存在、候选不存在、候选等于查询自身（自引用）、候选创建时间不早于
  `cutoff_utc`（同刻或未来），以及不满足 `ReplayCorpus.is_visible` 的严格早于查询
  可见性约束。

`--corpus` 默认使用夹具目录的 `corpus.jsonl`；可用 `--retriever bm25` 校验回退基线
身份，但默认夹具只绑定 `stage2`。

## 3. 合成契约夹具

`benchmarks/human_review_fixture.jsonl` 共 6 条记录、6 条查询、1 个合成评审者，
与包内 `issuelens/resources/benchmarks/human_review_fixture.jsonl` 字节一致。它仅覆盖：

| `scenario` | 判定 | 证据充分 | 响应 | 用途 |
| --- | --- | --- | --- | --- |
| `true_duplicate` | `duplicate` | `true` | `ok` | 真重复正例 |
| `similar_non_duplicate` | `similar` | `true` | `ok` | 相似但非重复，计误报 |
| `irrelevant` | `irrelevant` | `true` | `ok` | 无关候选，计误报 |
| `insufficient_evidence` | `unknown` | `false` | `ok` | 证据不足，不进入误报分母 |
| `no_result` | `unknown` | `false` | `empty` | 无结果/拒答 |
| `low_confidence` | `unknown` | `false` | `low_confidence` | 低置信响应/拒答 |

所有候选都严格早于对应 `cutoff_utc` 且对查询可见；夹具没有真实双人标注，所以默认
报告中的 agreement 必须为 `unavailable`。报告 `evidence_scope.synthetic_fixture`
为 `true`，`quality_evidence` 为 `none_synthetic_contract_fixture`，提示不得据此下真实
质量结论。

## 4. 离线评估命令与指标定义

```powershell
py -m issuelens review-validate
py -m issuelens review-eval
py -m issuelens review-eval --input <review.jsonl> --corpus <reports.jsonl> --output <report.json>
py -m issuelens review-eval --retriever bm25 --input <review.jsonl> --corpus <reports.jsonl>
```

默认输入为夹具目录的 `human_review_fixture.jsonl` 与 `corpus.jsonl`，无需原始快照、
联网或 Docker。`review-eval` 只读取输入与语料，只有显式给出 `--output` 时才写评估
报告。报告不含时间戳或绝对路径，同一输入重复运行逐字节一致，并带 `result_sha256`
覆盖报告全部字段（可篡改检测）。

指标定义（`unknown` 绝不当作负例）：

- **样本数** `samples`：记录数、查询数、响应组数（`query_id + cutoff_utc`）、候选记录数、
  明确判定候选数、正例记录数、评审者数；按场景分别统计。
- **正例候选覆盖** `positive_candidate_coverage`：在已复核的查询响应组中，至少有一个
  候选被判定为 `duplicate` 的响应组占比。
- **误报率** `false_positive_rate`：在有候选且判定明确（`duplicate` / `similar` /
  `irrelevant`）的记录中，非 `duplicate` 的占比；`unknown` 与无结果记录不进分母。
  分母为 0 时为 `null`。
- **unknown 率** `unknown_rate`：`verdict=unknown` 的记录占全部记录比例。
- **拒答率** `refusal_rate`：响应状态为 `empty` 或 `low_confidence` 的响应组占比。
- **unknown/拒答合并率** `unknown_or_refusal_rate`：判定为 `unknown` 或响应状态非 `ok`
  的记录占全部记录比例。
- **证据充分率** `evidence_sufficiency_rate`：`evidence_sufficient=true` 的记录占全部
  记录比例。
- **简单 agreement** `agreement`：按 `(query_id, candidate_id, cutoff_utc)` 对齐多位
  评审者；若存在至少两位评审者共同复核的条目，计算所有评审者对两两之间的
  verdict 原始一致率、证据充分性一致率与一致条目数；若没有多评审者条目，状态明确为
  `unavailable`、原因 `no_multi_reviewer_items`、比例为 `null`。本阶段夹具没有真实
  双人标注，因此默认报告为 `unavailable`；这不是零分歧的证明。agreement 只按文件中
  不同的 `reviewer_id` 标识计算，`reviewer_id` 未经过身份验证，不能证明是不同真人。

夹具默认评估结果（合成演示，非质量证据）：6 条记录、正例覆盖 `0.166667`、
误报率 `0.666667`、unknown 率 `0.5`、拒答率 `0.333333`、证据充分率 `0.5`、
agreement `unavailable`。

## 5. 只读与复用边界

- 仅读取复核 JSONL、校验语料与源码文件以计算哈希；不导入、不修改 `data/processed/`、
  `data/private/` 或任何训练/标签数据，不写入工单正文。
- 复用现有检索器身份计算（`api.retrieval_identity`）、UTC cutoff 解析
  （`api.parse_utc_cutoff`）与严格回放可见性（`ReplayCorpus.is_visible`）。
- 未改动 `retrieval.py`、`replay.py`、`pipeline.py`、`retrieval_candidates.py`、
  `config.RETRIEVAL_RULES` 或冻结比较协议；默认检索器与既有 validation 报告不受影响。
- 不包含 learned ranker、review UI、Docker 或 CI 变更。
