"""受约束的本机工单数据集导入与存储。

仅用于本机工作台：把用户有权处理的历史工单（JSONL/JSON/CSV）校验、规范化后
保存到本机应用数据目录，供检索与复核绑定使用。公开静态发布不会读取这些文件。
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from . import config
from .pipeline import TimeParseError, format_utc, id_sort_key, normalize_id, parse_time

ALLOWED_KEYS = ("id", "created_utc", "title", "body")
ALLOWED_EXTENSIONS = (".jsonl", ".ndjson", ".json", ".csv")
MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_ROWS = 2000
MAX_TITLE_CHARS = 512
MAX_BODY_CHARS = 8192
MAX_ID_CHARS = 32
MAX_NAME_CHARS = 80
SCHEMA = "issuelens-local-dataset/v1"
_DATASET_ID_RE = re.compile(r"^[0-9a-f]{64}$")


class DatasetImportError(ValueError):
    """面向普通用户的导入错误；不回显本机绝对路径或工单正文。"""


class DatasetStoreError(OSError):
    """本机应用数据目录不可写或读取；不包含本机路径。"""


def default_dir() -> Path:
    """与复核 SQLite 相同根目录下的 datasets/。"""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) / "IssueLens" if base else Path.home() / ".issuelens"
    else:
        root = Path.home() / ".issuelens"
    return root / "datasets"


def sanitize_name(filename: object) -> str:
    raw = str(filename or "").replace("\\", "/")
    name = raw.rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ord(ch) >= 32 and ch != "\x7f").strip()
    if not name:
        return "本地工单数据集"
    return name[:MAX_NAME_CHARS]


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else str(value or "").strip()


def _jsonl_rows(text: str) -> List[Tuple[int, object]]:
    rows: List[Tuple[int, object]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append((line_no, json.loads(line)))
        except json.JSONDecodeError as exc:
            raise DatasetImportError(f"第 {line_no} 行不是合法 JSON。") from exc
    return rows


def _json_rows(text: str) -> List[Tuple[int, object]]:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DatasetImportError("JSON 文件格式非法，应为工单数组或包含 tickets 数组。") from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("tickets"), list):
        items = parsed["tickets"]
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise DatasetImportError("JSON 文件应为工单数组，或包含 tickets 数组的对象。")
    return [(index, item) for index, item in enumerate(items, start=1)]


def _csv_rows(text: str) -> List[Tuple[int, object]]:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise DatasetImportError("CSV 文件缺少表头；需要 id、created_utc、title、body。")
    fields = [(name or "").strip() for name in reader.fieldnames]
    if len(set(fields)) != len(fields):
        raise DatasetImportError("CSV 表头包含重复列。")
    extra = sorted(set(fields) - set(ALLOWED_KEYS))
    missing = sorted(set(ALLOWED_KEYS) - set(fields))
    if extra or missing:
        detail = []
        if missing:
            detail.append(f"缺少字段 {', '.join(missing)}")
        if extra:
            detail.append(f"多出字段 {', '.join(extra)}")
        raise DatasetImportError(f"CSV 表头不符：{'；'.join(detail)}。需要 id、created_utc、title、body。")
    original = list(reader.fieldnames)
    rows: List[Tuple[int, object]] = []
    for row in reader:
        if None in row and row.get(None):
            raise DatasetImportError(f"第 {reader.line_num} 行字段数量多于表头。")
        mapped = {fields[index]: row.get(original[index]) for index in range(len(fields))}
        rows.append((reader.line_num, mapped))
    return rows


def _validate_rows(rows: Iterable[Tuple[int, object]]) -> List[Dict[str, str]]:
    clean: List[Dict[str, str]] = []
    seen: Dict[str, int] = {}
    for position, (row_no, raw) in enumerate(rows, start=1):
        if not isinstance(raw, Mapping):
            raise DatasetImportError(f"第 {position} 条记录必须是包含 id、created_utc、title、body 的对象。")
        keys = set(raw.keys())
        if keys != set(ALLOWED_KEYS):
            extra = sorted(str(key) for key in keys - set(ALLOWED_KEYS))
            missing = sorted(set(ALLOWED_KEYS) - keys)
            parts = []
            if missing:
                parts.append(f"缺少 {', '.join(missing)}")
            if extra:
                parts.append(f"多出 {', '.join(extra)}")
            raise DatasetImportError(f"第 {position} 条记录字段不符：{'；'.join(parts)}。")
        if any(not isinstance(raw.get(key), str) for key in ALLOWED_KEYS):
            raise DatasetImportError(
                f"第 {position} 条记录的 id、created_utc、title、body 都必须是字符串。"
            )
        rid = normalize_id(raw["id"])
        if rid is None or len(rid) > MAX_ID_CHARS:
            raise DatasetImportError(
                f"第 {position} 条记录的 id 必须是 1-{MAX_ID_CHARS} 位数字字符串。"
            )
        if rid in seen:
            raise DatasetImportError(f"第 {position} 条记录的 id 与第 {seen[rid]} 条重复：{rid}。")
        seen[rid] = position
        title = raw["title"].strip()
        if not title:
            raise DatasetImportError(f"第 {position} 条记录的 title 不能为空。")
        if len(title) > MAX_TITLE_CHARS:
            raise DatasetImportError(
                f"第 {position} 条记录的 title 超过 {MAX_TITLE_CHARS} 个字符。"
            )
        body = raw["body"]
        if len(body) > MAX_BODY_CHARS:
            raise DatasetImportError(
                f"第 {position} 条记录的 body 超过 {MAX_BODY_CHARS} 个字符。"
            )
        try:
            created = parse_time(raw["created_utc"])
        except TimeParseError as exc:
            raise DatasetImportError(
                f"第 {position} 条记录的 created_utc 必须是带时区的 ISO 时间（例如 2024-01-05T09:00:00Z）。"
            ) from exc
        clean.append(
            {
                "id": rid,
                "created_utc": format_utc(created),
                "title": title,
                "body": body,
            }
        )
    if not clean:
        raise DatasetImportError("文件中没有可用的工单记录。")
    if len(clean) > MAX_ROWS:
        raise DatasetImportError(f"一次最多导入 {MAX_ROWS} 条历史工单。")
    # 以创建时间和稳定 ID 排序，使相同工单集合得到相同的规范化内容和数据集 ID。
    clean.sort(key=lambda row: (parse_time(row["created_utc"]), id_sort_key(row["id"])))
    return clean


def canonical_content(rows: List[Mapping[str, str]]) -> str:
    lines = []
    for row in rows:
        payload = {
            "id": row["id"],
            "created_utc": row["created_utc"],
            "title": row["title"],
            "body": row["body"],
        }
        lines.append(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines) + "\n"


def _summary(rows: List[Mapping[str, str]], name: str, dataset_id: str, raw_bytes: int) -> Dict[str, Any]:
    return {
        "dataset_id": dataset_id,
        "dataset_name": name,
        "reports": len(rows),
        "time_min": rows[0]["created_utc"],
        "time_max": rows[-1]["created_utc"],
        "bytes": raw_bytes,
        "schema": SCHEMA,
    }


def parse_dataset(content: object, filename: object) -> Dict[str, Any]:
    """校验并规范化一份工单文件文本；不写磁盘，不返回正文到错误里。"""
    if not isinstance(content, str):
        raise DatasetImportError("content 必须是 UTF-8 文本。")
    if "\x00" in content:
        raise DatasetImportError("文件中包含 NUL 字符，无法作为文本工单导入。")
    name = sanitize_name(filename)
    extension = Path(name).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise DatasetImportError("仅支持 .jsonl、.json 或 .csv 工单文件。")
    text = content.lstrip("\ufeff")
    raw_bytes = len(content.encode("utf-8"))
    if raw_bytes > MAX_IMPORT_BYTES:
        raise DatasetImportError("文件超过 2 MB 上限，请拆分或精简后再导入。")
    if extension == ".csv":
        rows = _csv_rows(text)
    elif extension == ".json":
        rows = _json_rows(text)
    else:
        rows = _jsonl_rows(text)
    clean = _validate_rows(rows)
    canonical = canonical_content(clean)
    encoded = canonical.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return {
        "dataset_id": digest,
        "dataset_name": name,
        "rows": clean,
        "content": canonical,
        "summary": _summary(clean, name, digest, len(encoded)),
    }


def parse_dataset_file(path: Path, *, display_name: Optional[str] = None) -> Dict[str, Any]:
    config.reject_private_path(Path(path))
    target = Path(path)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise DatasetImportError("无法读取该工单文件，请确认路径存在且可读。") from exc
    if len(data) > MAX_IMPORT_BYTES:
        raise DatasetImportError("文件超过 2 MB 上限，请拆分或精简后再导入。")
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DatasetImportError("工单文件必须是 UTF-8 文本。") from exc
    parsed = parse_dataset(content, display_name or target.name)
    return parsed


def store_dataset(parsed: Mapping[str, Any], root: Optional[Path] = None) -> Tuple[Path, Dict[str, Any]]:
    """把已校验的数据集写入本机应用数据目录；返回规范化 JSONL 与元数据。"""
    root_dir = Path(root) if root is not None else default_dir()
    dataset_id = str(parsed["dataset_id"])
    if not _DATASET_ID_RE.fullmatch(dataset_id):
        raise DatasetImportError("数据集 ID 格式非法。")
    target = root_dir / dataset_id
    try:
        target.mkdir(parents=True, exist_ok=True)
        canonical = str(parsed["content"]).encode("utf-8")
        tickets = target / "tickets.jsonl"
        if not tickets.is_file() or tickets.read_bytes() != canonical:
            _atomic_write(tickets, canonical)
        meta = {
            **{key: value for key, value in parsed["summary"].items() if key != "schema"},
            "schema": SCHEMA,
            "data_origin": "custom_corpus",
            "stored_at_utc": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        _atomic_write(
            target / "meta.json",
            json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
        )
    except OSError as exc:
        raise DatasetStoreError("无法写入本机数据集存储，请检查应用数据目录权限。") from exc
    return tickets, meta


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_meta(directory: Path) -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads((Path(directory) / "meta.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    dataset_id = payload.get("dataset_id")
    name = payload.get("dataset_name")
    reports = payload.get("reports")
    time_min = payload.get("time_min")
    time_max = payload.get("time_max")
    if (
        not isinstance(dataset_id, str)
        or not _DATASET_ID_RE.fullmatch(dataset_id)
        or not isinstance(name, str)
        or not name
        or isinstance(reports, bool)
        or not isinstance(reports, int)
        or reports < 1
        or not isinstance(time_min, str)
        or not isinstance(time_max, str)
    ):
        return None
    return {
        "dataset_id": dataset_id,
        "dataset_name": name[:MAX_NAME_CHARS],
        "reports": reports,
        "time_min": time_min,
        "time_max": time_max,
        "schema": SCHEMA,
    }


def list_datasets(root: Optional[Path] = None) -> List[Dict[str, Any]]:
    root_dir = Path(root) if root is not None else default_dir()
    if not root_dir.is_dir():
        return []
    found: List[Dict[str, Any]] = []
    try:
        entries = list(root_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir() or not _DATASET_ID_RE.fullmatch(entry.name):
            continue
        meta = read_meta(entry)
        if meta is None or meta["dataset_id"] != entry.name:
            continue
        if not (entry / "tickets.jsonl").is_file():
            continue
        found.append(meta)
    found.sort(key=lambda item: (item["dataset_name"].lower(), item["dataset_id"]))
    return found


def load_dataset(dataset_id: object, root: Optional[Path] = None) -> Tuple[Path, Dict[str, Any]]:
    if not isinstance(dataset_id, str) or not _DATASET_ID_RE.fullmatch(dataset_id):
        raise DatasetImportError("数据集 ID 格式非法。")
    root_dir = Path(root) if root is not None else default_dir()
    directory = root_dir / dataset_id
    meta = read_meta(directory)
    tickets = directory / "tickets.jsonl"
    if meta is None or meta["dataset_id"] != dataset_id or not tickets.is_file():
        raise DatasetImportError("未找到该本地数据集，请重新选择或导入。")
    return tickets, meta
