"""仅用于核对任务书给出的清洗前抽查参考值，不参与数据生成。"""

from __future__ import annotations

from typing import Dict, List


def _pre_values(result: dict) -> Dict[str, int]:
    pre = result["pre_clean"]
    rc = pre["report_counts"]
    ec = pre["edge_counts"]
    reasons = ec["reasons"]
    splits = ec["splits"]
    related = ec["related"]["by_split"]
    strictly_older = (
        reasons.get("q_not_duplicate", 0)
        + reasons.get("created_out_of_range", 0)
        + reasons.get("resolved_missing_or_abnormal", 0)
        + reasons.get("late_label", 0)
        + reasons.get("usable", 0)
    )
    resolved_abnormal = sum(
        splits[s]["resolved_missing_or_abnormal_edges"] for s in ("train", "validation", "holdout")
    )
    return {
        "raw_reports": rc["raw_rows"],
        "unique_ids": rc["unique_valid_ids"],
        "missing_body": rc["missing_body_rows"],
        "raw_assoc": ec["association_rows"],
        "multi_id_rows": ec["multi_id_rows"],
        "expanded": ec["raw_edges"],
        "dedup_edges": ec["dedup_edges"],
        "unique_left_ids": ec["unique_left_ids"],
        "missing_endpoint": reasons["endpoint_missing"],
        "self_loop": reasons["self_loop"],
        "future": reasons["future"],
        "same_time": reasons["same_time"],
        "strictly_older": strictly_older,
        "q_not_duplicate": reasons["q_not_duplicate"],
        "strict_direct_edges": ec["strict_direct_edges"],
        "strict_direct_queries": ec["strict_direct_queries"],
        "train_direct_edges": splits["train"]["direct_edges"],
        "validation_direct_edges": splits["validation"]["direct_edges"],
        "holdout_direct_edges": splits["holdout"]["direct_edges"],
        "train_direct_queries": splits["train"]["direct_queries"],
        "validation_direct_queries": splits["validation"]["direct_queries"],
        "holdout_direct_queries": splits["holdout"]["direct_queries"],
        "resolved_abnormal": resolved_abnormal,
        "late_train": splits["train"]["late_label_edges"],
        "late_validation": splits["validation"]["late_label_edges"],
        "usable_train_edges": splits["train"]["usable_edges"],
        "usable_validation_edges": splits["validation"]["usable_edges"],
        "usable_holdout_edges": splits["holdout"]["usable_edges"],
        "usable_train_queries": splits["train"]["usable_queries"],
        "usable_validation_queries": splits["validation"]["usable_queries"],
        "usable_holdout_queries": splits["holdout"]["usable_queries"],
        "related_train": related["train"]["queries_with_related_larger"],
        "related_validation": related["validation"]["queries_with_related_larger"],
        "related_holdout": related["holdout"]["queries_with_related_larger"],
    }


def reference_checks(result: dict) -> Dict[str, object]:
    values = _pre_values(result)
    specifications = [
        ("原始报告", "行", "raw_reports", 24824),
        ("唯一 ID", "ID", "unique_ids", 24824),
        ("缺正文", "行", "missing_body", 597),
        ("原始关联", "行", "raw_assoc", 6254),
        ("多 ID 单元格", "行", "multi_id_rows", 573),
        ("展开后关联", "边", "expanded", 7611),
        ("去重直接边", "边", "dedup_edges", 7611),
        ("唯一左侧 ID", "ID", "unique_left_ids", 6254),
        ("缺任一端", "边", "missing_endpoint", 2657),
        ("自环", "边", "self_loop", 0),
        ("指向未来", "边", "future", 2472),
        ("同时刻", "边", "same_time", 10),
        ("目标严格更早", "边", "strictly_older", 2472),
        ("其中新单未标 DUPLICATE", "边", "q_not_duplicate", 641),
        ("严格直接关联（边）", "边", "strict_direct_edges", 1831),
        ("严格直接关联（唯一查询）", "唯一查询", "strict_direct_queries", 1821),
        ("按创建时间分组·训练（边）", "边", "train_direct_edges", 1141),
        ("按创建时间分组·验证（边）", "边", "validation_direct_edges", 234),
        ("按创建时间分组·留出（边）", "边", "holdout_direct_edges", 456),
        ("按创建时间分组·训练（唯一查询）", "唯一查询", "train_direct_queries", 1132),
        ("按创建时间分组·验证（唯一查询）", "唯一查询", "validation_direct_queries", 233),
        ("按创建时间分组·留出（唯一查询）", "唯一查询", "holdout_direct_queries", 456),
        ("上述关联解决时间缺失或异常", "边", "resolved_abnormal", 0),
        ("训练晚到标签", "边", "late_train", 54),
        ("验证晚到标签", "边", "late_validation", 26),
        ("通过时间筛选·训练（边）", "边", "usable_train_edges", 1087),
        ("通过时间筛选·验证（边）", "边", "usable_validation_edges", 208),
        ("通过时间筛选·留出（边）", "边", "usable_holdout_edges", 456),
        ("通过时间筛选·训练（唯一查询）", "唯一查询", "usable_train_queries", 1080),
        ("通过时间筛选·验证（唯一查询）", "唯一查询", "usable_validation_queries", 207),
        ("通过时间筛选·留出（唯一查询）", "唯一查询", "usable_holdout_queries", 456),
        ("辅助集合比直接目标更大·训练", "唯一查询", "related_train", 332),
        ("辅助集合比直接目标更大·验证", "唯一查询", "related_validation", 48),
        ("辅助集合比直接目标更大·留出", "唯一查询", "related_holdout", 164),
    ]
    rows: List[dict] = []
    for item, unit, key, expected in specifications:
        actual = values[key]
        rows.append(
            {
                "item": item,
                "unit": unit,
                "expected": expected,
                "actual": actual,
                "match": actual == expected,
            }
        )
    mismatches = [row for row in rows if not row["match"]]
    return {
        "rows": rows,
        "all_match": not mismatches,
        "mismatch_count": len(mismatches),
        "first_mismatch": mismatches[0] if mismatches else None,
    }
