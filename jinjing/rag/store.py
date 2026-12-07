"""Chroma-backed storage for the three retrieval dimensions.

为什么不用 Chroma 默认 embedding：默认模型通常需要联网下载，且与现有 BGE 权重不一致。
这里显式传入本地 BGE 向量；权重或 Chroma 不可用时所有方法只返回 0/空，由 hybrid 层降级。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger(__name__)

DIMENSIONS = ("knowledge", "cases", "evidence")
DEFAULT_DIR = Path(__file__).resolve().parents[2] / "data" / "chroma"
MODEL_DIR = Path(__file__).resolve().parents[2] / "models" / "bge-small-zh-v1.5"
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："

_encoder: "DenseEncoder | None" = None
_store: "RagStore | None" = None


class DenseEncoder:
    """只加载一次本地 BGE；权重缺失时 ``is_available`` 为 False，不触发下载。"""

    def __init__(self, model_dir: Path | str | None = None) -> None:
        env_dir = os.getenv("JINJING_BGE_DIR")
        self.model_dir = Path(env_dir or model_dir or MODEL_DIR)
        self._model = None

    def is_available(self) -> bool:
        return (self.model_dir / "model.safetensors").is_file() or (
            self.model_dir / "pytorch_model.bin"
        ).is_file()

    def encode(self, texts: Iterable[str], is_query: bool = False) -> list[list[float]] | None:
        """返回归一化向量；依赖不可用时返回 None 而不是抛异常。"""
        if not self.is_available():
            return None
        try:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer(
                    str(self.model_dir), device="cpu", local_files_only=True
                )
            batch = [QUERY_PREFIX + text if is_query else text for text in texts]
            vectors = self._model.encode(
                batch, normalize_embeddings=True, convert_to_numpy=True
            )
            return [vector.astype(float).tolist() for vector in vectors]
        except Exception:  # noqa: BLE001 - 降级必须覆盖任何模型/依赖错误
            log.exception("BGE encoding unavailable; falling back to BM25")
            return None


def get_encoder() -> DenseEncoder:
    global _encoder
    if _encoder is None:
        _encoder = DenseEncoder()
    return _encoder


def _clean_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Chroma 只接受标量 metadata；把 None/列表/嵌套对象转成安全值。

    valid_until 的 None 表示“长期有效”，保留为空字符串，便于过滤层把空值视为不过期。
    """
    cleaned: dict[str, Any] = {}
    for key, value in (metadata or {}).items():
        if value is None:
            cleaned[key] = ""
        elif isinstance(value, (str, int, float, bool)):
            cleaned[key] = value
        elif isinstance(value, (list, tuple)):
            cleaned[key] = ",".join(str(item) for item in value)
        elif isinstance(value, (datetime, date)):
            cleaned[key] = value.isoformat()
        elif isinstance(value, Decimal):
            cleaned[key] = float(value)
        else:
            cleaned[key] = json.dumps(value, ensure_ascii=False)
    return cleaned


class RagStore:
    """三个 collection 对应知识、案件、证据三个维度。"""

    def __init__(self, path: Path | str | None = None, encoder: DenseEncoder | None = None) -> None:
        self.path = Path(os.getenv("JINJING_RAG_DIR") or path or DEFAULT_DIR)
        self.encoder = encoder or get_encoder()
        self._client: Any = None
        self._disabled = False

    @property
    def client(self) -> Any:
        if self._disabled:
            return None
        if self._client is None:
            try:
                import chromadb
                from chromadb.config import Settings

                self.path.mkdir(parents=True, exist_ok=True)
                self._client = chromadb.PersistentClient(
                    path=str(self.path),
                    settings=Settings(anonymized_telemetry=False),
                )
            except Exception:  # noqa: BLE001 - 让上层看到空存储并降级
                log.exception("Chroma unavailable at %s", self.path)
                self._disabled = True
                return None
        return self._client

    def collection(self, dim: str) -> Any:
        if dim not in DIMENSIONS:
            raise ValueError(f"Unknown RAG dimension: {dim}")
        client = self.client
        if client is None:
            return None
        try:
            return client.get_or_create_collection(
                f"jinjing_{dim}", embedding_function=None, metadata={"hnsw:space": "cosine"}
            )
        except Exception:  # noqa: BLE001 - 已存在但 metadata 不同的旧集合也要能打开
            try:
                return client.get_collection(f"jinjing_{dim}", embedding_function=None)
            except Exception:  # noqa: BLE001
                log.exception("Cannot open Chroma collection for %s", dim)
                return None

    def upsert_documents(self, dim: str, docs: list[dict]) -> int:
        """按 id upsert；同 id 覆盖而非追加，因此迁移和重跑都幂等。"""
        if not docs:
            return self.count(dim)
        collection = self.collection(dim)
        if collection is None:
            return 0
        ids, texts, metadatas = [], [], []
        for doc in docs:
            metadata = _clean_metadata(doc.get("metadata"))
            text = doc.get("text") or doc.get("document") or ""
            doc_id = str(
                doc.get("id")
                or doc.get("doc_id")
                or metadata.get("doc_id")
                or hashlib.sha1(f"{dim}:{text}".encode()).hexdigest()[:16]
            )
            ids.append(doc_id)
            texts.append(text)
            metadatas.append(metadata)
        embeddings = self.encoder.encode(texts)
        if embeddings is None:
            return 0
        try:
            collection.upsert(ids=ids, documents=texts, metadatas=metadatas,
                              embeddings=embeddings)
        except Exception:  # noqa: BLE001
            log.exception("Chroma upsert failed for %s", dim)
            return 0
        return self.count(dim)

    def count(self, dim: str) -> int:
        collection = self.collection(dim)
        if collection is None:
            return 0
        try:
            return int(collection.count())
        except Exception:  # noqa: BLE001
            return 0

    def reset(self, dim: str) -> None:
        """删除整个 collection 后按需重建；用于测试和全量重索引。"""
        client = self.client
        if client is None:
            return
        try:
            client.delete_collection(f"jinjing_{dim}")
        except Exception:  # noqa: BLE001 - 不存在即视为已清空
            pass

    def fetch_documents(self, dims: Iterable[str]) -> list[dict]:
        """取出所有文档供 BM25 与 Python 元数据过滤使用（语料规模很小）。"""
        documents: list[dict] = []
        for dim in dims:
            collection = self.collection(dim)
            if collection is None:
                continue
            try:
                result = collection.get(include=["documents", "metadatas"])
            except Exception:  # noqa: BLE001
                log.exception("Chroma get failed for %s", dim)
                continue
            ids = result.get("ids") or []
            texts = result.get("documents") or []
            metas = result.get("metadatas") or []
            for index, doc_id in enumerate(ids):
                documents.append({
                    "key": f"{dim}:{doc_id}",
                    "id": doc_id,
                    "text": texts[index] if index < len(texts) else "",
                    "metadata": metas[index] if index < len(metas) else {},
                    "dimension": dim,
                })
        return documents

    def query_scores(self, dim: str, vector: list[float], n_results: int) -> dict[str, float]:
        """返回 ``key(dim:id) -> cosine similarity``，距离为 1-相似度。"""
        collection = self.collection(dim)
        if collection is None:
            return {}
        try:
            total = int(collection.count())
            if total == 0:
                return {}
            result = collection.query(
                query_embeddings=[vector],
                n_results=min(total, max(1, n_results)),
                include=["distances"],
            )
            ids = (result.get("ids") or [[]])[0]
            distances = (result.get("distances") or [[]])[0]
            return {
                f"{dim}:{doc_id}": 1.0 - float(distances[index] if index < len(distances) else 1.0)
                for index, doc_id in enumerate(ids)
            }
        except Exception:  # noqa: BLE001
            log.exception("Chroma query failed for %s", dim)
            return {}


def get_store() -> RagStore:
    global _store
    if _store is None:
        _store = RagStore()
    return _store


def reset_store() -> None:
    """测试或切换 JINJING_RAG_DIR 后丢弃单例。"""
    global _store
    _store = None
