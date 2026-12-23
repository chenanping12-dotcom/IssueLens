"""Offline, paired comparison against the frozen BM25 reference."""

from __future__ import annotations

from collections import Counter
import hashlib
import hmac
import io
import json
from pathlib import Path
import random
import re
from statistics import mean
from typing import Sequence

from . import benchmark, config
from .pipeline import TimeParseError, id_sort_key, normalize_id, parse_time
from .replay import ReplayCorpus, _ALLOWED_REPORT_KEYS, _CorpusEntry
from .retrieval import TimeAwareBM25Index

DEFAULT_PROTOCOL = benchmark.BENCHMARK_DIR / "comparison_protocol.json"
# Trusted anchor for the full canonical protocol content digest. Keep this in
# code (not inside the JSON file, which would be self-reported) so changing any
# field, including bootstrap.seed, fails for both repository benchmarks/ and
# packaged issuelens/resources/benchmarks/ copies.
EXPECTED_PROTOCOL_SHA256 = "20ed4e9227bd595462b254738bb9aac0f27882b57f141c6223c8bf6f9bee64f8"
RANKINGS_SCHEMA = "issuelens-candidate-rankings/v1"
REPORT_SCHEMA = "issuelens-paired-comparison/v1"
# TODO(HUMAN) Confirm the primary cutoff before comparing candidates.
PRIMARY_METRIC = "macro_recall_at_20"
_SHA256 = re.compile(r"[0-9a-f]{64}")
# TODO(HUMAN) Confirm the short-text cutoff and identifier heuristic before selection.
_TEXT_TOKEN = re.compile(r"\w+", re.UNICODE)
_ERROR_OR_VERSION = re.compile(
    r"\b(?:[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|(?:ERR|ERROR|[A-Z]{1,3})[-_]\d+"
    r"|0[xX][0-9a-fA-F]{2,}|[vV]?\d+(?:\.\d+){1,3})\b"
)
_SOURCE_FILES = ("issuelens/retrieval.py", "issuelens/replay.py", "issuelens/pipeline.py")


def digest_json(value: object) -> str:
    blob = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def verify_protocol_digest(
    protocol: object, expected_sha256: str = EXPECTED_PROTOCOL_SHA256
) -> None:
    if not isinstance(protocol, dict):
        raise ValueError("Comparison protocol must be a JSON object")
    if not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256):
        raise ValueError("Expected comparison protocol digest must be 64 lowercase hex characters")
    if not hmac.compare_digest(digest_json(protocol), expected_sha256):
        raise ValueError("Comparison protocol digest differs from the trusted expected digest")


def _reject_duplicate_keys(pairs: list) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def load_protocol(
    path: Path = DEFAULT_PROTOCOL, *, expected_sha256: str | None = None
) -> dict:
    protocol_bytes = config.read_regular_file_bytes(Path(path), label="comparison protocol")
    protocol = json.loads(protocol_bytes.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    verify_protocol_digest(
        protocol, EXPECTED_PROTOCOL_SHA256 if expected_sha256 is None else expected_sha256
    )
    if (
        protocol.get("schema") != "issuelens-comparison-protocol/v1"
        or protocol.get("primary_metric") != PRIMARY_METRIC
        or protocol.get("top_k") != benchmark.REAL_TOP_K
    ):
        raise ValueError("Unexpected frozen comparison protocol")
    baseline = protocol["baseline"]
    if digest_json(config.RETRIEVAL_RULES) != digest_json(baseline["retrieval_rules"]):
        raise ValueError("BM25 rules differ from the frozen baseline")
    for name in _SOURCE_FILES:
        source_bytes = config.read_regular_file_bytes(config.PROJECT_ROOT / name, label=f"source {name}")
        if hashlib.sha256(source_bytes.decode("utf-8").encode("utf-8")).hexdigest() != baseline["source_sha256"][name]:
            raise ValueError(f"{name} differs from the frozen BM25 source")
    return protocol


def verify_frozen_inputs(protocol: dict, split: str, corpus_sha256: str, qrels_sha256: str) -> None:
    if corpus_sha256 != protocol["corpus_sha256"]:
        raise ValueError("Corpus SHA-256 differs from the frozen snapshot")
    if qrels_sha256 != protocol["qrels_sha256"][split]:
        raise ValueError(f"{split} qrels SHA-256 differs from the frozen snapshot")


def _percentile(sorted_samples: list[float], p: float) -> float:
    position = p * (len(sorted_samples) - 1)
    lower = int(position)
    upper = min(lower + 1, len(sorted_samples) - 1)
    return sorted_samples[lower] + (position - lower) * (sorted_samples[upper] - sorted_samples[lower])


def paired_bootstrap(
    pairs: Sequence[tuple[float, float]], *, samples: int, seed: int
) -> dict:
    """Take (BM25, candidate) scores for each query and resample paired deltas."""
    if samples < 2:
        raise ValueError("At least two bootstrap samples are required")
    n = len(pairs)
    deltas = [candidate - baseline for baseline, candidate in pairs]
    ci = None
    if n >= 2:
        random_index = random.Random(seed).randrange
        draws = sorted(sum(deltas[random_index(n)] for _ in range(n)) / n for _ in range(samples))
        ci = [_percentile(draws, 0.025), _percentile(draws, 0.975)]
    return {
        "queries": n,
        "baseline": mean(pair[0] for pair in pairs) if n else None,
        "candidate": mean(pair[1] for pair in pairs) if n else None,
        "delta": mean(deltas) if n else None,
        "ci95": ci,
    }


def _normalize_title(title: str) -> str:
    return " ".join(title.casefold().split())


def _assign_strata(
    corpus: ReplayCorpus, query_id: str, expected: set[str], short_text_max_tokens: int
) -> tuple[str, ...]:
    query = corpus.query(query_id)
    normalized = _normalize_title(query.title)
    exact = bool(normalized) and any(
        normalized == _normalize_title(corpus.query(target).title) for target in expected
    )
    text = query.title + "\n" + query.body
    return (
        "exact_title" if exact else "no_exact_title",
        "short_text" if len(_TEXT_TOKEN.findall(text)) <= short_text_max_tokens else "longer_text",
        "error_code_or_version" if _ERROR_OR_VERSION.search(text) else "no_error_code_or_version",
        "multi_target" if len(expected) > 1 else "single_target",
    )


def _check_rankings(corpus: ReplayCorpus, query_id: str, ranked: object, top_k: int) -> list[str]:
    if (
        not isinstance(ranked, list)
        or len(ranked) > top_k
        or any(not isinstance(target, str) for target in ranked)
        or len(set(ranked)) != len(ranked)
    ):
        raise ValueError(f"Malformed top-{top_k} rankings for query {query_id}")
    if any(not corpus.is_visible(query_id, target) for target in ranked):
        raise ValueError(f"Unknown or temporally invisible ranked ID for query {query_id}")
    return ranked


def _strict_json_equal(actual: object, expected: object) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return type(actual) is type(expected) and actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            _strict_json_equal(actual[key], expected[key]) for key in actual
        )
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(
            _strict_json_equal(a, b) for a, b in zip(actual, expected)
        )
    return actual == expected


_BASE_ARTIFACT_KEYS = frozenset(
    {"schema", "split", "top_k", "corpus_sha256", "candidate_sha256", "rankings"}
)
_OPTIONAL_ARTIFACT_META_KEYS = frozenset(
    {"retriever", "retrieval_version", "retrieval_sha256", "config"}
)
_ALLOWED_ARTIFACT_KEYS = _BASE_ARTIFACT_KEYS | _OPTIONAL_ARTIFACT_META_KEYS


def _parse_corpus_bytes(raw_bytes: bytes) -> ReplayCorpus:
    entries = []
    for line_no, line in enumerate(io.StringIO(raw_bytes.decode("utf-8"), newline=""), start=1):
        if not line.strip():
            continue
        obj = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(obj, dict) or set(obj) != _ALLOWED_REPORT_KEYS:
            raise ValueError(f"Malformed corpus record at line {line_no}")
        rid = normalize_id(obj["id"])
        if rid is None or any(not isinstance(obj[key], str) for key in _ALLOWED_REPORT_KEYS):
            raise ValueError(f"Invalid corpus record field at line {line_no}")
        try:
            created = parse_time(obj["created_utc"])
        except TimeParseError as exc:
            raise ValueError(f"Invalid corpus timestamp at line {line_no}") from exc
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


def _parse_qrels_bytes(raw_bytes: bytes, split: str) -> dict:
    parsed = {}
    for line_no, line in enumerate(io.StringIO(raw_bytes.decode("utf-8"), newline=""), start=1):
        if not line.strip():
            continue
        obj = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(obj, dict):
            raise ValueError(f"{split} qrels line {line_no} is not a JSON object")
        qid = str(obj["query_id"])
        if qid in parsed:
            raise ValueError(f"{split} qrels line {line_no} duplicate query_id: {qid}")
        direct = tuple(sorted(set(str(x) for x in obj["direct_target_ids"]), key=id_sort_key))
        related = tuple(sorted(set(str(x) for x in obj["related_ids"]), key=id_sort_key))
        if not set(direct).issubset(related):
            raise ValueError(f"{split} qrels line {line_no} related_ids missing direct_target_ids")
        parsed[qid] = {"direct_target_ids": direct, "related_ids": related}
    return parsed


def compare(
    *,
    corpus_path: Path = benchmark.SNAPSHOT_CORPUS,
    qrels_dir: Path = benchmark.SNAPSHOT_QRELS,
    protocol_path: Path = DEFAULT_PROTOCOL,
    expected_protocol_sha256: str | None = None,
    candidate_path: Path | None = None,
    frozen_candidate_sha256: str | None = None,
) -> dict:
    """Default to validation. A declared frozen candidate enables the final holdout."""
    if frozen_candidate_sha256 is not None and (
        candidate_path is None or not _SHA256.fullmatch(frozen_candidate_sha256)
    ):
        raise ValueError("Final holdout requires candidate rankings and a frozen candidate SHA-256")
    split = "holdout" if frozen_candidate_sha256 is not None else "validation"
    protocol = load_protocol(protocol_path, expected_sha256=expected_protocol_sha256)
    top_k = protocol["top_k"]
    config.reject_private_path(corpus_path)
    corpus_bytes = config.read_regular_file_bytes(Path(corpus_path), label="corpus")
    corpus_sha256 = hashlib.sha256(corpus_bytes).hexdigest()

    artifact = None
    artifact_sha256 = None
    candidate_sha256 = None
    matched_builtin_choice = None
    matched_builtin_identity = None
    if candidate_path is not None:
        config.reject_reparse_ancestors(candidate_path, label="candidate rankings")
        config.reject_private_path(candidate_path)
        artifact_bytes = config.read_regular_file_bytes(Path(candidate_path), label="candidate rankings")
        artifact = json.loads(artifact_bytes.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(artifact, dict):
            raise ValueError("Candidate rankings artifact must be a JSON object")
        unknown_keys = sorted(set(artifact) - _ALLOWED_ARTIFACT_KEYS)
        if unknown_keys:
            raise ValueError(f"Candidate artifact contains unknown keys: {unknown_keys}")
        missing_keys = sorted(_BASE_ARTIFACT_KEYS - set(artifact))
        if missing_keys:
            raise ValueError(f"Candidate artifact missing required keys: {missing_keys}")
        candidate_sha256 = artifact.get("candidate_sha256")
        art_top_k = artifact.get("top_k")
        if (
            artifact.get("schema") != RANKINGS_SCHEMA
            or artifact.get("split") != split
            or artifact.get("corpus_sha256") != corpus_sha256
            or isinstance(art_top_k, bool)
            or not isinstance(art_top_k, int)
            or art_top_k != top_k
            or not isinstance(candidate_sha256, str)
            or not _SHA256.fullmatch(candidate_sha256)
            or not isinstance(artifact.get("rankings"), dict)
        ):
            raise ValueError("Candidate artifact must match the corpus, split, top_k and schema")
        if frozen_candidate_sha256 is not None and candidate_sha256 != frozen_candidate_sha256:
            raise ValueError("Candidate SHA-256 differs from the declared final freeze")

        from . import api

        for choice in api.RETRIEVER_CHOICES:
            cand_ident = api.retrieval_identity(choice)
            if cand_ident["candidate_sha256"] == candidate_sha256:
                matched_builtin_choice = choice
                matched_builtin_identity = cand_ident
                break

        present_meta = _OPTIONAL_ARTIFACT_META_KEYS & set(artifact)
        if present_meta:
            missing_meta = sorted(_OPTIONAL_ARTIFACT_META_KEYS - present_meta)
            if missing_meta:
                raise ValueError(f"Candidate artifact missing required metadata keys: {missing_meta}")
            if matched_builtin_identity is None:
                raise ValueError("Candidate artifact metadata requires a recognized candidate_sha256")
            if artifact["retriever"] != matched_builtin_identity["retriever"]:
                raise ValueError("Candidate artifact retriever differs from candidate_sha256 identity")
            if artifact["retrieval_version"] != matched_builtin_identity["version"]:
                raise ValueError("Candidate artifact retrieval_version differs from identity")
            if artifact["retrieval_sha256"] != matched_builtin_identity["retrieval_sha256"]:
                raise ValueError("Candidate artifact retrieval_sha256 differs from identity")
            art_cfg = artifact["config"]
            if not isinstance(art_cfg, dict):
                raise ValueError("Candidate artifact config must be a JSON object")
        artifact_sha256 = hashlib.sha256(artifact_bytes).hexdigest()

    qrels_path = Path(qrels_dir) / f"{split}.jsonl"
    qrels_bytes = config.read_regular_file_bytes(qrels_path, label=f"{split} qrels")
    qrels_sha256 = hashlib.sha256(qrels_bytes).hexdigest()
    holdout_sha = protocol.get("qrels_sha256", {}).get("holdout")
    if (
        split != "holdout"
        and isinstance(holdout_sha, str)
        and _SHA256.fullmatch(holdout_sha)
        and hmac.compare_digest(qrels_sha256, holdout_sha)
    ):
        raise ValueError("Disguised holdout qrels file rejected")
    verify_frozen_inputs(protocol, split, corpus_sha256, qrels_sha256)
    qrels = _parse_qrels_bytes(qrels_bytes, split)
    if not qrels:
        raise ValueError(f"{split} qrels are empty")
    rankings = artifact["rankings"] if artifact is not None else None
    if rankings is not None and rankings.keys() != qrels.keys():
        raise ValueError("Candidate rankings must cover exactly the frozen query set")

    corpus = _parse_corpus_bytes(corpus_bytes)
    index = TimeAwareBM25Index(corpus)

    candidate_service = None
    candidate_verified = False
    if candidate_path is None:
        candidate_verification_mode = "baseline_self_comparison_no_artifact"
    elif matched_builtin_choice is not None:
        from . import api

        candidate_service = api.RetrievalService(corpus, retriever=matched_builtin_choice)
        if "config" in artifact:
            expected_cfg = candidate_service.retrieval_metadata()
            if not _strict_json_equal(artifact["config"], expected_cfg):
                raise ValueError("Candidate artifact config differs from builtin retriever metadata")
        candidate_verification_mode = "reproduced_builtin_retriever"
        candidate_verified = True
    else:
        candidate_verification_mode = "declared_artifact_unverified"

    strata = {name: [] for name in (
        "exact_title", "no_exact_title", "short_text", "longer_text",
        "error_code_or_version", "no_error_code_or_version", "multi_target", "single_target",
    )}
    all_pairs: list[tuple[float, float]] = []
    baseline_rankings = {}
    target_counts: Counter[str] = Counter()
    for query_id in sorted(qrels, key=id_sort_key):
        expected = set(qrels[query_id]["direct_target_ids"])
        if not expected or any(not corpus.is_visible(query_id, target) for target in expected):
            raise ValueError(f"Query {query_id} has missing or temporally invisible direct targets")
        baseline_ranked = _check_rankings(
            corpus, query_id, [hit.id for hit in index.search(query_id, top_k=top_k)], top_k
        )
        candidate_ranked = (
            _check_rankings(corpus, query_id, rankings[query_id], top_k)
            if rankings is not None else baseline_ranked
        )
        if candidate_service is not None:
            expected_cand = [
                hit.id for hit in candidate_service._index.search(query_id, top_k=top_k)  # type: ignore[attr-defined]
            ]
            if candidate_ranked != expected_cand:
                raise ValueError(f"Candidate rankings mismatch reproduced retriever output for query {query_id}")
        baseline_rankings[query_id] = baseline_ranked
        pair = (benchmark.query_recall(expected, baseline_ranked),
                benchmark.query_recall(expected, candidate_ranked))
        all_pairs.append(pair)
        target_counts.update(expected)
        for name in _assign_strata(corpus, query_id, expected, protocol["short_text_max_tokens"]):
            strata[name].append(pair)

    baseline_rankings_sha256 = digest_json(baseline_rankings)
    report = {
        "schema": REPORT_SCHEMA,
        "split": split,
        "purpose": "final_evaluation" if split == "holdout" else "development",
        "primary_metric": PRIMARY_METRIC,
        "top_k": top_k,
        "identity": {
            "protocol_sha256": digest_json(protocol),
            "corpus_sha256": corpus_sha256,
            "qrels_sha256": qrels_sha256,
            "baseline_sha256": digest_json(protocol["baseline"]),
            "baseline_rankings_sha256": baseline_rankings_sha256,
            "candidate_sha256": candidate_sha256 or digest_json(protocol["baseline"]),
            "candidate_artifact_sha256": artifact_sha256,
            "candidate_rankings_sha256": digest_json(rankings) if rankings is not None else baseline_rankings_sha256,
            "candidate_verified": candidate_verified,
            "candidate_verification_mode": candidate_verification_mode,
        },
        "bootstrap": {**protocol["bootstrap"], "method": "query-paired percentile", "confidence": 0.95},
        "overall": paired_bootstrap(all_pairs, **protocol["bootstrap"]),
        "strata": {
            name: paired_bootstrap(pairs, **protocol["bootstrap"]) for name, pairs in strata.items()
        },
        "target_concentration": {
            "distinct_direct_targets": len(target_counts),
            "direct_target_edges": target_counts.total(),
            "most_frequent_target_query_count": max(target_counts.values()),
        },
    }
    return {**report, "result_sha256": digest_json(report)}


def verify_report_digest(report: dict) -> bool:
    """Check report content against its digest. Trust requires a retained digest or a rerun."""
    return report.get("result_sha256") == digest_json(
        {key: value for key, value in report.items() if key != "result_sha256"}
    )
