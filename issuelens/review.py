"""人工复核 JSONL 契约、导入校验与只读离线评估。

本模块只处理脱敏后的复核判定记录，不读取或写入工单正文，也不写回训练集、
qrels 或任何生产数据。复核记录通过 ``corpus_sha256`` 与 ``retrieval_sha256``
绑定数据与检索版本；候选必须严格早于记录中的 UTC ``cutoff_utc``，且满足
``ReplayCorpus.is_visible`` 的严格回放可见性约束（不是自身、不早于查询）。
未知判定 ``unknown`` 只作为拒答/不确定单独统计，绝不当作负例。
每个 ``scenario`` 强制绑定唯一的 ``response_status`` / ``verdict`` /
``evidence_sufficient`` / ``reason_code`` 组合，语义矛盾记录在导入时拒绝。
``reviewer_id`` 只校验脱敏格式，不能证明真实身份、独立性或真实双人标注。

随仓库提交的 ``benchmarks/human_review_fixture.jsonl`` 是**合成契约夹具**：
它只用于验证 schema、校验和评估公式，不代表任何真实人工标注或检索质量。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import io
import itertools
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import api, config
from .pipeline import TimeParseError, normalize_id, parse_time
from .replay import ReplayCorpus, _ALLOWED_REPORT_KEYS, _CorpusEntry

REVIEW_SCHEMA = "issuelens-human-review/v1"
REPORT_SCHEMA = "issuelens-human-review-report/v1"
DEFAULT_FIXTURE_NAME = "human_review_fixture.jsonl"

VERDICTS = ("duplicate", "similar", "irrelevant", "unknown")
SCENARIOS = (
    "true_duplicate",
    "similar_non_duplicate",
    "irrelevant",
    "insufficient_evidence",
    "no_result",
    "low_confidence",
)
RESPONSE_STATUSES = ("ok", "low_confidence", "empty")
REASON_CODES = (
    "same_root_cause",
    "similar_distinct_root_cause",
    "unrelated",
    "insufficient_evidence",
    "no_candidates_before_cutoff",
    "no_matching_terms",
    "low_confidence_threshold",
)

# 每个场景只允许一个自洽的响应状态/判定/证据充足性/原因码组合。
# 这样 low_confidence+irrelevant、no_result+duplicate 等语义矛盾记录会在导入时被拒绝，
# 不会悄悄改变 unknown/拒答率或误报率分母。多评审者可在各自记录中选择与自身判定
# 一致的场景，从而仍能表达分歧并计算 agreement。
SCENARIO_CONTRACTS = {
    "true_duplicate": {
        "response_status": "ok",
        "verdict": "duplicate",
        "evidence_sufficient": True,
        "reason_codes": ("same_root_cause",),
    },
    "similar_non_duplicate": {
        "response_status": "ok",
        "verdict": "similar",
        "evidence_sufficient": True,
        "reason_codes": ("similar_distinct_root_cause",),
    },
    "irrelevant": {
        "response_status": "ok",
        "verdict": "irrelevant",
        "evidence_sufficient": True,
        "reason_codes": ("unrelated",),
    },
    "insufficient_evidence": {
        "response_status": "ok",
        "verdict": "unknown",
        "evidence_sufficient": False,
        "reason_codes": ("insufficient_evidence",),
    },
    "no_result": {
        "response_status": "empty",
        "verdict": "unknown",
        "evidence_sufficient": False,
        "reason_codes": ("no_candidates_before_cutoff", "no_matching_terms"),
    },
    "low_confidence": {
        "response_status": "low_confidence",
        "verdict": "unknown",
        "evidence_sufficient": False,
        "reason_codes": ("low_confidence_threshold",),
    },
}

REQUIRED_FIELDS = (
    "schema",
    "query_id",
    "candidate_id",
    "cutoff_utc",
    "scenario",
    "response_status",
    "verdict",
    "evidence_sufficient",
    "reason_code",
    "reviewer_id",
    "reviewed_at",
    "corpus_sha256",
    "retrieval_sha256",
)

# 即使未来放宽字段白名单，这些明确的正文/标签/身份字段也永远不能进入复核记录。
SENSITIVE_FIELDS = frozenset(
    name.casefold()
    for name in (
        "title",
        "body",
        "text",
        "raw_text",
        "content",
        "description",
        "summary",
        "comment",
        "comments",
        "notes",
        "note",
        "reason_text",
        "message",
        "tag",
        "tags",
        "label",
        "labels",
        "duplicate_of",
        "dupe_of",
        "target",
        "targets",
        "target_ids",
        "direct_target_ids",
        "related_ids",
        "qrels",
        "email",
        "user",
        "username",
        "reviewer_name",
        "reviewer_email",
    )
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_REVIEWER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# 合成夹具固定摘要（原始 LF 字节 + 规范化记录）：
# 用于在报告中标记“仅合成契约演示”，避免 CRLF/换行/空格重排后伪装为外部人工证据。
SYNTHETIC_FIXTURE_SHA256 = "4bc4d2fb3c10ff41e0affce01979cde368ae1e933e92040868d130886439ed8b"
SYNTHETIC_FIXTURE_CANONICAL_SHA256 = "e70bf410785bab9c0084d9ec6787cc17f7da1fdc08e2be1b556971dde72912a9"


class ReviewValidationError(ValueError):
    """人工复核 JSONL 不符合版本化导入契约。"""


class _DuplicateKeyError(ValueError):
    pass


def _reject_duplicate_keys(pairs: list) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(str(key))
        result[key] = value
    return result


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def digest_json(value: object) -> str:
    blob = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _format_utc(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(value: object, field: str, line_no: int) -> dt.datetime:
    if not isinstance(value, str):
        raise ReviewValidationError(f"第 {line_no} 行 {field} 必须是 UTC 时间字符串")
    try:
        parsed = api.parse_utc_cutoff(value)
    except ValueError as exc:
        raise ReviewValidationError(f"第 {line_no} 行 {field} 非法：{exc}") from exc
    return parsed


def _require_id(value: object, field: str, line_no: int, *, nullable: bool = False) -> Optional[str]:
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        raise ReviewValidationError(f"第 {line_no} 行 {field} 必须是字符串")
    normalized = normalize_id(value)
    if normalized is None or normalized != value:
        raise ReviewValidationError(f"第 {line_no} 行 {field} 必须是规范化十进制 ID")
    return normalized


def _require_enum(value: object, field: str, allowed: Sequence[str], line_no: int) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ReviewValidationError(
            f"第 {line_no} 行 {field} 未知：{value!r}；可选 {list(allowed)}"
        )
    return value


def _require_hash(value: object, field: str, line_no: int) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ReviewValidationError(f"第 {line_no} 行 {field} 必须是 64 位小写十六进制 SHA-256")
    return value


@dataclasses.dataclass(frozen=True)
class ReviewRecord:
    """一条脱敏复核判定；不包含任何工单正文、标签或真实身份字段。"""

    query_id: str
    candidate_id: Optional[str]
    cutoff_utc: str
    cutoff: dt.datetime
    scenario: str
    response_status: str
    verdict: str
    evidence_sufficient: bool
    reason_code: str
    reviewer_id: str
    reviewed_at: str
    corpus_sha256: str
    retrieval_sha256: str
    line_no: int

    @property
    def record_key(self) -> Tuple[str, str, Optional[str]]:
        """导入去重键：同一脱敏评审者对同一 query/candidate 只能记录一次。"""
        return (self.reviewer_id, self.query_id, self.candidate_id)

    @property
    def item_key(self) -> Tuple[str, Optional[str], str]:
        """跨评审者对齐键：同一查询/候选/截止时刻被多位评审者分别判定。"""
        return (self.query_id, self.candidate_id, self.cutoff_utc)

    @property
    def response_group(self) -> Tuple[str, str]:
        return (self.query_id, self.cutoff_utc)


def _parse_record(obj: dict, line_no: int) -> ReviewRecord:
    keys = set(obj)
    sensitive = sorted(key for key in keys if key.casefold() in SENSITIVE_FIELDS)
    if sensitive:
        raise ReviewValidationError(
            f"第 {line_no} 行禁止包含敏感正文/标签字段：{sensitive}"
        )
    unknown = sorted(keys - set(REQUIRED_FIELDS))
    if unknown:
        raise ReviewValidationError(f"第 {line_no} 行含未知字段：{unknown}")
    missing = sorted(set(REQUIRED_FIELDS) - keys)
    if missing:
        raise ReviewValidationError(f"第 {line_no} 行缺少字段：{missing}")
    if obj["schema"] != REVIEW_SCHEMA:
        raise ReviewValidationError(
            f"第 {line_no} 行 schema 必须为 {REVIEW_SCHEMA!r}，实际为 {obj['schema']!r}"
        )

    query_id = _require_id(obj["query_id"], "query_id", line_no)
    candidate_id = _require_id(obj["candidate_id"], "candidate_id", line_no, nullable=True)
    cutoff = _parse_utc(obj["cutoff_utc"], "cutoff_utc", line_no)
    scenario = _require_enum(obj["scenario"], "scenario", SCENARIOS, line_no)
    response_status = _require_enum(
        obj["response_status"], "response_status", RESPONSE_STATUSES, line_no
    )
    verdict = _require_enum(obj["verdict"], "verdict", VERDICTS, line_no)
    if not isinstance(obj["evidence_sufficient"], bool):
        raise ReviewValidationError(f"第 {line_no} 行 evidence_sufficient 必须是布尔值")
    evidence_sufficient = obj["evidence_sufficient"]
    reason_code = _require_enum(obj["reason_code"], "reason_code", REASON_CODES, line_no)

    reviewer_id = obj["reviewer_id"]
    if (
        not isinstance(reviewer_id, str)
        or not _REVIEWER_RE.fullmatch(reviewer_id)
        or "@" in reviewer_id
    ):
        raise ReviewValidationError(
            f"第 {line_no} 行 reviewer_id 必须是脱敏标识（字母数字下划线连字符，不含 @）"
        )
    reviewed_at = _parse_utc(obj["reviewed_at"], "reviewed_at", line_no)
    corpus_sha256 = _require_hash(obj["corpus_sha256"], "corpus_sha256", line_no)
    retrieval_sha256 = _require_hash(obj["retrieval_sha256"], "retrieval_sha256", line_no)

    if response_status == "empty":
        if candidate_id is not None:
            raise ReviewValidationError(
                f"第 {line_no} 行 response_status=empty 时 candidate_id 必须为 null"
            )
    elif candidate_id is None:
        raise ReviewValidationError(
            f"第 {line_no} 行 response_status={response_status} 时必须提供 candidate_id"
        )
    contract = SCENARIO_CONTRACTS[scenario]
    expected_status = contract["response_status"]
    if response_status != expected_status:
        raise ReviewValidationError(
            f"第 {line_no} 行 {scenario} 场景与 response_status={response_status!r} 矛盾："
            f"必须为 {expected_status!r}"
        )
    expected_verdict = contract["verdict"]
    if verdict != expected_verdict:
        raise ReviewValidationError(
            f"第 {line_no} 行 {scenario} 场景与 verdict={verdict!r} 矛盾："
            f"必须为 {expected_verdict!r}"
        )
    expected_evidence = contract["evidence_sufficient"]
    if evidence_sufficient != expected_evidence:
        raise ReviewValidationError(
            f"第 {line_no} 行 {scenario} 场景与 evidence_sufficient={evidence_sufficient!r} 矛盾："
            f"必须为 {expected_evidence!r}"
        )
    allowed_reasons = contract["reason_codes"]
    if reason_code not in allowed_reasons:
        raise ReviewValidationError(
            f"第 {line_no} 行 {scenario} 场景与 reason_code={reason_code!r} 矛盾："
            f"允许 {list(allowed_reasons)}"
        )

    return ReviewRecord(
        query_id=query_id,
        candidate_id=candidate_id,
        cutoff_utc=_format_utc(cutoff),
        cutoff=cutoff,
        scenario=scenario,
        response_status=response_status,
        verdict=verdict,
        evidence_sufficient=evidence_sufficient,
        reason_code=reason_code,
        reviewer_id=reviewer_id,
        reviewed_at=_format_utc(reviewed_at),
        corpus_sha256=corpus_sha256,
        retrieval_sha256=retrieval_sha256,
        line_no=line_no,
    )


def _canonical_records_sha256(records: Sequence[ReviewRecord]) -> str:
    canonical = sorted(
        [
            {
                "schema": REVIEW_SCHEMA,
                "query_id": r.query_id,
                "candidate_id": r.candidate_id,
                "cutoff_utc": r.cutoff_utc,
                "scenario": r.scenario,
                "response_status": r.response_status,
                "verdict": r.verdict,
                "evidence_sufficient": r.evidence_sufficient,
                "reason_code": r.reason_code,
                "reviewer_id": r.reviewer_id,
                "reviewed_at": r.reviewed_at,
                "corpus_sha256": r.corpus_sha256,
                "retrieval_sha256": r.retrieval_sha256,
            }
            for r in records
        ],
        key=lambda item: (
            item["reviewer_id"],
            item["query_id"],
            item["candidate_id"] or "",
            item["cutoff_utc"],
        ),
    )
    return digest_json(canonical)


def _parse_corpus_bytes(raw_bytes: bytes) -> ReplayCorpus:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReviewValidationError("校验语料不是合法 UTF-8 编码") from exc
    entries: List[_CorpusEntry] = []
    for line_no, line in enumerate(io.StringIO(text, newline=""), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
        except (_DuplicateKeyError, json.JSONDecodeError) as exc:
            raise ReviewValidationError(f"校验语料第 {line_no} 行不是合法 JSON") from exc
        if not isinstance(obj, dict) or set(obj) != _ALLOWED_REPORT_KEYS:
            raise ReviewValidationError(f"校验语料第 {line_no} 行字段不符")
        rid = normalize_id(obj["id"])
        if rid is None or any(not isinstance(obj[key], str) for key in _ALLOWED_REPORT_KEYS):
            raise ReviewValidationError(f"校验语料第 {line_no} 行 ID 或字段类型不合法")
        try:
            created = parse_time(obj["created_utc"])
        except TimeParseError as exc:
            raise ReviewValidationError(f"校验语料第 {line_no} 行时间非法") from exc
        entries.append(
            _CorpusEntry(
                id=rid,
                created=created,
                created_utc=str(obj["created_utc"]),
                title=str(obj["title"]),
                body=str(obj["body"]),
            )
        )
    return ReplayCorpus(entries)


def _load_records_from_bytes(raw_bytes: bytes) -> List[ReviewRecord]:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReviewValidationError("人工复核文件不是合法 UTF-8 编码") from exc
    records: List[ReviewRecord] = []
    seen_keys: Dict[Tuple[str, str, Optional[str]], int] = {}
    group_status: Dict[Tuple[str, str], Tuple[str, int]] = {}
    for line_no, line in enumerate(io.StringIO(text, newline=""), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
        except _DuplicateKeyError as exc:
            raise ReviewValidationError(f"第 {line_no} 行 JSON 对象包含重复键：{exc}") from exc
        except json.JSONDecodeError as exc:
            raise ReviewValidationError(f"第 {line_no} 行不是合法 JSON") from exc
        if not isinstance(obj, dict):
            raise ReviewValidationError(f"第 {line_no} 行不是 JSON 对象")
        record = _parse_record(obj, line_no)
        previous_line = seen_keys.get(record.record_key)
        if previous_line is not None:
            raise ReviewValidationError(
                f"第 {line_no} 行与第 {previous_line} 行重复键："
                f"reviewer_id={record.reviewer_id} query_id={record.query_id} "
                f"candidate_id={record.candidate_id}"
            )
        seen_keys[record.record_key] = line_no
        prior_status = group_status.get(record.response_group)
        if prior_status is not None and prior_status[0] != record.response_status:
            raise ReviewValidationError(
                f"第 {line_no} 行与第 {prior_status[1]} 行同一查询响应 "
                f"{record.query_id}@{record.cutoff_utc} 的 response_status 不一致"
            )
        group_status[record.response_group] = (record.response_status, line_no)
        records.append(record)
    if not records:
        raise ReviewValidationError("人工复核 JSONL 不含任何记录")
    return records


def load_review_records(path: Path) -> List[ReviewRecord]:
    """读取 JSONL 并执行单文件契约校验（字段、枚举、重复键、状态一致性）。"""
    path = Path(path)
    config.reject_private_path(path)
    raw_bytes = config.read_regular_file_bytes(path, label="人工复核")
    return _load_records_from_bytes(raw_bytes)


def _validate_against_loaded_corpus(
    records: Sequence[ReviewRecord],
    *,
    corpus: ReplayCorpus,
    corpus_sha256: str,
    retriever: str,
) -> dict:
    identity = api.retrieval_identity(retriever)
    for record in records:
        prefix = f"第 {record.line_no} 行"
        if record.corpus_sha256 != corpus_sha256:
            raise ReviewValidationError(
                f"{prefix}数据版本哈希不匹配：记录 corpus_sha256={record.corpus_sha256}，"
                f"当前语料={corpus_sha256}"
            )
        if record.retrieval_sha256 != identity["retrieval_sha256"]:
            raise ReviewValidationError(
                f"{prefix}检索版本哈希不匹配：记录 retrieval_sha256={record.retrieval_sha256}，"
                f"当前 {identity['retriever']}={identity['retrieval_sha256']}"
            )
        try:
            query_meta = corpus.query_meta(record.query_id)
        except KeyError as exc:
            raise ReviewValidationError(
                f"{prefix} query_id 不在语料中：{record.query_id}"
            ) from exc
        query_created = parse_time(query_meta["created_utc"])
        if record.cutoff < query_created:
            raise ReviewValidationError(
                f"{prefix} cutoff_utc={record.cutoff_utc} 早于查询创建时间"
            )
        if record.candidate_id is None:
            continue
        if record.candidate_id == record.query_id:
            raise ReviewValidationError(
                f"{prefix}自引用候选：query_id 与 candidate_id 相同（{record.query_id}）"
            )
        try:
            candidate_meta = corpus.query_meta(record.candidate_id)
        except KeyError as exc:
            raise ReviewValidationError(
                f"{prefix} candidate_id 不在语料中：{record.candidate_id}"
            ) from exc
        candidate_created = parse_time(candidate_meta["created_utc"])
        if not candidate_created < record.cutoff:
            raise ReviewValidationError(
                f"{prefix}未来或同刻候选：candidate {record.candidate_id} 创建时间 "
                f"{candidate_meta['created_utc']} 不早于 cutoff {record.cutoff_utc}"
            )
        if not corpus.is_visible(record.query_id, record.candidate_id):
            raise ReviewValidationError(
                f"{prefix}候选 {record.candidate_id} 不满足严格早于查询的可见性约束"
            )
    return {
        "corpus_sha256": corpus_sha256,
        "retrieval_sha256": identity["retrieval_sha256"],
        "candidate_sha256": identity["candidate_sha256"],
        "retriever": identity["retriever"],
        "retrieval_version": identity["version"],
    }


def _validate_against_corpus(
    records: Sequence[ReviewRecord],
    *,
    corpus_path: Path,
    retriever: str,
) -> dict:
    corpus_path = Path(corpus_path)
    config.reject_private_path(corpus_path)
    corpus_bytes = config.read_regular_file_bytes(corpus_path, label="校验语料")
    corpus_sha256 = hashlib.sha256(corpus_bytes).hexdigest()
    corpus = _parse_corpus_bytes(corpus_bytes)
    return _validate_against_loaded_corpus(
        records, corpus=corpus, corpus_sha256=corpus_sha256, retriever=retriever
    )


def validate_review_records(
    records: Sequence[ReviewRecord],
    *,
    corpus_path: Path,
    retriever: str = "stage2",
    input_sha256: Optional[str] = None,
) -> dict:
    """对已加载记录执行版本哈希、时间 cutoff 与可见性校验。"""
    if not records:
        raise ReviewValidationError("人工复核输入不含任何记录")
    if retriever not in ("stage2", "bm25"):
        raise ReviewValidationError(f"未知检索器：{retriever}")
    identity = _validate_against_corpus(records, corpus_path=corpus_path, retriever=retriever)
    scenarios = [name for name in SCENARIOS if any(r.scenario == name for r in records)]
    summary = {
        "valid": True,
        "record_schema": REVIEW_SCHEMA,
        "records": len(records),
        "queries": len({r.query_id for r in records}),
        "response_groups": len({r.response_group for r in records}),
        "reviewers": len({r.reviewer_id for r in records}),
        "reviewer_ids": sorted({r.reviewer_id for r in records}),
        "scenarios": scenarios,
        **identity,
    }
    if input_sha256 is not None:
        summary["input_sha256"] = input_sha256
    return summary


def validate_review_file(
    input_path: Path,
    *,
    corpus_path: Path,
    retriever: str = "stage2",
) -> dict:
    """导入前校验入口：单次读取 review 与 corpus 字节并核对哈希、cutoff 与可见性。"""
    input_path = Path(input_path)
    config.reject_private_path(input_path)
    raw_bytes = config.read_regular_file_bytes(input_path, label="人工复核")
    input_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    records = _load_records_from_bytes(raw_bytes)
    return validate_review_records(
        records,
        corpus_path=corpus_path,
        retriever=retriever,
        input_sha256=input_sha256,
    )


def _ratio(numerator: float, denominator: int) -> Optional[float]:
    if denominator == 0:
        return None
    return round(numerator / denominator, 6)


def _metric_block(records: Sequence[ReviewRecord]) -> dict:
    records = list(records)
    groups: Dict[Tuple[str, str], ReviewRecord] = {}
    for record in records:
        groups[record.response_group] = record
    candidate_records = [r for r in records if r.candidate_id is not None]
    decisive = [r for r in candidate_records if r.verdict in ("duplicate", "similar", "irrelevant")]
    false_positives = [r for r in decisive if r.verdict != "duplicate"]
    positives = [r for r in candidate_records if r.verdict == "duplicate"]
    unknown = [r for r in records if r.verdict == "unknown"]
    refusal_groups = [
        group for group, record in groups.items() if record.response_status != "ok"
    ]
    positive_groups = {
        r.response_group for r in records
        if r.candidate_id is not None and r.verdict == "duplicate"
    }
    unknown_or_refusal = [
        r for r in records
        if r.verdict == "unknown" or groups[r.response_group].response_status != "ok"
    ]
    sufficient = [r for r in records if r.evidence_sufficient]
    return {
        "samples": {
            "records": len(records),
            "queries": len({r.query_id for r in records}),
            "response_groups": len(groups),
            "candidate_records": len(candidate_records),
            "decisive_candidate_records": len(decisive),
            "positive_candidate_records": len(positives),
            "reviewers": len({r.reviewer_id for r in records}),
        },
        # 正例候选覆盖：在已复核的查询响应组中，至少有一个候选被判定 duplicate 的比例。
        "positive_candidate_coverage": _ratio(len(positive_groups), len(groups)),
        # 误报率：在有候选且判定明确的记录中，non-duplicate 的占比；unknown 不进分母。
        "false_positive_rate": _ratio(len(false_positives), len(decisive)),
        "unknown_rate": _ratio(len(unknown), len(records)),
        # 拒答率：响应状态为 empty 或 low_confidence 的查询响应组占比。
        "refusal_rate": _ratio(len(refusal_groups), len(groups)),
        "unknown_or_refusal_rate": _ratio(len(unknown_or_refusal), len(records)),
        "evidence_sufficiency_rate": _ratio(len(sufficient), len(records)),
    }


def _agreement(records: Sequence[ReviewRecord]) -> dict:
    by_item: Dict[Tuple[str, Optional[str], str], List[ReviewRecord]] = {}
    for record in records:
        by_item.setdefault(record.item_key, []).append(record)
    multi_items = [items for items in by_item.values() if len(items) >= 2]
    verdict_pairs = 0
    verdict_agreed = 0
    evidence_pairs = 0
    evidence_agreed = 0
    unanimous = 0
    for items in multi_items:
        if len({item.verdict for item in items}) == 1:
            unanimous += 1
        for left, right in itertools.combinations(items, 2):
            verdict_pairs += 1
            if left.verdict == right.verdict:
                verdict_agreed += 1
            evidence_pairs += 1
            if left.evidence_sufficient == right.evidence_sufficient:
                evidence_agreed += 1
    base = {
        "method": "simple_pairwise_agreement",
        "reviewed_items": len(by_item),
        "multi_reviewer_items": len(multi_items),
    }
    if not multi_items:
        return {
            "status": "unavailable",
            "reason": "no_multi_reviewer_items",
            **base,
            "comparable_pairs": 0,
            "agreed_pairs": 0,
            "unanimous_items": 0,
            "verdict_agreement": None,
            "evidence_sufficient_agreement": None,
        }
    return {
        "status": "available",
        "reason": None,
        **base,
        "comparable_pairs": verdict_pairs,
        "agreed_pairs": verdict_agreed,
        "unanimous_items": unanimous,
        "verdict_agreement": _ratio(verdict_agreed, verdict_pairs),
        "evidence_sufficient_agreement": _ratio(evidence_agreed, evidence_pairs),
    }


def _is_synthetic_fixture(input_sha256: str, canonical_sha256: str) -> Tuple[bool, Optional[str]]:
    if SYNTHETIC_FIXTURE_SHA256 and input_sha256 == SYNTHETIC_FIXTURE_SHA256:
        return True, "raw_fixture_sha256"
    if SYNTHETIC_FIXTURE_CANONICAL_SHA256 and canonical_sha256 == SYNTHETIC_FIXTURE_CANONICAL_SHA256:
        return True, "canonical_fixture_sha256"
    for candidate in (
        config.PACKAGE_DIR / "resources" / "benchmarks" / DEFAULT_FIXTURE_NAME,
        config.PROJECT_ROOT / "benchmarks" / DEFAULT_FIXTURE_NAME,
    ):
        try:
            if not candidate.is_file():
                continue
            raw_bytes = config.read_regular_file_bytes(candidate, label="合成夹具")
            if hashlib.sha256(raw_bytes).hexdigest() == input_sha256:
                return True, "raw_fixture_sha256"
            fixture_records = _load_records_from_bytes(raw_bytes)
            if _canonical_records_sha256(fixture_records) == canonical_sha256:
                return True, "canonical_fixture_sha256"
        except (OSError, ValueError):
            continue
    return False, None


def _build_report(records: Sequence[ReviewRecord], validation: dict, input_sha256: str) -> dict:
    canonical_sha256 = _canonical_records_sha256(records)
    synthetic, matched_by = _is_synthetic_fixture(input_sha256, canonical_sha256)
    by_scenario = {
        scenario: _metric_block([r for r in records if r.scenario == scenario])
        for scenario in SCENARIOS
        if any(r.scenario == scenario for r in records)
    }
    report = {
        "schema": REPORT_SCHEMA,
        "record_schema": REVIEW_SCHEMA,
        "input": {
            "sha256": input_sha256,
            "canonical_sha256": canonical_sha256,
            "records": validation["records"],
            "queries": validation["queries"],
            "response_groups": validation["response_groups"],
            "reviewers": validation["reviewers"],
            "reviewer_ids": validation["reviewer_ids"],
            "scenarios": validation["scenarios"],
        },
        "identity": {
            "retriever": validation["retriever"],
            "retrieval_version": validation["retrieval_version"],
            "candidate_sha256": validation["candidate_sha256"],
            "retrieval_sha256": validation["retrieval_sha256"],
            "corpus_sha256": validation["corpus_sha256"],
        },
        "evidence_scope": {
            "synthetic_fixture": synthetic,
            "fixture_match_basis": matched_by,
            "quality_evidence": (
                "none_synthetic_contract_fixture"
                if synthetic
                else "external_review_file_unverified"
            ),
            "note": (
                "合成契约夹具只用于验证人工复核 schema、校验与指标公式，"
                "不是真实人工标注，不构成任何真实质量结论。"
                if synthetic
                else "输入为外部复核文件；本命令只按文件与版本哈希做确定性评估，不验证标注真实性。"
            ),
        },
        "metrics": _metric_block(records),
        "by_scenario": by_scenario,
        "agreement": _agreement(records),
    }
    report["result_sha256"] = digest_json(report)
    return report


def evaluate_review_file(
    input_path: Path,
    *,
    corpus_path: Path,
    retriever: str = "stage2",
) -> dict:
    """只读离线评估：单次读取 review 与 corpus 字节，校验导入契约后输出聚合指标与结果哈希。"""
    input_path = Path(input_path)
    config.reject_private_path(input_path)
    raw_bytes = config.read_regular_file_bytes(input_path, label="人工复核")
    input_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    records = _load_records_from_bytes(raw_bytes)
    validation = validate_review_records(
        records,
        corpus_path=corpus_path,
        retriever=retriever,
        input_sha256=input_sha256,
    )
    return _build_report(records, validation, input_sha256)


def verify_report_digest(report: object) -> bool:
    """核对报告内容与 ``result_sha256``；修改任一字段都会失败。"""
    if not isinstance(report, dict):
        return False
    body = {key: value for key, value in report.items() if key != "result_sha256"}
    return report.get("result_sha256") == digest_json(body)
