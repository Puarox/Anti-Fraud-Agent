"""URL 情报探针：同意门、PII 拦截、provider 选择与归一化。"""

import os
import unittest
from unittest.mock import patch

from jinjing.boundary.url_probe import (ThreatBookProbe, UrlscanProbe,
                                        get_probe, probe_url)

SAMPLE = {
    "response_code": 0,
    "data": {
        "https://evil.example/login": {
            "severity": "high",
            "confidence": "high",
            "judgments": ["phishing", "malware"],
            "tags_classes": [{"tags": ["fake-login", "c2"]}],
            "basic": {"url": "https://evil.example/login"},
        }
    },
}


class ThreatBookProbeTest(unittest.TestCase):
    def test_requires_explicit_consent(self):
        calls = []
        probe = ThreatBookProbe(api_key="k", client=lambda payload: calls.append(payload) or SAMPLE)
        result = probe.probe("https://evil.example/login", consent=False)
        self.assertEqual(result["status"], "CONSENT_REQUIRED")
        self.assertEqual(calls, [])

    def test_blocks_url_with_pii_before_sending(self):
        calls = []
        probe = ThreatBookProbe(api_key="k", client=lambda payload: calls.append(payload) or SAMPLE)
        result = probe.probe("https://evil.example/login?phone=13800138000", consent=True)
        self.assertEqual(result["status"], "BLOCKED_PII")
        self.assertEqual(calls, [])

    def test_missing_key_is_not_configured(self):
        with patch.dict(os.environ, {"THREATBOOK_API_KEY": ""}):
            probe = ThreatBookProbe(api_key="", client=lambda payload: SAMPLE)
            result = probe.probe("https://evil.example/login", consent=True)
        self.assertEqual(result["status"], "NOT_CONFIGURED")

    def test_normalizes_malicious_verdict(self):
        probe = ThreatBookProbe(api_key="k", client=lambda payload: SAMPLE)
        result = probe.probe("https://evil.example/login", consent=True)
        self.assertEqual(result["status"], "DONE")
        self.assertEqual(result["verdict"], "malicious")
        self.assertEqual(result["severity"], "high")
        self.assertIn("phishing", result["judgments"])
        self.assertTrue(any("不是司法认定" in item for item in result["limitations"]))

    def test_clean_verdict_when_no_tags(self):
        data = {"response_code": 0, "data": {"https://ok.example/": {"severity": "none",
                                                                    "judgments": []}}}
        probe = ThreatBookProbe(api_key="k", client=lambda payload: data)
        self.assertEqual(probe.probe("https://ok.example/", consent=True)["verdict"], "clean")

    def test_api_error_maps_to_error(self):
        probe = ThreatBookProbe(api_key="k", client=lambda payload: {"response_code": -1,
                                                                    "verbose_msg": "bad key"})
        result = probe.probe("https://evil.example/login", consent=True)
        self.assertEqual(result["status"], "ERROR")
        self.assertIn("bad key", result["reason"])

    def test_network_failure_is_contained(self):
        def boom(payload):
            raise TimeoutError("timeout")
        probe = ThreatBookProbe(api_key="k", client=boom)
        result = probe.probe("https://evil.example/login", consent=True)
        self.assertEqual(result["status"], "ERROR")
        self.assertEqual(result["reason"], "TimeoutError")


class ProviderSelectionTest(unittest.TestCase):
    def test_default_is_threatbook(self):
        with patch.dict(os.environ, {"URL_PROBE_PROVIDER": ""}, clear=False):
            self.assertIsInstance(get_probe(), ThreatBookProbe)

    def test_urlscan_can_be_selected(self):
        with patch.dict(os.environ, {"URL_PROBE_PROVIDER": "urlscan"}, clear=False):
            self.assertIsInstance(get_probe(), UrlscanProbe)

    def test_probe_url_routes_to_provider(self):
        with patch("jinjing.boundary.url_probe.ThreatBookProbe.probe",
                   return_value={"status": "DONE", "provider": "threatbook"}) as mocked:
            result = probe_url("https://evil.example/login", consent=True, provider="threatbook")
        self.assertEqual(result["status"], "DONE")
        mocked.assert_called_once()


class UrlSandboxRouteTest(unittest.TestCase):
    def test_route_requires_consent_and_persists_result(self):
        import tempfile
        from pathlib import Path as _Path
        import jinjing.intake.cases as cases_mod
        import local_web as lw
        from local_web import app

        url = "https://evil.example/login"
        with tempfile.TemporaryDirectory() as directory:
            base = _Path(directory)
            with unittest.mock.patch.object(cases_mod, "BASE_DIR", base),                     unittest.mock.patch.object(lw, "BASE_DIR", base):
                manifest = cases_mod.create_case(f"收到的短信链接 {url}")
                client = app.test_client()
                denied = client.post(f"/api/cases/{manifest['case_id']}/url-sandbox", json={"url": url})
                self.assertEqual(denied.status_code, 400)
                self.assertEqual(denied.json["status"], "CONSENT_REQUIRED")

                fake = {"provider": "threatbook", "status": "DONE", "verdict": "malicious",
                        "severity": "high", "observed_at": "2026-12-07T00:00:00+00:00",
                        "limitations": ["外部情报结论不是司法认定"]}
                with unittest.mock.patch("jinjing.boundary.url_probe.probe_url", return_value=fake):
                    ok = client.post(f"/api/cases/{manifest['case_id']}/url-sandbox",
                                     json={"url": url, "confirm_external_submission": True})
                self.assertEqual(ok.status_code, 202)
                self.assertEqual(ok.json["verdict"], "malicious")
                saved = cases_mod.load_case(manifest["case_id"])
                self.assertEqual(saved["url_checks"][0]["provider"], "threatbook")


if __name__ == "__main__":
    unittest.main()
