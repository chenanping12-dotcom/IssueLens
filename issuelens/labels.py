"""离线读取隔离标签的辅助函数。

回放模块 import 本模块是被禁止的；训练读取器只打开 train 分区的直接目标。
qrels 只输出 query_id、direct_target_ids 与诊断用 related_ids；未列入
direct_target_ids 的候选保持 unknown，不视为负例。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

from .pipeline import id_sort_key

_SPLITS = ("train", "validation", "holdout")


def _read_split(path: Path, keep_related: bool) -> Dict[str, dict]:
    labels: Dict[str, dict] = {}
    with path.open("r", encoding="utf-8", newline="") as f:
        for line_no, line in enumerate(f, start=1):
            if not line.strip():
                continue
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError(f"{path.name} 第 {line_no} 行不是 JSON 对象")
            qid = str(obj["query_id"])
            if qid in labels:
                raise ValueError(f"{path.name} 第 {line_no} 行 query_id 重复: {qid}")
            direct = tuple(sorted(set(str(x) for x in obj["direct_target_ids"]), key=id_sort_key))
            if keep_related:
                related = tuple(sorted(set(str(x) for x in obj["related_ids"]), key=id_sort_key))
                if not set(direct).issubset(related):
                    raise ValueError(f"{path.name} 第 {line_no} 行 related_ids 未包含全部 direct_target_ids")
                labels[qid] = {"direct_target_ids": direct, "related_ids": related}
            else:
                labels[qid] = {"direct_target_ids": direct}
    return labels


def load_split_qrels(qrels_dir: Path, split: str) -> Dict[str, dict]:
    """评测代码按分区读取隔离标签；仅按 ID 返回集合。"""
    if split not in _SPLITS:
        raise ValueError(f"未知分区: {split}")
    path = Path(qrels_dir) / f"{split}.jsonl"
    return _read_split(path, keep_related=True)


def load_train_direct_targets(qrels_dir: Path) -> Dict[str, Tuple[str, ...]]:
    """训练读取器：只打开 train.jsonl，只返回 direct_target_ids。"""
    path = Path(qrels_dir) / "train.jsonl"
    labels = _read_split(path, keep_related=False)
    return {qid: entry["direct_target_ids"] for qid, entry in labels.items()}


def classify_candidates(entry: dict, candidate_ids: Iterable[str]) -> Dict[str, str]:
    """把候选分成 relevant 或 unknown；未列入直接目标的候选绝不标记为负例。"""
    direct = {str(x) for x in entry.get("direct_target_ids", ())}
    return {
        str(candidate_id): ("relevant" if str(candidate_id) in direct else "unknown")
        for candidate_id in candidate_ids
    }


class TrainingLabelReader:
    """约束训练阶段只能访问训练分区直接目标的读取器。"""

    def __init__(self, qrels_dir: Path) -> None:
        self._labels = load_train_direct_targets(Path(qrels_dir))

    def direct_targets(self, query_id: str) -> Tuple[str, ...]:
        return self._labels.get(str(query_id), ())

    def query_ids(self) -> List[str]:
        return sorted(self._labels.keys(), key=id_sort_key)
