"""结束调查后的材料合集：分节、金额、证据、下载接口。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jinjing.core.materials import build_materials


def manifest():
    return {"case_id": "11111111-2222-3333-4444-555555555555", "media_type": "text",
            "risk_indicators": {"level": "UNKNOWN", "hits": []}, "url_checks": [],
            "media_sha256": None,
            "observations": [
                {"evidence_id": "ev_001", "type": "user_text",
                 "text": "三天前通过银行卡转账3000元"},
                {"evidence_id": "ev_002", "type": "user_followup",
                 "text": "对方还要我再交保证金"}]}


class MaterialsTest(unittest.TestCase):
    def test_sections_and_facts(self):
        bundle = build_materials(manifest(), {"fraud_risk": {"level": "UNKNOWN"}})
        text = bundle["markdown"]
        for heading in ("已确认事实", "证据清单", "报案材料", "银行 / 支付机构材料", "需保留的原始材料"):
            self.assertIn(heading, text)
        self.assertIn("3000 元", text)
        self.assertIn("ev_001", text)
        self.assertIn("止付", text)

    def test_download_route(self):
        import jinjing.intake.cases as cases_mod
        import local_web as lw
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch.object(cases_mod, "BASE_DIR", base), patch.object(lw, "BASE_DIR", base):
                case = cases_mod.create_case("三天前银行卡转账3000元")
                report = {"fraud_risk": {"level": "UNKNOWN"}, "status": "COMPLETED"}
                (base / case["case_id"] / "investigation.json").write_text(
                    json.dumps(report), encoding="utf-8")
                client = lw.app.test_client()
                data = client.get(f"/api/cases/{case['case_id']}/materials")
                self.assertEqual(data.status_code, 200)
                self.assertIn("报案材料", data.json["markdown"])
                md = client.get(f"/api/cases/{case['case_id']}/materials.md")
                self.assertEqual(md.status_code, 200)
                self.assertIn("attachment", md.headers["Content-Disposition"])

    def test_pdf_route(self):
        import jinjing.intake.cases as cases_mod
        import local_web as lw
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch.object(cases_mod, "BASE_DIR", base), patch.object(lw, "BASE_DIR", base):
                case = cases_mod.create_case("三天前银行卡转账3000元")
                (base / case["case_id"] / "investigation.json").write_text(
                    json.dumps({"fraud_risk": {"level": "UNKNOWN"}, "status": "COMPLETED"}),
                    encoding="utf-8")
                with patch.object(lw, "_html_to_pdf", return_value=b"%PDF-1.4 fake"):
                    response = lw.app.test_client().get(f"/api/cases/{case['case_id']}/report.pdf")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, "application/pdf")
                self.assertIn("attachment", response.headers["Content-Disposition"])


if __name__ == "__main__":
    unittest.main()
