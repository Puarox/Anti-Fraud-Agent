"""Relational persistence: write -> query -> idempotent rewrite for two cases."""

import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from sqlalchemy import text

from jinjing.store.db import connect, get_case, list_cases, persist_report, stats
from local_web import app


def _manifest(case_id, risk, text, media_type="text"):
    return {
        "case_id": case_id,
        "risk_indicators": {"level": risk},
        "media_type": media_type,
        "created_at": "2026-12-01T00:00:00+00:00",
        "observations": [
            {"evidence_id": "ev_001", "type": "user_text", "text": text},
            {"evidence_id": "ev_002", "type": "asr", "text": "补充线索", "at_ms": 1200},
        ],
    }


def _report(case_id, risk, tool_calls=2):
    return {
        "case_id": case_id,
        "status": "COMPLETED",
        "fraud_risk": {"level": risk},
        "metrics": {"planner_calls": 3, "tool_calls": tool_calls, "tool_errors": 1},
        "decisions": [
            {"action": "SEARCH_KNOWLEDGE", "query": "客服退款", "reason": "核实话术"},
            {"action": "FINISH", "query": "", "reason": "证据足够"},
        ],
        "tool_observations": [
            {"tool": "SEARCH_KNOWLEDGE", "status": "HIT", "source": "knowledge/seed.json",
             "latency_ms": 10, "evidence_ids": ["ev_001"]},
            {"tool": "CHECK_URL", "status": "ERROR", "error_code": "UNOBSERVED_URL",
             "source": "local", "latency_ms": 20, "evidence_ids": []},
        ],
    }


class StorePersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jinjing-db-")
        self.db_file = os.path.join(self.tmp, "test.db")
        self.env = patch.dict(os.environ, {
            "JINJING_DB": self.db_file,
            "JINJING_DB_URL": "",  # 测试只走 SQLite 回退路径
        })
        self.env.start()
        self.case_a = "11111111-1111-4111-8111-111111111111"
        self.case_b = "22222222-2222-4222-8222-222222222222"

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _persist_both(self):
        persist_report(self.case_a, _manifest(self.case_a, "HIGH", "客服要求屏幕共享"),
                       _report(self.case_a, "HIGH", tool_calls=2))
        persist_report(self.case_b, _manifest(self.case_b, "CRITICAL", "转账到安全账户", "audio"),
                       _report(self.case_b, "CRITICAL", tool_calls=4))

    def test_write_and_query_two_cases(self):
        self._persist_both()
        first = get_case(self.case_a)
        self.assertEqual(first["case"]["risk_level"], "HIGH")
        self.assertEqual(len(first["evidence"]), 2)
        self.assertEqual(len(first["decisions"]), 2)
        self.assertEqual(first["observations"][0]["evidence_ids"], ["ev_001"])
        self.assertEqual(first["report"]["status"], "COMPLETED")
        self.assertEqual({item["case_id"] for item in list_cases(10)},
                         {self.case_a, self.case_b})

        summary = stats()
        self.assertEqual(summary["case_count"], 2)
        self.assertEqual(summary["by_risk_level"], {"HIGH": 1, "CRITICAL": 1})
        self.assertEqual(summary["tool_calls"], 6)
        self.assertEqual(summary["avg_latency_ms"], 15.0)

    def test_rewrite_is_idempotent(self):
        self._persist_both()
        updated = _manifest(self.case_a, "CRITICAL", "补充：已经转账")
        updated["created_at"] = "2030-01-01T00:00:00+00:00"  # 不应覆盖首次创建时间
        persist_report(self.case_a, updated, _report(self.case_a, "CRITICAL", tool_calls=5))
        persist_report(self.case_a, updated, _report(self.case_a, "CRITICAL", tool_calls=5))

        with connect() as connection:
            self.assertEqual(connection.execute(
                text("SELECT COUNT(*) FROM cases")).scalar(), 2)
            counts = {table: connection.execute(
                text(f"SELECT COUNT(*) FROM {table} WHERE case_id=:case_id"),
                {"case_id": self.case_a},
            ).scalar() for table in ("evidence", "decisions", "observations", "reports")}
        self.assertEqual(counts, {"evidence": 2, "decisions": 2,
                                  "observations": 2, "reports": 1})
        stored = get_case(self.case_a)
        self.assertEqual(stored["case"]["risk_level"], "CRITICAL")
        self.assertEqual(stored["case"]["created_at"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(stats()["tool_calls"], 9)

    def test_stats_endpoint_reads_same_store(self):
        self._persist_both()
        response = app.test_client().get("/api/store/stats")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["case_count"], 2)
        self.assertEqual(response.json["by_risk_level"]["CRITICAL"], 1)

    def test_missing_mysql_driver_falls_back_to_sqlite(self):
        os.environ["JINJING_DB_URL"] = "mysql+missing_driver://127.0.0.1:3306/test"
        output = io.StringIO()
        with redirect_stdout(output):
            persist_report(self.case_a, _manifest(self.case_a, "HIGH", "客服退款"),
                           _report(self.case_a, "HIGH"))
        self.assertIn("falling back", output.getvalue())
        self.assertEqual(get_case(self.case_a)["case"]["risk_level"], "HIGH")
        self.assertTrue(stats()["database"].startswith("sqlite"))


if __name__ == "__main__":
    unittest.main()
