"""本地只读检索 API：Python 服务、标准库 HTTP 服务与 JSON 输出。

只加载清洗后的共享语料表（``data/processed/reports.jsonl``），拒绝 ``data/private``
下的隔离标签路径；排序结果只含 ID、分数与可选的最小证据（清洗后的标题与正文片段），
不返回任何标签字段。默认只监听回环地址，不发起网络请求。

提供两套查询契约：
- 回放查询：按已有报告 ID（``query_id``）在严格更早的历史中检索，保持 Stage 1 行为。
- 新工单 triage：``POST /search`` 接收任意 ``title/body`` 与必填的 UTC ``cutoff``，
  只在该截止时刻严格之前的历史中检索。默认检索器为通过 Stage 2 验证的
  ``qtf_char_tb_rrf_eq``（BM25F + 字符 n-gram TF-IDF 等权 RRF），可用 ``--retriever bm25``
  回退到 Stage 1 BM25 基线；两者都不读取标签。

服务无鉴权、无 TLS，只应绑定回环地址供本机使用；访问日志只记录方法、路径与状态码，
不记录请求正文或任何标签字段。
"""

from __future__ import annotations

import bisect
import copy
import datetime as dt
import hashlib
import json
import math
import os
import platform
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import config, local_datasets, webapp, workbench_reviews
from .replay import ReplayCorpus, ReplayRecord
from .retrieval import TimeAwareBM25Index
from .retrieval_candidates import CandidateSpec, TimeAwareFusionIndex, build_candidate_index

SERVICE_NAME = "issuelens-query"
REVIEW_PATH = "/workbench/reviews"
DATASETS_PATH = "/workbench/datasets"
DATASET_PATH = "/workbench/dataset"
DATASET_SELECT_PATH = "/workbench/dataset/select"
MAX_DATASET_REQUEST_BYTES = 6 * 1024 * 1024

# 公开静态示例包只允许这一份 canonical 合成夹具语料（SHA-256 固定，构建与
# 前端发布清单都会核验）。真实/自定义语料可以用于本机 live 服务，但必须
# 在来源元数据中标为非合成，且不能进入 Pages 公开构建。
CANONICAL_SYNTHETIC_CORPUS_SHA256 = (
    "19eff4be8473d4c7665472fd33ef71209d00b5918af5106f5aea2493649384d4"
)
DATA_ORIGIN_SYNTHETIC = "synthetic_fixture"
DATA_ORIGIN_CUSTOM = "custom_corpus"
DATA_ORIGIN_LOCAL_REAL = "local_real"
DATA_ORIGIN_UNKNOWN = "unknown"
DATA_ORIGINS = (
    DATA_ORIGIN_SYNTHETIC,
    DATA_ORIGIN_CUSTOM,
    DATA_ORIGIN_LOCAL_REAL,
    DATA_ORIGIN_UNKNOWN,
)


def default_corpus_path() -> Path:
    """默认语料路径；安装版从当前目录/数据目录解析，不再假定包父目录即仓库根。"""
    return config.resolve_data_dir() / "processed" / "reports.jsonl"


DEFAULT_CORPUS = default_corpus_path()
MAX_REQUEST_BYTES = 64 * 1024

# TODO(HUMAN) [API-1] 文本字段上限（按 Unicode 字符计）与最小证据长度。
#   改动影响：上限过大会放大单请求 CPU/内存与响应体积；过小会截断正常堆栈/日志。
MAX_TITLE_CHARS = 512
MAX_BODY_CHARS = 8192
MAX_EVIDENCE_TITLE_CHARS = 200
MAX_EVIDENCE_SNIPPET_CHARS = 240

# TODO(HUMAN) [API-2] 低置信判定阈值（按各检索器原始分数尺度）。
#   单一真源：API、metadata、fixture、error-analysis 与 docs 全部引用本配置。
#   对 qtf_char_tb_rrf_eq（rrf_k=60，双路等权 1.0/1.0）：
#   - 单路第 1 名上限：1 / (60 + 1) = 0.016393（四位小数约 0.0164）
#   - 双路第 1 名上限：2 / (60 + 1) = 0.032787
#   - 选定阈值 0.02 = 2 / (60 + 40)（双路均排第 40 名），严格高于单路第 1 名上限，
#     因此仅单路命中会标为 low_confidence；保持默认服务行为兼容。
#   改动影响：阈值越高，越多正常结果被标为 low_confidence；这里只做确定性提示，
#   不改变排序，也不作为自动关闭工单的依据；非校准概率。
LOW_CONFIDENCE_THRESHOLD_SPECS = {
    "qtf_char_tb_rrf_eq": {
        "threshold": 0.02,
        "formula": "2.0 / (rrf_k + 40) = 0.02",
        "rrf_k": 60.0,
        "single_leg_rank1_ceiling": round(1.0 / 61.0, 6),
        "dual_leg_rank1_ceiling": round(2.0 / 61.0, 6),
        "source": "issuelens.api.LOW_CONFIDENCE_THRESHOLDS",
        "rationale": (
            "启发式双路共识下界：等价于双路均排第 40 名（2/(60+40)=0.02），"
            "严格高于单路第 1 名上限 1/(60+1)=0.016393（约 0.0164），"
            "确保仅单路命中时标为 low_confidence；非校准概率。"
        ),
    },
    "bm25": {
        "threshold": 1.0,
        "formula": "1.0 (raw BM25 score)",
        "source": "issuelens.api.LOW_CONFIDENCE_THRESHOLDS",
        "rationale": "启发式 BM25 原始分下界（1.0），用于标记极弱偶发词项命中；非校准概率。",
    },
}
LOW_CONFIDENCE_THRESHOLDS = {
    name: float(spec["threshold"])
    for name, spec in LOW_CONFIDENCE_THRESHOLD_SPECS.items()
}

DEFAULT_RETRIEVER = "stage2"
RETRIEVER_CHOICES = ("stage2", "bm25")
_RETRIEVER_NAMES = {"stage2": "qtf_char_tb_rrf_eq", "bm25": "bm25"}

# 与 scripts/run_phase_b_ablation.py 中冻结的 Stage 2 候选定义完全一致。
# 其 candidate_sha256 绑定 retrieval_candidates.py、参数与检索基线配置；
# 测试会核对它等于脱敏证据夹具 tests/fixtures/stage2_evidence.json 记录的候选身份。
RETRIEVAL_DEPENDENCY_FILES = (
    "issuelens/retrieval.py",
    "issuelens/replay.py",
    "issuelens/pipeline.py",
)
RUNTIME_HASH_SCHEMA = "issuelens-retrieval-runtime/v1"
_CUTOFF_FRACTION_RE = re.compile(r"[.,](\d+)")


class _DuplicateKeyError(ValueError):
    """请求 JSON 中出现重复键时使用，避免后值静默覆盖前值。"""


def _reject_duplicate_keys(pairs: list) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(str(key))
        result[key] = value
    return result


STAGE2_SPEC = CandidateSpec(
    name="qtf_char_tb_rrf_eq",
    family="fusion_rrf",
    description="BM25F(t2,qtf) 与 char_tfidf_tb(4-5g) 等权 RRF 融合（k=60, w=1.0/1.0, depth=100）",
    params={
        "mode": "rrf",
        "rrf_k": 60.0,
        "depth": 100,
        "bm25f": {
            "k1": 1.2,
            "title_weight": 2.0,
            "body_weight": 1.0,
            "b_title": 0.5,
            "b_body": 0.75,
            "use_synonyms": True,
            "use_query_tf": True,
        },
        "bm25f_weight": 1.0,
        "char_weight": 1.0,
        "char_field": "title_body",
        "ngram_min": 4,
        "ngram_max": 5,
        "max_chars": 1500,
        "max_df_ratio": 0.85,
    },
)
STAGE2_CANDIDATE_SHA256 = "ea72b7a4524a5949325ca8e48033a3b89216be963fc45fea9f7f3a632c953538"


class _SingleQueryCorpus:
    """把任意新工单文本包装成只含一条虚拟查询的只读语料视图。

    检索索引只调用 ``query()`` 取标题/正文、调用 ``candidate_count()`` 取可见前缀长度；
    索引本身按完整共享语料建立，统计量仍在查询时截断到该前缀。索引内部不会写回语料。
    """

    __slots__ = ("_record", "_visible")

    def __init__(self, record: ReplayRecord, visible: int) -> None:
        self._record = record
        self._visible = visible

    def query(self, query_id: str) -> ReplayRecord:
        return self._record

    def candidate_count(self, query_id: str) -> int:
        return self._visible


def _bind_index(index: object, proxy: _SingleQueryCorpus) -> object:
    """浅拷贝索引并把语料引用绑定到单次查询代理，避免并发请求共享可变状态。

    倒排表、长度数组等大对象只读共享；仅 ``_corpus`` 与融合子索引的 ``_legs`` 被复制，
    因此复用 Stage 2 原始打分实现，不改动 ``retrieval.py`` / ``retrieval_candidates.py``。
    融合索引按 ``_legs`` 结构判断而不是按类身份，避免测试重载模块后出现“旧类实例”
    未被递归绑定、查询落到真实语料 ``query_id`` 的回归。
    """
    clone = copy.copy(index)
    if hasattr(index, "_legs"):
        clone._legs = tuple(  # type: ignore[attr-defined]
            (_bind_index(leg, proxy), weight) for leg, weight in index._legs
        )
    else:
        clone._corpus = proxy  # type: ignore[attr-defined]
    return clone


def _source_sha256(relative: str) -> str:
    source = (config.PROJECT_ROOT / relative).read_text(encoding="utf-8")
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _dependency_sha256s() -> Dict[str, str]:
    return {name: _source_sha256(name) for name in RETRIEVAL_DEPENDENCY_FILES}


def _baseline_sha256(*, k1: float, b: float) -> str:
    """Stage 1 BM25 基线身份：有效参数、配置与实现文件字节哈希。"""
    payload = {
        "name": "bm25",
        "rules": config.RETRIEVAL_RULES,
        "effective_params": {"k1": k1, "b": b},
        "source_sha256": _source_sha256("issuelens/retrieval.py"),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _runtime_sha256(candidate_sha256: str, dependencies: Dict[str, str]) -> str:
    """把候选身份与 tokenizer/回放依赖的源码哈希绑定成运行时检索身份。"""
    payload = {
        "schema": RUNTIME_HASH_SCHEMA,
        "candidate_sha256": candidate_sha256,
        "dependencies": dependencies,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def retrieval_identity(retriever: str = DEFAULT_RETRIEVER) -> dict:
    """返回指定检索器的确定性身份，不构建索引，也不读取任何工单文本。

    人工复核记录通过 ``retrieval_sha256`` 绑定到这里的运行时身份；本函数与
    ``RetrievalService`` 使用同一候选定义、依赖源码哈希和运行时哈希 schema。
    """
    if retriever not in _RETRIEVER_NAMES:
        raise ValueError(f"未知检索器：{retriever}；可选 {list(RETRIEVER_CHOICES)}")
    dependencies = _dependency_sha256s()
    if retriever == "bm25":
        rules = config.RETRIEVAL_RULES
        candidate_sha256 = _baseline_sha256(
            k1=float(rules["bm25_k1"]), b=float(rules["bm25_b"])
        )
        version = "issuelens-bm25/v1"
    else:
        candidate_sha256 = STAGE2_SPEC.candidate_sha256()
        version = "issuelens-stage2-qtf_char_tb_rrf_eq/v1"
    name = _RETRIEVER_NAMES[retriever]
    return {
        "retriever": name,
        "version": version,
        "runtime_hash_schema": RUNTIME_HASH_SCHEMA,
        "candidate_sha256": candidate_sha256,
        "retrieval_sha256": _runtime_sha256(candidate_sha256, dependencies),
        "dependencies": dependencies,
        "low_confidence_threshold": LOW_CONFIDENCE_THRESHOLDS[name],
        "low_confidence_threshold_spec": copy.deepcopy(LOW_CONFIDENCE_THRESHOLD_SPECS[name]),
    }


def parse_utc_cutoff(value: object) -> dt.datetime:
    """公开的 UTC cutoff 解析入口，与 ``POST /search`` 共用严格约束。"""
    return _parse_cutoff(value)


def _parse_cutoff(value: object) -> dt.datetime:
    """解析必填的 ISO 8601 UTC 截止时间；拒绝无时区、非 UTC 偏移与超微秒精度。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("cutoff 必填，且必须是 ISO 8601 UTC 时间字符串（如 2024-01-01T00:00:00Z）")
    text = value.strip()
    fraction = _CUTOFF_FRACTION_RE.search(text)
    if fraction is not None and len(fraction.group(1)) > 6:
        raise ValueError("cutoff 小数秒最多支持 6 位（微秒），更细精度会被截断，请先显式舍入")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("cutoff 不是合法的 ISO 8601 时间") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("cutoff 必须显式带 UTC 时区（Z 或 +00:00）")
    if parsed.utcoffset() != dt.timedelta(0):
        raise ValueError("cutoff 必须是 UTC（Z 或 +00:00），不接受其它偏移")
    return parsed.astimezone(dt.timezone.utc)


def _format_utc(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _index_doc_count(index: object) -> int:
    if hasattr(index, "doc_count"):
        return int(getattr(index, "doc_count"))
    legs = getattr(index, "_legs", ())
    return max((_index_doc_count(leg) for leg, _weight in legs), default=0)


def _make_evidence(record: ReplayRecord, *, created_utc: str, source: str) -> dict:
    """最小证据：可核对的候选标题、正文片段、创建时间与来源，不含标签字段。"""
    snippet = " ".join(record.body.split())
    if len(snippet) > MAX_EVIDENCE_SNIPPET_CHARS:
        snippet = snippet[: MAX_EVIDENCE_SNIPPET_CHARS - 1] + "…"
    return {
        "title": record.title[:MAX_EVIDENCE_TITLE_CHARS],
        "snippet": snippet,
        "created_utc": created_utc,
        "source": source,
    }


class RetrievalService:
    """严格时间截断的检索服务：支持已有 ID 回放与新工单文本搜索。"""

    def __init__(
        self,
        corpus: ReplayCorpus,
        *,
        top_k: Optional[int] = None,
        k1: Optional[float] = None,
        b: Optional[float] = None,
        retriever: str = DEFAULT_RETRIEVER,
        dataset_name: Optional[str] = None,
    ) -> None:
        rules = config.RETRIEVAL_RULES
        self._corpus = corpus
        self._default_top_k = int(rules["default_top_k"] if top_k is None else top_k)
        self._max_top_k = int(rules["max_top_k"])
        if not 1 <= self._default_top_k <= self._max_top_k:
            raise ValueError(f"默认 top_k 必须在 1 到 {self._max_top_k} 之间")
        if retriever not in _RETRIEVER_NAMES:
            raise ValueError(f"未知检索器：{retriever}；可选 {list(RETRIEVER_CHOICES)}")
        self._retriever = _RETRIEVER_NAMES[retriever]
        self._dependencies = _dependency_sha256s()
        if self._retriever == "bm25":
            self._bm25_k1 = float(rules["bm25_k1"] if k1 is None else k1)
            self._bm25_b = float(rules["bm25_b"] if b is None else b)
            self._index: object = TimeAwareBM25Index(
                corpus, k1=self._bm25_k1, b=self._bm25_b
            )
            self._candidate_sha256 = _baseline_sha256(k1=self._bm25_k1, b=self._bm25_b)
            self._retrieval_version = "issuelens-bm25/v1"
        else:
            if k1 is not None or b is not None:
                raise ValueError("k1/b 只适用于 bm25 检索器")
            self._bm25_k1 = None
            self._bm25_b = None
            self._index = build_candidate_index(STAGE2_SPEC, corpus)
            self._candidate_sha256 = STAGE2_SPEC.candidate_sha256()
            self._retrieval_version = "issuelens-stage2-qtf_char_tb_rrf_eq/v1"
        self._retrieval_sha256 = _runtime_sha256(self._candidate_sha256, self._dependencies)
        self._low_confidence_threshold = float(LOW_CONFIDENCE_THRESHOLDS[self._retriever])
        # 默认 fail closed：直接传入内存语料或未知来源时不宣称合成夹具。
        self._data_origin = DATA_ORIGIN_UNKNOWN
        self._corpus_sha256: Optional[str] = None
        cleaned_name = "".join(
            ch for ch in str(dataset_name or "") if ord(ch) >= 32 and ch != "\x7f"
        ).strip()
        self._dataset_name = cleaned_name[:80] if cleaned_name else None
        # 语料按 (created_utc, stable id) 排序，iter_timeline 的创建时间单调不减。
        self._times: Tuple[dt.datetime, ...] = tuple(
            created for created, _record in corpus.iter_timeline()
        )
        # 仅用于候选卡片/SQLite 历史的可核对时间；检索与打分仍只读取 id/title/body。
        self._created_utc_by_id: Dict[str, str] = {
            record.id: _format_utc(created) for created, record in corpus.iter_timeline()
        }
        self._indexed_docs = _index_doc_count(self._index)

    @classmethod
    def from_corpus_path(cls, path: Path, **kwargs: Any) -> "RetrievalService":
        actual = Path(path)
        config.reject_private_path(actual)
        try:
            corpus_sha256: Optional[str] = _file_sha256(actual)
        except OSError:
            corpus_sha256 = None
        service = cls(ReplayCorpus.from_reports_jsonl(actual), **kwargs)
        service._data_origin = classify_corpus_source(actual, corpus_sha256)
        service._corpus_sha256 = corpus_sha256
        if not service._dataset_name:
            if service._data_origin == DATA_ORIGIN_SYNTHETIC:
                service._dataset_name = "合成演示夹具"
            elif service._data_origin == DATA_ORIGIN_LOCAL_REAL:
                service._dataset_name = "本地真实语料"
            else:
                service._dataset_name = actual.name[:80]
        return service

    @property
    def reports(self) -> int:
        return len(self._corpus)

    @property
    def data_origin(self) -> str:
        return self._data_origin

    @property
    def dataset_id(self) -> Optional[str]:
        """当前数据集的稳定身份；只有从文件加载并完成哈希的语料才有。"""
        return self._corpus_sha256

    def dataset_info(self) -> dict:
        """当前数据集的可展示摘要；不包含本机文件路径或工单正文。"""
        return {
            "dataset_id": self._corpus_sha256,
            "dataset_name": self._dataset_name
            or ("合成演示夹具" if self._data_origin == DATA_ORIGIN_SYNTHETIC else "当前数据集"),
            "data_origin": self._data_origin,
            "reports": len(self._corpus),
            "time_min": _format_utc(self._times[0]) if self._times else None,
            "time_max": _format_utc(self._times[-1]) if self._times else None,
            "review_binding": "dataset_id" if self._corpus_sha256 else None,
        }

    def source_metadata(self) -> dict:
        """返回 live 数据来源分级，未知/缺失来源 fail closed 为非合成。"""
        return source_metadata(self._data_origin)

    def candidate_title(self, candidate_id: object) -> Optional[str]:
        """按当前语料解析候选标题，仅用于复核历史展示，不落库、不返回正文。"""
        if not isinstance(candidate_id, str) or not candidate_id:
            return None
        try:
            record = self._corpus.query(candidate_id)
        except (KeyError, ValueError):
            return None
        return record.title[:MAX_EVIDENCE_TITLE_CHARS]

    def candidate_created_utc(self, candidate_id: object) -> Optional[str]:
        """按当前语料解析候选创建时间，仅用于复核历史核对，不写入 SQLite。"""
        if not isinstance(candidate_id, str) or not candidate_id:
            return None
        return self._created_utc_by_id.get(candidate_id)

    def _source_label(self) -> str:
        """候选来源的可展示标签：只使用数据集名称，不返回本机路径。"""
        if self._dataset_name:
            return self._dataset_name
        if self._data_origin == DATA_ORIGIN_SYNTHETIC:
            return "合成演示夹具"
        return "当前数据集"

    @property
    def retriever(self) -> str:
        return self._retriever

    @property
    def retrieval_version(self) -> str:
        return self._retrieval_version

    @property
    def retrieval_sha256(self) -> str:
        return self._retrieval_sha256

    @property
    def candidate_sha256(self) -> str:
        return self._candidate_sha256

    def retrieval_metadata(self) -> dict:
        """可写入 API/构建元数据的检索配置版本与选型证据边界。"""
        if self._retriever == "bm25":
            family = "bm25"
            params = {
                "k1": self._bm25_k1,
                "b": self._bm25_b,
                "default_top_k": self._default_top_k,
                "max_top_k": self._max_top_k,
            }
        else:
            family = STAGE2_SPEC.family
            params = copy.deepcopy(STAGE2_SPEC.params)
        return {
            "name": self._retriever,
            "version": self._retrieval_version,
            "sha256": self._retrieval_sha256,
            "candidate_sha256": self._candidate_sha256,
            "runtime_hash_schema": RUNTIME_HASH_SCHEMA,
            "dependencies": dict(self._dependencies),
            "family": family,
            "params": params,
            "low_confidence_threshold": self._low_confidence_threshold,
            "low_confidence_threshold_spec": copy.deepcopy(
                LOW_CONFIDENCE_THRESHOLD_SPECS[self._retriever]
            ),
            # 选型与报告只使用 validation 与 train rolling window；holdout 曾参与旧门禁
            # 阈值标定，存在历史污染，不作为未见测试集使用。
            "evidence_splits": ["validation", "train"],
            "holdout_used": False,
            "holdout_note": "holdout 曾用于旧门禁阈值标定，存在历史污染，未参与本次选择或报告",
        }

    def health(self) -> dict:
        return {
            "status": "ok",
            "service": SERVICE_NAME,
            "version": config.BENCHMARK_VERSION,
            "reports": len(self._corpus),
            "retriever": self._retriever,
            "retrieval_version": self._retrieval_version,
            "retrieval_config": self.retrieval_metadata(),
            **self.source_metadata(),
            "dataset": self.dataset_info(),
        }

    def readiness(self) -> dict:
        """readiness：语料非空且索引文档数与语料一致时才可接收检索。"""
        ready = len(self._corpus) > 0 and self._indexed_docs == len(self._corpus)
        return {
            "status": "ready" if ready else "not_ready",
            "ready": ready,
            "service": SERVICE_NAME,
            "version": config.BENCHMARK_VERSION,
            "retriever": self._retriever,
            "retrieval_version": self._retrieval_version,
            "retrieval_config": self.retrieval_metadata(),
            "reports": len(self._corpus),
            "indexed_docs": self._indexed_docs,
            **self.source_metadata(),
            "dataset": self.dataset_info(),
        }

    def _validate(self, query_id: object, top_k: object, include_text: object) -> tuple[str, int, bool]:
        if not isinstance(query_id, str) or not query_id.strip():
            raise ValueError("query_id 必须是非空字符串")
        k = self._default_top_k if top_k is None else top_k
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= self._max_top_k:
            raise ValueError(f"top_k 必须是 1 到 {self._max_top_k} 的整数")
        if not isinstance(include_text, bool):
            raise ValueError("include_text 必须是布尔值")
        return query_id.strip(), k, include_text

    def _validate_search(
        self,
        title: object,
        body: object,
        cutoff: object,
        top_k: object,
        include_evidence: object,
    ) -> tuple[str, str, dt.datetime, int, bool]:
        if not isinstance(title, str):
            raise ValueError("title 必须是字符串")
        if not title.strip():
            raise ValueError("title 不能为空")
        if len(title) > MAX_TITLE_CHARS:
            raise ValueError(f"title 不能超过 {MAX_TITLE_CHARS} 个字符")
        if not isinstance(body, str):
            raise ValueError("body 必须是字符串")
        if len(body) > MAX_BODY_CHARS:
            raise ValueError(f"body 不能超过 {MAX_BODY_CHARS} 个字符")
        cutoff_dt = _parse_cutoff(cutoff)
        k = self._default_top_k if top_k is None else top_k
        if isinstance(k, bool) or not isinstance(k, int) or not 1 <= k <= self._max_top_k:
            raise ValueError(f"top_k 必须是 1 到 {self._max_top_k} 的整数")
        if not isinstance(include_evidence, bool):
            raise ValueError("include_evidence 必须是布尔值")
        return title, body, cutoff_dt, k, include_evidence

    def query(
        self,
        query_id: str,
        *,
        top_k: Optional[int] = None,
        include_text: bool = True,
    ) -> dict:
        """返回查询时刻可见历史中的排序候选；未知 ID 抛 KeyError。"""
        qid, k, with_text = self._validate(query_id, top_k, include_text)
        meta = self._corpus.query_meta(qid)
        hits = self._index.search(qid, top_k=k)  # type: ignore[attr-defined]
        results = []
        for rank, hit in enumerate(hits, start=1):
            item: Dict[str, Any] = {"rank": rank, "id": hit.id, "score": round(hit.score, 6)}
            if with_text:
                record = self._corpus.query(hit.id)
                item["title"] = record.title
                item["body"] = record.body
            results.append(item)
        return {
            "query_id": qid,
            "created_utc": meta["created_utc"],
            "candidate_count": meta["candidate_count"],
            "total_reports": meta["total_reports"],
            "top_k": k,
            "retriever": self._retriever,
            "retrieval_version": self._retrieval_version,
            "retrieval_sha256": self._retrieval_sha256,
            "candidate_sha256": self._candidate_sha256,
            "results": results,
        }

    def search(
        self,
        title: str,
        body: str = "",
        *,
        cutoff: str,
        top_k: Optional[int] = None,
        include_evidence: bool = False,
    ) -> dict:
        """对新工单文本在 ``cutoff`` 严格之前的历史中检索。

        ``cutoff`` 是显式 ISO 8601 UTC 时间；创建时间等于或晚于 ``cutoff`` 的语料记录
        不会成为候选，因此不存在同刻、未来或查询自身泄漏。空结果与低置信用 ``status``
        字段区分，排序本身不做阈值过滤。
        """
        title_text, body_text, cutoff_dt, k, with_evidence = self._validate_search(
            title, body, cutoff, top_k, include_evidence
        )
        visible = bisect.bisect_left(self._times, cutoff_dt)
        if visible <= 0:
            hits = []
            empty_reason: Optional[str] = "no_candidates_before_cutoff"
        else:
            proxy = _SingleQueryCorpus(ReplayRecord(id="__search__", title=title_text, body=body_text), visible)
            bound = _bind_index(self._index, proxy)
            hits = bound.search("__search__", top_k=k)  # type: ignore[attr-defined]
            empty_reason = None if hits else "no_matching_terms"

        results = []
        for rank, hit in enumerate(hits, start=1):
            item: Dict[str, Any] = {"rank": rank, "id": hit.id, "score": round(hit.score, 6)}
            if with_evidence:
                item["evidence"] = _make_evidence(
                    self._corpus.query(hit.id),
                    created_utc=self._created_utc_by_id[hit.id],
                    source=self._source_label(),
                )
            results.append(item)

        if not hits:
            status, low_confidence = "empty", False
        elif hits[0].score < self._low_confidence_threshold:
            status, low_confidence = "low_confidence", True
        else:
            status, low_confidence = "ok", False
        return {
            "status": status,
            "low_confidence": low_confidence,
            "empty_reason": empty_reason,
            "retriever": self._retriever,
            "retrieval_version": self._retrieval_version,
            "retrieval_sha256": self._retrieval_sha256,
            "candidate_sha256": self._candidate_sha256,
            "cutoff_utc": _format_utc(cutoff_dt),
            "candidate_count": visible,
            "top_k": k,
            "results": results,
        }


class QueryRequestHandler(BaseHTTPRequestHandler):
    server_version = "IssueLensQuery/" + config.BENCHMARK_VERSION
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """静默默认日志，避免在 CLI 标准输出中混入非 JSON 行。"""

    @staticmethod
    def _log_route(path: str) -> str:
        """访问日志只记录固定路由模板，避免回放 ID 与未知路径进入日志。"""
        if path in (
            "/health",
            "/ready",
            "/search",
            "/query",
            "/",
            REVIEW_PATH,
            DATASETS_PATH,
            DATASET_PATH,
            DATASET_SELECT_PATH,
        ):
            return path
        if path.startswith("/query/"):
            return "/query/<query_id>"
        if path in webapp.STATIC_ROUTE_PATHS:
            return "<static>"
        return "<unknown>"

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        """只向可选访问日志回调发送方法、路由模板与状态码，不记录正文/标题/标签。"""
        callback = getattr(self.server, "access_log", None)
        if callback is None:
            return
        path = urllib.parse.urlsplit(getattr(self, "path", "")).path
        try:
            callback({
                "event": "http_request",
                "method": getattr(self, "command", None),
                "path": self._log_route(path),
                "status": int(code) if str(code).isdigit() else code,
            })
        except Exception:  # 日志回调失败不能影响请求响应
            pass

    @property
    def service(self) -> RetrievalService:
        return self.server.query_service  # type: ignore[attr-defined]

    def _send_json(self, status: int, payload: dict, headers: Optional[dict] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, code: str, detail: str, headers: Optional[dict] = None) -> None:
        self._send_json(status, {"error": code, "detail": detail}, headers)

    def _send_static(self, relative: str, content_type: str) -> None:
        """只按 webapp 固定白名单读取静态文件，不接受请求路径拼接。"""
        root = getattr(self.server, "static_root", None)
        if root is None:
            root = webapp.web_root()
        path = Path(root) / relative
        try:
            body = path.read_bytes()
        except OSError:
            self._error(404, "not_found", "未找到该静态资源")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'",
        )
        # TODO(server-header): 以上含 frame-ancestors/X-Frame-Options 的响应头只在本机
        # 或自托管服务生效；GitHub Pages 静态托管无法设置自定义响应头。未来自托管
        # 部署必须在服务器/反向代理层配置同等响应头，再对外宣称防嵌入生效。
        self.end_headers()
        self.wfile.write(body)

    def _handle_get_static(self, path: str, query: str) -> bool:
        """返回 True 表示已处理；未命中白名单时返回 False 交给 API 路由。"""
        relative = webapp.ROUTE_TO_FILE.get(path)
        if relative is None:
            return False
        if query:
            params = urllib.parse.parse_qs(query, keep_blank_values=True)
            allowed_mode = (
                path == "/"
                and set(params) == {"mode"}
                and len(params.get("mode", ())) == 1
                and params["mode"][0] in ("static", "live")
            )
            if not allowed_mode:
                self._error(400, "invalid_request", "静态资源不接受该查询参数")
                return True
        self._send_static(relative, webapp.CONTENT_TYPES[relative])
        return True

    @staticmethod
    def _single_param(params: Dict[str, list], name: str) -> Optional[str]:
        values = params.get(name)
        if not values:
            return None
        return values[-1]

    def _discard_request_body(self, cap: int = MAX_REQUEST_BYTES + 64 * 1024) -> None:
        """在提前返回错误前有限读取并丢弃请求体，避免客户端未发完即被 RST 收不到响应。"""
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except ValueError:
            length = 0
        remaining = min(length, cap)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _read_json_object(self, max_bytes: int = MAX_REQUEST_BYTES) -> Optional[dict]:
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else -1
        except ValueError:
            length = -1
        if length < 0:
            self._error(400, "invalid_request", "缺少合法的 Content-Length")
            return None
        if length > max_bytes:
            self._discard_request_body()
            self._error(413, "payload_too_large", f"请求体不能超过 {max_bytes} 字节")
            return None
        body = self.rfile.read(length)
        try:
            payload = (
                json.loads(body.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
                if body
                else None
            )
        except _DuplicateKeyError as exc:
            self._error(400, "invalid_request", f"JSON 对象包含重复键：{exc}")
            return None
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._error(400, "invalid_request", "请求体不是合法 UTF-8 JSON")
            return None
        if not isinstance(payload, dict):
            self._error(400, "invalid_request", "请求体必须是 JSON 对象")
            return None
        return payload

    def _execute_query(self, query_id: object, top_k: object, include_text: object) -> None:
        try:
            payload = self.service.query(query_id, top_k=top_k, include_text=include_text)
        except KeyError:
            self._error(404, "query_not_found", "query_id 不在可用语料中")
        except ValueError as exc:
            self._error(400, "invalid_request", str(exc))
        else:
            self._send_json(200, payload)

    def _handle_get_query(self, query_id: str, top_k_param: Optional[str], text_param: Optional[str]) -> None:
        top_k: Optional[int] = None
        if top_k_param is not None:
            try:
                top_k = int(top_k_param)
            except (TypeError, ValueError):
                self._error(400, "invalid_request", "top_k 必须是整数")
                return
        include_text = True
        if text_param is not None:
            lowered = text_param.strip().lower()
            if lowered in ("0", "false", "no"):
                include_text = False
            elif lowered in ("1", "true", "yes"):
                include_text = True
            else:
                self._error(400, "invalid_request", "text 只能是 true/false 或 1/0")
                return
        self._execute_query(query_id, top_k, include_text)

    def _handle_search(self, payload: dict) -> None:
        allowed = {"title", "body", "cutoff", "top_k", "include_evidence"}
        unknown = set(payload) - allowed
        if unknown:
            self._error(400, "invalid_request", f"未知字段：{sorted(unknown)}")
            return
        if "title" not in payload:
            self._error(400, "invalid_request", "title 必填")
            return
        if "body" in payload and not isinstance(payload["body"], str):
            self._error(400, "invalid_request", "body 必须是字符串")
            return
        if "top_k" in payload:
            top_k = payload["top_k"]
            if isinstance(top_k, bool) or not isinstance(top_k, int):
                self._error(400, "invalid_request", "top_k 必须是整数")
                return
        else:
            top_k = None
        if "include_evidence" in payload:
            include_evidence = payload["include_evidence"]
            if not isinstance(include_evidence, bool):
                self._error(400, "invalid_request", "include_evidence 必须是布尔值")
                return
        else:
            include_evidence = False
        try:
            # 数据集切换与检索/登记互斥：避免旧数据集的结果被登记到新数据集的复核历史中。
            with self.server.dataset_lock:  # type: ignore[attr-defined]
                result = self.service.search(
                    payload["title"],
                    payload.get("body", ""),
                    cutoff=payload.get("cutoff"),
                    top_k=top_k,
                    include_evidence=include_evidence,
                )
                history = self._review_history()
                if history is not None and include_evidence and result["status"] == "ok":
                    result["review_id"] = history.register_search(result)
        except ValueError as exc:
            self._error(400, "invalid_request", str(exc))
        else:
            self._send_json(200, result)

    def _local_request_allowed(self) -> bool:
        """本机工作台写操作/数据集管理：仅回环 Host 且同源 Origin（或无 Origin）。"""
        if getattr(self.server, "review_history", None) is None:
            return False
        port = self.server.server_address[1]
        hosts = {"localhost", "127.0.0.1"}
        authorities = {f"{host}:{port}" for host in hosts}
        if port == 80:
            authorities |= hosts
        host = self.headers.get("Host", "")
        return host in authorities and self.headers.get("Origin") in (None, f"http://{host}")

    def _review_history(self) -> Optional[workbench_reviews.ReviewHistory]:
        history = self.server.review_history  # type: ignore[attr-defined]
        if history is None or not self._local_request_allowed():
            return None
        return history

    def _build_local_service(self, path: Path, dataset_name: str) -> RetrievalService:
        options = dict(self.server.service_options)  # type: ignore[attr-defined]
        options["dataset_name"] = dataset_name
        return RetrievalService.from_corpus_path(path, **options)

    def _activate_local_service(self, new_service: RetrievalService) -> workbench_reviews.ReviewHistory:
        review_path = getattr(self.server, "review_path", None)
        dataset_id = new_service.dataset_id
        if review_path is None or not dataset_id:
            raise ValueError("本机数据集缺少复核绑定信息。")
        info = new_service.dataset_info()
        new_history = workbench_reviews.ReviewHistory(
            review_path,
            dataset_id,
            dataset_name=info["dataset_name"],
            data_origin=new_service.data_origin,
        )
        with self.server.dataset_lock:  # type: ignore[attr-defined]
            self.server.query_service = new_service  # type: ignore[attr-defined]
            self.server.review_history = new_history  # type: ignore[attr-defined]
        return new_history

    def _handle_datasets_list(self, query: str = "") -> None:
        if not self._local_request_allowed():
            self._error(404, "not_found", "此来源未启用本机数据集管理。")
            return
        if query:
            self._error(400, "invalid_request", "本机数据集列表不接受查询参数。")
            return
        saved = local_datasets.list_datasets(self.server.datasets_dir)  # type: ignore[attr-defined]
        initial = getattr(self.server, "initial_dataset_info", None)
        self._send_json(
            200,
            {
                "current": self.service.dataset_info(),
                "initial": initial,
                "saved": saved,
            },
        )

    def _handle_dataset_import(self) -> None:
        if not self._local_request_allowed():
            self._discard_request_body()
            self._error(404, "not_found", "此来源未启用本机数据集导入。")
            return
        if self.headers.get_content_type() != "application/json":
            self._discard_request_body()
            self._error(415, "invalid_request", "数据集导入需要 JSON 请求体。")
            return
        payload = self._read_json_object(MAX_DATASET_REQUEST_BYTES)
        if payload is None:
            return
        if set(payload) != {"filename", "content"}:
            self._error(400, "invalid_dataset", "导入请求需要 filename 和 content 两个字段。")
            return
        try:
            parsed = local_datasets.parse_dataset(payload.get("content"), payload.get("filename"))
            tickets, meta = local_datasets.store_dataset(parsed, self.server.datasets_dir)  # type: ignore[attr-defined]
            new_service = self._build_local_service(tickets, meta["dataset_name"])
            self._activate_local_service(new_service)
        except local_datasets.DatasetImportError as exc:
            self._error(400, "invalid_dataset", str(exc))
            return
        except local_datasets.DatasetStoreError as exc:
            self._error(503, "dataset_unavailable", str(exc))
            return
        except (OSError, ValueError, sqlite3.Error):
            self._error(503, "dataset_unavailable", "本机数据集暂不可用，请稍后重试。")
            return
        self._send_json(201, {"dataset": new_service.dataset_info(), "local_reviews": True})

    def _handle_dataset_select(self) -> None:
        if not self._local_request_allowed():
            self._discard_request_body()
            self._error(404, "not_found", "此来源未启用本机数据集切换。")
            return
        if self.headers.get_content_type() != "application/json":
            self._discard_request_body()
            self._error(415, "invalid_request", "数据集切换需要 JSON 请求体。")
            return
        payload = self._read_json_object()
        if payload is None:
            return
        if set(payload) != {"dataset_id"}:
            self._error(400, "invalid_dataset", "切换请求需要 dataset_id 字段。")
            return
        dataset_id = payload.get("dataset_id")
        if not isinstance(dataset_id, str) or not re.fullmatch(r"[0-9a-f]{64}", dataset_id):
            self._error(400, "invalid_dataset", "数据集 ID 格式非法。")
            return
        try:
            with self.server.dataset_lock:  # type: ignore[attr-defined]
                current_id = self.service.dataset_id
            if current_id == dataset_id:
                self._send_json(200, {"dataset": self.service.dataset_info(), "local_reviews": True})
                return
            initial = getattr(self.server, "initial_dataset", None)
            if initial and initial.get("dataset_id") == dataset_id:
                path = initial.get("path")
                name = initial.get("dataset_name") or "初始数据集"
                if path is None:
                    raise local_datasets.DatasetImportError("初始数据集没有可重新载入的本机文件。")
            else:
                path, meta = local_datasets.load_dataset(dataset_id, self.server.datasets_dir)  # type: ignore[attr-defined]
                name = meta["dataset_name"]
            new_service = self._build_local_service(Path(path), name)
            self._activate_local_service(new_service)
        except local_datasets.DatasetImportError as exc:
            status, code = (404, "dataset_not_found") if "未找到" in str(exc) else (400, "invalid_dataset")
            self._error(status, code, str(exc))
            return
        except local_datasets.DatasetStoreError as exc:
            self._error(503, "dataset_unavailable", str(exc))
            return
        except (OSError, ValueError, sqlite3.Error):
            self._error(503, "dataset_unavailable", "本机数据集暂不可用，请稍后重试。")
            return
        self._send_json(200, {"dataset": new_service.dataset_info(), "local_reviews": True})

    def _handle_reviews(self, query: str = "") -> None:
        with self.server.dataset_lock:  # type: ignore[attr-defined]
            history = self._review_history()
            service = self.service
        if history is None:
            self._discard_request_body()
            self._error(404, "not_found", "此来源未启用本机复核历史。")
            return
        if query:
            self._error(400, "invalid_request", "本机复核不接受查询参数。")
            return
        try:
            if self.command == "GET":
                reviews = history.recent()
                for review in reviews:
                    decisions = review.get("decisions")
                    if not isinstance(decisions, list):
                        continue
                    for decision in decisions:
                        if not isinstance(decision, dict):
                            continue
                        title = service.candidate_title(decision.get("candidate_id"))
                        if title is not None:
                            decision["candidate_title"] = title
                        created_utc = service.candidate_created_utc(decision.get("candidate_id"))
                        if created_utc is not None:
                            decision["candidate_created_utc"] = created_utc
                self._send_json(200, {"reviews": reviews})
                return
            if self.headers.get_content_type() != "application/json":
                self._discard_request_body()
                self._error(415, "invalid_request", "复核提交需要 JSON 请求体。")
                return
            payload = self._read_json_object()
            if payload is None:
                return
            record, created = history.save(payload)
        except workbench_reviews.ReviewRequestError as exc:
            self._error(400, "invalid_request", str(exc))
        except workbench_reviews.ReviewExpired:
            self._error(409, "review_expired", "本轮候选已失效，请重新查找。")
        except workbench_reviews.ReviewConflict:
            self._error(409, "review_conflict", "本轮已有不同的判定，请查看历史。")
        except (sqlite3.Error, OSError, json.JSONDecodeError):
            self._error(503, "review_unavailable", "本机复核历史暂不可用，请检查应用数据目录。")
        else:
            self._send_json(201 if created else 200, {"review": record})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if self._handle_get_static(path, parsed.query):
            return
        if path == "/health":
            if parsed.query:
                self._error(400, "invalid_request", "GET /health 不接受查询参数")
                return
            payload = self.service.health()
            if self._review_history() is not None:
                payload["local_reviews"] = True
            self._send_json(200, payload)
            return
        if path == "/ready":
            if parsed.query:
                self._error(400, "invalid_request", "GET /ready 不接受查询参数")
                return
            payload = self.service.readiness()
            if self._review_history() is not None:
                payload["local_reviews"] = True
            self._send_json(200 if payload["ready"] else 503, payload)
            return
        if path == REVIEW_PATH:
            self._handle_reviews(parsed.query)
            return
        if path == DATASETS_PATH:
            self._handle_datasets_list(parsed.query)
            return
        if path in (DATASET_PATH, DATASET_SELECT_PATH):
            self._error(405, "method_not_allowed", "只支持 POST 导入或切换本机数据集", {"Allow": "POST"})
            return
        if path == "/search":
            self._error(405, "method_not_allowed", "只支持 POST /search", {"Allow": "POST"})
            return
        if path == "/query":
            self._error(405, "method_not_allowed", "只支持 POST /query", {"Allow": "POST"})
            return
        if path.startswith("/query/"):
            raw_id = urllib.parse.unquote(path[len("/query/"):])
            if not raw_id or "/" in raw_id:
                self._error(404, "not_found", "未找到该查询路径")
                return
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            unknown_params = set(params) - {"top_k", "text"}
            if unknown_params:
                self._error(
                    400,
                    "invalid_request",
                    f"未知查询参数：{sorted(unknown_params)}",
                )
                return
            for name in ("top_k", "text"):
                if len(params.get(name, [])) > 1:
                    self._error(400, "invalid_request", f"参数 {name} 只能出现一次")
                    return
            self._handle_get_query(
                raw_id,
                self._single_param(params, "top_k"),
                self._single_param(params, "text"),
            )
            return
        self._error(404, "not_found", "支持 GET /、静态资源、GET /health、GET /ready 与 GET /query/<query_id>")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if parsed.query:
            self._discard_request_body()
            self._error(400, "invalid_request", "POST 请求不接受查询参数")
            return
        if path in webapp.STATIC_ROUTE_PATHS:
            self._discard_request_body()
            self._error(405, "method_not_allowed", "静态页面与静态资源只支持 GET", {"Allow": "GET"})
            return
        if path == "/health":
            self._discard_request_body()
            self._error(405, "method_not_allowed", "只支持 GET /health", {"Allow": "GET"})
            return
        if path == "/ready":
            self._discard_request_body()
            self._error(405, "method_not_allowed", "只支持 GET /ready", {"Allow": "GET"})
            return
        if path == "/search":
            payload = self._read_json_object()
            if payload is None:
                return
            self._handle_search(payload)
            return
        if path == REVIEW_PATH:
            self._handle_reviews()
            return
        if path == DATASET_PATH:
            self._handle_dataset_import()
            return
        if path == DATASET_SELECT_PATH:
            self._handle_dataset_select()
            return
        if path == "/query":
            payload = self._read_json_object()
            if payload is None:
                return
            unknown = set(payload) - {"query_id", "top_k", "include_text"}
            if unknown:
                self._error(400, "invalid_request", f"未知字段：{sorted(unknown)}")
                return
            top_k = payload.get("top_k")
            if top_k is not None and (isinstance(top_k, bool) or not isinstance(top_k, int)):
                self._error(400, "invalid_request", "top_k 必须是整数")
                return
            include_text = payload.get("include_text", True)
            if not isinstance(include_text, bool):
                self._error(400, "invalid_request", "include_text 必须是布尔值")
                return
            self._execute_query(payload.get("query_id"), top_k, include_text)
            return
        if path.startswith("/query/"):
            self._discard_request_body()
            self._error(405, "method_not_allowed", "只支持 GET /query/<query_id>", {"Allow": "GET"})
            return
        self._discard_request_body()
        self._error(404, "not_found", "支持 POST /query 与 POST /search")

    def _method_not_allowed(self) -> None:
        self._discard_request_body()
        self._error(405, "method_not_allowed", "仅支持 GET 与 POST", {"Allow": "GET, POST"})

    do_PUT = _method_not_allowed  # noqa: N815
    do_DELETE = _method_not_allowed  # noqa: N815
    do_PATCH = _method_not_allowed  # noqa: N815
    do_OPTIONS = _method_not_allowed  # noqa: N815


def create_server(
    *,
    corpus: Optional[ReplayCorpus] = None,
    corpus_path: Optional[Path] = None,
    service: Optional[RetrievalService] = None,
    host: str = "127.0.0.1",
    port: int = 0,
    top_k: Optional[int] = None,
    retriever: str = DEFAULT_RETRIEVER,
    k1: Optional[float] = None,
    b: Optional[float] = None,
    access_log: Optional[Callable[[dict], None]] = None,
    static_root: Optional[Path] = None,
    review_path: Optional[Path] = None,
    dataset_name: Optional[str] = None,
    local_datasets_dir: Optional[Path] = None,
) -> ThreadingHTTPServer:
    """创建检索 HTTP 服务；``port=0`` 时由系统选择空闲端口。

    默认只绑定 ``127.0.0.1``。服务无鉴权、无 TLS，不应暴露到公网或不可信网络。
    ``access_log`` 若提供，仅接收方法/路径/状态码，不接收请求正文或标签。
    ``review_path`` 启用本机复核历史与数据集导入时，仍只允许回环地址；公开静态
    发布包不受影响，始终只包含 canonical 合成示例。
    """
    initial_path: Optional[Path] = None
    if service is None:
        if corpus is None:
            initial_path = Path(corpus_path) if corpus_path is not None else default_corpus_path()
            service = RetrievalService.from_corpus_path(
                initial_path,
                top_k=top_k,
                retriever=retriever,
                k1=k1,
                b=b,
                dataset_name=dataset_name,
            )
        else:
            service = RetrievalService(
                corpus,
                top_k=top_k,
                retriever=retriever,
                k1=k1,
                b=b,
                dataset_name=dataset_name,
            )
    review_history = None
    resolved_review_path: Optional[Path] = None
    resolved_datasets_dir: Optional[Path] = None
    initial_dataset: Optional[dict] = None
    initial_dataset_info: Optional[dict] = None
    if review_path is not None:
        if host != "127.0.0.1":
            raise ValueError("本机复核历史仅支持 127.0.0.1。")
        if service.dataset_id is None or service.data_origin not in (
            DATA_ORIGIN_SYNTHETIC,
            DATA_ORIGIN_CUSTOM,
            DATA_ORIGIN_LOCAL_REAL,
        ):
            raise ValueError("本机复核历史需要可识别的数据集（合成夹具或本机工单文件）。")
        resolved_review_path = Path(review_path).absolute()
        resolved_datasets_dir = (
            Path(local_datasets_dir).absolute()
            if local_datasets_dir is not None
            else resolved_review_path.parent / "datasets"
        )
        initial_dataset_info = service.dataset_info()
        if initial_path is not None:
            initial_dataset = {
                "path": initial_path,
                "dataset_name": initial_dataset_info["dataset_name"],
                "dataset_id": initial_dataset_info["dataset_id"],
            }
        review_history = workbench_reviews.ReviewHistory(
            resolved_review_path,
            service.dataset_id,
            dataset_name=initial_dataset_info["dataset_name"],
            data_origin=service.data_origin,
        )
    server = ThreadingHTTPServer((host, int(port)), QueryRequestHandler)
    server.daemon_threads = True
    server.query_service = service  # type: ignore[attr-defined]
    server.access_log = access_log  # type: ignore[attr-defined]
    server.review_history = review_history  # type: ignore[attr-defined]
    server.review_path = resolved_review_path  # type: ignore[attr-defined]
    server.datasets_dir = resolved_datasets_dir  # type: ignore[attr-defined]
    server.initial_dataset = initial_dataset  # type: ignore[attr-defined]
    server.initial_dataset_info = initial_dataset_info  # type: ignore[attr-defined]
    server.dataset_lock = threading.Lock()  # type: ignore[attr-defined]
    server.service_options = {  # type: ignore[attr-defined]
        "top_k": service._default_top_k,
        "retriever": "bm25" if service.retriever == "bm25" else "stage2",
        "k1": service._bm25_k1,
        "b": service._bm25_b,
    }
    server.static_root = Path(static_root) if static_root is not None else webapp.web_root()  # type: ignore[attr-defined]
    return server


def _percentile(ordered: Sequence[float], percentile: float) -> float:
    """nearest-rank 百分位（``ordered`` 已升序），结果确定且不依赖第三方库。"""
    if not ordered:
        return 0.0
    if percentile <= 0:
        return float(ordered[0])
    if percentile >= 100:
        return float(ordered[-1])
    rank = math.ceil(percentile / 100.0 * len(ordered))
    return float(ordered[max(0, min(len(ordered) - 1, rank - 1))])


def _memory_snapshot() -> Optional[dict]:
    """读取当前进程内存（MB）；仅用标准库，失败时返回 None。"""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.windll.psapi
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_ProcessMemoryCounters),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            ok = psapi.GetProcessMemoryInfo(
                kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
            )
            if not ok:
                return None
            return {
                "rss_mb": round(counters.WorkingSetSize / 1048576.0, 2),
                "peak_rss_mb": round(counters.PeakWorkingSetSize / 1048576.0, 2),
                "method": "windows_psapi_working_set",
            }
        values: Dict[str, Any] = {}
        with open("/proc/self/status", "r", encoding="ascii", errors="ignore") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    values["rss_mb"] = round(int(line.split()[1]) / 1024.0, 2)
                elif line.startswith("VmHWM:"):
                    values["peak_rss_mb"] = round(int(line.split()[1]) / 1024.0, 2)
        if "rss_mb" in values:
            values["method"] = "linux_proc_status"
            return values
    except Exception:
        pass
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF)
        rss_mb = (
            usage.ru_maxrss / (1024.0 * 1024.0)
            if sys.platform == "darwin"
            else usage.ru_maxrss / 1024.0
        )
        return {
            "rss_mb": round(rss_mb, 2),
            "peak_rss_mb": round(rss_mb, 2),
            "method": "resource_ru_maxrss",
        }
    except Exception:
        return None


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_local_real_corpus_path(path: Path) -> bool:
    """按数据目录/文件名识别本地 processed 真实语料，不读取其内容。"""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    return resolved.name == "reports.jsonl" and resolved.parent.name == "processed"


def classify_corpus_source(
    corpus_path: Optional[Path],
    corpus_sha256: Optional[str] = None,
) -> str:
    """对 live 语料做来源分级；只有 canonical 合成夹具哈希才视为合成。

    其余文件按路径分为本地真实语料（data/processed/reports.jsonl）或自定义语料；
    读不到文件/哈希或没有路径时返回 unknown，供 UI 与发布构建 fail closed。
    """
    if corpus_path is None:
        return DATA_ORIGIN_UNKNOWN
    path = Path(corpus_path)
    # 本地 processed 真实语料按路径直接判定为非合成，避免为来源分级再次整文件
    # 读取/哈希本地真实数据；即使内容碰巧与 canonical 相同也保持 fail closed。
    if _is_local_real_corpus_path(path) and path.is_file():
        return DATA_ORIGIN_LOCAL_REAL
    if corpus_sha256 is None:
        try:
            corpus_sha256 = _file_sha256(path)
        except OSError:
            return DATA_ORIGIN_UNKNOWN
    if corpus_sha256 == CANONICAL_SYNTHETIC_CORPUS_SHA256:
        return DATA_ORIGIN_SYNTHETIC
    return DATA_ORIGIN_CUSTOM


def source_metadata(data_origin: Optional[str]) -> dict:
    origin = data_origin if data_origin in DATA_ORIGINS else DATA_ORIGIN_UNKNOWN
    synthetic = origin == DATA_ORIGIN_SYNTHETIC
    return {
        "data_origin": origin,
        "synthetic": synthetic,
        "public_demo_eligible": synthetic,
    }


def _detect_data_scope(corpus_sha256: Optional[str]) -> str:
    if corpus_sha256 is None:
        return "in_memory_corpus"
    if corpus_sha256 == CANONICAL_SYNTHETIC_CORPUS_SHA256:
        return "synthetic_fixture"
    return "local_snapshot_or_custom"


def run_api_benchmark(
    *,
    corpus_path: Optional[Path] = None,
    corpus: Optional[ReplayCorpus] = None,
    service: Optional[RetrievalService] = None,
    retriever: str = DEFAULT_RETRIEVER,
    mode: str = "search",
    requests_count: int = 100,
    warmup: int = 10,
    concurrency: int = 1,
    top_k: int = 5,
    include_evidence: bool = False,
) -> dict:
    """在本地回环 HTTP 服务上测量端到端延迟分位、吞吐与进程内存，不写死硬件指标。

    固定从语料按等距采样生成请求序列并循环复用；结果不含工单正文、标签或敏感本地路径。
    延迟包含连接建立、请求发送与完整响应读取；吞吐为全部实测请求完成的总速率。
    """
    if mode not in ("search", "query", "mixed"):
        raise ValueError("mode 必须是 search、query 或 mixed")
    if not isinstance(requests_count, int) or isinstance(requests_count, bool) or requests_count < 1:
        raise ValueError("requests 必须是正整数")
    if not isinstance(warmup, int) or isinstance(warmup, bool) or warmup < 0:
        raise ValueError("warmup 必须是非负整数")
    if not isinstance(concurrency, int) or isinstance(concurrency, bool) or concurrency < 1:
        raise ValueError("concurrency 必须是正整数")
    rules = config.RETRIEVAL_RULES
    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= int(rules["max_top_k"]):
        raise ValueError(f"top_k 必须是 1 到 {int(rules['max_top_k'])} 的整数")
    if not isinstance(include_evidence, bool):
        raise ValueError("include_evidence 必须是布尔值")

    measured_at_utc = _format_utc(dt.datetime.now(dt.timezone.utc))
    startup_t0 = time.perf_counter()
    memory_before = _memory_snapshot()
    corpus_sha256: Optional[str] = None
    corpus_load_seconds: Optional[float] = None
    index_build_seconds: Optional[float] = None
    if service is None:
        if corpus is None:
            path = Path(corpus_path) if corpus_path is not None else default_corpus_path()
            config.reject_private_path(path)
            corpus_sha256 = _file_sha256(path)
            load_t0 = time.perf_counter()
            corpus = ReplayCorpus.from_reports_jsonl(path)
            corpus_load_seconds = round(time.perf_counter() - load_t0, 6)
        build_t0 = time.perf_counter()
        service = RetrievalService(corpus, retriever=retriever)
        index_build_seconds = round(time.perf_counter() - build_t0, 6)
    elif corpus_path is not None:
        path = Path(corpus_path)
        config.reject_private_path(path)
        corpus_sha256 = _file_sha256(path)
    memory_after_build = _memory_snapshot()
    timeline = list(service._corpus.iter_timeline())  # noqa: SLF001 - 同模块内构造可复跑负载
    if not timeline:
        raise ValueError("语料为空，无法生成基准请求")

    sample_count = min(64, len(timeline))
    sampled = [timeline[(i * len(timeline)) // sample_count] for i in range(sample_count)]
    payloads: List[Tuple[str, bytes]] = []
    for index, (created, record) in enumerate(sampled):
        use_search = mode == "search" or (mode == "mixed" and index % 2 == 0)
        if use_search:
            # 基准负载遵守 API 文本上限，避免长工单被 400 拒绝而测不到服务端延迟。
            payload = {
                "title": (record.title or "").strip()[:MAX_TITLE_CHARS] or "benchmark query",
                "body": (record.body or "")[:MAX_BODY_CHARS],
                "cutoff": _format_utc(created),
                "top_k": top_k,
                "include_evidence": include_evidence,
            }
            payloads.append(("/search", json.dumps(payload, ensure_ascii=False).encode("utf-8")))
        else:
            payload = {"query_id": record.id, "top_k": top_k, "include_text": False}
            payloads.append(("/query", json.dumps(payload, ensure_ascii=False).encode("utf-8")))

    import http.client
    from concurrent.futures import ThreadPoolExecutor

    server = create_server(service=service, host="127.0.0.1", port=0)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    startup_seconds = round(time.perf_counter() - startup_t0, 6)

    def _post(path: str, body: bytes) -> float:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
        try:
            started = time.perf_counter()
            connection.request("POST", path, body=body, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            raw = response.read()
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            if response.status != 200:
                detail = raw.decode("utf-8", errors="replace")[:200]
                raise ValueError(f"基准请求失败：status={response.status} detail={detail}")
            return elapsed_ms
        finally:
            connection.close()

    try:
        for i in range(warmup):
            path, body = payloads[i % len(payloads)]
            _post(path, body)
        latencies: List[float] = []
        wall_start = time.perf_counter()
        if concurrency == 1:
            for i in range(requests_count):
                path, body = payloads[i % len(payloads)]
                latencies.append(_post(path, body))
        else:
            def _task(index: int) -> float:
                path, body = payloads[index % len(payloads)]
                return _post(path, body)

            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                latencies = list(pool.map(_task, range(requests_count)))
        wall_seconds = time.perf_counter() - wall_start
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)

    memory_after = _memory_snapshot()
    build_delta = None
    if (
        memory_before is not None
        and memory_after_build is not None
        and "rss_mb" in memory_before
        and "rss_mb" in memory_after_build
    ):
        build_delta = round(memory_after_build["rss_mb"] - memory_before["rss_mb"], 2)
    ordered = sorted(latencies)
    return {
        "schema": "issuelens-api-bench/v1",
        "measured_at_utc": measured_at_utc,
        "mode": mode,
        "retriever": service.retriever,
        "retrieval_version": service.retrieval_version,
        "retrieval_sha256": service.retrieval_sha256,
        "candidate_sha256": service.candidate_sha256,
        "corpus_sha256": corpus_sha256,
        "qrels_sha256": None,
        "qrels_used": False,
        "holdout_used": False,
        "data_scope": _detect_data_scope(corpus_sha256),
        "corpus_reports": service.reports,
        "config": service.retrieval_metadata(),
        "requests": requests_count,
        "warmup": warmup,
        "concurrency": concurrency,
        "top_k": top_k,
        "include_evidence": include_evidence if mode in ("search", "mixed") else False,
        "corpus_load_seconds": corpus_load_seconds,
        "index_build_seconds": index_build_seconds,
        "startup_seconds": startup_seconds,
        "wall_seconds": round(wall_seconds, 6),
        "throughput_rps": round(requests_count / wall_seconds, 3) if wall_seconds > 0 else 0.0,
        "latency_ms": {
            "min": round(ordered[0], 3),
            "mean": round(sum(ordered) / len(ordered), 3),
            "p50": round(_percentile(ordered, 50), 3),
            "p95": round(_percentile(ordered, 95), 3),
            "p99": round(_percentile(ordered, 99), 3),
            "max": round(ordered[-1], 3),
        },
        "percentile_method": "nearest-rank",
        "memory": {
            "before_index_build": memory_before,
            "after_index_build": memory_after_build,
            "after_requests": memory_after,
            "index_build_rss_delta_mb": build_delta,
            "note": "内存为当前服务进程快照；服务若由调用方传入，before/after_index_build 不包含重新建索引。",
        },
        "errors": 0,
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
        },
        "note": "本地回环端到端 HTTP 测量（含连接建立与响应读取）；数值随本机硬件、语料与并发设置变化，不预设固定指标。",
    }
