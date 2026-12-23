"""共享语料表与严格时间回放。

回放只依赖 data/processed/reports.jsonl 的清洗后快照文本；不导入、不读取
data/private/ 下的标签或排除文件。查询 ID 与时间只用于定位和过滤，
对外返回的 ReplayRecord 只暴露 id/title/body，检索打分只能读取 title/body。
"""

from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import json
import os
from pathlib import Path
from typing import Dict, Iterator, List, Sequence, Tuple

from .config import PROJECT_ROOT
from .pipeline import normalize_id, id_sort_key, parse_time, TimeParseError

_ALLOWED_REPORT_KEYS = {"id", "created_utc", "title", "body"}
_PRIVATE_DIR = (PROJECT_ROOT / "data" / "private").resolve()
_PRIVATE_MESSAGE = "回放禁止读取 data/private 下的隔离标签或排除文件"


def _normalized_path_text(path: Path) -> str:
    return str(path).replace("\\", "/").rstrip("/").casefold()


def _has_private_component(path: Path) -> bool:
    parts = str(path).replace("\\", "/").split("/")
    return any(part.casefold() == "private" for part in parts)


def _reject_private_path(path: Path) -> None:
    """回放只允许读取处理后的与标签无关的语料，禁止打开任何 private 目录。"""
    raw = Path(path)
    resolved = raw.resolve()
    absolute = Path(os.path.abspath(os.fspath(raw)))
    private_root = _normalized_path_text(_PRIVATE_DIR)
    for candidate in (absolute, resolved):
        if _has_private_component(candidate):
            raise ValueError(_PRIVATE_MESSAGE)
        candidate_text = _normalized_path_text(candidate)
        if candidate_text == private_root or candidate_text.startswith(private_root + "/"):
            raise ValueError(_PRIVATE_MESSAGE)


@dataclasses.dataclass(frozen=True)
class ReplayRecord:
    """对检索/打分暴露的最小记录；不含时间、状态、解决时间、标签等字段。"""

    id: str
    title: str
    body: str

    def scoring_fields(self) -> Tuple[str, str]:
        """检索打分只允许读取清洗后的标题和正文。"""
        return self.title, self.body


@dataclasses.dataclass(frozen=True)
class _CorpusEntry:
    id: str
    created: dt.datetime
    created_utc: str
    title: str
    body: str


class ReplayCorpus:
    """按 (created_utc, stable id) 排序的共享语料表。"""

    def __init__(self, entries: Sequence[_CorpusEntry]) -> None:
        ordered = sorted(entries, key=lambda e: (e.created, id_sort_key(e.id)))
        if len({e.id for e in ordered}) != len(ordered):
            raise ValueError("reports.jsonl 中存在重复 ID")
        self._entries: Tuple[_CorpusEntry, ...] = tuple(ordered)
        self._times: Tuple[dt.datetime, ...] = tuple(e.created for e in ordered)
        self._by_id: Dict[str, _CorpusEntry] = {e.id: e for e in ordered}

    @classmethod
    def from_reports_jsonl(cls, path: Path) -> "ReplayCorpus":
        path = Path(path)
        _reject_private_path(path)
        entries: List[_CorpusEntry] = []
        with path.open("r", encoding="utf-8", newline="") as f:
            for line_no, line in enumerate(f, start=1):
                if not line.strip():
                    continue
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError(f"reports.jsonl 第 {line_no} 行不是 JSON 对象")
                keys = set(obj.keys())
                if keys != _ALLOWED_REPORT_KEYS:
                    extra = sorted(keys - _ALLOWED_REPORT_KEYS)
                    missing = sorted(_ALLOWED_REPORT_KEYS - keys)
                    raise ValueError(
                        f"reports.jsonl 第 {line_no} 行字段不符：extra={extra} missing={missing}"
                    )
                rid = normalize_id(obj["id"])
                if rid is None or any(not isinstance(obj[key], str) for key in _ALLOWED_REPORT_KEYS):
                    raise ValueError(f"reports.jsonl 第 {line_no} 行 ID 或字段类型不合法")
                created_utc = str(obj["created_utc"])
                try:
                    created = parse_time(created_utc)
                except TimeParseError as exc:
                    raise ValueError(f"reports.jsonl 第 {line_no} 行时间非法：{created_utc}") from exc
                entries.append(
                    _CorpusEntry(
                        id=rid,
                        created=created,
                        created_utc=created_utc,
                        title=str(obj["title"]),
                        body=str(obj["body"]),
                    )
                )
        return cls(entries)

    def query(self, query_id: str) -> ReplayRecord:
        entry = self._query_entry(query_id)
        return ReplayRecord(entry.id, entry.title, entry.body)

    def __len__(self) -> int:
        return len(self._entries)

    def _query_entry(self, query_id: str) -> _CorpusEntry:
        entry = self._by_id.get(query_id)
        if entry is None:
            raise KeyError(f"query_id 不在可用语料中: {query_id}")
        return entry

    def iter_all(self) -> Iterator[ReplayRecord]:
        """面向混合流量遍历全报告表；不暴露时间/标签。"""
        for entry in self._entries:
            yield ReplayRecord(entry.id, entry.title, entry.body)

    def iter_timeline(self) -> Iterator[Tuple[dt.datetime, ReplayRecord]]:
        """按 (created_utc, stable id) 顺序返回创建时间与最小记录。

        仅用于检索索引按时间前缀维护统计量；返回的记录仍只含 id/title/body，
        不包含状态、解决时间、标签或排除信息。
        """
        for entry in self._entries:
            yield entry.created, ReplayRecord(entry.id, entry.title, entry.body)

    def iter_candidates(self, query_id: str) -> Iterator[ReplayRecord]:
        """按查询 Created 严格截断历史；同刻、自己和未来均不可见。"""
        q = self._query_entry(query_id)
        end = bisect.bisect_left(self._times, q.created)
        for idx in range(end):
            entry = self._entries[idx]
            if entry.id == q.id:
                continue
            yield ReplayRecord(entry.id, entry.title, entry.body)

    def candidate_count(self, query_id: str) -> int:
        q = self._query_entry(query_id)
        return bisect.bisect_left(self._times, q.created)

    def candidate_ids(self, query_id: str) -> Iterator[str]:
        for record in self.iter_candidates(query_id):
            yield record.id

    def is_visible(self, query_id: str, target_id: str) -> bool:
        """仅检查可见性，不读取或返回文本。"""
        q = self._query_entry(query_id)
        t = self._by_id.get(target_id)
        if t is None or t.id == q.id:
            return False
        return t.created < q.created

    def query_meta(self, query_id: str) -> dict:
        q = self._query_entry(query_id)
        return {
            "query_id": q.id,
            "created_utc": q.created_utc,
            "candidate_count": bisect.bisect_left(self._times, q.created),
            "total_reports": len(self._entries),
        }
