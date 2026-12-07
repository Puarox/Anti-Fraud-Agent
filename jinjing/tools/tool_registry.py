"""可扩展的工具注册表：只定义“规划器可选什么、可用条件与执行契约”。

边界：本模块只做注册与薄适配，具体业务逻辑在各 handler 模块
（investigation_tools / response_tools / review_queue / url_check 等）里；
这里不新增业务规则，也不直接改变案件状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .investigation_tools import build_evidence_timeline, check_evidence_gaps, verify_evidence_chain
from .related_media import find_related_videos
from .response_tools import build_response_playbook, prepare_reporting_checklist
from .review_queue import create_ticket
from .url_check import check_url
from ..boundary.url_sandbox import static_preflight


@dataclass(frozen=True)
class InvestigationTool:
    """一个受控工具的静态契约。

    字段用途：
      * name/description/input：暴露给规划器的“叫什么、做什么、要什么输入”；
      * side_effect：read_only / local_compute / local_write 等，供调用方审计副作用；
      * available：基于当前 state 判断本轮是否允许选择该工具；
      * execute：真正执行，接收 (state, decision)，返回统一回执 dict；
      * summarize：把执行回执压成一行摘要与要点列表，供 trace/UI 展示。
    """

    name: str
    description: str
    input: str
    side_effect: str
    available: Callable[[dict[str, Any]], bool]
    execute: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
    summarize: Callable[[dict[str, Any]], tuple[str, list[str]]]

    def planner_spec(self) -> dict[str, Any]:
        """只暴露规划器需要的四个字段。

        输入：无。输出：name/description/input/side_effect 组成的 dict。
        执行函数、可用性判断和摘要函数属于运行时实现细节；放进 prompt 既浪费
        上下文，也会诱导模型讨论“工具怎么实现”而不是“下一步查什么”。
        """
        return {"name": self.name, "description": self.description,
                "input": self.input, "side_effect": self.side_effect}


def _knowledge(state: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    """检索已复核知识：优先混合 RAG，失败时回退 BM25；返回统一工具回执。"""
    from .retrieval import get_knowledge

    query = decision.get("query", "").strip() or " ".join(
        fact.get("text", "") for fact in state.get("facts", []))[:240]
    result = None
    try:
        # 新 RAG 层优先；它自己会在 Chroma/权重缺失时回退，这里再兜一层空结果。
        from ..rag.hybrid import get_hybrid
        # 同时查“已复核知识”和“历史相似案例”；只查 knowledge 会让 257 条案例永远用不上。
        candidate = get_hybrid().search(query, dims=["knowledge", "cases"], k=5)
        if candidate.get("results"):
            result = candidate
    except Exception:  # noqa: BLE001 - 检索增强不能阻断调查主流程
        result = None
    if result is None:
        result = get_knowledge().search(query, limit=3)
    dimensions = sorted({item.get("dimension") for item in result.get("results", [])
                         if item.get("dimension")})
    return {"status": "HIT" if result.get("results") else "MISS",
            "source": "local_rag", "source_version": "+".join(dimensions) or "knowledge",
            "result": result,
            "evidence_ids": [hit.get("evidence_id") for hit in result.get("results", [])],
            "limitations": (["vector_model_unavailable_bm25_fallback"]
                            if result.get("mode") == "BM25_ONLY" else [])}


def _search_available(state: dict[str, Any]) -> bool:
    """搜索工具只在“有事实 + 配了 key + 未被显式关闭”时对 Planner 可见。"""
    if not state.get("facts"):
        return False
    from ..boundary.web_search import get_search
    return get_search().available


def _web_search(state: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    """用已脱敏的查询检索公开网页，用于核实平台、域名或话术。"""
    from ..boundary.web_search import get_search
    query = decision.get("query", "").strip() or " ".join(
        fact.get("text", "") for fact in state.get("facts", []))[:200]
    result = get_search().search(query)
    return {"status": result.get("status", "UNKNOWN"), "source": "tavily_web_search",
            "source_version": "web-search-v1", "result": result,
            "evidence_ids": [fact.get("evidence_id") for fact in state.get("facts", [])
                             if fact.get("evidence_id")],
            "limitations": result.get("limitations", [])}


def _check_url(state: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    """核验案件中真实出现过的 URL；未观察到的 URL 直接拒绝，避免规划器凭空访问。"""
    url = decision.get("query", "").strip()
    if url not in state.get("known_urls", []):
        return {"status": "ERROR", "error_code": "UNOBSERVED_URL",
                "reason": "URL was not observed in this case"}
    result = check_url(url)
    result["static_preflight"] = static_preflight(url)
    evidence_ids = [fact.get("evidence_id") for fact in state.get("facts", [])
                    if url in fact.get("text", "")]
    return {"status": result.get("status", "UNKNOWN"),
            "source": "offline_official_domain_registry", "source_version": "curated-domains-v1",
            "result": result, "evidence_ids": evidence_ids,
            "limitations": [result.get("note", "No live reputation source queried")]}


def _forensics(state: dict[str, Any], _decision: dict[str, Any]) -> dict[str, Any]:
    """按需检查本地媒体来源与质量；找不到源文件时沿用已注入的取证观察。"""
    from ..intake.cases import BASE_DIR
    from ..intake.forensics import inspect_media

    case_dir = BASE_DIR / state["case_id"]
    source = next(iter(case_dir.glob("source.*")), None)
    if source is not None and source.is_file():
        frames = [(case_dir / "raw_frames" / item["file"], item["at_ms"])
                  for item in state.get("frame_samples", [])
                  if (case_dir / "raw_frames" / item["file"]).is_file()]
        result = inspect_media(source, state.get("media_type", "text"), frames)
    else:
        # Injected manifests used by offline graph callers may already carry forensic observations.
        result = state.get("forensics", {"authenticity": "UNKNOWN", "reason": "media_source_unavailable"})
    return {"status": "HIT", "source": "local_media_forensics",
            "source_version": "local-forensics-v2", "result": result,
            "evidence_ids": [fact.get("evidence_id") for fact in state.get("facts", [])
                             if fact.get("evidence_id")],
            "limitations": ["experimental_scores_are_not_authenticity_verdicts"]}


def _timeline(state: dict[str, Any], _decision: dict[str, Any]) -> dict[str, Any]:
    """按媒体时间或入案顺序整理证据时间线。"""
    result = build_evidence_timeline(state.get("facts", []))
    return {"status": "HIT", "source": "case_evidence_manifest",
            "source_version": "evidence-timeline-v1", "result": result,
            "evidence_ids": [item.get("evidence_id") for item in result["events"]
                             if item.get("evidence_id")], "limitations": result["limitations"]}


def _gaps(state: dict[str, Any], _decision: dict[str, Any]) -> dict[str, Any]:
    """找出尚未被提及的关键事实，只生成补问建议，不把“缺失”当成否定结论。"""
    result = check_evidence_gaps(state.get("facts", []), state.get("media_type", "text"))
    return {"status": "HIT", "source": "case_evidence_manifest",
            "source_version": "evidence-gaps-v1", "result": result,
            "evidence_ids": [item.get("evidence_id") for item in state.get("facts", [])
                             if item.get("evidence_id")], "limitations": result["limitations"]}


def _evidence_chain(state: dict[str, Any], _decision: dict[str, Any]) -> dict[str, Any]:
    """检查事实、规则和观察里的证据编号是否都能在案件或知识库中解析。"""
    from .retrieval import get_knowledge

    valid_ids = {f"kb_{doc['doc_id']}" for doc in get_knowledge().docs}
    result = verify_evidence_chain(state.get("facts", []), state.get("rules", {}),
                                  state.get("observations", []), valid_ids)
    return {"status": result["status"], "source": "case_and_knowledge_manifests",
            "source_version": "evidence-chain-v1", "result": result,
            "evidence_ids": [item.get("evidence_id") for item in state.get("facts", [])
                             if item.get("evidence_id")], "limitations": [result["meaning"]]}


def _playbook(state: dict[str, Any], _decision: dict[str, Any]) -> dict[str, Any]:
    """按案件信号返回带官方出处的条件式止损建议。"""
    result = build_response_playbook(state.get("facts", []))
    return {"status": "HIT", "source": "curated_official_response_guidance",
            "source_version": "response-playbook-v1", "result": result,
            "evidence_ids": result["matched_case_evidence_ids"], "limitations": [result["notice"]]}


def _reporting(state: dict[str, Any], _decision: dict[str, Any]) -> dict[str, Any]:
    """整理联系银行/报警前已有的案件材料与仍待补充的细节。"""
    checked_urls = [item.get("result", {}) for item in state.get("observations", [])
                    if item.get("tool") == "CHECK_URL" and item.get("result")]
    result = prepare_reporting_checklist(state.get("facts", []), state.get("rules", {}),
                                        checked_urls, state.get("media_sha256"))
    return {"status": "HIT", "source": "case_evidence_manifest",
            "source_version": "reporting-checklist-v1", "result": result,
            "evidence_ids": [item.get("evidence_id") for item in state.get("facts", [])
                             if item.get("evidence_id")], "limitations": [result["notice"]]}


def _related_videos(state: dict[str, Any], _decision: dict[str, Any]) -> dict[str, Any]:
    """按精确哈希与 OCR/ASR 重合度检索本机历史视频。"""
    result = find_related_videos(state["case_id"])
    return {"status": "HIT" if result["matches"] else "MISS",
            "source": "local_case_manifests", "source_version": "related-video-v1",
            "result": result,
            "evidence_ids": [evidence_id for match in result["matches"]
                             for evidence_id in match["matched_evidence_ids"]],
            "limitations": result["limitations"]}


def _understand_video(state: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    """基于本机 OCR/ASR 时间线回答视频问题；未配置视觉后端时不猜画面语义。"""
    from ..agents.video_analyst import VideoAnalyst

    result = VideoAnalyst().ask(state["case_id"], decision.get("query", ""))
    evidence_ids = [evidence_id for segment in result.get("segments", [])
                    for evidence_id in segment.get("evidence_ids", [])]
    return {"status": result.get("status", "UNKNOWN"), "source": "local_video_analyst",
            "source_version": "video-analyst-v1", "result": result,
            "evidence_ids": list(dict.fromkeys(evidence_ids)),
            "limitations": result.get("limitations", [])}


def _video_summary(observation: dict[str, Any]) -> tuple[str, list[str]]:
    """把视频问答回执压成“状态 + 片段数 + 时间跨度”的一行摘要。"""
    result = observation.get("result") or {}
    status = result.get("status", observation.get("status", "UNKNOWN"))
    segments = result.get("segments") or []
    if not segments:
        return f"视频问答：{status}，无命中片段", []
    start = min(int(segment.get("start_ms", 0)) for segment in segments)
    end = max(int(segment.get("end_ms", 0)) for segment in segments)
    span = f"{start // 60000:02d}:{(start // 1000) % 60:02d}–{end // 60000:02d}:{(end // 1000) % 60:02d}"
    return (f"视频问答：{status}，命中 {len(segments)} 个片段 {span}",
            [str(segment.get("text", ""))[:40] for segment in segments[:3]])


def _review_ticket(state: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    """建立或复用本地人工复核工单；建单只代表已入队，不代表人工已受理。"""
    priority = "URGENT" if state.get("rules", {}).get("level") == "CRITICAL" else "HIGH"
    evidence_ids = [fact.get("evidence_id") for fact in state.get("facts", []) if fact.get("evidence_id")]
    hit_reasons = [hit.get("rule_id", "") for hit in state.get("rules", {}).get("hits", [])]
    media_reason = state.get("forensics", {}).get("reason", "")
    reason = decision.get("query", "").strip() or (
        "风险规则待人工复核：" + "、".join(hit_reasons) if hit_reasons
        else f"媒体线索需要复核：{media_reason or '真实性尚未确认'}")
    result = create_ticket(state["case_id"], reason, evidence_ids, priority)
    return {"status": "HIT", "source": "local_review_queue",
            "source_version": "review-ticket-v1", "result": result,
            "evidence_ids": result["evidence_ids"],
            "limitations": ["工单已建立不代表人工已经受理或完成复核。"]}


def _summary(text: str, items: Callable[[dict[str, Any]], list[str]] | None = None
             ) -> Callable[[dict[str, Any]], tuple[str, list[str]]]:
    """构造一个固定摘要文本的 summarize 函数，可选从回执里提取要点列表。"""
    return lambda result: (text, items(result) if items else [])


def default_tool_registry() -> dict[str, InvestigationTool]:
    """返回内置工具表；调用方可另传工具给 Investigator 扩展注册表。

    输入：无。输出：name -> InvestigationTool 的新 dict（每次调用互不共享）。
    失败模式：不抛异常；单个工具的可用性由 available 在运行时判定。
    """
    # available 只判断“当前 state 是否具备执行前提”（如是否有事实、是否有媒体），
    # 不做风险结论；返回 False 的工具会在规划阶段被过滤，模型看不到它。
    return {
        "SEARCH_KNOWLEDGE": InvestigationTool(
            "SEARCH_KNOWLEDGE", "Search reviewed guidance and similar historical cases (knowledge + cases).",
            "A short question grounded in observed case facts.", "read_only",
            lambda state: bool(state.get("facts")), _knowledge,
            _summary("检索到知识资料", lambda result: [item.get("title", "") for item in result.get("result", {}).get("results", [])[:3]])),
        "CHECK_URL": InvestigationTool(
            "CHECK_URL", "Check an observed URL against an offline registry and local static-risk heuristics.",
            "An exact URL copied from case evidence.", "read_only",
            lambda state: bool(state.get("known_urls")), _check_url,
            lambda result: (f"网址状态：{result.get('result', {}).get('status', result.get('status', 'UNKNOWN'))}；"
                            f"本地预检：{result.get('result', {}).get('static_preflight', {}).get('status', 'UNKNOWN')}", [])),
        "WEB_SEARCH": InvestigationTool(
            "WEB_SEARCH", "Search public web pages to verify a platform, domain or claim; results are leads only.",
            "A short query grounded in observed case facts.", "read_only",
            _search_available, _web_search,
            _summary("检索公开网页",
                     lambda result: [item.get("title", "") for item in
                                     result.get("result", {}).get("results", [])[:3]])),
        "REVIEW_FORENSICS": InvestigationTool(
            "REVIEW_FORENSICS", "On demand, inspect local media provenance, technical quality and available experimental signals.",
            "The case's local original media and sampled frames.", "local_compute",
            lambda state: state.get("media_type") not in {"text", None}, _forensics,
            lambda result: ("复核了本地媒体取证信号；分数不是真伪结论", [])),
        "BUILD_EVIDENCE_TIMELINE": InvestigationTool(
            "BUILD_EVIDENCE_TIMELINE", "Arrange observations by media timestamp or intake order.",
            "Current case observations and evidence IDs.", "read_only",
            lambda state: len(state.get("facts", [])) > 1, _timeline,
            lambda result: (f"整理 {len(result.get('result', {}).get('events', []))} 条证据线索", [])),
        "CHECK_EVIDENCE_GAPS": InvestigationTool(
            "CHECK_EVIDENCE_GAPS", "Find material facts not yet mentioned and suggest follow-up questions.",
            "Redacted case observations.", "read_only",
            lambda state: bool(state.get("facts")) or state.get("media_type") not in {"text", None}, _gaps,
            _summary("检查待确认事实", lambda result: result.get("result", {}).get("suggested_questions", [])[:3])),
        "VERIFY_EVIDENCE_CHAIN": InvestigationTool(
            "VERIFY_EVIDENCE_CHAIN", "Check evidence references against case and knowledge records.",
            "Current evidence, rules and tool observations.", "read_only",
            lambda state: bool(state.get("facts")), _evidence_chain,
            lambda result: (f"证据引用检查：{result.get('result', {}).get('status', 'UNKNOWN')}", [])),
        "GET_RESPONSE_PLAYBOOK": InvestigationTool(
            "GET_RESPONSE_PLAYBOOK", "Return conditional, source-backed next steps for common scam situations.",
            "Current redacted case signals.", "read_only",
            lambda state: bool(state.get("facts")), _playbook,
            _summary("生成分场景止损建议；请确认条件是否适用",
                     lambda result: [item.get("scenario", "") for item in result.get("result", {}).get("branches", [])])),
        "PREPARE_REPORTING_CHECKLIST": InvestigationTool(
            "PREPARE_REPORTING_CHECKLIST", "Organize case evidence and missing details for contacting bank or police.",
            "Case evidence, rule hits, observed URL checks and media hash.", "read_only",
            lambda state: bool(state.get("facts")), _reporting,
            _summary("整理了联系银行/报警前的材料清单",
                     lambda result: result.get("result", {}).get("details_to_prepare", [])[:3])),
        "FIND_RELATED_VIDEOS": InvestigationTool(
            "FIND_RELATED_VIDEOS", "Search local historical videos by exact hash and extracted OCR/ASR overlap.",
            "Current case id and local case manifests.", "local_read_only",
            lambda state: state.get("media_type") == "video", _related_videos,
            _summary("检索本机历史视频候选",
                     lambda result: [f"{item['case_id'][:8]} · {item['basis']}"
                                     for item in result.get("result", {}).get("matches", [])[:3]])),
        "UNDERSTAND_VIDEO": InvestigationTool(
            "UNDERSTAND_VIDEO",
            "Answer a question about this video from its local OCR/ASR timeline; optional VLM only if configured.",
            "A question about this video.", "local_compute",
            lambda state: state.get("media_type") == "video", _understand_video,
            _video_summary),
        "CREATE_REVIEW_TICKET": InvestigationTool(
            "CREATE_REVIEW_TICKET", "Create or reuse a local human-review ticket linked to case evidence.",
            "A concise reason; ticket creation is a local write and does not mean review is complete.", "local_write",
            lambda state: (state.get("rules", {}).get("level") in {"HIGH", "CRITICAL"}
                           or (state.get("media_type") not in {"text", None}
                               and state.get("forensics", {}).get("authenticity") in {"UNKNOWN", "NEEDS_REVIEW"})),
            _review_ticket,
            lambda result: (f"人工复核工单 {result.get('result', {}).get('status')} · {result.get('result', {}).get('priority')}",
                            [result.get("result", {}).get("ticket_id", "")])),
    }
