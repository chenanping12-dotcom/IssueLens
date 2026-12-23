"""IssueLens / Stage 1 核心管线。

输入：csv.DictReader 解析后的报告行与关联表行。
输出：清洗前/后两套统计、可用报告、直接目标与辅助集合、唯一主原因排除列表。
本模块不联网、不打印工单文本。
"""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import re
from functools import lru_cache
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

from . import config
from .cleaning import clean_text_with_stats, merge_stats, scan_residual_text, bare_number_overlap

UTC = dt.timezone.utc
_ID_RE = re.compile(r"^[0-9]+$")

SPLITS = ("train", "validation", "holdout")


class TimeParseError(ValueError):
    """时间缺失、无法解析或不带时区。"""


class PipelineError(RuntimeError):
    """管线内部守恒校验失败。"""


def normalize_id(value: object) -> Optional[str]:
    """ID 去除首尾空格；只接受十进制数字字符串。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not _ID_RE.fullmatch(text):
        return None
    return text


def parse_time(value: object) -> dt.datetime:
    """解析必须带时区的时间并转为 UTC。"""
    if value is None:
        raise TimeParseError("missing")
    text = str(value).strip()
    if not text:
        raise TimeParseError("empty")
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise TimeParseError("unparseable") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise TimeParseError("timezone_required")
    return parsed.astimezone(UTC)


def format_utc(value: dt.datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def id_sort_key(value: str) -> Tuple[int, str]:
    return (int(value), value) if _ID_RE.fullmatch(value or "") else (0, value or "")


def _sort_ids(values: Iterable[str]) -> List[str]:
    return sorted(set(values), key=id_sort_key)


@dataclasses.dataclass(frozen=True)
class ReportView:
    id: str
    created: dt.datetime
    resolved: Optional[dt.datetime]
    resolution: str
    title: str
    body: str


@dataclasses.dataclass(frozen=True)
class _ReportRecord:
    id: str
    created: Optional[dt.datetime]
    resolved: Optional[dt.datetime]
    resolution: str
    title_raw: str
    body_raw: str


@dataclasses.dataclass(frozen=True)
class _Bounds:
    train_start: dt.datetime
    validation_start: dt.datetime
    holdout_start: dt.datetime


@lru_cache(maxsize=4)
def _bounds(train_start: str, validation_start: str, holdout_start: str) -> _Bounds:
    b = _Bounds(parse_time(train_start), parse_time(validation_start), parse_time(holdout_start))
    if not b.train_start < b.validation_start < b.holdout_start:
        raise PipelineError("分区起点必须按时间严格递增")
    return b


def split_for_created(created: dt.datetime, snapshot_end: dt.datetime) -> Optional[str]:
    b = _bounds(**config.B_RULES)
    if b.train_start <= created < b.validation_start:
        return "train"
    if b.validation_start <= created < b.holdout_start:
        return "validation"
    if b.holdout_start <= created <= snapshot_end:
        return "holdout"
    return None


def split_end(split: str) -> Optional[dt.datetime]:
    b = _bounds(**config.B_RULES)
    return {"train": b.validation_start, "validation": b.holdout_start, "holdout": None}[split]


def _exclusion_report(mode: str, report_id: str, reason: str) -> dict:
    return {
        "mode": mode,
        "kind": "report",
        "report_id": report_id,
        "stage": config.REPORT_STAGE_BY_REASON[reason],
        "reason": reason,
    }


def _exclusion_edge(mode: str, query_id: str, target_id: str, reason: str) -> dict:
    return {
        "mode": mode,
        "kind": "edge",
        "query_id": query_id,
        "target_id": target_id,
        "stage": config.EDGE_STAGE_BY_REASON[reason],
        "reason": reason,
    }


def _empty_reason_counts(order: Iterable[str]) -> Dict[str, int]:
    return {reason: 0 for reason in order}


def _process_reports(report_rows: List[Mapping[str, str]]) -> dict:
    """报告层：ID 校验、同 ID 折叠/冲突隔离、时间/文本可用性、清洗与残余扫描。"""
    raw_rows = len(report_rows)
    missing_body_rows = 0
    invalid_id_rows = 0
    conflict_rows = 0
    conflict_groups = 0
    folded_rows = 0
    groups: Dict[str, List[Tuple[int, Mapping[str, str], Tuple[str, ...]]]] = {}
    pre_exclusions: List[dict] = []
    post_exclusions: List[dict] = []

    for idx, row in enumerate(report_rows):
        body_raw = row.get("Description") or ""
        if not body_raw.strip():
            missing_body_rows += 1
        raw_id = row.get("Issue id") or ""
        rid = normalize_id(raw_id)
        if rid is None:
            invalid_id_rows += 1
            excl = _exclusion_report("pre_clean", "", "id_invalid")
            pre_exclusions.append(excl)
            post_exclusions.append({**excl, "mode": "post_clean"})
            continue
        signature = (rid,) + tuple((row.get(field) or "") for field in config.REPORT_FIELDS if field != "Issue id")
        groups.setdefault(rid, []).append((idx, row, signature))

    unique_records: List[_ReportRecord] = []
    unique_reports = 0
    unique_valid_ids = len(groups)
    raw_valid_ids = set(groups.keys())

    for rid in sorted(groups.keys(), key=id_sort_key):
        members = groups[rid]
        distinct = {member[2] for member in members}
        if len(distinct) > 1:
            conflict_groups += 1
            conflict_rows += len(members)
            for _idx, _row, _sig in members:
                ex = _exclusion_report("pre_clean", rid, "id_conflict")
                pre_exclusions.append(ex)
                post_exclusions.append({**ex, "mode": "post_clean"})
            continue
        unique_reports += 1
        for _idx, _row, _sig in members[1:]:
            folded_rows += 1
            ex = _exclusion_report("pre_clean", rid, "duplicate_folded")
            pre_exclusions.append(ex)
            post_exclusions.append({**ex, "mode": "post_clean"})
        row = members[0][1]
        created: Optional[dt.datetime]
        try:
            created = parse_time(row.get("Created"))
        except TimeParseError:
            created = None
        try:
            resolved: Optional[dt.datetime] = parse_time(row.get("Resolved"))
        except TimeParseError:
            resolved = None
        unique_records.append(
            _ReportRecord(
                id=rid,
                created=created,
                resolved=resolved,
                resolution=(row.get("Resolution") or "").strip(),
                title_raw=row.get("Summary") or "",
                body_raw=row.get("Description") or "",
            )
        )

    pre_usable: Dict[str, ReportView] = {}
    post_usable: Dict[str, ReportView] = {}
    pre_reasons = _empty_reason_counts(config.REPORT_REASON_ORDER)
    post_reasons = _empty_reason_counts(config.REPORT_REASON_ORDER)
    # 先合计行级排除（无效 ID、冲突、折叠），剩余唯一报告的排除在下面按首次命中计。
    for ex in pre_exclusions:
        pre_reasons[ex["reason"]] += 1
    for ex in post_exclusions:
        post_reasons[ex["reason"]] += 1

    cleaning_stats = {
        "records_checked_after_report_level_usable": 0,
        "records_changed": 0,
        "rule_occurrences": {},
        "rule_records": {},
        "cleaned_empty_records": 0,
        "residual_records": 0,
        "residual_rule_occurrences": {},
        "residual_rule_records": {},
    }
    sample_ids: Dict[str, List[str]] = collections.defaultdict(list)

    def remember(reason: str, rid: str) -> None:
        if len(sample_ids[reason]) < 8:
            sample_ids[reason].append(rid)

    for rec in sorted(unique_records, key=lambda r: id_sort_key(r.id)):
        if rec.created is None:
            for mode, target_list, reasons in (
                ("pre_clean", pre_exclusions, pre_reasons),
                ("post_clean", post_exclusions, post_reasons),
            ):
                target_list.append(_exclusion_report(mode, rec.id, "created_invalid"))
                reasons["created_invalid"] += 1
            remember("created_invalid", rec.id)
            continue
        raw_usable = bool(rec.title_raw.strip() or rec.body_raw.strip())
        if not raw_usable:
            for mode, target_list, reasons in (
                ("pre_clean", pre_exclusions, pre_reasons),
                ("post_clean", post_exclusions, post_reasons),
            ):
                target_list.append(_exclusion_report(mode, rec.id, "raw_text_unusable"))
                reasons["raw_text_unusable"] += 1
            remember("raw_text_unusable", rec.id)
            continue

        # 清洗前可用：直接使用原始标题/正文。
        pre_usable[rec.id] = ReportView(
            id=rec.id,
            created=rec.created,
            resolved=rec.resolved,
            resolution=rec.resolution,
            title=rec.title_raw,
            body=rec.body_raw,
        )

        # 清洗后：规则一致执行，然后独立残余扫描。
        cleaning_stats["records_checked_after_report_level_usable"] += 1
        clean_title, stats_title = clean_text_with_stats(rec.title_raw)
        clean_body, stats_body = clean_text_with_stats(rec.body_raw)
        combined: Dict[str, int] = {}
        merge_stats(combined, stats_title)
        merge_stats(combined, stats_body)
        if combined:
            cleaning_stats["records_changed"] += 1
            for name, count in combined.items():
                cleaning_stats["rule_occurrences"][name] = (
                    cleaning_stats["rule_occurrences"].get(name, 0) + count
                )
                cleaning_stats["rule_records"][name] = cleaning_stats["rule_records"].get(name, 0) + 1

        if not clean_title.strip() and not clean_body.strip():
            cleaning_stats["cleaned_empty_records"] += 1
            post_exclusions.append(_exclusion_report("post_clean", rec.id, "cleaned_text_empty"))
            post_reasons["cleaned_text_empty"] += 1
            remember("cleaned_text_empty", rec.id)
            continue

        residual = scan_residual_text(clean_title, clean_body)
        if residual:
            cleaning_stats["residual_records"] += 1
            for name, count in residual.items():
                cleaning_stats["residual_rule_occurrences"][name] = (
                    cleaning_stats["residual_rule_occurrences"].get(name, 0) + count
                )
                cleaning_stats["residual_rule_records"][name] = (
                    cleaning_stats["residual_rule_records"].get(name, 0) + 1
                )
            post_exclusions.append(_exclusion_report("post_clean", rec.id, "residual_reference"))
            post_reasons["residual_reference"] += 1
            remember("residual_reference", rec.id)
            continue

        post_usable[rec.id] = ReportView(
            id=rec.id,
            created=rec.created,
            resolved=rec.resolved,
            resolution=rec.resolution,
            title=clean_title,
            body=clean_body,
        )

    # 丢弃 pre_exclusions 的详情以节省内存，仅保留计数；post_exclusions 用于交付。
    pre_counts = {
        "mode": "pre_clean",
        "raw_rows": raw_rows,
        "unique_valid_ids": unique_valid_ids,
        "missing_body_rows": missing_body_rows,
        "id_invalid_rows": invalid_id_rows,
        "id_conflict_rows": conflict_rows,
        "id_conflict_groups": conflict_groups,
        "duplicate_folded_rows": folded_rows,
        "unique_reports": unique_reports,
        "usable_reports": len(pre_usable),
        "reasons": pre_reasons,
    }
    post_counts = {
        "mode": "post_clean",
        "raw_rows": raw_rows,
        "unique_valid_ids": unique_valid_ids,
        "missing_body_rows": missing_body_rows,
        "id_invalid_rows": invalid_id_rows,
        "id_conflict_rows": conflict_rows,
        "id_conflict_groups": conflict_groups,
        "duplicate_folded_rows": folded_rows,
        "unique_reports": unique_reports,
        "usable_reports": len(post_usable),
        "reasons": post_reasons,
    }

    def check_report_conservation(counts: dict, has_cleaning: bool) -> None:
        if counts["id_invalid_rows"] + counts["id_conflict_rows"] + counts["duplicate_folded_rows"] + counts["unique_reports"] != raw_rows:
            raise PipelineError(f"{counts['mode']} 报告总行数守恒失败")
        excluded_unique = (
            counts["reasons"]["created_invalid"]
            + counts["reasons"]["raw_text_unusable"]
            + (counts["reasons"]["cleaned_text_empty"] if has_cleaning else 0)
            + (counts["reasons"]["residual_reference"] if has_cleaning else 0)
        )
        if counts["usable_reports"] + excluded_unique != counts["unique_reports"]:
            raise PipelineError(f"{counts['mode']} 唯一报告守恒失败")

    check_report_conservation(pre_counts, has_cleaning=False)
    check_report_conservation(post_counts, has_cleaning=True)
    if raw_rows != len(post_exclusions) + len(post_usable):
        raise PipelineError("post_clean 排除行 + 可用报告 与原始行数不守恒")

    return {
        "pre_usable": pre_usable,
        "post_usable": post_usable,
        "pre_report_counts": pre_counts,
        "post_report_counts": post_counts,
        "post_report_exclusions": post_exclusions,
        "cleaning": cleaning_stats,
        "report_samples": dict(sample_ids),
        "raw_valid_ids": raw_valid_ids,
    }


def _process_edges(
    assoc_rows: List[Mapping[str, str]],
    raw_valid_ids: Set[str],
    usable_reports: Mapping[str, ReportView],
    snapshot_end: dt.datetime,
    mode: str,
) -> dict:
    raw_edges = 0
    multi_id_rows = 0
    reasons = _empty_reason_counts(config.EDGE_REASON_ORDER)
    seen_pairs: Set[Tuple[str, str]] = set()
    valid_left_ids: Set[str] = set()
    strict_direct_qs: Set[str] = set()
    direct_edges_by_split: Dict[str, int] = collections.defaultdict(int)
    direct_queries_by_split: Dict[str, Set[str]] = collections.defaultdict(set)
    resolved_abnormal_by_split: Dict[str, int] = collections.defaultdict(int)
    late_by_split: Dict[str, int] = collections.defaultdict(int)
    usable_by_split: Dict[str, int] = collections.defaultdict(int)
    usable_queries_by_split: Dict[str, Set[str]] = collections.defaultdict(set)
    usable_edges: List[Tuple[str, str]] = []
    exclusions: List[dict] = []

    def classify(q: str, t: str) -> str:
        # 分类顺序与审计表相同，一条输入关联只能命中一个主原因。
        if not q or not t:
            return "id_invalid"
        valid_left_ids.add(q)
        if (q, t) in seen_pairs:
            return "duplicate_edge"
        seen_pairs.add((q, t))
        if q not in raw_valid_ids or t not in raw_valid_ids:
            return "endpoint_missing"
        if q not in usable_reports or t not in usable_reports:
            return "endpoint_unavailable"
        if q == t:
            return "self_loop"
        query, target = usable_reports[q], usable_reports[t]
        if target.created > query.created:
            return "future"
        if target.created == query.created:
            return "same_time"
        if query.resolution != config.A_RULES["duplicate_resolution"]:
            return "q_not_duplicate"

        split = split_for_created(query.created, snapshot_end)
        strict_direct_qs.add(q)
        key = split or "out_of_range"
        direct_edges_by_split[key] += 1
        direct_queries_by_split[key].add(q)
        if split is None:
            return "created_out_of_range"
        if query.resolved is None or query.resolved < query.created:
            resolved_abnormal_by_split[split] += 1
            return "resolved_missing_or_abnormal"
        end = split_end(split)
        if end is not None and query.resolved >= end:
            late_by_split[split] += 1
            return "late_label"
        usable_by_split[split] += 1
        usable_queries_by_split[split].add(q)
        usable_edges.append((q, t))
        return "usable"

    for row in assoc_rows:
        q = normalize_id(row.get("Issue id")) or ""
        # CSV 字段可能含多个工单号，空项按无效 ID 处理。
        targets = (row.get("Duplicate id") or "").split(",")
        raw_edges += len(targets)
        multi_id_rows += int(len(targets) > 1)
        for token in targets:
            t = normalize_id(token) or ""
            reason = classify(q, t)
            reasons[reason] += 1
            if reason != "usable":
                exclusions.append(_exclusion_edge(mode, q, t, reason))

    if sum(reasons.values()) != raw_edges:
        raise PipelineError(f"{mode} 关联行数守恒失败")

    direct_map: Dict[str, List[str]] = collections.defaultdict(list)
    for q, t in usable_edges:
        direct_map[q].append(t)
    direct_by_q = {q: _sort_ids(ts) for q, ts in direct_map.items()}

    # 辅助集合：仅扩展一步，s→t 与 q→t 都必须是当前模式的可用边。
    incoming_by_target: Dict[str, Set[str]] = collections.defaultdict(set)
    for q, ts in direct_by_q.items():
        for t in ts:
            incoming_by_target[t].add(q)
    related_by_q: Dict[str, List[str]] = {}
    related_enabled = bool(config.RELATED_RULES.get("enabled", True))
    for q in sorted(direct_by_q.keys(), key=id_sort_key):
        qv = usable_reports[q]
        direct = list(direct_by_q[q])
        related_set = set(direct)
        if related_enabled:
            for t in direct:
                for s in incoming_by_target.get(t, ()):
                    if s == q:
                        continue
                    sv = usable_reports.get(s)
                    if sv is None or sv.resolved is None:
                        continue
                    if sv.created <= sv.resolved < qv.created:
                        related_set.add(s)
        related_by_q[q] = _sort_ids(related_set)

    related_by_split: Dict[str, dict] = {
        s: {
            "queries": 0,
            "queries_with_related_larger": 0,
            "direct_target_count": 0,
            "related_id_count": 0,
            "additional_related_count": 0,
        }
        for s in SPLITS
    }
    multi_target_by_split = {s: 0 for s in SPLITS}
    for q, direct in direct_by_q.items():
        qv = usable_reports[q]
        sp = split_for_created(qv.created, snapshot_end)
        if sp is None:
            continue
        rel = related_by_q[q]
        bucket = related_by_split[sp]
        bucket["queries"] += 1
        bucket["direct_target_count"] += len(direct)
        bucket["related_id_count"] += len(rel)
        bucket["additional_related_count"] += len(rel) - len(direct)
        if len(rel) > len(direct):
            bucket["queries_with_related_larger"] += 1
        if len(direct) > 1:
            multi_target_by_split[sp] += 1

    split_summary: Dict[str, dict] = {}
    for sp in SPLITS:
        split_summary[sp] = {
            "direct_edges": direct_edges_by_split.get(sp, 0),
            "direct_queries": len(direct_queries_by_split.get(sp, set())),
            "resolved_missing_or_abnormal_edges": resolved_abnormal_by_split.get(sp, 0),
            "late_label_edges": late_by_split.get(sp, 0),
            "usable_edges": usable_by_split.get(sp, 0),
            "usable_queries": len(usable_queries_by_split.get(sp, set())),
            "multi_target_queries": multi_target_by_split.get(sp, 0),
        }
    out_of_range = {
        "direct_edges": direct_edges_by_split.get("out_of_range", 0),
        "direct_queries": len(direct_queries_by_split.get("out_of_range", set())),
        "usable_edges": 0,
        "usable_queries": 0,
    }

    # 按创建时间分组守恒：direct = resolved异常 + 晚到 + 可用。
    for sp in SPLITS:
        ss = split_summary[sp]
        if ss["direct_edges"] != ss["resolved_missing_or_abnormal_edges"] + ss["late_label_edges"] + ss["usable_edges"]:
            raise PipelineError(f"{mode}/{sp} 时间筛选守恒失败")
    strict_direct_edges = sum(s["direct_edges"] for s in split_summary.values()) + out_of_range["direct_edges"]
    if len(strict_direct_qs) > strict_direct_edges:
        raise PipelineError(f"{mode} 严格直接查询数不可能大于边数")

    related_total = {
        "queries": sum(v["queries"] for v in related_by_split.values()),
        "queries_with_related_larger": sum(
            v["queries_with_related_larger"] for v in related_by_split.values()
        ),
        "direct_target_count": sum(v["direct_target_count"] for v in related_by_split.values()),
        "related_id_count": sum(v["related_id_count"] for v in related_by_split.values()),
        "additional_related_count": sum(
            v["additional_related_count"] for v in related_by_split.values()
        ),
    }
    usable_edge_total = sum(s["usable_edges"] for s in split_summary.values())
    if usable_edge_total != sum(len(v) for v in direct_by_q.values()):
        raise PipelineError(f"{mode} 可用直接边与 qrels 长度不守恒")
    if usable_edge_total != len(usable_edges):
        raise PipelineError(f"{mode} 可用边列表长度不守恒")

    edge_counts = {
        "mode": mode,
        "association_rows": len(assoc_rows),
        "multi_id_rows": multi_id_rows,
        "reciprocal_edges": sum((t, q) in seen_pairs for q, t in seen_pairs if q != t),
        "raw_edges": raw_edges,
        "dedup_edges": len(seen_pairs),
        "unique_left_ids": len(valid_left_ids),
        "unlabeled_reports": len(usable_reports.keys() - valid_left_ids),
        "linked_without_usable_query": len((usable_reports.keys() & valid_left_ids) - direct_by_q.keys()),
        "reasons": reasons,
        "strict_direct_edges": strict_direct_edges,
        "strict_direct_queries": len(strict_direct_qs),
        "out_of_range": out_of_range,
        "splits": split_summary,
        "related": {"by_split": related_by_split, "total": related_total},
        "usable_edges_total": usable_edge_total,
        "usable_queries_total": len(direct_by_q),
        "multi_target_queries": sum(multi_target_by_split.values()),
    }
    if len(exclusions) + len(usable_edges) != raw_edges:
        raise PipelineError(f"{mode} 排除项 + 可用边 与原始关联行不守恒")

    return {
        "edge_counts": edge_counts,
        "direct_by_q": direct_by_q,
        "related_by_q": related_by_q,
        "exclusions": exclusions,
    }


def _snapshot_end(report_rows: List[Mapping[str, str]]) -> dt.datetime:
    latest: Optional[dt.datetime] = None
    for row in report_rows:
        try:
            created = parse_time(row.get("Created"))
        except TimeParseError:
            continue
        if latest is None or created > latest:
            latest = created
    if latest is None:
        raise PipelineError("无法从报告表推导快照结束时间")
    return latest


def run_pipeline(
    report_rows: List[Mapping[str, str]], assoc_rows: List[Mapping[str, str]]
) -> dict:
    """运行完整两套（清洗前/清洗后）处理。输入为 CSV 行字典列表。"""
    snapshot_end = _snapshot_end(report_rows)
    report_result = _process_reports(report_rows)
    pre_edges = _process_edges(
        assoc_rows,
        report_result["raw_valid_ids"],
        report_result["pre_usable"],
        snapshot_end,
        "pre_clean",
    )
    post_edges = _process_edges(
        assoc_rows,
        report_result["raw_valid_ids"],
        report_result["post_usable"],
        snapshot_end,
        "post_clean",
    )

    # 离线裸数字审计：不改文本、不改候选。
    known_target_ids = set()
    for row in assoc_rows:
        for token in (row.get("Duplicate id") or "").split(","):
            t = normalize_id(token)
            if t is not None:
                known_target_ids.add(t)
    post_usable = report_result["post_usable"]
    all_texts = ((v.title, v.body) for v in post_usable.values())
    known_overlap = bare_number_overlap(all_texts, known_target_ids)
    direct_overlap_docs = 0
    direct_overlap_occ = 0
    for q, direct in post_edges["direct_by_q"].items():
        qv = post_usable.get(q)
        if qv is None:
            continue
        hit = bare_number_overlap(((qv.title, qv.body),), set(direct))
        if hit["documents"]:
            direct_overlap_docs += 1
            direct_overlap_occ += hit["occurrences"]
    bare_audit = {
        "known_target_ids_count": len(known_target_ids),
        "bare_number_overlap_with_known_target_ids": known_overlap,
        "queries_with_direct_target_id_as_bare_number": direct_overlap_docs,
        "direct_target_id_bare_number_occurrences_in_queries": direct_overlap_occ,
    }

    post_exclusions = list(report_result["post_report_exclusions"]) + list(
        post_edges["exclusions"]
    )
    post_exclusions.sort(
        key=lambda e: (
            e.get("kind", ""),
            e.get("report_id", ""),
            e.get("query_id", ""),
            e.get("target_id", ""),
            e.get("stage", ""),
            e.get("reason", ""),
        )
    )

    return {
        "snapshot_end_utc": format_utc(snapshot_end),
        "pre_clean": {
            "reports": report_result["pre_usable"],
            "report_counts": report_result["pre_report_counts"],
            "edge_counts": pre_edges["edge_counts"],
            "direct_by_q": pre_edges["direct_by_q"],
            "related_by_q": pre_edges["related_by_q"],
        },
        "post_clean": {
            "reports": report_result["post_usable"],
            "report_counts": report_result["post_report_counts"],
            "edge_counts": post_edges["edge_counts"],
            "direct_by_q": post_edges["direct_by_q"],
            "related_by_q": post_edges["related_by_q"],
        },
        "cleaning": report_result["cleaning"],
        "report_samples": report_result["report_samples"],
        "bare_number_audit": bare_audit,
        "exclusions": post_exclusions,
    }
