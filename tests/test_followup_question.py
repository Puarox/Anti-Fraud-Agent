"""补问：问题基于当前 view 由模型生成；只在重复追问已答事实时介入。"""

import unittest

from jinjing.core.agent import Investigator


def inv():
    return Investigator.__new__(Investigator)


class FollowupQuestionTest(unittest.TestCase):
    def test_new_question_about_uncovered_field_is_kept(self):
        state = {"facts": [{"text": "对方让我按他说的操作一下"}], "media_type": "image",
                 "decisions": []}
        item = {"action": "ASK_USER", "query": "对方是否让你共享屏幕或远程控制手机？",
                "reason": "基于当前线索"}
        refined = inv()._refine_question(state, item)
        self.assertEqual(refined["query"], item["query"])  # 屏幕共享尚未被回答，保留模型的问法

    def test_reasking_answered_field_is_replaced(self):
        state = {"facts": [{"text": "我已经转账3000元，三天前"}], "media_type": "image",
                 "decisions": [{"action": "ASK_USER", "query": "旧问题"}]}
        item = {"action": "ASK_USER", "query": "你是否已经转账、付款或充值？", "reason": "x"}
        refined = inv()._refine_question(state, item)
        self.assertEqual(refined["action"], "ASK_USER")
        self.assertNotIn("转账", refined["query"])
        self.assertIn("缺口检查", refined["reason"])

    def test_combined_reask_of_answered_fields_is_replaced(self):
        state = {"facts": [{"text": "我已经转账3000元，银行卡信息泄露"}],
                 "media_type": "image",
                 "decisions": [{"action": "ASK_USER", "query": "旧问题"}]}
        item = {"action": "ASK_USER",
                "query": "你是否已经转账？对方是否已经拿到银行卡？", "reason": "x"}
        refined = inv()._refine_question(state, item)
        self.assertIn("通话", refined["query"])

    def test_all_fields_covered_finishes(self):
        state = {"facts": [{"text": "已转账，银行卡，仍在联系对方，已通过官方渠道核实"}],
                 "media_type": "image",
                 "decisions": [{"action": "ASK_USER", "query": "问过了"}]}
        item = {"action": "ASK_USER", "query": "问过了", "reason": "x"}
        self.assertEqual(inv()._refine_question(state, item)["action"], "FINISH")

    def test_qa_pairs_pair_questions_with_followups(self):
        state = {"decisions": [{"action": "ASK_USER", "query": "问1"},
                               {"action": "ASK_USER", "query": "问2"}],
                 "facts": [{"type": "user_text", "text": "原始"},
                           {"type": "user_followup", "text": "答1"}]}
        pairs = inv()._qa_pairs(state)
        self.assertEqual(pairs[0], {"question": "问1", "answer": "答1"})
        self.assertIsNone(pairs[1]["answer"])

    def test_followup_cap_stops_asking(self):
        state = {"facts": [{"text": "对方让我操作"}], "media_type": "image",
                 "decisions": [{"action": "ASK_USER", "query": f"问{i}"} for i in range(4)]}
        item = {"action": "ASK_USER", "query": "一个全新的问题", "reason": "x"}
        refined = inv()._refine_question(state, item)
        self.assertEqual(refined["action"], "FINISH")
        self.assertIn("上限", refined["reason"])


if __name__ == "__main__":
    unittest.main()
