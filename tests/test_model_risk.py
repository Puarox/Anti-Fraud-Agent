"""模型风险研判：结构化输出、证据过滤、失败降级。"""

import json
import unittest

from jinjing.core.risk import ModelRiskAssessor, assess_manifest_risk

MANIFEST = {
    "media_type": "text",
    "risk_indicators": {"level": "UNKNOWN", "hits": []},
    "observations": [
        {"evidence_id": "ev_001", "type": "user_text", "text": "我已经转账 3000 元到对方银行卡"},
        {"evidence_id": "ev_002", "type": "user_followup", "text": "对方还要我再交 1.2 万保证金"},
    ],
}


def fake(content: str):
    return lambda payload: content


class ModelRiskTest(unittest.TestCase):
    def test_unconfigured_returns_unknown(self):
        assessor = ModelRiskAssessor(api_key="", client=fake("{}"))
        result = assessor.assess(MANIFEST)
        self.assertEqual(result["level"], "UNKNOWN")
        self.assertIn("未配置", result["rationale"])

    def test_parses_level_and_filters_unknown_evidence(self):
        content = json.dumps({"level": "HIGH", "rationale": "已转账且被要求追加保证金",
                              "evidence_ids": ["ev_002", "ev_999"], "confidence": "medium"})
        result = ModelRiskAssessor(api_key="k", client=fake(content)).assess(MANIFEST, "UNKNOWN")
        self.assertEqual(result["level"], "HIGH")
        self.assertEqual(result["confidence"], "medium")
        self.assertEqual(result["evidence_ids"], ["ev_002"])  # ev_999 不存在，被丢弃
        self.assertTrue(any("不是规则命中" in item for item in result["limitations"]))

    def test_invalid_level_falls_back_to_unknown(self):
        content = json.dumps({"level": "SEVERE", "rationale": "x", "evidence_ids": []})
        result = ModelRiskAssessor(api_key="k", client=fake(content)).assess(MANIFEST)
        self.assertEqual(result["level"], "UNKNOWN")

    def test_non_json_reply_is_contained(self):
        result = ModelRiskAssessor(api_key="k", client=fake("我觉得这像诈骗")).assess(MANIFEST)
        self.assertEqual(result["level"], "UNKNOWN")
        self.assertIn("JSON", result["rationale"])

    def test_call_failure_is_contained(self):
        def boom(payload):
            raise TimeoutError("timeout")
        result = ModelRiskAssessor(api_key="k", client=boom).assess(MANIFEST)
        self.assertEqual(result["level"], "UNKNOWN")
        self.assertIn("TimeoutError", result["rationale"])

    def test_manifest_helper_uses_rule_level(self):
        captured = {}

        def client(payload):
            captured["user"] = payload["messages"][1]["content"]
            return json.dumps({"level": "MEDIUM", "rationale": "r", "evidence_ids": []})

        assessor = ModelRiskAssessor(api_key="k", client=client)
        result = assessor.assess(MANIFEST, "HIGH")
        self.assertEqual(result["level"], "MEDIUM")
        self.assertIn('"rule_level": "HIGH"', captured["user"])


if __name__ == "__main__":
    unittest.main()
