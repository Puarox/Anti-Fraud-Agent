"""补问问题：一律由缺口检查生成，已问过的不再问，够用就收尾。"""

import unittest

from jinjing.core.agent import Investigator


def make_investigator():
    return Investigator.__new__(Investigator)


class FollowupQuestionTest(unittest.TestCase):
    def test_first_question_comes_from_gap_check(self):
        state = {"facts": [{"text": "对方让我按他说的操作一下"}], "media_type": "image",
                 "decisions": []}
        item = {"action": "ASK_USER", "query": "模型自己编的问题", "reason": "r"}
        refined = make_investigator()._refine_question(state, item)
        self.assertEqual(refined["action"], "ASK_USER")
        self.assertIn("转账", refined["query"])  # 第一条缺口是“是否已转账”
        self.assertIn("缺口检查", refined["reason"])

    def test_combined_reask_is_replaced_by_remaining_gap(self):
        state = {
            "facts": [{"text": "我已经转账3000元，银行卡信息泄露"}],
            "media_type": "image",
            "decisions": [{"action": "ASK_USER", "query": "旧问题"}],
        }
        item = {"action": "ASK_USER",
                "query": "你是否已经转账？对方是否已经拿到银行卡？", "reason": "x"}
        refined = make_investigator()._refine_question(state, item)
        self.assertEqual(refined["action"], "ASK_USER")
        self.assertIn("通话", refined["query"])  # 剩下的缺口是“是否仍在联系”
        self.assertNotIn("已经转账", refined["query"])

    def test_all_gaps_covered_finishes(self):
        state = {
            "facts": [{"text": "已转账，银行卡，仍在联系对方，已通过官方渠道核实"}],
            "media_type": "image",
            "decisions": [{"action": "ASK_USER", "query": "问过了"}],
        }
        item = {"action": "ASK_USER", "query": "问过了", "reason": "x"}
        self.assertEqual(make_investigator()._refine_question(state, item)["action"], "FINISH")


if __name__ == "__main__":
    unittest.main()
