"""相似案例抽取：只取 cases 维度、去重、按分数排序。"""

import unittest

from jinjing.core.agent import Investigator

OBS = [{
    "tool": "SEARCH_KNOWLEDGE", "status": "HIT",
    "result": {"results": [
        {"dimension": "knowledge", "doc_id": "kb_1", "title": "官方提醒", "score": 0.9},
        {"dimension": "cases", "doc_id": "CASE_000001", "title": "刷单返利诈骗",
         "summary": "先垫付后返利", "source_url": "https://example.gov/1", "score": 0.03},
        {"dimension": "cases", "doc_id": "CASE_000002", "title": "冒充客服诈骗",
         "summary": "退款为由", "score": 0.02},
        {"dimension": "cases", "doc_id": "CASE_000001", "title": "重复条目", "score": 0.01},
    ]},
}]


class SimilarCasesTest(unittest.TestCase):
    def test_only_cases_and_deduped(self):
        items = Investigator._similar_cases(OBS)
        self.assertEqual([item["case_id"] for item in items], ["CASE_000001", "CASE_000002"])
        self.assertEqual(items[0]["title"], "刷单返利诈骗")

    def test_empty_when_no_search(self):
        self.assertEqual(Investigator._similar_cases([]), [])


if __name__ == "__main__":
    unittest.main()
