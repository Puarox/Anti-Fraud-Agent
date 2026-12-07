"""外部网页搜索（默认 Tavily）：给 Agent 补上"公开信息核实"这一路。

边界：
- 只发送**已经脱敏**的查询文本，不发送媒体或原始证据；
- 发送前再过一次 PII 检查，命中就拒绝；
- 搜索结果属于第三方内容，只作为线索，永远不当作事实依据；
- 没有 key 或显式关闭时工具不可用，Agent 不会看到它。
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

from ..intake.privacy import Redactor

DEFAULT_BASE = "https://api.tavily.com/search"


class TavilySearch:
    name = "tavily"

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 timeout: float = 20.0, client: Any | None = None) -> None:
        self.api_key = api_key if api_key is not None else os.getenv("TAVILY_API_KEY", "")
        self.base_url = (base_url or os.getenv("JINJING_SEARCH_BASE_URL", DEFAULT_BASE)).rstrip("/")
        self.timeout = timeout
        self.client = client

    @property
    def available(self) -> bool:
        allowed = os.getenv("JINJING_WEB_SEARCH_ALLOW", "1") != "0"
        return bool(self.api_key) and allowed

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.client is not None:
            return self.client(payload)
        request = urllib.request.Request(
            self.base_url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read(512 * 1024).decode("utf-8"))

    def search(self, query: str, max_results: int = 5) -> dict[str, Any]:
        base = {"provider": self.name,
                "limitations": ["搜索结果来自第三方网页，不能作为事实或法律依据"]}
        query = (query or "").strip()
        if not query:
            return {**base, "status": "ERROR", "reason": "empty_query"}
        if Redactor().contains_known_pii(query):
            return {**base, "status": "BLOCKED_PII", "reason": "查询中含未脱敏的个人信息"}
        if not self.available:
            return {**base, "status": "UNAVAILABLE", "reason": "未配置 TAVILY_API_KEY 或已关闭搜索"}
        try:
            data = self._post({"query": query[:200], "max_results": max_results,
                               "search_depth": "basic", "include_answer": False})
        except Exception as exc:  # 网络/鉴权失败都降级，不打断调查
            return {**base, "status": "ERROR", "reason": type(exc).__name__}
        results = [{"title": item.get("title", ""), "url": item.get("url", ""),
                    "snippet": (item.get("content") or "")[:200],
                    "score": item.get("score")}
                   for item in (data.get("results") or [])][:max_results]
        return {**base, "status": "HIT" if results else "MISS", "query": query,
                "results": results}


def get_search() -> TavilySearch:
    return TavilySearch()


def search_web(query: str, max_results: int = 5) -> dict[str, Any]:
    return get_search().search(query, max_results)
