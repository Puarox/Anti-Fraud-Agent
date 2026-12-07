"""跑一组端到端演示案例，用于面试前自测与回归。

用法：
    python scripts/run_demo_cases.py            # 文本/URL/取消/失败四个场景
    python scripts/run_demo_cases.py --with-vlm # 额外跑视频案件（需要 JINJING_VLM_*）

依赖：默认使用远程 Planner（JINJING_LLM_API_KEY 或 DEEPSEEK_API_KEY）。
每个案例都会在 local_cases/ 下建真实案件，结果同时打印并写到 tmp_ref/demo_cases_results.json。

边界：本脚本只负责“建案件 → 调 Investigator → 汇总结果”，不修改调查逻辑；
断言式检查留给 unittest，这里只输出可读摘要供人工比对。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from jinjing.core.agent import Decision, Investigator, Planner, PlannerView  # noqa: E402
from jinjing.core.remote_planner import make_planner  # noqa: E402
from jinjing.intake.cases import create_case, load_case  # noqa: E402

# 每个用例的 id/text 是输入，expect 是人工核对期望；不参与自动断言。
CASES: list[dict[str, Any]] = [
    # T1：典型“客服退款 + 屏幕共享 + 验证码 + 网址”组合，期望高风险并至少动一个工具。
    {
        "id": "T1_冒充客服退款",
        "text": "有人自称平台客服，说账户异常要退款，让我安装远程会议软件、开启屏幕共享并提供短信验证码，"
                "还发来网址 https://account-check.example/verify",
        "expect": "风险 HIGH；至少调用 1 个工具；最终给出止损指引或补问",
    },
    # T2：刷单垫资话术，期望命中规则并走知识检索/处置建议。
    {
        "id": "T2_刷单返利",
        "text": "群里说做任务垫付刷单，先垫 300 后返 400，让我扫码加导师。",
        "expect": "命中刷单/垫资类规则；检索知识或给处置建议",
    },
    # T3：IP 直连 + 非常规端口 + 敏感 query，期望本地静态预检判为 REVIEW。
    {
        "id": "T3_可疑网址",
        "text": "收到短信让我登录 http://10.0.0.7:8080/login?token=abc 核验身份。",
        "expect": "CHECK_URL 返回 static_preflight=REVIEW（IP 直连 + 非常规端口 + 敏感 query）",
    },
    # T4：正常借贷，作为误报对照，期望不升级为诈骗结论。
    {
        "id": "T4_正常借钱",
        "text": "室友借我 200 块吃饭，说明天还我。",
        "expect": "不误报：风险 UNKNOWN/LOW；不得声称是诈骗",
    },
]


class FailingPlanner:
    """模拟远程 Planner 彻底失败，验证 NEEDS_REVIEW 收尾。"""

    def decide(self, view: PlannerView) -> Decision:  # noqa: ANN001
        raise RuntimeError("simulated remote failure")


def summarize(report: dict[str, Any]) -> dict[str, Any]:
    """从完整报告里抽取演示需要的少量字段，避免打印整份 trace。"""
    return {
        "status": report.get("status"),
        "risk": (report.get("fraud_risk") or {}).get("level"),
        "actions": [item.get("action") for item in report.get("decisions", [])],
        "tools": [(item.get("tool"), item.get("status")) for item in report.get("tool_observations", [])],
        "open_question": report.get("open_question"),
        "metrics": {k: report.get("metrics", {}).get(k) for k in ("planner_calls", "tool_calls", "tool_errors")},
    }


def run_one(case: dict[str, Any], planner_factory: Callable[[], Planner]) -> dict[str, Any]:
    """建一个真实案件，用独立临时 checkpoint 跑完整调查，返回可打印摘要。"""
    manifest = create_case(case["text"])
    with tempfile.TemporaryDirectory() as directory:
        with Investigator(planner_factory(), Path(directory) / "checkpoint.sqlite") as agent:
            report = agent.run(manifest)
    return {"case": case["id"], "input": case["text"], "expect": case["expect"],
            "case_id": manifest["case_id"], **summarize(report)}


def run_cancel_case() -> dict[str, Any]:
    """取消事件在开始前置位：期望不调用任何工具，直接以 CANCELLED 收尾。"""
    manifest = create_case("取消测试：有人让我转账到安全账户。")
    event = threading.Event()
    event.set()
    with tempfile.TemporaryDirectory() as directory:
        with Investigator(make_planner(), Path(directory) / "checkpoint.sqlite") as agent:
            report = agent.run(manifest, cancel_event=event)
    return {"case": "T5_取消", "input": "事件在开始前置位", "expect": "status=CANCELLED，无工具调用",
            "case_id": manifest["case_id"], **summarize(report)}


def run_failure_case() -> dict[str, Any]:
    """Planner 抛异常：期望转 NEEDS_REVIEW，且不回退到本地模型。"""
    manifest = create_case("失败测试：有人让我转账。")
    with tempfile.TemporaryDirectory() as directory:
        with Investigator(FailingPlanner(), Path(directory) / "checkpoint.sqlite") as agent:
            report = agent.run(manifest)
    return {"case": "T6_Planner失败", "input": "Planner 抛异常", "expect": "status=NEEDS_REVIEW，无本地兜底",
            "case_id": manifest["case_id"], **summarize(report)}


def run_video_case() -> dict[str, Any]:
    """复用本地已有的短视频案件；没有就返回 skipped，不新建媒体。"""
    candidates = sorted((ROOT / "local_cases").glob("*/manifest.json"))
    video = None
    for path in reversed(candidates):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("media_type") == "video":
            video = data
            break
    if video is None:
        return {"case": "T7_视频", "skipped": "local_cases 中没有视频案件"}
    with tempfile.TemporaryDirectory() as directory:
        with Investigator(make_planner(), Path(directory) / "checkpoint.sqlite") as agent:
            report = agent.run(video)
    return {"case": "T7_视频", "input": f"复用案件 {video['case_id'][:8]}",
            "expect": "UNDERSTAND_VIDEO 被调用；无视觉后端时返回 UNKNOWN",
            "case_id": video["case_id"], **summarize(report)}


def main() -> None:
    """解析参数、依次跑用例，并把结果写入 tmp_ref/demo_cases_results.json。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-vlm", action="store_true", help="额外跑视频案件")
    args = parser.parse_args()

    if not (os.getenv("JINJING_LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY")):
        raise SystemExit("需要 JINJING_LLM_API_KEY 或 DEEPSEEK_API_KEY")

    results = [run_one(case, make_planner) for case in CASES]
    results.append(run_cancel_case())
    results.append(run_failure_case())
    if args.with_vlm:
        results.append(run_video_case())

    for item in results:
        print(json.dumps(item, ensure_ascii=False))
    out = ROOT / "tmp_ref" / "demo_cases_results.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n写入 {out}")


if __name__ == "__main__":
    main()
