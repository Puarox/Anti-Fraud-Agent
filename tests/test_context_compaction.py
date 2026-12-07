"""上下文压缩的确定性测试：只看纯函数输出，不调用任何模型或网络。"""

import os
import unittest
from unittest.mock import patch

from jinjing.core.context import compact_state


def observation(tool, status, evidence_ids=(), result=None):
    return {"tool": tool, "status": status, "evidence_ids": list(evidence_ids),
            "result": result or {}}


class ContextCompactionTest(unittest.TestCase):
    def test_recent_three_kept_and_older_compacted_into_notes(self):
        observations = [
            observation("SEARCH_KNOWLEDGE", "ERROR", ["ev_001"]),
            observation("SEARCH_KNOWLEDGE", "HIT", ["ev_001"]),
            observation("SEARCH_KNOWLEDGE", "ERROR"),
            observation("SEARCH_KNOWLEDGE", "DUPLICATE_BLOCKED"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
        ]
        result = compact_state({"observations": observations, "facts": []})

        self.assertEqual(result["recent_observations"], observations[-3:])
        self.assertEqual(len(result["recent_observations"]), 3)
        self.assertIn("SEARCH_KNOWLEDGE × 7", result["context_notes"])
        self.assertIn("最近 HIT", result["context_notes"])
        # 旧 ERROR/DUPLICATE_BLOCKED 都被后续 HIT 覆盖：只计数，不列为现存错误。
        self.assertEqual(result["stats"]["compacted"], 7)
        self.assertEqual(result["stats"]["superseded"], 3)
        self.assertIn("已由后续结果覆盖", result["context_notes"])
        self.assertNotIn("错误 ERROR", result["context_notes"])
        self.assertNotIn("错误 DUPLICATE_BLOCKED", result["context_notes"])

    def test_unsuperseded_error_stays_in_notes(self):
        observations = [
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "HIT"),
            observation("SEARCH_KNOWLEDGE", "ERROR"),
            observation("SEARCH_KNOWLEDGE", "ERROR"),
            observation("SEARCH_KNOWLEDGE", "ERROR"),
            observation("SEARCH_KNOWLEDGE", "ERROR"),
        ]
        result = compact_state({"observations": observations, "facts": []})

        self.assertEqual(result["stats"]["superseded"], 0)
        self.assertIn("错误 ERROR×1", result["context_notes"])
        self.assertNotIn("已由后续结果覆盖", result["context_notes"])

    def test_facts_keep_only_latest_eight(self):
        facts = [{"evidence_id": f"ev_{index:03d}", "text": "x" * 200}
                 for index in range(12)]
        result = compact_state({"observations": [], "facts": facts})

        self.assertEqual(len(result["facts"]), 8)
        self.assertEqual(result["facts"][0]["evidence_id"], "ev_004")
        self.assertEqual(result["facts"][-1]["evidence_id"], "ev_011")
        self.assertTrue(all(len(item["text"]) == 120 for item in result["facts"]))

    def test_notes_are_capped_and_report_omissions(self):
        observations = [observation(f"T{index:02d}", "HIT") for index in range(40)]
        result = compact_state({"observations": observations, "facts": []})

        self.assertLessEqual(len(result["context_notes"]), 600)
        self.assertIn("已省略", result["context_notes"])
        self.assertEqual(result["stats"]["total_observations"], 40)

    def test_total_context_budget_reads_environment(self):
        observations = [observation("SEARCH_KNOWLEDGE", "HIT", ["ev_001"],
                                    result={"summary": "y" * 200})
                        for _ in range(10)]
        facts = [{"evidence_id": f"ev_{index:03d}", "text": "z" * 200} for index in range(5)]
        state = {"observations": observations, "facts": facts}
        default = compact_state(state)
        with patch.dict(os.environ, {"JINJING_CONTEXT_CHARS": "150"}):
            limited = compact_state(state)

        self.assertGreater(default["stats"]["context_chars"], 150)
        self.assertLessEqual(limited["stats"]["context_chars"], 150)


if __name__ == "__main__":
    unittest.main()
