"""Migrate documents from the deprecated Chroma directory into the new RAG store.

旧库的向量可能来自不同模型，因此只迁移 documents/metadatas，并用新的本地 BGE 重新编码。
空库、集合为空或缺少 BGE 权重时都正常退出并打印 0，方便在 CI/空环境反复执行。
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jinjing.rag.store import DIMENSIONS, RagStore  # noqa: E402

log = logging.getLogger("migrate_legacy_chroma")


def infer_dimension(collection_name: str, metadata: dict | None, explicit: str | None) -> str:
    """优先参数，其次 metadata.dimension/dim，最后按旧集合名推断。"""
    if explicit in DIMENSIONS:
        return explicit
    metadata = metadata or {}
    declared = metadata.get("dimension") or metadata.get("dim")
    if declared in DIMENSIONS:
        return declared
    name = collection_name.lower()
    if "evidence" in name or "frame" in name:
        return "evidence"
    if "case" in name or "fraud" in name:
        return "cases"
    return "knowledge"


def migrate(legacy: Path, rag_dir: Path | None, explicit_dim: str | None,
            only_collection: str | None) -> int:
    try:
        import chromadb
        from chromadb.config import Settings
    except Exception:  # noqa: BLE001
        print("chromadb unavailable: 0")
        return 0
    if not legacy.exists():
        print(f"legacy chroma not found ({legacy}): 0")
        return 0
    client = chromadb.PersistentClient(
        path=str(legacy), settings=Settings(anonymized_telemetry=False)
    )
    collections = client.list_collections()
    if not collections:
        print("legacy chroma has no collections: 0")
        return 0
    store = RagStore(path=rag_dir)
    total = 0
    for collection in collections:
        name = getattr(collection, "name", str(collection))
        if only_collection and name != only_collection:
            continue
        try:
            payload = collection.get(include=["documents", "metadatas"])
        except Exception:  # noqa: BLE001
            log.exception("Cannot read legacy collection %s", name)
            continue
        ids = payload.get("ids") or []
        texts = payload.get("documents") or []
        metadatas = payload.get("metadatas") or []
        docs = []
        for index, item_id in enumerate(ids):
            text = texts[index] if index < len(texts) else ""
            metadata = dict(metadatas[index] or {}) if index < len(metadatas) else {}
            metadata.setdefault("legacy_collection", name)
            dim = infer_dimension(name, metadata, explicit_dim)
            metadata["dimension"] = dim
            docs.append({"id": item_id, "text": text or "", "metadata": metadata})
        if not docs:
            print(f"{name}: 0 documents")
            continue
        by_dim: dict[str, list[dict]] = {}
        for doc in docs:
            by_dim.setdefault(doc["metadata"]["dimension"], []).append(doc)
        for dim, items in by_dim.items():
            written = store.upsert_documents(dim, items)
            total += len(items)
            print(f"{name} -> {dim}: {len(items)} documents (store count={written})")
    print(f"migrated total: {total}")
    return total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", default=str(ROOT / "deprecated" / "chroma_db"))
    parser.add_argument("--rag-dir", default=None, help="target Chroma dir (default data/chroma)")
    parser.add_argument("--dim", choices=DIMENSIONS, default=None,
                        help="force every document into this dimension")
    parser.add_argument("--collection", default=None, help="only migrate this collection")
    args = parser.parse_args(argv)
    migrate(Path(args.legacy), Path(args.rag_dir) if args.rag_dir else None,
            args.dim, args.collection)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
