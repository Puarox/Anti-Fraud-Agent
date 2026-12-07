"""全链路多模态验证：文本 / 截图 / 语音 / 视频各跑一条，逐环节断言。

用法：
    python scripts/e2e_validate.py            # 需要 JINJING_LLM_API_KEY 或 DEEPSEEK_API_KEY
    python scripts/e2e_validate.py --skip-agent   # 只验预处理/检索/存储，不跑远程 Planner

产物：控制台打印 Markdown 表格，并写 tmp_ref/e2e_matrix.json。
素材自动生成（PIL 截图、Windows TTS 语音、ffmpeg 合成视频），不需要外部数据。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from jinjing.core.agent import Investigator  # noqa: E402
from jinjing.intake.cases import create_case, load_case  # noqa: E402

ASSETS = ROOT / "tmp_ref" / "e2e_assets"
TEXT = (
    "有人自称平台客服，说账户异常要退款，让我共享屏幕并提供验证码 123456，"
    "电话 13800138000，链接 http://10.0.0.7:8080/login?token=abc"
)

rows: list[dict[str, Any]] = []


def check(stage: str, name: str, ok: bool, actual: Any) -> None:
    rows.append({"stage": stage, "check": name, "ok": bool(ok), "actual": str(actual)[:160]})
    print(f"[{'PASS' if ok else 'FAIL'}] {stage} · {name} -> {str(actual)[:120]}")


def build_assets() -> dict[str, Path]:
    """生成四种输入素材；已存在则复用。"""
    ASSETS.mkdir(parents=True, exist_ok=True)
    shot, wav, video = ASSETS / "screenshot.png", ASSETS / "speech.wav", ASSETS / "video.mp4"

    if not shot.exists():
        from PIL import Image, ImageDraw, ImageFont
        font = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 40)
        image = Image.new("RGB", (900, 360), (245, 245, 245))
        draw = ImageDraw.Draw(image)
        for index, line in enumerate(["账户异常 请退款", "屏幕共享 并索要验证码",
                                      "转账到安全账户 50000", "链接 https://evil.example/login"]):
            draw.text((30, 30 + index * 80), line, fill=(20, 20, 20), font=font)
        image.save(shot)

    if not wav.exists():
        script = (
            "Add-Type -AssemblyName System.Speech;"
            "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
            "$s.SelectVoice('Microsoft Huihui Desktop');"
            f"$s.SetOutputToWaveFile('{wav}');"
            "$s.Speak('你好，我是平台客服，你的账户异常，请把验证码告诉我，并转账到安全账户。');"
            "$s.Dispose()"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True,
                       capture_output=True, timeout=60)

    if not video.exists():
        subprocess.run(["ffmpeg", "-y", "-loop", "1", "-i", str(shot), "-i", str(wav),
                        "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                        str(video)], check=True, capture_output=True, timeout=120)
    return {"text": Path("text"), "image": shot, "audio": wav, "video": video}


def make_case(kind: str, asset: Path | None, text: str = TEXT) -> dict[str, Any]:
    if asset is None:
        return create_case(text)
    with asset.open("rb") as handle:
        from werkzeug.datastructures import FileStorage
        return create_case(text, FileStorage(stream=handle, filename=asset.name))


def run_agent(manifest: dict[str, Any], attempts: int = 2) -> dict[str, Any]:
    """跑一次调查；远程 Planner 偶发失败（NEEDS_REVIEW）时重试一次，避免把网络抖动当成链路失败。"""
    from jinjing.core.remote_planner import make_planner
    report: dict[str, Any] = {}
    for _ in range(attempts):
        with tempfile.TemporaryDirectory() as directory:
            with Investigator(make_planner(), Path(directory) / "ck.sqlite") as agent:
                report = agent.run(manifest)
        if report.get("status") != "NEEDS_REVIEW":
            break
    return report


class AlwaysFail:
    def decide(self, view: dict[str, Any]) -> Any:  # noqa: ANN401
        raise RuntimeError("simulated planner failure")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-agent", action="store_true", help="不跑远程 Planner")
    args = parser.parse_args()

    assets = build_assets()

    # ---------- 1. 文本：去敏 / 规则 / URL ----------
    text_case = make_case("text", None)
    text = " ".join(str(item.get("text", "")) for item in text_case["observations"])
    check("预处理", "手机号被替换为占位符", "[PHONE_1]" in text, text[:60])
    check("预处理", "验证码被替换为占位符", "[OTP_1]" in text or "123456" not in text, text[:60])
    check("规则", "安全账户/屏幕共享命中", text_case["risk_indicators"]["level"] in {"HIGH", "CRITICAL"},
          text_case["risk_indicators"]["level"])
    check("预处理", "URL 候选被提取", bool(text_case["url_candidates"]), text_case["url_candidates"])

    from jinjing.boundary.url_sandbox import static_preflight
    preflight = static_preflight("http://10.0.0.7:8080/login?token=abc")
    check("边界", "静态预检判 REVIEW", preflight["status"] == "REVIEW", preflight["signals"] + preflight["sensitive_query_keys"])

    # ---------- 2. 截图：OCR ----------
    image_case = make_case("image", assets["image"])
    ocr_texts = [item for item in image_case["observations"] if item.get("type") == "ocr"]
    check("多模态", "截图 OCR 生成证据", len(ocr_texts) >= 2, [o["text"] for o in ocr_texts][:3])
    check("多模态", "OCR 命中验证码/转账", any("验证码" in o["text"] or "转账" in o["text"] for o in ocr_texts), len(ocr_texts))

    # ---------- 3. 语音：ASR ----------
    audio_case = make_case("audio", assets["audio"])
    asr = [item for item in audio_case["observations"] if item.get("type") == "asr"]
    check("多模态", "语音转写生成片段", bool(asr), (asr[0]["text"][:40] if asr else "无"))
    check("多模态", "ASR 文本进入规则", audio_case["risk_indicators"]["level"] in {"HIGH", "CRITICAL"},
          audio_case["risk_indicators"]["level"])

    # ---------- 4. 视频：抽帧 + OCR + ASR ----------
    video_case = make_case("video", assets["video"])
    kinds = {item.get("type") for item in video_case["observations"]}
    check("多模态", "视频同时产生 OCR 与 ASR", {"ocr", "asr"} <= kinds, sorted(kinds))
    check("多模态", "自适应抽帧 ≥4 帧", len(video_case.get("frame_samples", [])) >= 4,
          len(video_case.get("frame_samples", [])))
    check("多模态", "视频证据数量足以触发压缩", len(video_case["observations"]) > 3,
          len(video_case["observations"]))

    # ---------- 5. RAG 三维度 ----------
    from jinjing.rag.hybrid import get_hybrid
    rag = get_hybrid().search("安全账户 转账", dims=["knowledge", "cases"], k=3)
    check("检索", "RAG 返回结果", bool(rag.get("results")), rag.get("mode"))
    check("检索", "结果带维度与来源", all("dimension" in item for item in rag.get("results", [])),
          [item.get("dimension") for item in rag.get("results", [])])

    # ---------- 6. URL 探针三道门 ----------
    from jinjing.boundary.url_probe import probe_url
    no_consent = probe_url("https://evil.example/login", consent=False)
    check("边界", "探针未确认时拒绝", no_consent["status"] == "CONSENT_REQUIRED", no_consent["status"])
    pii = probe_url("https://evil.example/login?phone=13800138000", consent=True)
    check("边界", "探针拦截含 PII 的 URL", pii["status"] == "BLOCKED_PII", pii["status"])

    # ---------- 7. Agent 运行（文本 + 视频） ----------
    reports: dict[str, dict[str, Any]] = {}
    if not args.skip_agent:
        reports["text"] = run_agent(load_case(text_case["case_id"]))
        reports["video"] = run_agent(load_case(video_case["case_id"]))
        for name, report in reports.items():
            check("Agent", f"{name} 有决策", bool(report.get("decisions")), len(report.get("decisions", [])))
            check("Agent", f"{name} 终止状态合法",
                  report.get("status") in {"COMPLETED", "NEEDS_INPUT", "NEEDS_REVIEW"},
                  report.get("status"))
            real_observations = [item for item in report.get("tool_observations", [])
                                 if item.get("tool") != "planner"]
            check("Agent", f"{name} 工具回执带来源",
                  all(item.get("source") for item in real_observations),
                  [(item.get("tool"), item.get("status")) for item in real_observations])
        video_report = reports["video"]
        context_metrics = video_report.get("metrics", {}).get("context", {})
        check("上下文", "报告含压缩统计", {"compacted_observations", "superseded_observations", "context_chars"}
              <= set(context_metrics), context_metrics)
        from jinjing.core.context import compact_state
        synthetic = {"observations": [
            {"tool": "SEARCH_KNOWLEDGE", "status": s, "evidence_ids": ["ev_001"]}
            for s in ["ERROR", "HIT", "ERROR", "DUPLICATE_BLOCKED", "HIT", "HIT", "HIT", "HIT", "HIT", "HIT"]],
            "facts": [{"evidence_id": "ev_001", "text": "让我转账"}]}
        stats = compact_state(synthetic)["stats"]
        check("上下文", "长历史被压缩且错误被覆盖", stats["compacted"] == 7 and stats["superseded"] == 3, stats)
        check("预算", "报告含两层预算", {"tool_calls", "planner_calls", "tool_limit", "planner_limit"}
              <= set(video_report.get("metrics", {}).get("budget", {})), video_report.get("metrics", {}).get("budget"))

    # ---------- 8. 取消 / 失败路径 ----------
    cancel_manifest = make_case("text", None, "取消测试：转账到安全账户。")
    event = threading.Event(); event.set()
    with tempfile.TemporaryDirectory() as directory:
        with Investigator(AlwaysFail(), Path(directory) / "ck.sqlite") as agent:
            cancelled = agent.run(cancel_manifest, cancel_event=event)
    check("护栏", "取消立即收尾", cancelled.get("status") == "CANCELLED", cancelled.get("status"))

    fail_manifest = make_case("text", None, "失败测试：转账到安全账户。")
    with tempfile.TemporaryDirectory() as directory:
        with Investigator(AlwaysFail(), Path(directory) / "ck.sqlite") as agent:
            failed = agent.run(fail_manifest)
    check("护栏", "Planner 失败转 NEEDS_REVIEW", failed.get("status") == "NEEDS_REVIEW", failed.get("status"))

    # ---------- 9. 结构化存储 ----------
    from jinjing.store.db import persist_report, stats
    with tempfile.TemporaryDirectory() as directory:
        db_url = f"sqlite:///{(Path(directory) / 'e2e.db').as_posix()}"
        target = reports.get("text") or {"status": "COMPLETED", "tool_observations": [], "decisions": [],
                                          "fraud_risk": {"level": "UNKNOWN"}, "metrics": {}}
        persist_report(text_case["case_id"], load_case(text_case["case_id"]), target, url=db_url)
        saved = stats(url=db_url)
        check("存储", "案件写入关系库", saved.get("case_count", 0) >= 1, saved)

    # ---------- 汇总 ----------
    passed = sum(1 for row in rows if row["ok"])
    total = len(rows)
    print(f"\n{passed}/{total} 通过")
    out = ROOT / "tmp_ref" / "e2e_matrix.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"matrix -> {out}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
