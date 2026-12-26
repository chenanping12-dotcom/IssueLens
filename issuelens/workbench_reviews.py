"""Local workbench review history, isolated from retrieval and evaluation."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import threading
import uuid
from collections import OrderedDict
from contextlib import closing
from pathlib import Path

SCHEMA = "issuelens-workbench-review/v1"
MAX_PENDING_SEARCHES = 256
RECENT_LIMIT = 25
_REVIEW_ID = re.compile(r"[0-9a-f]{32}")


def default_path() -> Path:
    app_data = os.environ.get("LOCALAPPDATA") if os.name == "nt" else None
    directory = Path(app_data) / "IssueLens" if app_data else Path.home() / ".issuelens"
    return directory / "workbench-reviews.sqlite3"


class ReviewRequestError(ValueError):
    """Malformed review request."""


class ReviewExpired(ValueError):
    """Search context was evicted or did not originate on this server."""


class ReviewConflict(ValueError):
    """This search already has a different saved review."""


def parse_submission(payload: dict) -> tuple[str, dict[int, str]]:
    from .review import VERDICTS

    review_id, decisions = payload.get("review_id"), payload.get("decisions")
    if set(payload) != {"review_id", "decisions"} or not isinstance(review_id, str):
        raise ReviewRequestError("请求需要复核编号和判定列表。")
    if not _REVIEW_ID.fullmatch(review_id) or not isinstance(decisions, list) or not decisions:
        raise ReviewRequestError("复核编号不合法，或尚未选择候选判定。")
    verdicts: dict[int, str] = {}
    for decision in decisions:
        if not isinstance(decision, dict) or set(decision) != {"rank", "verdict"}:
            raise ReviewRequestError("判定仅接受候选序号和固定选项。")
        rank, verdict = decision["rank"], decision["verdict"]
        if type(rank) is not int or rank < 1 or rank in verdicts or verdict not in VERDICTS:
            raise ReviewRequestError("候选序号或判定不合法，且候选不可重复。")
        verdicts[rank] = verdict
    return review_id, verdicts


def _record_dataset(record: dict) -> str:
    value = record.get("dataset_id")
    if not isinstance(value, str) or not value:
        value = record.get("corpus_sha256")
    return value if isinstance(value, str) else ""


class ReviewHistory:
    def __init__(
        self,
        path: Path,
        dataset_id: str,
        *,
        dataset_name: str = "",
        data_origin: str = "unknown",
    ):
        self.path = Path(path).absolute()
        self.dataset_id = dataset_id
        # 兼容旧字段名：公开静态合成夹具的 corpus_sha256 就是其数据集 ID。
        self.corpus_sha256 = dataset_id
        self.dataset_name = dataset_name
        self.data_origin = data_origin
        self._pending: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.Lock()

    def register_search(self, result: dict) -> str:
        review_id = uuid.uuid4().hex
        context = {
            "schema": SCHEMA,
            "dataset_id": self.dataset_id,
            "dataset_name": self.dataset_name,
            "data_origin": self.data_origin,
            "corpus_sha256": self.corpus_sha256,
            "retrieval_sha256": result["retrieval_sha256"],
            "cutoff_utc": result["cutoff_utc"],
            "candidates": {item["rank"]: item["id"] for item in result["results"]},
        }
        with self._lock:
            self._pending[review_id] = context
            if len(self._pending) > MAX_PENDING_SEARCHES:
                self._pending.popitem(last=False)
        return review_id

    def recent(self) -> list[dict]:
        if not self.path.exists():
            return []
        records: list[dict] = []
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=2)) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'reviews'"
            ).fetchone() is None:
                # The first concurrent save may not have committed its schema yet.
                return []
            cursor = conn.execute("SELECT record FROM reviews ORDER BY seq DESC")
            for (raw,) in cursor:
                try:
                    record = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                # 复核记录与所属数据集绑定；旧记录按 corpus_sha256 归入合成夹具。
                if _record_dataset(record) != self.dataset_id:
                    continue
                records.append(record)
                if len(records) >= RECENT_LIMIT:
                    break
        return records

    def save(self, payload: dict) -> tuple[dict, bool]:
        review_id, verdicts = parse_submission(payload)
        with self._lock:
            context = self._pending.get(review_id)
        if not self.path.exists() and context is None:
            raise ReviewExpired
        if context is not None and verdicts.keys() - context["candidates"].keys():
            raise ReviewRequestError("只能保存本轮检索返回的候选。")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=2)) as conn, conn:
            # Serializes the existing-row check and INSERT across concurrent UI requests.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS reviews (
                    seq INTEGER PRIMARY KEY,
                    review_id TEXT NOT NULL UNIQUE,
                    record TEXT NOT NULL
                )"""
            )
            previous = conn.execute(
                "SELECT record FROM reviews WHERE review_id = ?", (review_id,)
            ).fetchone()
            if previous is not None:
                saved = json.loads(previous[0])
                if _record_dataset(saved) != self.dataset_id:
                    # 同一复核编号只属于生成它的数据集；数据集切换后旧编号视为失效。
                    raise ReviewExpired
                prior_verdicts = {row["rank"]: row["verdict"] for row in saved["decisions"]}
                if prior_verdicts != verdicts:
                    raise ReviewConflict
                return saved, False
            if context is None:
                raise ReviewExpired

            candidates = context["candidates"]
            record = {
                **{key: value for key, value in context.items() if key != "candidates"},
                "review_id": review_id,
                "reviewed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "returned_candidates": len(candidates),
                "decisions": [
                    {"rank": rank, "candidate_id": candidates[rank], "verdict": verdicts[rank]}
                    for rank in sorted(verdicts)
                ],
            }
            conn.execute(
                "INSERT INTO reviews (review_id, record) VALUES (?, ?)",
                (review_id, json.dumps(record, separators=(",", ":"))),
            )
        return record, True
