"""只使用聚合统计和固定配置来生成本地审计报告。"""

REASONS = {
    "id_invalid": "无效 ID", "duplicate_edge": "重边", "endpoint_missing": "端点缺失",
    "endpoint_unavailable": "端点已隔离", "self_loop": "自环", "future": "目标晚于查询",
    "same_time": "创建时间相同", "q_not_duplicate": "新单未标为重复",
    "created_out_of_range": "区间外", "resolved_missing_or_abnormal": "解决时间缺失或异常",
    "late_label": "标签晚到", "usable": "可用直接边",
}
NAMES = {"train": "训练", "validation": "验证", "holdout": "留出"}


def render_audit(m: dict) -> str:
    pre, post = m["pre_clean"], m["post_clean"]
    a, b = pre["edge_counts"], post["edge_counts"]
    old, new = pre["report_counts"], post["report_counts"]
    source, cfg = m["source"], m["config"]
    checks, clean, bare = m["reference_checks"], m["cleaning"], m["bare_number_audit"]
    lines = [
        "# IssueLens · Firefox 工单数据审计", "",
        f"清洗后可回放 **{new['usable_reports']:,}** 张工单，"
        f"其中 **{b['usable_queries_total']:,}** 张有可评测的弱标签，"
        f"共 **{b['usable_edges_total']:,}** 个直接目标关联。"
        "这些数字描述数据规模，尚未评估检索或模型效果。", "",
        f"来源为 {source['attribution']}，许可为 {source['license']}。"
        f"固定提交为 `{source['commit']}`。最新创建时间为 {m['snapshot_max_created_utc']}。", "",
        f"## 来源与口径", "",
        f"报告表有 {old['raw_rows']:,} 行，缺正文 {old['missing_body_rows']:,} 行。"
        f"关联表 {a['association_rows']:,} 行中有 {a['multi_id_rows']:,} 行含多个目标，"
        f"逐项展开得到 {a['raw_edges']:,} 条有向边，其中 {a['reciprocal_edges']:,} 条有反向记录。"
        "仅保留旧单严格早于新单且新单终态为指定重复状态的关联，按解决时间筛选可用标签。", "",
        f"训练、验证、留出的起点依次为 {'、'.join(cfg['B'].values())}。"
        "训练和验证仅保留下一分区开始前已解决的查询。留出按快照末状态计分。", "",
        "| 分区 | 清洗前查询 | 清洗后查询 | 可用边 | 多目标查询 | 辅助集合扩大 | 唯一目标 | 与训练重合的目标 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key, name in NAMES.items():
        s = b["splits"][key]
        overlap = post["target_overlap"][key]
        shared = overlap["shared_with_train"] if key != "train" else "—"
        lines.append(
            f"| {name} | {a['splits'][key]['usable_queries']} | {s['usable_queries']} "
            f"| {s['usable_edges']} | {s['multi_target_queries']} "
            f"| {b['related']['by_split'][key]['queries_with_related_larger']} "
            f"| {overlap['unique_targets']} | {shared} |"
        )
    lines += [
        "", f"可用语料中，{b['unlabeled_reports']:,} 张没有作为有效关联的左侧 ID，"
        f"{b['linked_without_usable_query']:,} 张有关联但没有合格目标。这两组都保持未知。", "",
        "## 计数核对", "", "| 关联处理结果 | 清洗前边数 | 清洗后边数 |", "| --- | ---: | ---: |",
    ]
    for reason, name in REASONS.items():
        lines.append(f"| {name} | {a['reasons'][reason]} | {b['reasons'][reason]} |")
    lines += [
        f"| 合计 | {sum(a['reasons'].values())} | {sum(b['reasons'].values())} |", "",
        f"原始报告 {new['raw_rows']} = 可用 {new['usable_reports']} + 排除 {sum(new['reasons'].values())}。"
        f"清洗规则命中 {clean['records_changed']} 张，清洗后无内容 {clean['cleaned_empty_records']} 张，"
        f"残余引用隔离 {clean['residual_records']} 张。", "",
        f"裸数字与已知目标 ID 重合 {bare['bare_number_overlap_with_known_target_ids']['occurrences']} 次。"
        f"其中查询文本与自身直接目标重合 {bare['direct_target_id_bare_number_occurrences_in_queries']} 次。"
        "这项统计不影响入选。", "",
        f"清洗前独立对照项共 {len(checks['rows'])} 项，差异 {checks['mismatch_count']} 项。"
        "逐项核对、清洗影响、原始文件和输出指纹见同目录的 `manifest.json`。", "",
        "## 解释边界", "", *["- " + line for line in m["limitations"]], "",
    ]
    if checks["first_mismatch"]:
        row = checks["first_mismatch"]
        lines.append(f"首个差异为{row['item']}，预期 {row['expected']}，实际 {row['actual']}。请核对配置和源文件。")
    return "\n".join(lines) + "\n"
