"""可离线复跑的 CPU 时间感知检索候选（纯标准库实现）。

本模块保留与 ``TimeAwareBM25Index`` 相同的时间前缀安全契约：
- 仅读取 ``ReplayCorpus`` 暴露的最小记录（``id/title/body``），不导入 ``labels.py``，
  不接触 ``data/private/``。
- 按 ``(created_utc, stable id)`` 顺序建立倒排索引；查询时所有的文档数 ``N``、
  平均字段长度 ``avgdl``、词项/字符 n-gram 文档频率 ``df`` 与候选集合都严格
  截断到 ``visible = corpus.candidate_count(query_id)`` 前缀内。
- 字符 n-gram TF-IDF 的文档 L2 范数仅依赖文档自身词频（不含任何全局 IDF），
  确保未来文本变更或新增报告不会影响更早查询的候选或分数。

提供三类简单可解释的候选：
1. ``TimeAwareBM25FIndex``：标题/正文双字段 BM25F（独立字段权重与长度归一化）。
2. ``TimeAwareCharNgramTFIDFIndex``：词边界字符 n-gram TF-IDF 余弦检索。
3. ``TimeAwareFusionIndex``：多路时间感知检索器的 RRF 或查询内归一化线性融合。
"""

from __future__ import annotations

import bisect
import dataclasses
import hashlib
import json
import math
import re
from array import array
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from . import config
from .pipeline import id_sort_key
from .replay import ReplayCorpus
from .retrieval import RetrievalHit, TimeAwareBM25Index, query_terms, tokenize

_CHAR_WORD_RE = re.compile(r"[a-z0-9._\-/]+")
_WHITESPACE_RE = re.compile(r"\s+")


def _digest_json(value: object) -> str:
    blob = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _query_terms_with_tf(text: str, *, use_synonyms: bool = True) -> Dict[str, float]:
    """查询词权重：保留查询内出现频次的次线性权重，可选同义扩展。"""
    counts: Dict[str, int] = {}
    for token in tokenize(text):
        counts[token] = counts.get(token, 0) + 1
    if not counts:
        return {}
    if not use_synonyms:
        return {token: 1.0 + math.log(count) for token, count in counts.items()}
    base_weights = query_terms(text)
    weights: Dict[str, float] = {}
    for token, weight in base_weights.items():
        if token in counts:
            weights[token] = 1.0 + math.log(counts[token])
        else:
            weights[token] = weight
    return weights


class TimeAwareBM25FIndex:
    """严格时间前缀截断的双字段 BM25F 索引（title + body）。

    与单字段 BM25 相比，允许分别设置标题/正文权重与长度归一化参数，
    避免长堆栈正文淹没短标题中的关键信号；联合 ``df`` 在查询时刻通过
    双指针合并 ``title`` 与 ``body`` 倒排表的可见前缀精确计算。
    """

    def __init__(
        self,
        corpus: ReplayCorpus,
        *,
        k1: float = 1.2,
        title_weight: float = 2.0,
        body_weight: float = 1.0,
        b_title: float = 0.5,
        b_body: float = 0.75,
        use_synonyms: bool = True,
        use_query_tf: bool = False,
        synonym_weight: Optional[float] = None,
    ) -> None:
        if k1 < 0:
            raise ValueError("k1 不能为负数")
        if title_weight < 0 or body_weight < 0 or (title_weight == 0 and body_weight == 0):
            raise ValueError("字段权重必须非负且不能同时为 0")
        if not (0.0 <= b_title <= 1.0) or not (0.0 <= b_body <= 1.0):
            raise ValueError("b_title/b_body 必须在 [0, 1] 范围内")

        self._corpus = corpus
        self._k1 = float(k1)
        self._title_weight = float(title_weight)
        self._body_weight = float(body_weight)
        self._b_title = float(b_title)
        self._b_body = float(b_body)
        self._use_synonyms = bool(use_synonyms)
        self._use_query_tf = bool(use_query_tf)
        self._synonym_weight = (
            float(config.RETRIEVAL_RULES["synonym_weight"])
            if synonym_weight is None
            else float(synonym_weight)
        )
        self._default_top_k = int(config.RETRIEVAL_RULES["default_top_k"])

        doc_ids: List[str] = []
        title_lens = array("I")
        body_lens = array("I")
        prefix_title_dl: List[int] = [0]
        prefix_body_dl: List[int] = [0]
        title_postings: Dict[str, Tuple[array, array]] = {}
        body_postings: Dict[str, Tuple[array, array]] = {}

        for _created, record in corpus.iter_timeline():
            doc_idx = len(doc_ids)
            doc_ids.append(record.id)

            t_tokens = tokenize(record.title)
            b_tokens = tokenize(record.body)
            t_len = len(t_tokens)
            b_len = len(b_tokens)
            title_lens.append(t_len)
            body_lens.append(b_len)
            prefix_title_dl.append(prefix_title_dl[-1] + t_len)
            prefix_body_dl.append(prefix_body_dl[-1] + b_len)

            if self._title_weight > 0 and t_tokens:
                t_counts: Dict[str, int] = {}
                for token in t_tokens:
                    t_counts[token] = t_counts.get(token, 0) + 1
                for token, tf in t_counts.items():
                    entry = title_postings.get(token)
                    if entry is None:
                        entry = (array("I"), array("I"))
                        title_postings[token] = entry
                    entry[0].append(doc_idx)
                    entry[1].append(tf)

            if self._body_weight > 0 and b_tokens:
                b_counts: Dict[str, int] = {}
                for token in b_tokens:
                    b_counts[token] = b_counts.get(token, 0) + 1
                for token, tf in b_counts.items():
                    entry = body_postings.get(token)
                    if entry is None:
                        entry = (array("I"), array("I"))
                        body_postings[token] = entry
                    entry[0].append(doc_idx)
                    entry[1].append(tf)

        self._doc_ids = tuple(doc_ids)
        self._title_lens = title_lens
        self._body_lens = body_lens
        self._prefix_title_dl = prefix_title_dl
        self._prefix_body_dl = prefix_body_dl
        self._title_postings = title_postings
        self._body_postings = body_postings

    @property
    def doc_count(self) -> int:
        return len(self._doc_ids)

    def _query_terms(self, title: str, body: str) -> Dict[str, float]:
        text = title + "\n" + body
        if self._use_query_tf:
            return _query_terms_with_tf(text, use_synonyms=self._use_synonyms)
        if self._use_synonyms:
            base = query_terms(text)
            if self._synonym_weight != float(config.RETRIEVAL_RULES["synonym_weight"]):
                exact = set(tokenize(text))
                return {
                    term: (1.0 if term in exact else self._synonym_weight)
                    for term in base
                }
            return base
        return {token: 1.0 for token in tokenize(text)}

    def search(
        self,
        query_id: str,
        top_k: Optional[int] = None,
        *,
        pool_limit: Optional[int] = None,
    ) -> List[RetrievalHit]:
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

        terms = self._query_terms(record.title, record.body)
        if not terms:
            return []

        total_title_dl = self._prefix_title_dl[visible]
        total_body_dl = self._prefix_body_dl[visible]
        if (self._title_weight == 0 or total_title_dl == 0) and (
            self._body_weight == 0 or total_body_dl == 0
        ):
            return []

        n = visible
        avgdl_t = total_title_dl / n if total_title_dl > 0 else 1.0
        avgdl_b = total_body_dl / n if total_body_dl > 0 else 1.0
        k1 = self._k1
        wt, wb = self._title_weight, self._body_weight
        bt, bb = self._b_title, self._b_body
        inv_avg_t = bt / avgdl_t
        inv_avg_b = bb / avgdl_b
        base_t = 1.0 - bt
        base_b = 1.0 - bb
        t_lens = self._title_lens
        b_lens = self._body_lens
        t_postings = self._title_postings
        b_postings = self._body_postings
        k1_plus_1 = k1 + 1.0

        scores: Dict[int, float] = {}
        for term, q_weight in terms.items():
            t_entry = t_postings.get(term) if wt > 0 else None
            b_entry = b_postings.get(term) if wb > 0 else None
            t_docs = t_entry[0] if t_entry is not None else None
            t_tfs = t_entry[1] if t_entry is not None else None
            b_docs = b_entry[0] if b_entry is not None else None
            b_tfs = b_entry[1] if b_entry is not None else None
            t_end = bisect.bisect_left(t_docs, visible) if t_docs is not None else 0
            b_end = bisect.bisect_left(b_docs, visible) if b_docs is not None else 0
            if t_end == 0 and b_end == 0:
                continue

            # 双指针一次扫描同时完成精确联合 df 计算与字段加权 TF 累加。
            matched: List[Tuple[int, float]] = []
            i = 0
            j = 0
            while i < t_end and j < b_end:
                td = t_docs[i]  # type: ignore[index]
                bd = b_docs[j]  # type: ignore[index]
                if td == bd:
                    tf_norm = (
                        wt * t_tfs[i] / (base_t + inv_avg_t * t_lens[td])  # type: ignore[index]
                        + wb * b_tfs[j] / (base_b + inv_avg_b * b_lens[bd])  # type: ignore[index]
                    )
                    matched.append((td, tf_norm))
                    i += 1
                    j += 1
                elif td < bd:
                    tf_norm = wt * t_tfs[i] / (base_t + inv_avg_t * t_lens[td])  # type: ignore[index]
                    matched.append((td, tf_norm))
                    i += 1
                else:
                    tf_norm = wb * b_tfs[j] / (base_b + inv_avg_b * b_lens[bd])  # type: ignore[index]
                    matched.append((bd, tf_norm))
                    j += 1
            while i < t_end:
                td = t_docs[i]  # type: ignore[index]
                tf_norm = wt * t_tfs[i] / (base_t + inv_avg_t * t_lens[td])  # type: ignore[index]
                matched.append((td, tf_norm))
                i += 1
            while j < b_end:
                bd = b_docs[j]  # type: ignore[index]
                tf_norm = wb * b_tfs[j] / (base_b + inv_avg_b * b_lens[bd])  # type: ignore[index]
                matched.append((bd, tf_norm))
                j += 1

            df = len(matched)
            idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
            factor = q_weight * idf * k1_plus_1
            for doc_idx, tf_norm in matched:
                scores[doc_idx] = scores.get(doc_idx, 0.0) + factor * tf_norm / (k1 + tf_norm)

        ranked = sorted(
            scores.items(),
            key=lambda item: (-item[1], id_sort_key(self._doc_ids[item[0]])),
        )[:top_k]
        return [
            RetrievalHit(id=self._doc_ids[doc_idx], score=float(score))
            for doc_idx, score in ranked
        ]


def extract_char_ngrams(
    text: str,
    *,
    ngram_min: int = 3,
    ngram_max: int = 5,
    max_chars: Optional[int] = None,
) -> Dict[str, int]:
    """提取词边界字符 n-gram 计数；完全确定性且只依赖输入文本自身。

    对每个匹配 ``[a-z0-9._\\-/]+`` 的小写片段在首尾补 ``<`` / ``>``，
    既保留错误码/版本号的局部形态，也避免跨无关单词产生伪 n-gram。
    若片段长度小于 ``ngram_min``，则保留带边界的整体片段以防短词丢失。
    """
    if ngram_min < 1 or ngram_max < ngram_min:
        raise ValueError("ngram_min/ngram_max 必须满足 1 <= ngram_min <= ngram_max")
    cleaned = _WHITESPACE_RE.sub(" ", (text or "").lower()).strip()
    if max_chars is not None and max_chars >= 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
    counts: Dict[str, int] = {}
    for match in _CHAR_WORD_RE.finditer(cleaned):
        word = match.group(0)
        padded = f"<{word}>"
        length = len(padded)
        if length < ngram_min:
            counts[padded] = counts.get(padded, 0) + 1
            continue
        upper = min(ngram_max, length)
        for n in range(ngram_min, upper + 1):
            limit = length - n + 1
            for start in range(limit):
                gram = padded[start : start + n]
                counts[gram] = counts.get(gram, 0) + 1
    return counts


class TimeAwareCharNgramTFIDFIndex:
    """严格时间前缀截断的字符 n-gram TF-IDF 余弦检索索引。

    无未来泄漏保证：
    - 文档侧向量在索引时按 ``tf_sub = 1 + log(tf)`` 做文档自身 L2 归一化，
      不依赖任何语料级 ``df`` 或全局词表裁剪。
    - 查询侧 ``idf = log((N_vis + 1) / (df_vis + 1)) + 1`` 和可选的 ``max_df_ratio``
      全部使用严格早于查询时刻的前缀统计量。
    - 候选生成只遍历 ``docs_arr[:bisect_left(docs_arr, visible)]``。
    """

    def __init__(
        self,
        corpus: ReplayCorpus,
        *,
        field: str = "title",
        ngram_min: int = 3,
        ngram_max: int = 5,
        max_chars: Optional[int] = 1500,
        max_df_ratio: float = 0.85,
        sublinear_tf: bool = True,
    ) -> None:
        if field not in ("title", "title_body"):
            raise ValueError("field 必须为 'title' 或 'title_body'")
        if not (0.0 < max_df_ratio <= 1.0):
            raise ValueError("max_df_ratio 必须在 (0, 1] 范围内")

        self._corpus = corpus
        self._field = field
        self._ngram_min = int(ngram_min)
        self._ngram_max = int(ngram_max)
        self._max_chars = max_chars
        self._max_df_ratio = float(max_df_ratio)
        self._sublinear_tf = bool(sublinear_tf)
        self._default_top_k = int(config.RETRIEVAL_RULES["default_top_k"])

        doc_ids: List[str] = []
        postings: Dict[str, Tuple[array, array]] = {}
        for _created, record in corpus.iter_timeline():
            doc_idx = len(doc_ids)
            doc_ids.append(record.id)
            raw_text = record.title if field == "title" else (record.title + " " + record.body)
            counts = extract_char_ngrams(
                raw_text,
                ngram_min=self._ngram_min,
                ngram_max=self._ngram_max,
                max_chars=self._max_chars,
            )
            if not counts:
                continue
            if self._sublinear_tf:
                weights = {g: 1.0 + math.log(tf) for g, tf in counts.items()}
            else:
                weights = {g: float(tf) for g, tf in counts.items()}
            norm = math.sqrt(sum(w * w for w in weights.values()))
            if norm <= 0.0:
                continue
            inv_norm = 1.0 / norm
            for gram, w in weights.items():
                entry = postings.get(gram)
                if entry is None:
                    entry = (array("I"), array("f"))
                    postings[gram] = entry
                entry[0].append(doc_idx)
                entry[1].append(w * inv_norm)

        self._doc_ids = tuple(doc_ids)
        self._postings = postings

    @property
    def doc_count(self) -> int:
        return len(self._doc_ids)

    @property
    def vocab_size(self) -> int:
        return len(self._postings)

    def search(
        self,
        query_id: str,
        top_k: Optional[int] = None,
        *,
        pool_limit: Optional[int] = None,
    ) -> List[RetrievalHit]:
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

        raw_text = record.title if self._field == "title" else (record.title + " " + record.body)
        counts = extract_char_ngrams(
            raw_text,
            ngram_min=self._ngram_min,
            ngram_max=self._ngram_max,
            max_chars=self._max_chars,
        )
        if not counts:
            return []

        n = visible
        max_df = max(1, int(math.ceil(self._max_df_ratio * n))) if n >= 5 else n
        postings = self._postings
        scores: Dict[int, float] = {}
        q_norm_sq = 0.0

        for gram, tf in counts.items():
            entry = postings.get(gram)
            if entry is None:
                continue
            docs_arr, vals_arr = entry
            end = bisect.bisect_left(docs_arr, visible)
            if end == 0 or end > max_df:
                continue
            idf = math.log((n + 1.0) / (end + 1.0)) + 1.0
            q_tf = (1.0 + math.log(tf)) if self._sublinear_tf else float(tf)
            q_w = q_tf * idf
            q_norm_sq += q_w * q_w
            factor = q_w * idf
            for pos in range(end):
                doc_idx = docs_arr[pos]
                scores[doc_idx] = scores.get(doc_idx, 0.0) + factor * vals_arr[pos]

        if not scores or q_norm_sq <= 0.0:
            return []

        inv_q_norm = 1.0 / math.sqrt(q_norm_sq)
        ranked = sorted(
            ((doc_idx, score * inv_q_norm) for doc_idx, score in scores.items()),
            key=lambda item: (-item[1], id_sort_key(self._doc_ids[item[0]])),
        )[:top_k]
        return [
            RetrievalHit(id=self._doc_ids[doc_idx], score=float(score))
            for doc_idx, score in ranked
        ]


class TimeAwareFusionIndex:
    """将多个严格时间前缀检索器的可见候选做融合排序。

    支持两种融合方式：
    - ``rrf``：倒数排名融合 ``sum_i weight_i / (rrf_k + rank_i)``，对分数尺度不敏感。
    - ``normalized_sum``：按各路在当前查询可见前缀内的最大分归一化后加权求和。
    """

    def __init__(
        self,
        legs: Sequence[Tuple[object, float]],
        *,
        mode: str = "rrf",
        rrf_k: float = 60.0,
        depth: int = 100,
    ) -> None:
        if not legs:
            raise ValueError("至少需要一个检索子索引")
        if mode not in ("rrf", "normalized_sum"):
            raise ValueError("mode 必须为 'rrf' 或 'normalized_sum'")
        if rrf_k <= 0:
            raise ValueError("rrf_k 必须为正数")
        if depth < 1:
            raise ValueError("depth 必须为正整数")
        if any(weight < 0 for _, weight in legs) or all(weight == 0 for _, weight in legs):
            raise ValueError("融合权重必须非负且不能全部为 0")

        self._legs = tuple((idx, float(weight)) for idx, weight in legs if weight > 0)
        self._mode = mode
        self._rrf_k = float(rrf_k)
        self._depth = int(depth)
        self._default_top_k = int(config.RETRIEVAL_RULES["default_top_k"])

    def search(
        self,
        query_id: str,
        top_k: Optional[int] = None,
        *,
        pool_limit: Optional[int] = None,
    ) -> List[RetrievalHit]:
        if top_k is None:
            top_k = self._default_top_k
        if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
            raise ValueError("top_k 必须为正整数")

        fetch_k = max(top_k, self._depth)
        combined: Dict[str, float] = {}
        for index, weight in self._legs:
            hits: List[RetrievalHit] = index.search(  # type: ignore[attr-defined]
                query_id, top_k=fetch_k, pool_limit=pool_limit
            )
            if not hits:
                continue
            if self._mode == "rrf":
                rrf_k = self._rrf_k
                for rank, hit in enumerate(hits, start=1):
                    combined[hit.id] = combined.get(hit.id, 0.0) + weight / (rrf_k + rank)
            else:
                max_score = max(hit.score for hit in hits)
                if max_score <= 0.0:
                    continue
                scale = weight / max_score
                for hit in hits:
                    combined[hit.id] = combined.get(hit.id, 0.0) + hit.score * scale

        ranked = sorted(
            combined.items(),
            key=lambda item: (-item[1], id_sort_key(item[0])),
        )[:top_k]
        return [RetrievalHit(id=doc_id, score=float(score)) for doc_id, score in ranked]


@dataclasses.dataclass(frozen=True)
class CandidateSpec:
    """可序列化、可哈希的检索候选定义。"""

    name: str
    family: str
    description: str
    params: Dict[str, object]

    def manifest(self) -> dict:
        return {
            "name": self.name,
            "family": self.family,
            "description": self.description,
            "params": self.params,
            "module": "issuelens/retrieval_candidates.py",
            "baseline_rules": config.RETRIEVAL_RULES,
        }

    def candidate_sha256(self) -> str:
        """同时绑定候选配置与实现文件哈希，保证可复跑身份可验证。"""
        source = (config.PROJECT_ROOT / "issuelens" / "retrieval_candidates.py").read_text(
            encoding="utf-8"
        )
        payload = {
            **self.manifest(),
            "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        }
        return _digest_json(payload)


def default_candidate_specs() -> Tuple[CandidateSpec, ...]:
    """返回本次 CPU 离线实验预先定义的候选清单（简单、可解释、无外网依赖）。"""
    return (
        CandidateSpec(
            name="bm25f_t2_b05",
            family="bm25f",
            description="双字段 BM25F（标题权重 2.0，正文权重 1.0，b_title=0.5，b_body=0.75）",
            params={
                "k1": 1.2,
                "title_weight": 2.0,
                "body_weight": 1.0,
                "b_title": 0.5,
                "b_body": 0.75,
                "use_synonyms": True,
                "use_query_tf": False,
            },
        ),
        CandidateSpec(
            name="bm25f_t3_b05",
            family="bm25f",
            description="双字段 BM25F（标题权重 3.0，正文权重 1.0，b_title=0.5，b_body=0.75）",
            params={
                "k1": 1.2,
                "title_weight": 3.0,
                "body_weight": 1.0,
                "b_title": 0.5,
                "b_body": 0.75,
                "use_synonyms": True,
                "use_query_tf": False,
            },
        ),
        CandidateSpec(
            name="bm25f_t2_qtf",
            family="bm25f",
            description="双字段 BM25F + 次线性查询词频权重（标题权重 2.0，正文权重 1.0）",
            params={
                "k1": 1.2,
                "title_weight": 2.0,
                "body_weight": 1.0,
                "b_title": 0.5,
                "b_body": 0.75,
                "use_synonyms": True,
                "use_query_tf": True,
            },
        ),
        CandidateSpec(
            name="char_tfidf_title",
            family="char_tfidf",
            description="标题词边界字符 3-5 gram TF-IDF 余弦（文档自身 L2 范数 + 前缀 IDF）",
            params={
                "field": "title",
                "ngram_min": 3,
                "ngram_max": 5,
                "max_chars": 512,
                "max_df_ratio": 0.85,
                "sublinear_tf": True,
            },
        ),
        CandidateSpec(
            name="char_tfidf_tb",
            family="char_tfidf",
            description="标题+正文词边界字符 4-5 gram TF-IDF 余弦（前 1500 字符，前缀 IDF）",
            params={
                "field": "title_body",
                "ngram_min": 4,
                "ngram_max": 5,
                "max_chars": 1500,
                "max_df_ratio": 0.85,
                "sublinear_tf": True,
            },
        ),
        CandidateSpec(
            name="bm25_char_title_rrf",
            family="fusion_rrf",
            description="BM25 与标题字符 3-5 gram TF-IDF 的 RRF 融合（k=60, w=1.0/1.0, depth=100）",
            params={
                "mode": "rrf",
                "rrf_k": 60.0,
                "depth": 100,
                "bm25_weight": 1.0,
                "char_weight": 1.0,
                "char_field": "title",
                "ngram_min": 3,
                "ngram_max": 5,
                "max_chars": 512,
                "max_df_ratio": 0.85,
            },
        ),
        CandidateSpec(
            name="bm25_char_title_norm",
            family="fusion_norm",
            description="BM25 与标题字符 3-5 gram TF-IDF 查询内最大分归一化融合（w=0.65/0.35）",
            params={
                "mode": "normalized_sum",
                "depth": 100,
                "bm25_weight": 0.65,
                "char_weight": 0.35,
                "char_field": "title",
                "ngram_min": 3,
                "ngram_max": 5,
                "max_chars": 512,
                "max_df_ratio": 0.85,
            },
        ),
        CandidateSpec(
            name="bm25f_char_tb_rrf",
            family="fusion_rrf",
            description="BM25F（标题权重 2.0）与标题+正文字符 4-5 gram TF-IDF 的 RRF 融合（k=60, w=1.0/0.8）",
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
                    "use_query_tf": False,
                },
                "bm25f_weight": 1.0,
                "char_weight": 0.8,
                "char_field": "title_body",
                "ngram_min": 4,
                "ngram_max": 5,
                "max_chars": 1500,
                "max_df_ratio": 0.85,
            },
        ),
    )


def build_candidate_index(
    spec: CandidateSpec,
    corpus: ReplayCorpus,
    *,
    shared_bm25: Optional[TimeAwareBM25Index] = None,
    shared_cache: Optional[Dict[str, object]] = None,
):
    """按 ``CandidateSpec`` 构建对应的时间感知检索索引，可选复用已建子索引。"""
    cache = shared_cache if shared_cache is not None else {}
    params = spec.params

    def _get_bm25() -> TimeAwareBM25Index:
        if shared_bm25 is not None:
            return shared_bm25
        key = "bm25"
        if key not in cache:
            cache[key] = TimeAwareBM25Index(corpus)
        return cache[key]  # type: ignore[return-value]

    def _get_bm25f(bm25f_params: Dict[str, object]) -> TimeAwareBM25FIndex:
        key = "bm25f:" + _digest_json(bm25f_params)
        if key not in cache:
            cache[key] = TimeAwareBM25FIndex(corpus, **bm25f_params)  # type: ignore[arg-type]
        return cache[key]  # type: ignore[return-value]

    def _get_char(char_params: Dict[str, object]) -> TimeAwareCharNgramTFIDFIndex:
        key = "char:" + _digest_json(char_params)
        if key not in cache:
            cache[key] = TimeAwareCharNgramTFIDFIndex(corpus, **char_params)  # type: ignore[arg-type]
        return cache[key]  # type: ignore[return-value]

    if spec.family == "bm25f":
        return _get_bm25f(params)
    if spec.family == "char_tfidf":
        return _get_char(params)
    if spec.family in ("fusion_rrf", "fusion_norm"):
        char_params = {
            "field": params["char_field"],
            "ngram_min": params["ngram_min"],
            "ngram_max": params["ngram_max"],
            "max_chars": params["max_chars"],
            "max_df_ratio": params["max_df_ratio"],
        }
        char_idx = _get_char(char_params)
        if "bm25f" in params:
            base_idx = _get_bm25f(params["bm25f"])  # type: ignore[arg-type]
            base_w = float(params["bm25f_weight"])  # type: ignore[arg-type]
        else:
            base_idx = _get_bm25()
            base_w = float(params["bm25_weight"])  # type: ignore[arg-type]
        legs = [(base_idx, base_w), (char_idx, float(params["char_weight"]))]  # type: ignore[arg-type]
        return TimeAwareFusionIndex(
            legs,
            mode=str(params["mode"]),
            rrf_k=float(params.get("rrf_k", 60.0)),
            depth=int(params.get("depth", 100)),
        )
    raise ValueError(f"未知候选族: {spec.family}")


def generate_rankings_artifact(
    index: object,
    corpus: ReplayCorpus,
    query_ids: Iterable[str],
    *,
    split: str,
    corpus_sha256: str,
    candidate_sha256: str,
    top_k: int = 20,
    on_query: Optional[Callable[[str, List[RetrievalHit], float], None]] = None,
) -> dict:
    """生成符合 ``issuelens-candidate-rankings/v1`` 的可复跑排序文件对象。

    调用方只需传入 ``data/processed/queries/<split>.jsonl`` 中的查询 ID；
    函数本身不读取 qrels，并校验每条返回 ID 都对当前查询严格可见。
    """
    rankings: Dict[str, List[str]] = {}
    import time

    for query_id in sorted(query_ids, key=id_sort_key):
        t0 = time.perf_counter()
        hits: List[RetrievalHit] = index.search(query_id, top_k=top_k)  # type: ignore[attr-defined]
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ids = [hit.id for hit in hits]
        if len(set(ids)) != len(ids):
            raise ValueError(f"查询 {query_id} 的排序结果包含重复 ID")
        for target_id in ids:
            if not corpus.is_visible(query_id, target_id):
                raise ValueError(f"时间可见性违例：query={query_id} target={target_id}")
        rankings[query_id] = ids
        if on_query is not None:
            on_query(query_id, hits, elapsed_ms)

    return {
        "schema": "issuelens-candidate-rankings/v1",
        "split": split,
        "top_k": top_k,
        "corpus_sha256": corpus_sha256,
        "candidate_sha256": candidate_sha256,
        "rankings": rankings,
    }
