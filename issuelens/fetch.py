"""固定提交原始文件的本地校验与显式下载入口。

默认只做本地校验，不发起网络请求；只有调用方显式传入
allow_download=True 且 offline=False 时才会下载缺失文件。
"""

from __future__ import annotations

import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List

from . import config
from .data_io import InputValidationError, check_file, file_bytes_and_sha256, verify_raw_dir


def _download_one(url: str, dest: Path, spec: Dict[str, object], timeout: int = 60) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    if tmp.exists():
        tmp.unlink()
    request = urllib.request.Request(url, headers={"User-Agent": "IssueLens-Stage1/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, tmp.open("wb") as out:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        actual = file_bytes_and_sha256(tmp)
        if actual["bytes"] != int(spec["bytes"]) or actual["sha256"] != str(spec["sha256"]):
            raise InputValidationError(
                f"{dest.name}: 下载校验不符（期望 bytes={spec['bytes']} sha256={spec['sha256']}；"
                f"实际 bytes={actual['bytes']} sha256={actual['sha256']}），已保留原路径与已有产物"
            )
        os.replace(tmp, dest)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise InputValidationError(f"下载 {dest.name} 失败: {exc}") from exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def fetch_raw(
    raw_dir: Path, allow_download: bool = False, offline: bool = False
) -> Dict[str, object]:
    """校验本地缓存；仅在显式允许且非离线时下载缺失文件。

    已存在但校验不符的文件不会被覆盖；函数报实际值后停止。
    """
    raw_dir = Path(raw_dir)
    report: List[Dict[str, object]] = []
    # 先检查已有文件：任何不符都立即停止，避免覆盖成功产物。
    for name, spec in config.SOURCE["files"].items():
        path = raw_dir / name
        if path.exists():
            result = check_file(path, spec)
            if not result["ok"]:
                raise InputValidationError(
                    f"{name}: 本地缓存校验不符（期望 bytes={spec['bytes']} sha256={spec['sha256']}；"
                    f"实际 bytes={result['bytes']} sha256={result['sha256']}），已停止并保留现有文件"
                )
            report.append(
                {
                    "file": name,
                    "action": "verified_local",
                    "bytes": result["bytes"],
                    "sha256": result["sha256"],
                }
            )
        else:
            if offline or not allow_download:
                raise InputValidationError(
                    f"{name}: 本地缺失；请提供 --raw-dir 中的本地文件，或显式使用 --download 联网获取"
                )
            url = config.SOURCE["base_url"] + name
            _download_one(url, path, spec)
            result = check_file(path, spec)
            if not result["ok"]:  # 理论上已在 _download_one 校验
                raise InputValidationError(f"{name}: 下载后校验不符，已停止")
            report.append(
                {
                    "file": name,
                    "action": "downloaded_and_verified",
                    "bytes": result["bytes"],
                    "sha256": result["sha256"],
                }
            )
    verified = verify_raw_dir(raw_dir, check_zip_member=True)
    return {"raw_dir": str(raw_dir), "files": report, "verified": verified}
