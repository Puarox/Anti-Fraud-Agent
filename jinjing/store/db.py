"""Portable relational store: MySQL primary, SQLite fallback.

为什么用 SQLAlchemy Core：同一套表定义和查询能跑在 MySQL 8 与 SQLite 上，不需要 ORM，
也避免 SQLite 专有语法。幂等写入采用“按 case_id 先删子表、再插”，两种后端一致。
连接失败（例如 pymysql 未安装或 MySQL 未启动）只打印提示并回退 SQLite，绝不抛给请求层。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import (Column, ForeignKey, Index, Integer, MetaData, String, Table, Text,
                        UniqueConstraint, create_engine, func, inspect, select, text)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateIndex, CreateTable

log = logging.getLogger(__name__)
DEFAULT_DB = Path(__file__).resolve().parents[2] / "data" / "jinjing.db"
LONG_TEXT = Text().with_variant(LONGTEXT(), "mysql")
MYSQL_KW = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4",
            "mysql_collate": "utf8mb4_unicode_ci"}
_warned: set[str] = set()

metadata = MetaData()
cases = Table(
    "cases", metadata,
    Column("case_id", String(64), primary_key=True),
    Column("risk_level", String(32)),
    Column("media_type", String(32)),
    Column("created_at", String(40), nullable=False),
    Column("updated_at", String(40), nullable=False),
    Index("idx_cases_updated", "updated_at"),
    Index("idx_cases_risk", "risk_level"),
    **MYSQL_KW,
)
evidence = Table(
    "evidence", metadata,
    Column("case_id", String(64), ForeignKey("cases.case_id", ondelete="CASCADE"),
           primary_key=True),
    Column("evidence_id", String(64), primary_key=True),
    Column("type", String(32)),
    Column("text", LONG_TEXT),
    Column("at_ms", Integer),
    Index("idx_evidence_case", "case_id"),
    **MYSQL_KW,
)
decisions = Table(
    "decisions", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("case_id", String(64), ForeignKey("cases.case_id", ondelete="CASCADE"),
           nullable=False),
    Column("seq", Integer, nullable=False),
    Column("action", String(64)),
    Column("query", String(240)),
    Column("reason", Text()),
    UniqueConstraint("case_id", "seq", name="uq_decisions_case_seq"),
    Index("idx_decisions_case", "case_id"),
    **MYSQL_KW,
)
observations = Table(
    "observations", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("case_id", String(64), ForeignKey("cases.case_id", ondelete="CASCADE"),
           nullable=False),
    Column("seq", Integer, nullable=False),
    Column("tool", String(64)),
    Column("status", String(32)),
    Column("error_code", String(64)),
    Column("source", String(128)),
    Column("latency_ms", Integer),
    Column("evidence_ids", Text()),
    UniqueConstraint("case_id", "seq", name="uq_observations_case_seq"),
    Index("idx_observations_case", "case_id"),
    **MYSQL_KW,
)
reports = Table(
    "reports", metadata,
    Column("case_id", String(64), ForeignKey("cases.case_id", ondelete="CASCADE"),
           primary_key=True),
    Column("status", String(32)),
    Column("report_json", LONG_TEXT, nullable=False),
    Column("planner_calls", Integer, default=0),
    Column("tool_calls", Integer, default=0),
    Column("tool_errors", Integer, default=0),
    Column("updated_at", String(40), nullable=False),
    **MYSQL_KW,
)


def _sqlite_url(path: Path | str | None = None) -> str:
    target = Path(path or os.getenv("JINJING_DB") or DEFAULT_DB)
    return "sqlite:///" + target.as_posix()


def requested_url(url: str | None = None) -> str:
    """URL 优先级：显式参数 > JINJING_DB_URL > JINJING_DB/SQLite 默认值。"""
    if url:
        return str(url)
    env_url = os.getenv("JINJING_DB_URL")
    if env_url:
        return env_url
    return _sqlite_url()


def _safe_url(url: str) -> str:
    try:
        from sqlalchemy.engine import make_url
        return make_url(url).render_as_string(hide_password=True)
    except Exception:  # noqa: BLE001
        return "<invalid-url>"


def _build_engine(target: str) -> Engine:
    options = {"poolclass": NullPool}
    if target.startswith("sqlite"):
        options["connect_args"] = {"check_same_thread": False, "timeout": 5}
    engine = create_engine(target, **options)
    if engine.dialect.name == "sqlite":
        from sqlalchemy import event

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))  # 真正验证驱动/网络，而不只是 URL 语法
    _ensure_schema(engine)
    return engine


def _ensure_schema(engine: Engine) -> None:
    """跨后端幂等建表：CREATE TABLE IF NOT EXISTS；索引按实际存在情况补齐。"""
    with engine.begin() as connection:
        for table in metadata.sorted_tables:
            connection.execute(CreateTable(table, if_not_exists=True))
    inspector = inspect(engine)
    with engine.begin() as connection:
        for table in metadata.sorted_tables:
            existing = {item.get("name") for item in inspector.get_indexes(table.name)}
            for index in table.indexes:
                if index.name not in existing:
                    connection.execute(CreateIndex(index))


def _engine(url: str | None = None) -> Engine:
    target = requested_url(url)
    try:
        return _build_engine(target)
    except Exception as exc:  # noqa: BLE001 - 驱动缺失/连接失败都必须降级
        fallback = _sqlite_url()
        if fallback == target:
            raise
        key = _safe_url(target)
        if key not in _warned:
            _warned.add(key)
            message = (f"[jinjing.store] cannot use {key} ({type(exc).__name__}); "
                       f"falling back to {_safe_url(fallback)}")
            print(message)
            log.warning(message)
        return _build_engine(fallback)


def connect(url: str | None = None) -> Connection:
    """返回已建表的连接；调用方负责 close（测试和只读查询使用）。"""
    return _engine(url).connect()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _case_created_at(case_id: str, manifest: dict) -> str:
    if manifest.get("created_at"):
        return str(manifest["created_at"])
    base = Path(os.getenv(
        "JINJING_CASE_DIR", Path(__file__).resolve().parents[2] / "local_cases"
    ))
    try:
        return datetime.fromtimestamp((base / case_id).stat().st_mtime, UTC).isoformat()
    except OSError:
        return _now()


def _evidence_row(case_id: str, item: dict, seq: int) -> dict:
    return {"case_id": case_id, "evidence_id": item.get("evidence_id", f"ev_{seq:03d}"),
            "type": item.get("type"), "text": item.get("text", ""),
            "at_ms": item.get("at_ms", item.get("start_ms"))}


def persist_report(case_id: str, manifest: dict, report: dict,
                   url: str | None = None) -> dict:
    """幂等写入一个案件：upsert 主表，按 case 删除并重写子表与报告快照。"""
    now = _now()
    metrics = report.get("metrics", {})
    risk_level = (manifest.get("risk_indicators", {}) or {}).get("level") or (
        report.get("fraud_risk", {}) or {}
    ).get("level")
    engine = _engine(url)
    try:
        with engine.begin() as connection:
            existing = connection.execute(
                select(cases.c.created_at).where(cases.c.case_id == case_id)
            ).scalar()
            created_at = existing or _case_created_at(case_id, manifest)
            values = {"risk_level": risk_level, "media_type": manifest.get("media_type", "text"),
                      "updated_at": now}
            if existing is None:
                connection.execute(cases.insert().values(
                    case_id=case_id, created_at=created_at, **values))
            else:
                connection.execute(cases.update().where(
                    cases.c.case_id == case_id).values(**values))
            for table in (evidence, decisions, observations, reports):
                connection.execute(table.delete().where(table.c.case_id == case_id))
            evidence_by_id = {}
            for index, item in enumerate(manifest.get("observations", []), 1):
                row = _evidence_row(case_id, item, index)
                evidence_by_id[row["evidence_id"]] = row  # 注入数据可能有重复 evidence_id
            if evidence_by_id:
                connection.execute(evidence.insert(), list(evidence_by_id.values()))
            decision_rows = [{
                "case_id": case_id, "seq": index, "action": item.get("action"),
                "query": item.get("query"), "reason": item.get("reason"),
            } for index, item in enumerate(report.get("decisions", []), 1)]
            if decision_rows:
                connection.execute(decisions.insert(), decision_rows)
            observation_rows = [{
                "case_id": case_id, "seq": index, "tool": item.get("tool"),
                "status": item.get("status"), "error_code": item.get("error_code"),
                "source": item.get("source"), "latency_ms": item.get("latency_ms"),
                "evidence_ids": json.dumps(item.get("evidence_ids") or [], ensure_ascii=False),
            } for index, item in enumerate(report.get("tool_observations", []), 1)]
            if observation_rows:
                connection.execute(observations.insert(), observation_rows)
            connection.execute(reports.insert().values(
                case_id=case_id, status=report.get("status"),
                report_json=json.dumps(report, ensure_ascii=False),
                planner_calls=int(metrics.get("planner_calls", 0) or 0),
                tool_calls=int(metrics.get("tool_calls", 0) or 0),
                tool_errors=int(metrics.get("tool_errors", 0) or 0), updated_at=now))
    finally:
        engine.dispose()
    return {"case_id": case_id, "risk_level": risk_level,
            "evidence": len(evidence_by_id),
            "decisions": len(report.get("decisions", [])),
            "observations": len(report.get("tool_observations", []))}


def get_case(case_id: str, url: str | None = None) -> dict | None:
    engine = _engine(url)
    try:
        with engine.connect() as connection:
            case = connection.execute(
                select(cases).where(cases.c.case_id == case_id)
            ).mappings().first()
            if case is None:
                return None
            evidence_rows = connection.execute(
                select(evidence).where(evidence.c.case_id == case_id)
                .order_by(evidence.c.evidence_id)
            ).mappings().all()
            decision_rows = connection.execute(
                select(decisions.c.seq, decisions.c.action, decisions.c.query,
                       decisions.c.reason)
                .where(decisions.c.case_id == case_id).order_by(decisions.c.seq)
            ).mappings().all()
            observation_rows = connection.execute(
                select(observations.c.seq, observations.c.tool, observations.c.status,
                       observations.c.error_code, observations.c.source,
                       observations.c.latency_ms, observations.c.evidence_ids)
                .where(observations.c.case_id == case_id).order_by(observations.c.seq)
            ).mappings().all()
            report_row = connection.execute(
                select(reports).where(reports.c.case_id == case_id)
            ).mappings().first()
            parsed = []
            for row in observation_rows:
                item = dict(row)
                try:
                    item["evidence_ids"] = json.loads(item.get("evidence_ids") or "[]")
                except (TypeError, ValueError):
                    item["evidence_ids"] = []
                parsed.append(item)
            return {
                "case": dict(case),
                "evidence": [dict(row) for row in evidence_rows],
                "decisions": [dict(row) for row in decision_rows],
                "observations": parsed,
                "report": json.loads(report_row["report_json"]) if report_row else None,
            }
    finally:
        engine.dispose()


def list_cases(limit: int = 20, url: str | None = None) -> list[dict]:
    engine = _engine(url)
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                select(cases, reports.c.status.label("report_status"),
                       reports.c.tool_calls)
                .select_from(cases.outerjoin(reports, reports.c.case_id == cases.c.case_id))
                .order_by(cases.c.updated_at.desc()).limit(max(1, int(limit)))
            ).mappings().all()
            return [dict(row) for row in rows]
    finally:
        engine.dispose()


def stats(url: str | None = None) -> dict:
    """案件数、风险等级分布、工具调用总数与观察平均耗时。"""
    engine = _engine(url)
    try:
        with engine.connect() as connection:
            case_count = connection.execute(
                select(func.count()).select_from(cases)).scalar() or 0
            by_risk = {row[0] or "UNKNOWN": row[1] for row in connection.execute(
                select(cases.c.risk_level, func.count()).group_by(cases.c.risk_level))}
            tool_calls = connection.execute(
                select(func.coalesce(func.sum(reports.c.tool_calls), 0))).scalar() or 0
            average = connection.execute(
                select(func.avg(observations.c.latency_ms))
                .where(observations.c.latency_ms.is_not(None))).scalar()
            return {
                "case_count": int(case_count),
                "by_risk_level": {key: int(value) for key, value in by_risk.items()},
                "tool_calls": int(tool_calls),
                "avg_latency_ms": round(float(average), 2) if average is not None else None,
                "database": _safe_url(str(engine.url)),
            }
    finally:
        engine.dispose()
