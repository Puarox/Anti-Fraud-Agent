"""Local Python Web workbench; never binds to a public network interface."""

from __future__ import annotations

import atexit
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for
import io
import subprocess
import tempfile
from datetime import datetime
from werkzeug.datastructures import FileStorage
from urllib.parse import urlsplit

from jinjing.core.agent import Investigator
from jinjing.core.remote_planner import make_planner
from jinjing.intake.cases import BASE_DIR, add_user_fact, create_case, load_case, preview_path
from jinjing.tools.related_media import find_related_videos
from jinjing.tools.review_queue import create_ticket, list_tickets, update_ticket
from jinjing.boundary.url_sandbox import submit_urlscan_private


app = Flask(__name__)
APP_BUILD = "2026-12-07.18"  # 用于确认浏览器看到的是新代码，而不是旧进程
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024
_agent = None
_agent_lock = threading.Lock()
_job_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jinjing-intake")
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()

TOOL_CATALOG = [
    {"name": "混合知识检索", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "Agent 根据当前疑点组织检索，再将已核对的反诈知识返回规划环。", "availability": "观察后按需选择"},
    {"name": "网址线索静态预检", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "检查案件中实际出现 URL 的主机、混淆特征和敏感参数；不联网、不访问目标站。", "availability": "发现网址时"},
    {"name": "URL 私有沙箱提交", "kind": "用户确认后", "group": "受控外部服务", "description": "用户显式确认后才将 URL 发送 urlscan.io，固定请求 private 可见性；需配置 URLSCAN_API_KEY。", "availability": "必须有明确外送确认"},
    {"name": "分场景止损指引", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "根据疑似转账、凭据泄露和远程控制等线索，提供有官方出处的条件式应对步骤。", "availability": "出现高危线索时"},
    {"name": "报警与银行材料清单", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "把案件已有证据编号和待补信息整理成联系银行或公安机关前的准备清单；不代为提交。", "availability": "需要线下处置时"},
    {"name": "媒体取证汇总", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "Agent 选中后才本机运行媒体质量、C2PA 来源凭证与可用的 AASIST/DFDS 实验信号。", "availability": "案件含媒体且 Agent 选择时"},
    {"name": "补问与 Checkpoint 恢复", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "缺少关键事实时暂停并追问；用户补充后保留案件状态继续调查。", "availability": "信息不足时"},
    {"name": "证据时间线整理", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "按媒体时间戳组织 OCR、ASR 和文本线索；没有时间戳时保留录入顺序并标明未知。", "availability": "有多条证据时"},
    {"name": "关键事实缺口检查", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "检查是否尚未确认转账、验证码/远程控制、联系状态和独立核验，并建议补问。", "availability": "案件事实可用时"},
    {"name": "证据链引用校验", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "校验规则、知识卡和工具观察中的证据编号是否能对应到已知记录。", "availability": "报告生成前"},
    {"name": "本地人工复核工单", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "高风险或媒体真实性未明时创建可追踪工单，保存优先级、原因和关联证据；不冒充人工结论。", "availability": "高风险或不确定时"},
    {"name": "历史相关视频检索", "kind": "Agent 可调", "group": "Agent 可调工具", "description": "在本机历史案件中按文件 SHA-256 与已提取 OCR/ASR 文本找候选相似视频。", "availability": "案件包含视频时"},
    {"name": "本地实时守护进程", "kind": "本地服务", "group": "持续监测", "description": "命令行显式指定监控目录后，稳定文件自动入案、运行 Agent 并归档；不扫描其他目录。", "availability": "用户主动启动时"},
    {"name": "本地隐私去敏", "kind": "自动前置", "group": "自动感知与预处理", "description": "手机号、证件号、邮箱等先替换为稳定占位符，原始映射留在本机。", "availability": "文本入库前"},
    {"name": "截图文字 OCR", "kind": "自动前置", "group": "自动感知与预处理", "description": "RapidOCR 从聊天截图及抽样视频帧提取文字、时间戳和画面坐标。", "availability": "图像或视频"},
    {"name": "二维码内容识别", "kind": "自动前置", "group": "自动感知与预处理", "description": "提取截图或视频帧中的二维码文本，并作为待核验线索去敏保存。", "availability": "图像或视频"},
    {"name": "人脸预览遮挡", "kind": "自动前置", "group": "自动感知与预处理", "description": "本机检测预览中的人脸并模糊处理；遮挡结果需要用户检查。", "availability": "图像或视频"},
    {"name": "视频关键帧抽样", "kind": "自动前置", "group": "自动感知与预处理", "description": "按时间间隔抽样视频帧并绑定时间戳，限制时长和帧数。", "availability": "视频证据"},
    {"name": "离线语音转写", "kind": "自动前置", "group": "自动感知与预处理", "description": "使用本地 Whisper 转写音频；没有本地权重时标记不可用，不上传云端。", "availability": "音频或视频"},
    {"name": "诈骗行为规则", "kind": "自动前置", "group": "自动感知与预处理", "description": "匹配安全账户、验证码、屏幕共享、刷单垫资等规则并关联证据编号。", "availability": "案件入库时"},
    {"name": "网址线索提取", "kind": "自动前置", "group": "自动感知与预处理", "description": "从去敏文本、OCR 和语音证据中提取 URL，供 Agent 选择是否核验。", "availability": "有文本证据时"},
    {"name": "媒体技术质量探测", "kind": "自动前置", "group": "多模态取证信号", "description": "ffprobe 读取时长、编码、分辨率和采样率，辅助判断证据是否足够。", "availability": "有媒体文件时"},
    {"name": "C2PA 来源凭证检查", "kind": "自动前置", "group": "多模态取证信号", "description": "离线检查媒体内容凭证及校验状态；无凭证不能据此判定伪造。", "availability": "依赖与格式可用时"},
    {"name": "AASIST 语音伪造信号", "kind": "实验信号", "group": "多模态取证信号", "description": "对音频输出未校准的研究分数，不作为概率或真伪结论。", "availability": "本地权重可用时"},
    {"name": "DFDS 视频人脸信号", "kind": "实验信号", "group": "多模态取证信号", "description": "对抽样人脸帧输出未校准的实验分数；裁剪流程与训练流程存在差异。", "availability": "视频及权重可用时"},
    {"name": "BM25 关键词召回", "kind": "RAG 子模块", "group": "RAG 检索子模块", "description": "对经过时效筛选的资料做中文分词和 BM25 词项匹配。", "availability": "知识检索时"},
    {"name": "BGE 中文向量召回", "kind": "RAG 子模块", "group": "RAG 检索子模块", "description": "本地 BGE-small-zh 语义向量召回；模型缺失时自动退化为 BM25。", "availability": "本地向量权重可用时"},
    {"name": "查询扩展与 RRF 重排", "kind": "RAG 子模块", "group": "RAG 检索子模块", "description": "按反诈词表扩展查询，融合词法与向量排名，并以 RRF 和关键词加权重排。", "availability": "知识检索时"},
]


def _investigator() -> Investigator:
    global _agent
    if _agent is None:
        _agent = Investigator(make_planner())
    return _agent


@atexit.register
def _close_agent():
    if _agent is not None:
        _agent.close()
    _job_pool.shutdown(wait=False, cancel_futures=True)

@app.get("/")
def index():
    active_tickets = [ticket for ticket in list_tickets(limit=500)
                      if ticket["status"] in {"OPEN", "IN_REVIEW"}][:8]
    return render_template("index.html", tools=TOOL_CATALOG,
                           review_tickets=active_tickets)


def _run_intake_job(job_id: str, text: str, staged: Path | None, filename: str | None) -> None:
    with _jobs_lock:
        _jobs[job_id].update({"status": "RUNNING", "stage": "提取证据"})
    try:
        if staged is None:
            result = create_case(text)
        else:
            with staged.open("rb") as source:
                result = create_case(text, FileStorage(stream=source, filename=filename))
        with _jobs_lock:
            _jobs[job_id].update({"status": "DONE", "stage": "完成", "case_id": result["case_id"]})
    except Exception as exc:
        app.logger.exception("Local intake job failed")
        with _jobs_lock:
            _jobs[job_id].update({"status": "ERROR", "error": type(exc).__name__})
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


@app.post("/api/jobs")
def submit_job():
    text_value = request.form.get("text", "")
    upload = request.files.get("media")
    if not text_value.strip() and (upload is None or not upload.filename):
        return jsonify({"error": "Provide text or one media file"}), 400
    staged = None
    filename = upload.filename if upload is not None and upload.filename else None
    if filename:
        suffix = Path(filename).suffix.lower()
        from jinjing.intake.cases import EXTENSIONS
        if suffix not in EXTENSIONS:
            return jsonify({"error": "Unsupported media file extension"}), 400
        staging_dir = BASE_DIR / "_jobs"
        staging_dir.mkdir(parents=True, exist_ok=True)
        staged = staging_dir / f"{uuid.uuid4()}{suffix}"
        upload.save(staged)
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {"status": "QUEUED", "trace": [], "task": "intake"}
    _job_pool.submit(_run_intake_job, job_id, text_value, staged, filename)
    return jsonify({"job_id": job_id, "status": "QUEUED"}), 202


@app.get("/api/jobs/<job_id>")
def job_status(job_id):
    try:
        job_id = str(uuid.UUID(job_id))
    except ValueError:
        abort(404)
    with _jobs_lock:
        status = _jobs.get(job_id)
        if status is None:
            abort(404)
        # cancel_event 是 threading.Event，不能进 JSON；其余字段照旧返回。
        return jsonify({key: value for key, value in status.items() if key != "cancel_event"})


@app.post("/api/jobs/<job_id>/cancel")
def cancel_job(job_id):
    """请求取消一个 Agent 调查 job（investigation-job/demo）；建案 job 不消费取消事件。"""
    try:
        job_id = str(uuid.UUID(job_id))
    except ValueError:
        abort(404)
    with _jobs_lock:
        job = _jobs.get(job_id)
        if job is None:
            abort(404)
        event = job.get("cancel_event")
        if event is None:
            # 兼容没有预先创建事件的旧 job：补一个，消费方读到后同样生效。
            event = threading.Event()
            job["cancel_event"] = event
        event.set()
    return jsonify({"status": "CANCELLING", "job_id": job_id})


@app.post("/cases")
def create_from_form():
    try:
        result = create_case(request.form.get("text", ""), request.files.get("media"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return redirect(url_for("show_case", case_id=result["case_id"]))


@app.post("/api/cases")
def create_from_api():
    try:
        result = create_case(request.form.get("text", ""), request.files.get("media"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(result), 201


@app.get("/api/cases/<case_id>")
def case_json(case_id):
    try:
        return jsonify(load_case(case_id))
    except (FileNotFoundError, OSError):
        abort(404)


@app.get("/api/review-tickets")
def review_ticket_list():
    return jsonify({"tickets": list_tickets(request.args.get("status"))})


@app.post("/api/cases/<case_id>/review-ticket")
def review_ticket_create(case_id):
    try:
        manifest = load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    data = request.get_json(silent=True) or {}
    evidence = {item.get("evidence_id") for item in manifest.get("observations", [])}
    requested = data.get("evidence_ids", [])
    if not isinstance(requested, list) or any(item not in evidence for item in requested):
        return jsonify({"error": "Evidence IDs must belong to this case"}), 400
    ticket = create_ticket(case_id, data.get("reason", "用户请求人工复核"), requested,
                           data.get("priority", "NORMAL"))
    return jsonify(ticket), 201


@app.patch("/api/review-tickets/<ticket_id>")
def review_ticket_update(ticket_id):
    data = request.get_json(silent=True) or {}
    try:
        result = update_ticket(ticket_id, data.get("status", ""), data.get("reviewer_note", ""))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if result is None:
        abort(404)
    return jsonify(result)


@app.post("/api/cases/<case_id>/url-sandbox")
def url_sandbox_submit(case_id):
    try:
        manifest = load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    data = request.get_json(silent=True) or {}
    url = data.get("url", "")
    observed_urls = set(manifest.get("url_candidates", [])) | {
        item.get("url") for item in manifest.get("url_checks", [])}
    if url not in observed_urls:
        return jsonify({"error": "URL must be observed in this case"}), 400
    if data.get("confirm_external_submission") is not True:
        return jsonify({"status": "CONSENT_REQUIRED",
                        "message": "This sends the full URL to an external threat-intel service. Confirm explicitly to continue."}), 400
    from jinjing.boundary.url_probe import probe_url
    result = probe_url(url, consent=True)
    if result.get("status") in {"DONE", "SUBMITTED"}:
        # 只回填真实结论；NOT_CONFIGURED/ERROR 不写成"已检查"
        manifest.setdefault("url_checks", []).append({
            "url": url, "provider": result.get("provider"), "status": result.get("status"),
            "verdict": result.get("verdict"), "severity": result.get("severity"),
            "observed_at": result.get("observed_at"), "limitations": result.get("limitations"),
        })
        (BASE_DIR / case_id / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return jsonify(result), 202


@app.get("/api/cases/<case_id>/related-videos")
def related_videos_api(case_id):
    try:
        return jsonify(find_related_videos(case_id))
    except (FileNotFoundError, OSError):
        abort(404)


@app.get("/cases/<case_id>")
def show_case(case_id):
    try:
        data = load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    report_file = BASE_DIR / case_id / "investigation.json"
    report = json.loads(report_file.read_text(encoding="utf-8")) if report_file.exists() else None
    observations = report.get("tool_observations", []) if report and not data.get("report_stale") else []
    knowledge_observations = [item for item in observations if item.get("tool") == "SEARCH_KNOWLEDGE"]
    url_observations = [item for item in observations if item.get("tool") == "CHECK_URL"]
    url_candidates = []
    for url in data.get("url_candidates") or [item.get("url", "") for item in data.get("url_checks", [])]:
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""
        url_candidates.append({"url": url, "host": host})
    return render_template("case.html", d=data, report=report, tools=TOOL_CATALOG,
                           knowledge_observations=knowledge_observations,
                           url_observations=url_observations, url_candidates=url_candidates)


@app.post("/api/cases/<case_id>/investigate")
def investigate_api(case_id):
    try:
        load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    return jsonify(_perform_investigation(case_id))


def _perform_investigation(case_id: str, job_id: str | None = None,
                           cancel_event=None) -> dict:
    manifest = load_case(case_id)
    with _agent_lock:
        agent = _investigator()
        if job_id:
            def publish(event: dict) -> None:
                with _jobs_lock:
                    if job_id in _jobs:
                        _jobs[job_id]["trace"].append(event)
                        _jobs[job_id]["stage"] = event.get("action") or event.get("tool") or "观察"
            agent.progress_callback = publish
        try:
            report = agent.run(manifest, cancel_event=cancel_event)
        finally:
            agent.progress_callback = None
    try:
        # 规则只覆盖固定话术；再让模型在已脱敏事实上做一次研判，和规则等级并列展示。
        from jinjing.core.risk import assess_manifest_risk
        report["model_risk"] = assess_manifest_risk(
            manifest, report.get("fraud_risk", {}).get("level"))
        from jinjing.core.disposition import build_disposition
        report["disposition"] = build_disposition(manifest, report)  # 带上模型等级重建
    except Exception:  # noqa: BLE001 - 模型研判失败不能影响已完成的调查
        app.logger.exception("Model risk assessment failed")
        report["model_risk"] = {"level": "UNKNOWN", "rationale": "模型研判失败",
                                "confidence": "low", "evidence_ids": [],
                                "limitations": ["模型研判失败，仅保留规则等级"]}
    (BASE_DIR / case_id / "investigation.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    forensics = next((item.get("result") for item in reversed(report.get("tool_observations", []))
                      if item.get("tool") == "REVIEW_FORENSICS" and item.get("result")), None)
    if forensics is not None:
        manifest["forensics"] = forensics
        manifest.setdefault("tool_status", {})["forensics"] = "DONE"
    url_checks = [item.get("result") for item in report.get("tool_observations", [])
                  if item.get("tool") == "CHECK_URL" and item.get("result")]
    if url_checks:
        # 把 Agent 的网址核验结果回填到 manifest，案件页才能显示最新检查状态。
        manifest["url_checks"] = url_checks
    manifest["report_stale"] = False
    (BASE_DIR / case_id / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    try:
        # 关系库只是旁路持久化；写入失败不能影响已经完成的调查请求。
        from jinjing.store.db import persist_report
        persist_report(case_id, manifest, report)
    except Exception:  # noqa: BLE001
        app.logger.exception("Persisting report to SQLite failed")
    return report


@app.get("/api/store/stats")
def store_stats():
    from jinjing.store.db import stats
    return jsonify(stats())


def _run_agent_job(job_id: str, case_id: str) -> None:
    with _jobs_lock:
        _jobs[job_id].update({"status": "RUNNING", "stage": "Agent 正在规划"})
        cancel_event = _jobs[job_id].get("cancel_event")
    try:
        report = _perform_investigation(case_id, job_id, cancel_event=cancel_event)
        with _jobs_lock:
            # job 生命周期仍是 DONE；请求是否被取消看 report 里的 status=CANCELLED。
            _jobs[job_id].update({"status": "DONE", "stage": "调查完成", "case_id": case_id,
                                  "result": {"status": report.get("status", "UNKNOWN")}})
    except Exception as exc:
        app.logger.exception("Local Agent job failed")
        with _jobs_lock:
            _jobs[job_id].update({"status": "ERROR", "error": type(exc).__name__})


@app.post("/api/cases/<case_id>/investigation-job")
def investigate_job(case_id):
    try:
        load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        # 取消事件随 job 创建，避免“取消请求先到、worker 后读”的竞态。
        _jobs[job_id] = {"status": "QUEUED", "trace": [], "task": "investigation",
                         "cancel_event": threading.Event()}
    _job_pool.submit(_run_agent_job, job_id, case_id)
    return jsonify({"job_id": job_id, "status": "QUEUED"}), 202


@app.get("/chat")
def chat():
    return render_template("chat.html", build=APP_BUILD)


EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)


def _find_browser() -> str | None:
    from pathlib import Path as _Path
    return next((path for path in EDGE_CANDIDATES if _Path(path).is_file()), None)


def _html_to_pdf(html: str) -> bytes:
    """用本机 Edge/Chrome 无头模式把 HTML 打成 PDF。

    选浏览器而不是 reportlab：中文排版、表格分页、CSS 都由浏览器处理，
    不需要额外依赖，也不会在服务器上引入字体路径问题。
    """
    browser = _find_browser()
    if browser is None:
        raise RuntimeError("no headless browser found")
    # 临时目录放在仓库所在盘：C 盘可能已满，PDF 渲染不能因系统临时目录失败。
    with tempfile.TemporaryDirectory(dir=BASE_DIR / "_pdf_tmp") as directory:
        root = Path(directory)
        html_path = root / "report.html"
        pdf_path = root / "report.pdf"
        html_path.write_text(html, encoding="utf-8")
        subprocess.run([
            browser, "--headless=new", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", f"--user-data-dir={root / 'profile'}",
            "--no-pdf-header-footer", f"--print-to-pdf={pdf_path}", html_path.as_uri(),
        ], check=True, capture_output=True, timeout=90)
        if not pdf_path.is_file():
            raise RuntimeError("browser did not produce a PDF")
        return pdf_path.read_bytes()


@app.get("/api/cases/<case_id>/report.pdf")
def report_pdf(case_id):
    """面向用户的 PDF 报告：结论、事实、证据、处置与材料清单。"""
    try:
        manifest = load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    report_path = BASE_DIR / case_id / "investigation.json"
    if not report_path.exists():
        abort(404)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    from jinjing.core.disposition import build_disposition
    disposition = report.get("disposition") or build_disposition(manifest, report)
    severity = str(disposition.get("severity", "UNKNOWN"))
    severity_class = ("high" if severity in {"HIGH", "CRITICAL"}
                      else "medium" if severity == "MEDIUM" else "low")
    evidence = [{"id": fact.get("evidence_id", ""), "type": fact.get("type", ""),
                 "time": fact.get("at_ms", fact.get("start_ms", "")),
                 "text": str(fact.get("text", ""))[:160]}
                for fact in manifest.get("observations", [])[:40]]
    html = render_template("report_pdf.html", case_id=case_id,
                           generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
                           status=report.get("status", "UNKNOWN"),
                           disposition=disposition, severity_class=severity_class,
                           similar_cases=report.get("similar_cases", []),
                           evidence=evidence, metrics=report.get("metrics", {}))
    try:
        data = _html_to_pdf(html)
    except Exception as exc:  # noqa: BLE001 - 浏览器不可用时明确报错
        app.logger.exception("PDF render failed")
        return jsonify({"error": "PDF render failed", "reason": type(exc).__name__}), 503
    return send_file(io.BytesIO(data), mimetype="application/pdf", as_attachment=True,
                     download_name=f"反诈报告_{case_id[:8]}.pdf")


@app.get("/api/cases/<case_id>/materials")
def materials_json(case_id):
    """结束调查后的材料合集（JSON），供前端或外部脚本取用。"""
    try:
        manifest = load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    report_path = BASE_DIR / case_id / "investigation.json"
    if not report_path.exists():
        abort(404)
    from jinjing.core.materials import build_materials
    return jsonify(build_materials(manifest, json.loads(report_path.read_text(encoding="utf-8"))))


@app.get("/api/cases/<case_id>/materials.md")
def materials_markdown(case_id):
    """同上的 Markdown 下载版，直接作为报案/银行材料草稿。"""
    try:
        manifest = load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    report_path = BASE_DIR / case_id / "investigation.json"
    if not report_path.exists():
        abort(404)
    from jinjing.core.materials import build_materials
    bundle = build_materials(manifest, json.loads(report_path.read_text(encoding="utf-8")))
    from urllib.parse import quote
    filename = quote(bundle["filename"])
    return app.response_class(
        bundle["markdown"], mimetype="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})


@app.get("/api/cases/<case_id>/report.json")
def report_json_view(case_id):
    try:
        manifest = load_case(case_id)
    except (FileNotFoundError, OSError):
        abort(404)
    path = BASE_DIR / case_id / "investigation.json"
    if not path.exists():
        abort(404)
    if manifest.get("report_stale"):
        return jsonify({"error": "Report is stale; rerun investigation"}), 409
    return jsonify(json.loads(path.read_text(encoding="utf-8")))


@app.post("/api/demo")
def start_demo():
    demo_text = (
        "合成演示案例：有人自称平台客服，说账户异常要退款，要求安装远程会议软件、开启屏幕共享并提供短信验证码。"
        "对方发来网址 https://account-check.example/verify。"
    )
    case = create_case(demo_text)
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {"status": "QUEUED", "trace": [], "task": "demo", "case_id": case["case_id"],
                         "cancel_event": threading.Event()}
    _job_pool.submit(_run_agent_job, job_id, case["case_id"])
    return jsonify({"job_id": job_id, "case_id": case["case_id"], "status": "QUEUED"}), 202


@app.get("/api/cases/<case_id>/report")
def report_json(case_id):
    try:
        manifest = load_case(case_id)
        if manifest.get("report_stale"):
            return jsonify({"error": "Report is stale; rerun investigation"}), 409
        report = BASE_DIR / case_id / "investigation.json"
        return send_file(report, mimetype="application/json", as_attachment=True,
                         download_name=f"jinjing-{case_id}.json")
    except (FileNotFoundError, OSError):
        abort(404)


@app.post("/cases/<case_id>/investigate")
def investigate_form(case_id):
    response = investigate_api(case_id)
    if response.status_code != 200:
        return response
    return redirect(url_for("show_case", case_id=case_id))


@app.post("/api/cases/<case_id>/reply")
def reply_api(case_id):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(add_user_fact(case_id, data.get("text", "")))
    except (FileNotFoundError, OSError):
        abort(404)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/cases/<case_id>/reply")
def reply_form(case_id):
    try:
        add_user_fact(case_id, request.form.get("text", ""))
    except (FileNotFoundError, OSError):
        abort(404)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return redirect(url_for("show_case", case_id=case_id))


@app.get("/cases/<case_id>/preview/<filename>")
def preview(case_id, filename):
    try:
        return send_file(preview_path(case_id, filename), mimetype="image/jpeg")
    except (FileNotFoundError, OSError):
        abort(404)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5050, debug=False)
