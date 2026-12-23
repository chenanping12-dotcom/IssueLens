"""对固定 Firefox 快照做只读验收。在项目目录运行 py -m scripts.verify_stage1。

按任务书的默认 UTC 年界，从原始 CSV 独立计算监督集合。清洗后以落盘语料
确定可用端点，检查每个查询的全部候选。只输出汇总，不输出工单文本。
"""

import csv
import hashlib
import io
import json
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from issuelens.replay import ReplayCorpus

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data/raw"
CORPUS = ROOT / "data/processed/reports.jsonl"
SPLITS = ("train", "validation", "holdout")


def check(ok, where):
    if not ok:
        raise ValueError(f"Stage 1 check failed: {where}")


def rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            yield json.loads(line)


def utc(value):
    stamp = datetime.fromisoformat(value)
    check(stamp.tzinfo is not None, "timezone")
    return stamp.astimezone(timezone.utc)


def split(created):
    check(created.year >= 2020, "snapshot start")
    return "train" if created.year < 2023 else "validation" if created.year == 2023 else "holdout"


def read_source():
    created, confirmed = {}, {}
    with zipfile.ZipFile(RAW / "Firefox_bugs.csv.zip") as archive:
        with archive.open("Firefox_bugs.csv") as data:
            for row in csv.DictReader(io.TextIOWrapper(data, encoding="utf-8-sig", newline="")):
                q = row["Issue id"].strip()
                check(q.isdecimal() and q not in created, "snapshot report ID")
                created[q] = utc(row["Created"])
                if row["Resolution"].strip() == "DUPLICATE" and row["Resolved"].strip():
                    when = utc(row["Resolved"])
                    cutoff = {"train": 2023, "validation": 2024}.get(split(created[q]))
                    if created[q] <= when and (cutoff is None or when.year < cutoff):
                        confirmed[q] = when
    with (RAW / "Firefox_bugs-combined.csv").open(encoding="utf-8-sig", newline="") as stream:
        cells = [(r["Issue id"].strip(), r["Duplicate id"].strip()) for r in csv.DictReader(stream)]
    return created, confirmed, cells


def reference(pairs, allowed, created, confirmed):
    direct = defaultdict(set)
    for q, t in pairs:
        if q in confirmed and q in allowed and t in allowed and created[t] < created[q]:
            direct[q].add(t)
    related = {}
    for q, targets in direct.items():
        related[q] = targets | {
            s for s, other in direct.items() if confirmed[s] < created[q] and targets & other
        }
    return dict(direct), related


def verify_files(manifest):
    for name in ("Firefox_bugs.csv.zip", "Firefox_bugs-combined.csv"):
        with (RAW / name).open("rb") as stream:
            fingerprint = hashlib.file_digest(stream, "sha256").hexdigest()
        check(fingerprint == manifest["source"]["files"][name]["sha256"], name)
    paths = {"data/processed/reports.jsonl", "data/private/exclusions.jsonl"}
    for name in SPLITS:
        paths.update((f"data/processed/queries/{name}.jsonl", f"data/private/qrels/{name}.jsonl"))
    check(set(manifest["outputs"]) == paths, "output list")
    for name in sorted(paths):
        blob = (ROOT / name).read_bytes()
        observed = {"sha256": hashlib.sha256(blob).hexdigest(),
                    "bytes": len(blob), "rows": blob.count(b"\n")}
        check(observed == manifest["outputs"][name], name)


def verify_queries(created, ordered, direct, related):
    replay = ReplayCorpus.from_reports_jsonl(CORPUS)
    check([r.id for r in replay.iter_all()] == ordered, "corpus order")
    comparisons = 0
    for name in SPLITS:
        qs = list(rows(ROOT / f"data/processed/queries/{name}.jsonl"))
        labels = list(rows(ROOT / f"data/private/qrels/{name}.jsonl"))
        expected = [q for q in ordered if q in direct and split(created[q]) == name]
        check([r["query_id"] for r in qs] == expected, f"{name} queries")
        check([r["query_id"] for r in labels] == expected, f"{name} qrels")
        for q, query, label in zip(expected, qs, labels, strict=True):
            check(set(query) == {"query_id", "created_utc"} and
                  utc(query["created_utc"]) == created[q], f"query {q}")
            check(label == {"query_id": q, "direct_target_ids": sorted(direct[q], key=int),
                            "related_ids": sorted(related[q], key=int)}, f"labels {q}")
            history = [t for t in ordered if created[t] < created[q]]
            check(replay.candidate_count(q) == len(history), f"history size {q}")
            check(list(replay.candidate_ids(q)) == history, f"history IDs {q}")
            comparisons += len(history)
        print(f"{name}: {len(qs)} queries, {sum(len(direct[q]) for q in expected)} direct edges")
    print(f"PASS: {len(direct)} histories, {comparisons} candidate IDs")


def main():
    manifest = json.loads((ROOT / "reports/manifest.json").read_text(encoding="utf-8"))
    verify_files(manifest)
    created, confirmed, cells = read_source()
    pairs = [(q, t.strip()) for q, cell in cells for t in cell.split(",")]
    print(f"{len(cells)} rows, {sum(',' in cell for _, cell in cells)} multi-ID, {len(pairs)} edges")
    ordered = []
    for report in rows(CORPUS):
        q = report["id"]
        check(set(report) == {"id", "created_utc", "title", "body"}, f"fields {q}")
        check(utc(report["created_utc"]) == created[q], f"created {q}")
        ordered.append(q)
    allowed = set(ordered)
    check(sorted(allowed, key=lambda q: (created[q], int(q))) == ordered, "order/uniqueness")
    def summarize(name, edges, ids):
        direct, related = reference(edges, ids, created, confirmed)
        print(f"{name}: {len(direct)} queries, {sum(map(len, direct.values()))} direct edges, "
              f"{sum(related[q] != direct[q] for q in direct)} queries with extra related IDs")
        return direct, related

    summarize("legacy", cells, created)
    summarize("expanded", pairs, created)
    direct, related = summarize("cleaned", pairs, allowed)
    excluded_reports, excluded_pairs = Counter(), Counter()
    for row in rows(ROOT / "data/private/exclusions.jsonl"):
        if row["kind"] == "report":
            excluded_reports[row["report_id"]] += 1
        else:
            check(row["kind"] == "edge", "exclusion kind")
            excluded_pairs[row["query_id"], row["target_id"]] += 1
    check(Counter(ordered) + excluded_reports == Counter(created.keys()), "report conservation")
    positives = Counter((q, t) for q, ts in direct.items() for t in ts)
    check(positives + excluded_pairs == Counter(pairs), "edge conservation")
    verify_queries(created, ordered, direct, related)


if __name__ == "__main__":
    main()
