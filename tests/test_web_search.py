"""网页搜索工具：归一化、PII 拦截、开关与可用性。"""

import os
import unittest
from unittest.mock import patch

from jinjing.boundary.web_search import TavilySearch

SAMPLE = {"results": [
    {"title": "27PG 平台风险提示", "url": "https://example.org/1",
     "content": "该平台被多地警方提示为赌博网站", "score": 0.9},
    {"title": "网友举报", "url": "https://example.org/2", "content": "充值后无法提现", "score": 0.7},
]}


def fake(payload):
    return SAMPLE


class WebSearchTest(unittest.TestCase):
    def test_normalizes_results(self):
        result = TavilySearch(api_key="k", client=fake).search("27PG.com 赌博")
        self.assertEqual(result["status"], "HIT")
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["results"][0]["title"], "27PG 平台风险提示")

    def test_blocks_pii_query(self):
        result = TavilySearch(api_key="k", client=fake).search("电话13800138000 是什么平台")
        self.assertEqual(result["status"], "BLOCKED_PII")

    def test_allow_flag_disables_search(self):
        with patch.dict(os.environ, {"JINJING_WEB_SEARCH_ALLOW": "0"}, clear=False):
            search = TavilySearch(api_key="k", client=fake)
            self.assertFalse(search.available)
            self.assertEqual(search.search("abc")["status"], "UNAVAILABLE")

    def test_empty_results_is_miss(self):
        result = TavilySearch(api_key="k", client=lambda payload: {"results": []}).search("abc")
        self.assertEqual(result["status"], "MISS")

    def test_tool_availability_follows_key(self):
        from jinjing.tools.tool_registry import _search_available
        with patch.dict(os.environ, {"JINJING_WEB_SEARCH_ALLOW": "1"}, clear=False):
            with patch("jinjing.boundary.web_search.os.getenv",
                       side_effect=lambda key, default=None: "k" if key == "TAVILY_API_KEY"
                       else ("1" if key == "JINJING_WEB_SEARCH_ALLOW" else default)):
                self.assertTrue(_search_available({"facts": [{"text": "x"}]}))
                self.assertFalse(_search_available({"facts": []}))


if __name__ == "__main__":
    unittest.main()
