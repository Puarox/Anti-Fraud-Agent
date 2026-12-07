"""SQLAlchemy Core persistence: MySQL primary with SQLite fallback.

连接 URL 来自 ``JINJING_DB_URL``；未设置或驱动/连接不可用时回退到 ``JINJING_DB``
（默认 ``data/jinjing.db``）。说明：``review_tickets`` 暂时保留在原
``jinjing/tools/review_queue.py`` 的独立 SQLite 中，本包不迁移、不改动它。
"""

from .db import connect, get_case, list_cases, persist_report, stats

__all__ = ["connect", "get_case", "list_cases", "persist_report", "stats"]
