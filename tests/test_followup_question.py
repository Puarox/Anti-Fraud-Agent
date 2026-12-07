"""补问问题去重：模型复读上一轮问题时，用缺口检查替换或收尾。"""

import unittest

from jinjing.core.agent import Investigator


def make_investigator():
    return Investigator.__new__(Investigator)


class FollowupQuestionTest(unittest.TestCase):
    def test_first_question_is_kept(self):
        state = {"facts": [{"text": "我还没转账"}], "media_type": "text", "decisions": []}
        item = {"action": "ASK_USER", "query": "对方让你做什么操作？", "reason": "r"}
        self.assertEqual(make_investigator()._refine_question(state, item)["query"], "对方让你做什么操作？")

    def test_duplicate_question_is_replaced_by_gap(self):
        state = {
            "facts": [{"text": "我已经转账3000元，三天前，银行卡"}],
            "media_type": "text",
            "decisions": [{"action": "ASK_USER", "query": "你是否已经转账、付款或充值？"}],
        }
        item = {"action": "ASK_USER", "query": "你是否已经转账、付款或充值？", "reason": "x"}
        refined = make_investigator()._refine_question(state, item)
        self.assertEqual(refined["action"], "ASK_USER")
        self.assertNotEqual(refined["query"], item["query"])
        self.assertIn("缺口检查", refined["reason"])

    def test_duplicate_after_all_facts_finishes(self):
        state = {
            "facts": [{"text": "已转账3000元，银行卡，仍在联系对方，没有通过官方渠道核实"}],
            "media_type": "image",  # 非纯文本，避免始终追加“补充原始证据”的缺口
            "decisions": [{"action": "ASK_USER", "query": "问过了"}],
        }
        item = {"action": "ASK_USER", "query": "问过了", "reason": "x"}
        self.assertEqual(make_investigator()._refine_question(state, item)["action"], "FINISH")


if __name__ == "__main__":
    unittest.main()
