"""规则化文本清洗与独立残余扫描。

清洗只接收文本，目标 ID 仅用于构建完成后的统计。
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, Mapping, Tuple

from . import config


def _compile(pattern: str, flags: str = "") -> re.Pattern[str]:
    flag_value = 0
    if "i" in flags:
        flag_value |= re.IGNORECASE
    if "m" in flags:
        flag_value |= re.MULTILINE
    return re.compile(pattern, flag_value)


_MARKER_LINE_RES = tuple(
    _compile(p, "i") for p in config.C_RULES["marker_line_patterns"]
)
_REMOVE_RULES = tuple(
    (
        rule["name"],
        _compile(rule["pattern"], rule.get("flags", "")),
        rule.get("replacement", ""),
    )
    for rule in config.C_RULES["remove_patterns"]
)
_RESIDUAL_RULES = tuple(
    (rule["name"], _compile(rule["pattern"], rule.get("flags", "")))
    for rule in config.C_RULES["residual_scan_patterns"]
)
_BARE_NUMBER_RE = _compile(config.C_RULES["bare_number_pattern"])


def clean_text_with_stats(text: str | None) -> Tuple[str, Dict[str, int]]:
    """清洗一段文本，返回 (cleaned, 命中计数)。不打印或记录原文。"""
    if not text:
        return "", {}
    counts: Dict[str, int] = {}

    # 1) 整行删除明确的关联标记行，保留其它行的原始换行。
    kept_lines = []
    for line in text.splitlines(keepends=True):
        content = line.strip().strip("*").strip()
        if any(rx.search(content) for rx in _MARKER_LINE_RES):
            counts["marker_line_removed"] = counts.get("marker_line_removed", 0) + 1
            continue
        # 逐行替换，防止前一行的 bug 把下一行的数字吞掉。
        for name, rx, replacement in _REMOVE_RULES:
            line, n = rx.subn(replacement, line)
            if n:
                counts[name] = counts.get(name, 0) + n
        kept_lines.append(line)
    return "".join(kept_lines), counts


def clean_text(text: str | None) -> str:
    cleaned, _ = clean_text_with_stats(text)
    return cleaned


def scan_residual_text(title: str, body: str) -> Dict[str, int]:
    """独立扫描清洗后的文本；返回命中规则名称与次数。"""
    hits: Dict[str, int] = {}
    for name, rx in _RESIDUAL_RULES:
        n = len(rx.findall(title or "")) + len(rx.findall(body or ""))
        if n:
            hits[name] = n
    return hits


def bare_number_tokens(text: str) -> list[str]:
    """提取裸数字 token（排除版本号、错误码、连字符/点号相邻数字）。"""
    return _BARE_NUMBER_RE.findall(text or "")


def bare_number_overlap(
    texts: Iterable[Tuple[str, str]], target_ids: Mapping[str, object] | set[str]
) -> Dict[str, int]:
    """离线审计：统计裸数字与给定 ID 集合重合的文档数与出现次数。

    只返回聚合计数，绝不修改文本或候选。
    """
    targets = set(target_ids)
    docs_hit = 0
    occurrences = 0
    for title, body in texts:
        hits = 0
        for token in bare_number_tokens(title) + bare_number_tokens(body):
            if token in targets:
                hits += 1
        if hits:
            docs_hit += 1
            occurrences += hits
    return {"documents": docs_hit, "occurrences": occurrences}


def merge_stats(dst: Dict[str, int], src: Mapping[str, int]) -> None:
    for key, value in src.items():
        dst[key] = dst.get(key, 0) + value
