"""Multi-dimensional retrieval layer: Chroma storage plus BM25/RRF fusion.

设计动机：沿用现有 BGE 权重与 BM25，不引入默认 embedding 模型，避免联网下载；
任何依赖缺失都退回 ``jinjing.tools.retrieval``，保证旧调用方行为不变。
"""

from .store import DenseEncoder, RagStore, get_store, reset_store

__all__ = ["DenseEncoder", "RagStore", "get_store", "reset_store"]
