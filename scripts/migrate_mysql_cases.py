"""Index MySQL ``jinjingdb.fraud_cases`` into the Chroma ``cases`` dimension.

只读原库；连接串一律来自环境变量 ``JINJING_MYSQL_URL``，不在代码/文档中保存账号密码。
分批 embed 后用固定 id upsert，因此重复运行不会产生重复向量。``--dry-run`` 只统计条数。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jinjing.rag.store import RagStore  # noqa: E402

COLUMNS = ("`id`, `case_id`, `title`, `target_group`, `fraud_type`, `scenario`, `process`, "
           "`key_features`, `risk_level`, `amount_involved`, `region`, `case_year`, "
           "`case_source`, `source_url`, `created_at`, `updated_at`, `rag_text`")


def _jsonable(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value)
    return value


def _features(value) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return [str(item) for item in parsed] if isinstance(parsed, list) else [value]
        except ValueError:
            return [value]
    return []


def _rag_text(row: dict) -> str:
    if row.get("rag_text"):
        return str(row["rag_text"])
    parts = [row.get("title"), row.get("target_group"), row.get("fraud_type"),
             row.get("scenario"), row.get("process"), " ".join(_features(row.get("key_features"))),
             row.get("amount_involved"), row.get("region"), row.get("case_year"),
             row.get("case_source")]
    return "；".join(str(item) for item in parts if item not in (None, ""))


def _document(row: dict) -> dict:
    case_id = str(row.get("case_id") or row.get("id"))
    rag_text = _rag_text(row)
    metadata = {
        "doc_id": case_id,
        "case_id": case_id,
        "evidence_id": f"case_{case_id}",
        "title": row.get("title") or f"案件 {case_id}",
        "fraud_type": row.get("fraud_type"),
        "risk_level": row.get("risk_level"),
        "case_source": row.get("case_source"),
        "source_url": row.get("source_url"),
        "region": row.get("region"),
        "target_group": row.get("target_group"),
        "scenario": row.get("scenario"),
        "case_year": row.get("case_year"),
        "amount_involved": _jsonable(row.get("amount_involved")),
        "created_at": _jsonable(row.get("created_at")),
        "updated_at": _jsonable(row.get("updated_at")),
        "summary": rag_text,
        "dimension": "cases",
    }
    return {"id": case_id, "text": rag_text, "metadata": metadata}


def seed_knowledge(store: RagStore) -> int:
    """把 knowledge/seed.json 写入 knowledge 维度（仅 SOURCE_VERIFIED 且未过期）。"""
    today = date.today().isoformat()
    docs = json.loads((ROOT / "knowledge" / "seed.json").read_text(encoding="utf-8"))
    payload = []
    for doc in docs:
        if doc.get("review_status") != "SOURCE_VERIFIED":
            continue
        if doc.get("valid_until") and doc["valid_until"] < today:
            continue
        payload.append({
            "id": doc["doc_id"],
            "text": doc["text"] + " " + " ".join(doc.get("keywords", [])),
            "metadata": {
                "doc_id": doc["doc_id"], "title": doc["title"],
                "source_url": doc["source_url"], "published_at": doc.get("published_at"),
                "reviewed_at": doc.get("reviewed_at"), "valid_until": doc.get("valid_until"),
                "doc_type": "knowledge", "source_tier": doc.get("source_tier"),
                "region": doc.get("region"), "summary": doc["text"],
                "evidence_id": f"kb_{doc['doc_id']}", "dimension": "knowledge",
            },
        })
    written = store.upsert_documents("knowledge", payload)
    print(f"knowledge seed: {len(payload)} documents (store count={written})")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=50)
    parser.add_argument("--dry-run", action="store_true", help="only count source rows")
    parser.add_argument("--seed-knowledge", action="store_true",
                        help="also index knowledge/seed.json into the knowledge dimension")
    parser.add_argument("--rag-dir", default=None)
    args = parser.parse_args(argv)

    store = RagStore(path=args.rag_dir)
    if args.seed_knowledge and not args.dry_run:
        seed_knowledge(store)

    url = os.getenv("JINJING_MYSQL_URL")
    if not url:
        print("JINJING_MYSQL_URL is not set: nothing migrated (SQLite fallback unaffected)")
        return 0
    parsed = make_url(url)
    print(f"source: {parsed.host}:{parsed.port or 3306}/{parsed.database}")
    engine = None
    try:
        engine = create_engine(url, poolclass=NullPool)
        with engine.connect() as connection:
            total = connection.execute(text("SELECT COUNT(*) FROM fraud_cases")).scalar() or 0
            if args.dry_run:
                print(f"fraud_cases rows: {total} (dry-run, no embedding)")
                return 0
            if not store.encoder.is_available():
                print("BGE weights unavailable: 0 documents embedded")
                return 0
            batch_size = max(1, args.batch_size)
            processed = 0
            for offset in range(0, int(total), batch_size):
                rows = connection.execute(text(
                    f"SELECT {COLUMNS} FROM fraud_cases ORDER BY `id` "
                    f"LIMIT {batch_size} OFFSET {offset}"
                )).mappings().all()
                documents = {}
                for row in rows:
                    document = _document(dict(row))
                    documents[document["id"]] = document
                if documents:
                    store.upsert_documents("cases", list(documents.values()))
                processed += len(documents)
                print(f"processed {processed}/{total}")
            print(f"cases collection count: {store.count('cases')}")
    except Exception as exc:  # noqa: BLE001 - 脚本失败给出可读提示，不泄露连接串
        print(f"MySQL migration failed ({type(exc).__name__}): no credentials are printed")
        return 1
    finally:
        if engine is not None:
            engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
