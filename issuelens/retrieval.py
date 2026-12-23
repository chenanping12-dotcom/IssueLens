"""确定性 BM25 检索基线，严格按查询时刻截断历史。

检索层只读取 ``ReplayRecord`` 的 ``id/title/body``。索引按共享语料表的
``(created_utc, stable id)`` 顺序建立，打分时的文档数、平均长度与词频都只
统计查询时刻之前可见的前缀，因此不会使用未来报告或全库拟合的统计量。
本模块不导入、不读取 ``data/private`` 下的标签或排除文件。
"""

from __future__ import annotations

import bisect
import dataclasses
import math
import re
from array import array
from typing import Dict, List, Optional, Tuple

from . import config
from .pipeline import id_sort_key
from .replay import ReplayCorpus

# 标识符与普通词共用一套切分：保留 R-114、ERR_PROXY_114、123.0.4 这类整体 token。
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+(?:[.\-_/][A-Za-z0-9_]+)*")
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_SEPARATOR_RE = re.compile(r"[._\-/]")

_STOP_WORDS = frozenset(config.RETRIEVAL_RULES["stop_words"])


def _stem(token: str) -> str:
    """轻量、确定性的英文词干归一；标识符与数字原样保留。"""
    if len(token) < 4 or not token.isalpha():
        return token
    if len(token) > 4 and token.endswith("ies"):
        token = token[:-3] + "y"
    elif len(token) > 4 and token.endswith(("ses", "xes", "zes", "ches", "shes")):
        token = token[:-2]
    elif len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        token = token[:-1]
    if token.endswith("ing") and len(token) > 5:
        token = token[:-3]
        if len(token) > 2 and token[-1] == token[-2] and token[-1] not in "lsz":
            token = token[:-1]
    elif token.endswith("ed") and len(token) > 4:
        token = token[:-2]
        if len(token) > 2 and token[-1] == token[-2] and token[-1] not in "lsz":
            token = token[:-1]
    if token.endswith("e") and len(token) > 3:
        token = token[:-1]
    return token


def tokenize(text: str) -> List[str]:
    """把文本切成规范化 token 列表；顺序稳定，不依赖外部词表或语料统计。"""
    tokens: List[str] = []
    for match in _TOKEN_RE.finditer(text or ""):
        raw = match.group(0)
        lowered = raw.lower()
        pieces = [lowered]
        if _SEPARATOR_RE.search(raw):
            parts = [p for p in _SEPARATOR_RE.split(raw) if p]
            # 纯字母连字符/下划线词补充分拆形式（如 high-dpi）；带编号标识符不拆，
            # 避免 R-114 与 R-1140 因公共数字片段产生误配。
            if len(parts) > 1 and all(p.isalpha() for p in parts):
                pieces.extend(p.lower() for p in parts)
        elif raw.isalpha() and not raw.islower() and not raw.isupper():
            pieces.extend(p.lower() for p in _CAMEL_RE.findall(raw))
        for piece in pieces:
            if piece in _STOP_WORDS:
                continue
            tokens.append(_stem(piece))
    return tokens


def _build_synonym_map() -> Dict[str, Tuple[str, ...]]:
    mapping: Dict[str, set[str]] = {}
    for group in config.RETRIEVAL_RULES["synonym_groups"]:
        stems = sorted({_stem(str(word).lower()) for word in group})
        for stem in stems:
            mapping.setdefault(stem, set()).update(other for other in stems if other != stem)
    return {stem: tuple(sorted(others)) for stem, others in mapping.items()}


_SYNONYMS = _build_synonym_map()


def query_terms(text: str) -> Dict[str, float]:
    """查询词权重：原文词权重 1.0，同义扩展词使用配置中的较低权重。"""
    weights: Dict[str, float] = {}
    for token in tokenize(text):
        weights[token] = max(weights.get(token, 0.0), 1.0)
    synonym_weight = float(config.RETRIEVAL_RULES["synonym_weight"])
    for token in list(weights):
        for alternative in _SYNONYMS.get(token, ()):
            if alternative not in weights:
                weights[alternative] = synonym_weight
    return weights


@dataclasses.dataclass(frozen=True)
class RetrievalHit:
    """一条排序结果；只含语料 ID 与分数，不携带任何标签或时间字段。"""

    id: str
    score: float


class TimeAwareBM25Index:
    """基于共享语料表的确定性 BM25 索引。

    ``pool_limit`` 仅供基准的回退探针使用：只在前 N 条可见历史记录中打分，
    用来模拟“候选池被缩小”的故障版本，正常查询与 API 不会传该参数。
    """

    def __init__(
        self,
        corpus: ReplayCorpus,
        *,
        k1: Optional[float] = None,
        b: Optional[float] = None,
    ) -> None:
        rules = config.RETRIEVAL_RULES
        self._corpus = corpus
        self._k1 = float(rules["bm25_k1"] if k1 is None else k1)
        self._b = float(rules["bm25_b"] if b is None else b)
        self._default_top_k = int(rules["default_top_k"])

        doc_ids: List[str] = []
        doc_lens = array("I")
        prefix_dl: List[int] = [0]
        postings: Dict[str, Tuple[array, array]] = {}
        for _created, record in corpus.iter_timeline():
            doc_idx = len(doc_ids)
            doc_ids.append(record.id)
            tokens = tokenize(record.title + "\n" + record.body)
            doc_lens.append(len(tokens))
            prefix_dl.append(prefix_dl[-1] + len(tokens))
            counts: Dict[str, int] = {}
            for token in tokens:
                counts[token] = counts.get(token, 0) + 1
            for token, tf in counts.items():
                entry = postings.get(token)
                if entry is None:
                    entry = (array("I"), array("I"))
                    postings[token] = entry
                entry[0].append(doc_idx)
                entry[1].append(tf)

        self._doc_ids = tuple(doc_ids)
        self._doc_lens = doc_lens
        self._prefix_dl = prefix_dl
        self._postings = postings

    @property
    def doc_count(self) -> int:
        return len(self._doc_ids)

    def search(
        self,
        query_id: str,
        top_k: Optional[int] = None,
        *,
        pool_limit: Optional[int] = None,
    ) -> List[RetrievalHit]:
        """返回按分数降序、ID 升序打破平局的候选；候选严格早于查询创建时间。"""
        if top_k is None:
            top_k = self._default_top_k
        if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
            raise ValueError("top_k 必须为正整数")
        record = self._corpus.query(query_id)
        visible = self._corpus.candidate_count(query_id)
        if pool_limit is not None:
            if not isinstance(pool_limit, int) or isinstance(pool_limit, bool) or pool_limit < 0:
                raise ValueError("pool_limit 必须为非负整数")
            visible = min(visible, pool_limit)
        if visible <= 0:
            return []
        terms = query_terms(record.title + "\n" + record.body)
        if not terms:
            return []
        total_dl = self._prefix_dl[visible]
        if total_dl <= 0:
            return []
        n = visible
        avgdl = total_dl / n
        k1, b = self._k1, self._b
        scores: Dict[int, float] = {}
        for term, weight in terms.items():
            posting = self._postings.get(term)
            if posting is None:
                continue
            docs_arr, tfs_arr = posting
            end = bisect.bisect_left(docs_arr, visible)
            if end == 0:
                continue
            df = end
            idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
            factor = weight * idf * (k1 + 1.0)
            for pos in range(end):
                doc_idx = docs_arr[pos]
                tf = tfs_arr[pos]
                dl = self._doc_lens[doc_idx]
                denom = tf + k1 * (1.0 - b + b * dl / avgdl)
                scores[doc_idx] = scores.get(doc_idx, 0.0) + factor * tf / denom
        ranked = sorted(
            scores.items(),
            key=lambda item: (-item[1], id_sort_key(self._doc_ids[item[0]])),
        )[:top_k]
        return [RetrievalHit(id=self._doc_ids[doc_idx], score=float(score)) for doc_idx, score in ranked]
