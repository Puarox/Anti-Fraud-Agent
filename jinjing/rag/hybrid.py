"""Hybrid multi-dimension retrieval: Chroma vectors + BM25 fused with RRF.

为什么保留 BM25：中文短查询里精确词项仍然重要，且它不依赖任何模型权重。
为什么 RRF：只比较排名、不比较不同检索器的原始分数，融合稳定且无需调参。
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from typing import Iterable

from ..tools.retrieval import EXPANSIONS, _tokens
from .store import DIMENSIONS, RagStore, get_store

log = logging.getLogger(__name__)
RRF_K = 60


def _filters_for(dim: str, filters: dict | None) -> dict:
    """支持全局过滤 ``{"region":"CN"}`` 与按维度过滤 ``{"knowledge":{...}}``。"""
    if not filters:
        return {}
    if all(key in DIMENSIONS for key in filters):
        return filters.get(dim, {})
    return filters


def _value_matches(actual, expected) -> bool:
    if isinstance(expected, dict):
        for operator, operand in expected.items():
            if operator == "$exists":
                if (actual is not None) != bool(operand):
                    return False
            elif operator in {"$gte", "$lte"}:
                # 空值表示“未设置/长期有效”，不阻断范围过滤。
                if actual in (None, ""):
                    continue
                try:
                    if (operator == "$gte" and actual < operand) or (
                        operator == "$lte" and actual > operand
                    ):
                        return False
                except TypeError:
                    return False
            elif operator == "$in":
                if actual not in operand:
                    return False
            elif operator == "$ne":
                if actual == operand:
                    return False
            elif operator == "$eq":
                if actual != operand:
                    return False
        return True
    return actual == expected


def _matches(metadata: dict, filters: dict) -> bool:
    return all(_value_matches(metadata.get(key), expected)
               for key, expected in filters.items())


def rrf_fuse(lexical_keys: list[str], dense_keys: list[str]) -> dict[str, float]:
    """``1/(60+rank)`` 融合两路排名，rank 从 1 开始。"""
    fused: dict[str, float] = {}
    for keys in (lexical_keys, dense_keys):
        for rank, key in enumerate(keys, start=1):
            fused[key] = fused.get(key, 0.0) + 1.0 / (RRF_K + rank)
    return fused


def _bm25_scores(texts: list[str], query: str) -> list[float]:
    """与现有检索器同构的轻量 BM25；语料小，直接线性计算。"""
    tokenized = [_tokens(text) for text in texts]
    query_terms = set(_tokens(query))
    total = len(tokenized)
    avg_length = sum(len(words) for words in tokenized) / max(total, 1)
    df = Counter(term for words in tokenized for term in set(words))
    scores: list[float] = []
    for words in tokenized:
        tf = Counter(words)
        length = len(words)
        score = 0.0
        for term in query_terms:
            if term not in tf:
                continue
            idf = math.log(1 + (total - df[term] + 0.5) / (df[term] + 0.5))
            score += idf * tf[term] * 2.2 / (
                tf[term] + 1.2 * (0.25 + 0.75 * length / max(avg_length, 1e-9))
            )
        scores.append(score)
    return scores


def _evidence_id(doc: dict) -> str:
    metadata = doc.get("metadata", {})
    if metadata.get("evidence_id"):
        return str(metadata["evidence_id"])
    if doc["dimension"] == "knowledge":
        return f"kb_{metadata.get('doc_id', doc['id'])}"
    if doc["dimension"] == "cases":
        return f"case_{metadata.get('case_id', doc['id'])}"
    return str(metadata.get("evidence_id") or doc["id"])


def _result(doc: dict, score: float, lexical: float, dense: float | None) -> dict:
    metadata = doc.get("metadata", {})
    if doc["dimension"] == "cases":
        doc_id = str(metadata.get("case_id") or metadata.get("doc_id") or doc["id"])
    elif doc["dimension"] == "evidence":
        doc_id = str(metadata.get("evidence_id") or doc["id"])
    else:
        doc_id = str(metadata.get("doc_id") or metadata.get("case_id") or doc["id"])
    title = metadata.get("title") or (
        f"案件 {doc_id[:8]}" if doc["dimension"] == "cases" else f"证据 {doc_id}"
    )
    return {
        "evidence_id": _evidence_id(doc),
        "doc_id": doc_id,
        "title": title,
        "source_url": metadata.get("source_url", ""),
        "summary": metadata.get("summary") or doc.get("text", ""),
        "score": round(score, 5),
        "lexical_score": round(lexical, 4),
        "dense_score": round(dense, 4) if dense is not None else None,
        "dimension": doc["dimension"],
    }


class HybridSearch:
    """优先 Chroma 多维召回；任何前置条件不满足都无缝回到旧检索器。"""

    def __init__(self, store: RagStore | None = None, fallback=None) -> None:
        self.store = store or get_store()
        self._fallback_fn = fallback

    def _fallback(self, query: str, k: int) -> dict:
        if self._fallback_fn is not None:
            return self._fallback_fn(query, k)
        # 运行时再取 get_knowledge，保证测试/调用方对该符号的 patch 生效。
        from ..tools import retrieval
        return retrieval.get_knowledge().search(query, limit=k)

    def search(self, query: str, dims: list[str] | None = None,
               filters: dict | None = None, k: int = 3) -> dict:
        """在指定维度召回，元数据过滤后做 BM25 + 向量 RRF。"""
        dims = [dim for dim in (dims or list(DIMENSIONS)) if dim in DIMENSIONS]

        def fallback() -> dict:
            # 延迟计算：只有降级时才初始化旧检索器，避免重复加载 BGE。
            return self._fallback(query, k)

        try:
            if not dims or not self.store.encoder.is_available():
                return fallback()
            documents = self.store.fetch_documents(dims)
            if not documents:
                return fallback()
            filtered = [doc for doc in documents
                        if _matches(doc["metadata"], _filters_for(doc["dimension"], filters))]
            if not filtered:
                return {**fallback(), "results": [],
                        "dimensions": {dim: 0 for dim in dims}}
            texts = [doc["text"] + " " + str(doc["metadata"].get("title", ""))
                     for doc in filtered]
            lexical_scores = _bm25_scores(texts, query)
            lexical_order = sorted(
                range(len(filtered)),
                key=lambda index: (-lexical_scores[index], filtered[index]["key"]),
            )
            query_vector = self.store.encoder.encode([query], is_query=True)
            dense_scores: dict[str, float] = {}
            if query_vector:
                for dim in dims:
                    dense_scores.update(
                        self.store.query_scores(dim, query_vector[0], max(k * 3, len(filtered)))
                    )
            dense_order = sorted(
                (doc["key"] for doc in filtered if doc["key"] in dense_scores),
                key=lambda key: (-dense_scores[key], key),
            )
            fused = rrf_fuse([filtered[index]["key"] for index in lexical_order], dense_order)
            order = sorted(fused, key=lambda key: (-fused[key], key))[:k]
            by_key = {doc["key"]: doc for doc in filtered}
            results = []
            for key in order:
                index = next(i for i, doc in enumerate(filtered) if doc["key"] == key)
                results.append(_result(
                    by_key[key], fused[key], lexical_scores[index], dense_scores.get(key)
                ))
            dimensions = {dim: 0 for dim in dims}
            for item in results:
                dimensions[item["dimension"]] += 1
            expanded = query + " " + " ".join(
                word for trigger, words in EXPANSIONS.items() if trigger in query
                for word in words
            )
            return {
                "query": query,
                "expanded_query": expanded,
                "mode": "CHROMA_RRF" if dense_order else "BM25_ONLY",
                "results": results,
                "dimension": results[0]["dimension"] if results else None,
                "dimensions": dimensions,
            }
        except Exception as exc:  # noqa: BLE001 - 检索失败绝不能影响主流程
            log.warning("Hybrid search failed (%s); using legacy retrieval", type(exc).__name__)
            return fallback()


_hybrid: HybridSearch | None = None


def get_hybrid() -> HybridSearch:
    global _hybrid
    if _hybrid is None:
        _hybrid = HybridSearch()
    return _hybrid
