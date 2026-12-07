"""外部 URL 情报探针：默认微步在线 ThreatBook，保留 urlscan 适配器。

边界（为什么不放进 Agent 工具）：
- 探针会把**完整 URL** 发给第三方，URL 的 query 里可能带 token、手机号；
  因此必须由用户在页面上显式确认，Agent 只能做离线核验。
- 所有 provider 共用同一道门：确认 → PII 拦截 → 静态预检 → 外送 → 归一化。
- 归一化后的回执带 provider/source/observed_at/limitations，才能写进案件证据。

环境变量（凭据只读环境变量，不落盘）：
  URL_PROBE_PROVIDER   threatbook（默认）/ urlscan
  THREATBOOK_API_KEY   微步 API key
  THREATBOOK_BASE_URL  默认 https://api.threatbook.cn/v3/scene/urls
  URLSCAN_API_KEY      urlscan 适配器沿用旧键
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from typing import Any

from ..intake.privacy import Redactor
from .url_sandbox import static_preflight, submit_urlscan_private

MALICIOUS_TAGS = {
    "phishing", "malware", "scam", "fraud", "c2", "botnet", "spam",
    "gambling", "porn", "mining", "exploit", "ransomware",
}
SEVERITY_RANK = {"none": 0, "info": 1, "low": 2, "medium": 3, "high": 4, "critical": 5}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _gate(url: str, consent: bool) -> dict | None:
    """三道前置检查；返回 None 表示可以外送。"""
    if not consent:
        return {"status": "CONSENT_REQUIRED", "limitations": ["外送完整 URL 需要用户显式确认"]}
    if Redactor().contains_known_pii(url):
        return {"status": "BLOCKED_PII", "limitations": ["URL 含本地识别到的个人信息，未外送"]}
    preflight = static_preflight(url)
    if preflight.get("status") == "ERROR":
        return {"status": "ERROR", "reason": preflight.get("reason"),
                "limitations": ["URL 无法解析或协议不支持"]}
    return None


class ThreatBookProbe:
    """微步在线 URL 情报查询（v3/scene/urls，同步返回结论）。

    只做“查询现有情报”，不提交扫描任务；比 urlscan 的异步提交更适合演示。
    """

    name = "threatbook"

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 timeout: float = 15.0, client: Any | None = None) -> None:
        self.api_key = api_key if api_key is not None else os.getenv("THREATBOOK_API_KEY", "")
        self.base_url = (base_url or os.getenv("THREATBOOK_BASE_URL",
                                                "https://api.threatbook.cn/v3/scene/urls")).rstrip("/")
        self.timeout = timeout
        self.client = client  # 测试注入：client(payload: dict) -> dict

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _post(self, url: str) -> dict:
        payload = {"apikey": self.api_key, "resource": url}
        if self.client is not None:
            return self.client(payload)
        body = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(
            self.base_url, data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read(512 * 1024).decode("utf-8"))

    def probe(self, url: str, consent: bool = False) -> dict:
        blocked = _gate(url, consent)
        if blocked is not None:
            return {"provider": self.name, "observed_at": _now(), **blocked}
        if not self.configured:
            return {"provider": self.name, "status": "NOT_CONFIGURED", "observed_at": _now(),
                    "limitations": ["未设置 THREATBOOK_API_KEY"]}
        try:
            data = self._post(url)
        except Exception as exc:  # 网络/鉴权/解析失败都不抛出到请求层
            return {"provider": self.name, "status": "ERROR", "reason": type(exc).__name__,
                    "observed_at": _now(), "limitations": ["外部情报服务调用失败"]}
        return self._normalize(url, data)

    def _normalize(self, url: str, data: dict) -> dict:
        """把微步的 judgments/severity 归一化成统一的 verdict。"""
        base = {"provider": self.name, "observed_at": _now(),
                "limitations": ["外部情报结论不是司法认定；完整 URL 已外送"]}
        if data.get("response_code") != 0:
            return {**base, "status": "ERROR", "reason": data.get("verbose_msg") or "response_code"}
        entry = (data.get("data") or {}).get(url) or {}
        judgments = [str(item).lower() for item in (entry.get("judgments") or [])]
        severity = str(entry.get("severity") or "none").lower()
        tags: list[str] = []
        for group in entry.get("tags_classes") or []:
            tags.extend(str(tag).lower() for tag in (group.get("tags") or []))
        if any(tag in MALICIOUS_TAGS for tag in judgments + tags):
            verdict = "malicious"
        elif SEVERITY_RANK.get(severity, 0) >= 3:
            verdict = "suspicious"
        elif SEVERITY_RANK.get(severity, 0) <= 1 and not judgments:
            verdict = "clean"
        else:
            verdict = "unknown"
        return {**base, "status": "DONE", "verdict": verdict, "severity": severity,
                "confidence": entry.get("confidence"), "judgments": judgments,
                "tags": sorted(set(tags))[:10], "score": entry.get("score"),
                "final_url": (entry.get("basic") or {}).get("url"),
                "request_id": data.get("data", {}).get("id") if isinstance(data.get("data"), dict) else None}


class UrlscanProbe:
    """保留旧适配器：提交扫描任务（异步），需用户确认 + URLSCAN_API_KEY。"""

    name = "urlscan"

    def probe(self, url: str, consent: bool = False) -> dict:
        blocked = _gate(url, consent)
        if blocked is not None:
            return {"provider": self.name, "observed_at": _now(), **blocked}
        result = submit_urlscan_private(url, explicit_consent=True)
        return {**result, "provider": self.name,
                "observed_at": result.get("observed_at") or _now()}


def get_probe(provider: str | None = None) -> ThreatBookProbe | UrlscanProbe:
    provider = (provider or os.getenv("URL_PROBE_PROVIDER") or "threatbook").lower()
    return UrlscanProbe() if provider == "urlscan" else ThreatBookProbe()


def probe_url(url: str, consent: bool, provider: str | None = None) -> dict:
    return get_probe(provider).probe(url, consent)
