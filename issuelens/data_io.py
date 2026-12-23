"""原始文件校验与标准 CSV 读取。"""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from pathlib import Path
from typing import Dict, List, Mapping

from . import config


class InputValidationError(RuntimeError):
    """输入文件缺失、校验失败或 CSV 结构不符。"""


def file_bytes_and_sha256(path: Path) -> Dict[str, object]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            size += len(chunk)
            h.update(chunk)
    return {"bytes": size, "sha256": h.hexdigest()}


def check_file(path: Path, spec: Mapping[str, object]) -> Dict[str, object]:
    expected_bytes = int(spec["bytes"])
    expected_sha = str(spec["sha256"])
    if not path.is_file():
        return {
            "path": str(path),
            "exists": False,
            "ok": False,
            "expected_bytes": expected_bytes,
            "expected_sha256": expected_sha,
            "bytes": None,
            "sha256": None,
        }
    actual = file_bytes_and_sha256(path)
    ok = actual["bytes"] == expected_bytes and actual["sha256"] == expected_sha
    return {
        "path": str(path),
        "exists": True,
        "ok": ok,
        "expected_bytes": expected_bytes,
        "expected_sha256": expected_sha,
        "bytes": actual["bytes"],
        "sha256": actual["sha256"],
    }


def verify_raw_dir(raw_dir: Path, check_zip_member: bool = True) -> Dict[str, object]:
    """校验固定提交的两份原文件；失败时报告实际值并停止。"""
    raw_dir = Path(raw_dir)
    checks: List[Dict[str, object]] = []
    errors: List[str] = []
    for name, spec in config.SOURCE["files"].items():
        result = check_file(raw_dir / name, spec)
        checks.append(result)
        if not result["exists"]:
            errors.append(f"{name}: 缺失（期望 bytes={result['expected_bytes']} sha256={result['expected_sha256']}）")
        elif not result["ok"]:
            errors.append(
                f"{name}: 校验不符（期望 bytes={result['expected_bytes']} sha256={result['expected_sha256']}；"
                f"实际 bytes={result['bytes']} sha256={result['sha256']}）"
            )
    zip_path = raw_dir / "Firefox_bugs.csv.zip"
    if not errors and check_zip_member:
        try:
            with zipfile.ZipFile(zip_path) as zf:
                if config.SOURCE["zip_member"] not in zf.namelist():
                    errors.append(f"ZIP 缺少成员 {config.SOURCE['zip_member']}")
        except zipfile.BadZipFile as exc:
            errors.append(f"ZIP 无法读取: {exc}")
    if errors:
        raise InputValidationError("；".join(errors))
    return {"raw_dir": str(raw_dir), "files": checks}


def _csv_rows(stream: io.TextIOBase, required_fields: tuple[str, ...]) -> List[Dict[str, str]]:
    reader = csv.DictReader(stream, strict=True)
    fieldnames = reader.fieldnames or []
    if len(set(fieldnames)) != len(fieldnames):
        raise InputValidationError("CSV 含同名列")
    missing = [name for name in required_fields if name not in fieldnames]
    if missing:
        raise InputValidationError(f"CSV 缺少列: {', '.join(missing)}")
    rows: List[Dict[str, str]] = []
    for row in reader:
        if None in row:
            raise InputValidationError(f"CSV 第 {reader.line_num} 行存在未加引号的多余字段")
        # csv 模块已正确处理带引号的逗号与换行；这里只把缺失单元格归一为空串。
        rows.append({name: (row.get(name) or "") for name in fieldnames})
    return rows


def parse_reports_text(text: str) -> List[Dict[str, str]]:
    return _csv_rows(io.StringIO(text, newline=""), config.REPORT_FIELDS)


def parse_associations_text(text: str) -> List[Dict[str, str]]:
    return _csv_rows(io.StringIO(text, newline=""), config.ASSOC_FIELDS)


def read_reports_zip(path: Path) -> List[Dict[str, str]]:
    path = Path(path)
    member = config.SOURCE["zip_member"]
    try:
        with zipfile.ZipFile(path) as zf:
            if member not in zf.namelist():
                raise InputValidationError(f"ZIP 缺少成员 {member}")
            with zf.open(member) as raw:
                # 只读取固定成员 Firefox_bugs.csv。
                with io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as stream:
                    return _csv_rows(stream, config.REPORT_FIELDS)
    except zipfile.BadZipFile as exc:
        raise InputValidationError(f"ZIP 无法读取: {exc}") from exc


def read_associations_csv(path: Path) -> List[Dict[str, str]]:
    path = Path(path)
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            return _csv_rows(stream, config.ASSOC_FIELDS)
    except OSError as exc:
        raise InputValidationError(f"无法读取关联表: {exc}") from exc
