"""以确定的顺序导出快照，最后发布描述本次构建的清单。"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Iterable

from . import config, data_io
from .fetch import fetch_raw
from .pipeline import SPLITS, PipelineError, format_utc, id_sort_key, parse_time, run_pipeline, split_for_created
from .reference import reference_checks
from .report import render_audit


def write_jsonl(path: Path, rows: Iterable[dict]) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8", newline="\n") as out:
        for obj in rows:
            out.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
            count += 1
    return {"rows": count, **data_io.file_bytes_and_sha256(path)}


def export_data(directory: Path, result: dict) -> dict:
    post = result["post_clean"]
    reports = post["reports"]
    direct, related = post["direct_by_q"], post["related_by_q"]
    latest = parse_time(result["snapshot_end_utc"])
    ordered = sorted(reports.values(), key=lambda r: (r.created, id_sort_key(r.id)))
    queries = {k: [] for k in SPLITS}
    for r in ordered:
        if r.id in direct:
            split = split_for_created(r.created, latest)
            if split is None or not direct[r.id] or not set(direct[r.id]).issubset(related[r.id]):
                raise PipelineError(f"监督数据不完整，检查工单 {r.id}")
            if any(reports[t].created >= r.created for t in related[r.id]):
                raise PipelineError(f"目标晚于查询或同刻，检查工单 {r.id}")
            queries[split].append(r.id)
    if sum(map(len, queries.values())) != len(direct) or direct.keys() != related.keys():
        raise PipelineError("查询和标签集合不一致")
    files = {}

    def emit(name, records):
        files[name] = write_jsonl(directory / name, records)

    emit("data/processed/reports.jsonl", (
        {"id": r.id, "created_utc": format_utc(r.created), "title": r.title, "body": r.body}
        for r in ordered
    ))
    for split, ids in queries.items():
        emit(f"data/processed/queries/{split}.jsonl", (
            {"query_id": q, "created_utc": format_utc(reports[q].created)} for q in ids
        ))
        emit(f"data/private/qrels/{split}.jsonl", (
            {"query_id": q, "direct_target_ids": direct[q], "related_ids": related[q]} for q in ids
        ))
    emit("data/private/exclusions.jsonl", result["exclusions"])
    return files


def summarize(block: dict, latest: str) -> dict:
    end = parse_time(latest)
    targets = {s: set() for s in SPLITS}
    for q, ids in block["direct_by_q"].items():
        split = split_for_created(block["reports"][q].created, end)
        targets[split].update(ids)
    overlap = {}
    for split in SPLITS:
        edges = block["edge_counts"]
        n = edges["splits"][split]["usable_queries"]
        if n != edges["related"]["by_split"][split]["queries"]:
            raise PipelineError(f"{split} 查询与辅助标签不一致")
        overlap[split] = {
            "unique_targets": len(targets[split]),
            "shared_with_train": len(targets[split] & targets["train"]),
        }
    return {"report_counts": block["report_counts"], "edge_counts": block["edge_counts"],
            "target_overlap": overlap}


def publish(root: Path, staging: Path, files: list[str]) -> None:
    """只替换本项目明确生成的文件，常规 I/O 失败时恢复上一版。"""
    moved, installed = [], []
    try:
        for name in files:
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                if not dest.is_file():
                    raise IsADirectoryError(dest)
                backup = staging / "old" / name
                backup.parent.mkdir(parents=True, exist_ok=True)
                os.replace(dest, backup)
                moved.append((backup, dest))
            os.replace(staging / name, dest)
            installed.append(dest)
    except BaseException:
        for dest in reversed(installed):
            dest.unlink(missing_ok=True)
        for backup, dest in reversed(moved):
            os.replace(backup, dest)
        raise


def build(root: Path, raw_dir: Path) -> dict:
    # 输入验证和计算都在创建输出前完成。构建过程中没有下载分支。
    fetch_raw(raw_dir, offline=True)
    result = run_pipeline(data_io.read_reports_zip(raw_dir / "Firefox_bugs.csv.zip"),
                          data_io.read_associations_csv(raw_dir / "Firefox_bugs-combined.csv"))
    latest = result["snapshot_end_utc"]
    manifest = {
        "source": config.SOURCE, "snapshot_max_created_utc": latest,
        "config": config.effective_config(), "config_sha256": config.config_sha256(),
        "pre_clean": summarize(result["pre_clean"], latest),
        "post_clean": summarize(result["post_clean"], latest),
        "reference_checks": reference_checks(result),
        "limitations": config.SNAPSHOT_LIMITATIONS,
        "cleaning": result["cleaning"], "bare_number_audit": result["bare_number_audit"],
        "example_ids": result["report_samples"],
    }
    root.mkdir(parents=True, exist_ok=True)
    # 用普通 mkdir 建暂存目录（继承工作区权限）。tempfile.TemporaryDirectory 在
    # Windows 上会创建仅 Owner 可访问的 0o700 目录，受限令牌（如沙箱/服务账号）
    # 下会出现无法写入或发布后文件不可读的问题。
    staging = root / f".build-{os.getpid()}-{uuid.uuid4().hex[:12]}"
    staging.mkdir(parents=False, exist_ok=False)
    try:
        manifest["outputs"] = export_data(staging, result)
        reports = staging / "reports"
        reports.mkdir()
        (reports / "audit.md").write_text(render_audit(manifest), encoding="utf-8", newline="\n")
        (reports / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8", newline="\n",
        )
        publish(root, staging, [*manifest["outputs"], "reports/audit.md", "reports/manifest.json"])
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return manifest
