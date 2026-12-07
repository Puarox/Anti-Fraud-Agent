"""运行时护栏测试：远程熔断、规划预算、取消请求与 HTTP 取消路由。"""

import os
import tempfile
import threading
import time
import unittest
import urllib.error
import uuid
from pathlib import Path
from unittest.mock import patch

from jinjing.core.agent import Decision, Investigator, LocalQwenPlanner
from jinjing.core.remote_planner import (FallbackPlanner, RemotePlanner, build_messages,
                                         make_planner)
from jinjing.tools.tool_registry import InvestigationTool
from local_web import app


def manifest():
    return {
        "case_id": str(uuid.uuid4()),
        "observations": [{"evidence_id": "ev_001", "text": "让我转账到安全账户"}],
        "risk_indicators": {"level": "HIGH", "hits": []},
        "media_type": "text",
    }


def _noop_tool(name):
    return InvestigationTool(
        name=name,
        description="Test-only no-op tool.",
        input="none",
        side_effect="read_only",
        available=lambda state: True,
        execute=lambda state, decision: {"status": "HIT", "result": {"echo": decision["query"]}},
        summarize=lambda observation: ("noop", []),
    )


class ToolCycler:
    """每轮选择当前可用的第一个真实工具，用来稳定触发规划次数。"""

    def __init__(self):
        self.calls = 0

    def decide(self, view):
        self.calls += 1
        names = [tool["name"] for tool in view["available_tools"]
                 if tool["name"] not in {"ASK_USER", "FINISH"}]
        if not names:
            return Decision(action="FINISH")
        return Decision(action=names[0], query=f"q{self.calls}")


class RemoteCircuitTest(unittest.TestCase):
    def test_circuit_opens_after_consecutive_failures(self):
        planner = RemotePlanner("key", "http://unused", "fake")
        requests = []

        def always_timeout(messages):
            requests.append(1)
            raise TimeoutError("timeout")

        planner._chat = always_timeout
        with patch.dict(os.environ, {"JINJING_LLM_MAX_FAILURES": "3"}):
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    planner.decide({})
            self.assertEqual(planner.failure_count, 3)
            before = len(requests)
            with self.assertRaisesRegex(RuntimeError, "circuit open"):
                planner.decide({})
        # 每次失败 decide 在内部重试 2 次；熔断后不再产生新请求。
        self.assertEqual(before, 6)
        self.assertEqual(len(requests), before)

    def test_success_clears_failure_count(self):
        planner = RemotePlanner("key", "http://unused", "fake")
        state = {"fail": True}

        def flaky(messages):
            if state["fail"]:
                raise TimeoutError("timeout")
            return '{"action": "FINISH"}'

        planner._chat = flaky
        with patch.dict(os.environ, {"JINJING_LLM_MAX_FAILURES": "3"}):
            with self.assertRaises(RuntimeError):
                planner.decide({})
            self.assertEqual(planner.failure_count, 1)
            state["fail"] = False
            decision = planner.decide({})
        self.assertEqual(decision.action, "FINISH")
        self.assertEqual(planner.failure_count, 0)

    def test_4xx_is_not_retried(self):
        planner = RemotePlanner("key", "http://unused", "fake")
        requests = []

        def unauthorized(messages):
            requests.append(1)
            raise urllib.error.HTTPError("http://unused", 401, "unauthorized", {}, None)

        planner._chat = unauthorized
        with patch.dict(os.environ, {"JINJING_LLM_MAX_FAILURES": "9"}):
            with self.assertRaises(urllib.error.HTTPError):
                planner.decide({})
        self.assertEqual(len(requests), 1)
        self.assertEqual(planner.failure_count, 1)

    def test_remote_user_text_puts_summary_before_observations(self):
        _allowed, user = build_messages({
            "facts": [], "available_tools": [],
            "context_notes": "SEARCH_KNOWLEDGE × 2 · 最近 HIT",
            "tool_observations": [],
        })
        self.assertIn("历史摘要（已压缩）", user)
        self.assertLess(user.index("历史摘要（已压缩）"), user.index("tool_observations"))


class RemoteFailurePolicyTest(unittest.TestCase):
    def test_auto_with_key_returns_remote_without_local_fallback(self):
        with patch.dict(os.environ, {"JINJING_PLANNER": "auto",
                                     "JINJING_LLM_API_KEY": "test-key"}), \
                patch("jinjing.core.remote_planner.LocalQwenPlanner") as local:
            planner = make_planner()
        self.assertIsInstance(planner, RemotePlanner)
        self.assertNotIsInstance(planner, FallbackPlanner)
        local.assert_not_called()

    def test_auto_without_key_does_not_silently_use_local(self):
        with patch.dict(os.environ, {"JINJING_PLANNER": "auto",
                                     "JINJING_LLM_API_KEY": "",
                                     "DEEPSEEK_API_KEY": ""}):
            with self.assertRaises(RuntimeError):
                make_planner()

    def test_explicit_local_mode_still_available(self):
        with patch.dict(os.environ, {"JINJING_PLANNER": "local", "JINJING_LLM_API_KEY": ""}):
            planner = make_planner()
        self.assertIsInstance(planner, LocalQwenPlanner)

    def test_remote_failure_needs_review_and_never_uses_local(self):
        planner = RemotePlanner("key", "http://unused", "fake")

        def always_timeout(messages):
            raise TimeoutError("timeout")

        planner._chat = always_timeout
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"JINJING_LLM_MAX_FAILURES": "9"}), \
                patch("jinjing.core.agent.LocalQwenPlanner") as local:
            with Investigator(planner, Path(directory) / "state.sqlite") as agent:
                report = agent.run(manifest())

        self.assertEqual(report["status"], "NEEDS_REVIEW")
        self.assertEqual(report["trace"][-1]["kind"], "planner_error")
        self.assertEqual(report["trace"][-1]["error_code"], "PLANNER_ERROR")
        self.assertEqual(report["tool_observations"][0]["error_code"], "PLANNER_ERROR")
        local.assert_not_called()


class PlannerBudgetTest(unittest.TestCase):
    def test_planner_budget_exhausts_before_tool_budget(self):
        planner = ToolCycler()
        tools = {"NOOP_A": _noop_tool("NOOP_A"), "NOOP_B": _noop_tool("NOOP_B")}
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"JINJING_MAX_PLANNER_CALLS": "2"}):
            with Investigator(planner, Path(directory) / "state.sqlite",
                              tool_registry=tools) as agent:
                report = agent.run(manifest())

        self.assertEqual(report["status"], "BUDGET_EXHAUSTED")
        self.assertEqual(planner.calls, 2)
        self.assertEqual(report["metrics"]["budget"]["planner_limit"], 2)
        self.assertEqual(report["metrics"]["budget"]["planner_calls"], 2)
        self.assertEqual(report["metrics"]["budget"]["tool_limit"], 8)
        self.assertTrue(any(event["kind"] == "budget" for event in report["trace"]))

    def test_report_contains_context_and_budget_metrics(self):
        planner = ToolCycler()
        tools = {"NOOP_A": _noop_tool("NOOP_A")}
        with tempfile.TemporaryDirectory() as directory:
            with Investigator(planner, Path(directory) / "state.sqlite",
                              tool_registry=tools) as agent:
                report = agent.run(manifest())

        self.assertIn("context", report["metrics"])
        self.assertIn("budget", report["metrics"])
        self.assertEqual(report["metrics"]["budget"]["tool_limit"], 8)
        self.assertEqual(report["metrics"]["budget"]["planner_limit"], 12)
        self.assertIn("planner_fallbacks", report["metrics"])


class CancelAgentTest(unittest.TestCase):
    def test_cancel_before_plan_skips_all_tools(self):
        planner = ToolCycler()
        cancel_event = threading.Event()
        cancel_event.set()
        with tempfile.TemporaryDirectory() as directory:
            with Investigator(planner, Path(directory) / "state.sqlite",
                              tool_registry={"NOOP_A": _noop_tool("NOOP_A")}) as agent:
                report = agent.run(manifest(), cancel_event=cancel_event)

        self.assertEqual(report["status"], "CANCELLED")
        self.assertEqual(report["tool_observations"], [])
        self.assertEqual(planner.calls, 0)
        self.assertEqual(report["metrics"]["budget"]["tool_calls"], 0)
        self.assertEqual(report["trace"][-1]["kind"], "cancel")


class CancelRouteTest(unittest.TestCase):
    def test_http_cancel_route_returns_200_and_job_finishes(self):
        client = app.test_client()
        case = client.post("/api/cases", data={"text": "有人让我转账"}).json
        seen = {}

        def fake_investigation(case_id, job_id=None, cancel_event=None):
            seen["event"] = cancel_event
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    break
                time.sleep(0.01)
            return {"status": "CANCELLED", "tool_observations": []}

        with patch("local_web._perform_investigation", side_effect=fake_investigation):
            submitted = client.post(f"/api/cases/{case['case_id']}/investigation-job")
            self.assertEqual(submitted.status_code, 202)
            job_id = submitted.json["job_id"]
            deadline = time.monotonic() + 5
            while "event" not in seen and time.monotonic() < deadline:
                time.sleep(0.01)

            response = client.post(f"/api/jobs/{job_id}/cancel")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["status"], "CANCELLING")

            deadline = time.monotonic() + 5
            status = None
            while time.monotonic() < deadline:
                status = client.get(f"/api/jobs/{job_id}").json
                if status["status"] == "DONE":
                    break
                time.sleep(0.01)
            else:
                self.fail("cancelled job did not finish")

        self.assertNotIn("cancel_event", status)
        self.assertEqual(status["status"], "DONE")
        self.assertEqual(status["result"]["status"], "CANCELLED")


if __name__ == "__main__":
    unittest.main()
