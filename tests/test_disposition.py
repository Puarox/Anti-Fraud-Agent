"""最终处理结果：事实提取、结论句、动作与后续步骤。"""

import unittest

from jinjing.core.disposition import build_disposition

BASE = {"risk_indicators": {"level": "UNKNOWN", "hits": []}, "media_type": "text",
        "url_checks": [], "media_sha256": None}


def manifest(*texts):
    return {**BASE, "observations": [
        {"evidence_id": f"ev_{index:03d}", "type": "user_text", "text": text}
        for index, text in enumerate(texts, start=1)]}


class DispositionTest(unittest.TestCase):
    def test_paid_amount_channel_and_actions(self):
        result = build_disposition(manifest("三天前通过银行卡转账3000元"))
        labels = {item["label"]: item["value"] for item in result["confirmed_facts"]}
        self.assertEqual(labels["转账金额"], "3000 元")
        self.assertIn("银行卡", labels["支付渠道"])
        self.assertIn("资金转出", result["verdict"])
        self.assertTrue(result["actions"])
        self.assertTrue(any("止付" in step for step in result["next_steps"]))
        self.assertIn("ev_001", result["evidence_ids"])

    def test_credentials_leak_escalates_and_adds_password_step(self):
        result = build_disposition(manifest("对方拿到了我的银行卡和验证码"))
        self.assertIn("凭据", result["verdict"])
        self.assertTrue(any("修改" in step or "挂失" in step for step in result["next_steps"]))

    def test_no_facts_stays_unknown(self):
        result = build_disposition(manifest("有人加我好友"))
        self.assertIn("不足以判断", result["verdict"])
        self.assertEqual(len(result["unknown_facts"]), 4)

    def test_paid_and_credentials_is_critical(self):
        result = build_disposition(manifest("已转账3000元，对方还说拿到了验证码"))
        self.assertEqual(result["severity"], "CRITICAL")

    def test_model_level_is_considered(self):
        report = {"fraud_risk": {"level": "UNKNOWN"}, "model_risk": {"level": "HIGH"}}
        result = build_disposition(manifest("对方让我再交保证金"), report)
        self.assertEqual(result["severity"], "HIGH")

    def test_amount_without_transfer_context_is_ignored(self):
        # 博彩/充值页面截图里出现“100000元”，但没有转账动词，不能当转账金额
        result = build_disposition(manifest("抢庄牛牛 红包雨 存款 100000元 送3%"))
        labels = [item["label"] for item in result["confirmed_facts"]]
        self.assertNotIn("转账金额", labels)
        self.assertEqual(result["actions"][0]["scenario"], "尚不能确定具体场景")

    def test_medium_without_facts_uses_cautious_verdict(self):
        report = {"fraud_risk": {"level": "UNKNOWN"}, "model_risk": {"level": "MEDIUM"}}
        result = build_disposition(manifest("存款 赚钱 优惠"), report)
        self.assertIn("缺少转账", result["verdict"])


if __name__ == "__main__":
    unittest.main()
