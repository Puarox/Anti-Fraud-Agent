"""Multi-dimension RAG: graceful degradation, RRF ordering, metadata filters, upsert dedup."""

import shutil
import tempfile
import unittest

try:
    import chromadb  # noqa: F401
except Exception:  # pragma: no cover - dependency guard
    chromadb = None

from jinjing.rag.hybrid import HybridSearch, rrf_fuse
from jinjing.rag.store import RagStore


class FakeEncoder:
    """确定性 3 维向量，避免测试依赖 BGE 权重。"""

    def __init__(self, available=True):
        self._available = available

    def is_available(self):
        return self._available

    def encode(self, texts, is_query=False):
        vectors = []
        for text in texts:
            if "刷单" in text or "返利" in text:
                vectors.append([1.0, 0.0, 0.0])
            elif "屏幕" in text or "共享" in text:
                vectors.append([0.0, 1.0, 0.0])
            elif "转账" in text or "账户" in text:
                vectors.append([0.0, 0.0, 1.0])
            else:
                vectors.append([0.577, 0.577, 0.577])
        return vectors


KNOWLEDGE = [
    {"id": "k1", "text": "刷单返利通常先给小利再要求垫资充值",
     "metadata": {"doc_id": "k1", "title": "刷单返利", "evidence_id": "kb_k1",
                  "source_url": "https://example.gov.cn/k1", "region": "CN",
                  "valid_until": ""}},
    {"id": "k2", "text": "屏幕共享可能泄露验证码与账户密码",
     "metadata": {"doc_id": "k2", "title": "屏幕共享", "evidence_id": "kb_k2",
                  "source_url": "https://example.gov.cn/k2", "region": "CN",
                  "valid_until": "2027-01-01"}},
    {"id": "k3", "text": "境外投资平台承诺高额回报",
     "metadata": {"doc_id": "k3", "title": "境外投资", "evidence_id": "kb_k3",
                  "source_url": "https://example.com/k3", "region": "US",
                  "valid_until": ""}},
    {"id": "k4", "text": "旧的刷单返利提示已经过期",
     "metadata": {"doc_id": "k4", "title": "过期资料", "evidence_id": "kb_k4",
                  "source_url": "https://example.gov.cn/k4", "region": "CN",
                  "valid_until": "2020-01-01"}},
]


def _fallback_stub(query, k):
    return {"query": query, "expanded_query": query, "mode": "BM25_ONLY",
            "results": [{"evidence_id": "kb_legacy", "doc_id": "legacy",
                         "title": "旧检索", "source_url": "", "summary": "", "score": 1.0}]}


@unittest.skipIf(chromadb is None, "chromadb is not installed")
class MultiDimRagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jinjing-rag-")
        self.store = RagStore(path=self.tmp, encoder=FakeEncoder())
        self.assertIn(self.store.upsert_documents("knowledge", KNOWLEDGE), (4,))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_upsert_is_deduplicated(self):
        self.assertEqual(self.store.count("knowledge"), 4)
        self.store.upsert_documents("knowledge", [KNOWLEDGE[0]])
        self.assertEqual(self.store.count("knowledge"), 4)

    def test_rrf_prefers_document_ranked_by_both_paths(self):
        result = HybridSearch(store=self.store).search("刷单返利", dims=["knowledge"], k=2)
        self.assertEqual(result["mode"], "CHROMA_RRF")
        self.assertEqual(result["results"][0]["doc_id"], "k1")
        self.assertEqual(result["dimensions"], {"knowledge": 2})
        self.assertTrue(result["results"][0]["dense_score"] is not None)

    def test_rrf_fusion_order_is_deterministic(self):
        fused = rrf_fuse(["a", "b", "c"], ["a"])
        self.assertGreater(fused["a"], fused["b"])
        self.assertGreater(fused["b"], fused["c"])
        self.assertEqual(set(fused), {"a", "b", "c"})

    def test_metadata_filter_and_expiry(self):
        cn = HybridSearch(store=self.store).search(
            "返利", dims=["knowledge"], filters={"region": "CN"}, k=5)
        self.assertTrue(cn["results"])
        self.assertTrue({item["doc_id"] for item in cn["results"]} <= {"k1", "k2", "k4"})

        unexpired = HybridSearch(store=self.store).search(
            "返利", dims=["knowledge"],
            filters={"valid_until": {"$gte": "2026-01-01"}}, k=5)
        docs = {item["doc_id"] for item in unexpired["results"]}
        self.assertIn("k1", docs)       # 空值代表长期有效
        self.assertNotIn("k4", docs)    # 已过期

    def test_degrades_to_legacy_when_dense_is_unavailable(self):
        empty_store = RagStore(path=self.tmp, encoder=FakeEncoder(available=False))
        result = HybridSearch(store=empty_store, fallback=_fallback_stub).search(
            "刷单返利", dims=["knowledge"], k=3)
        self.assertEqual(result["mode"], "BM25_ONLY")
        self.assertEqual(result["results"][0]["doc_id"], "legacy")


if __name__ == "__main__":
    unittest.main()
