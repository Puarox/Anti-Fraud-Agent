"""Deterministic video question answering over local OCR/ASR evidence.

This is intentionally *not* another LLM tool loop. A case video is reduced to a
timeline of 3-second windows built from the intake manifest (OCR text attached
to sampled frames, ASR segments with start/end times, and optional captions).
Questions are routed to summary / existence / detail intents, ranked with
jieba + BM25, and answered only from matched text. If text cannot answer an
existence/detail question, an explicitly configured VLM may inspect a handful
of frames; otherwise the answer is ``UNKNOWN`` with the limitation recorded.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import jieba

from ..intake.cases import BASE_DIR, load_case
from .vision import VisionBackend, get_vision_backend

WINDOW_MS = 3000
TOP_K = 3
MAX_SUMMARY_SEGMENTS = 20
MAX_ANSWER_CHARS = 1800

SUMMARY_WORDS = ("讲了什么", "讲了", "内容", "总结", "概述", "说了什么", "什么内容",
                 "summary", "what is this video about", "what happens")
EXISTS_WORDS = ("是否出现", "有没有", "能否看到", "能看到", "是否看到", "是否包含",
                "出现", "看到", "看见", "画面里", "画面中", "is there", "does ",
                "appear", "visible")
STOP_TERMS = {
    "是否", "出现", "有没有", "能否", "看到", "看见", "画面", "视频", "里", "中",
    "有", "的", "吗", "呢", "这个", "这", "那", "一个", "一辆", "一位", "什么",
    "内容", "讲", "了", "请", "帮我", "看看", "可以", "能", "存在", "包含", "是",
    "what", "is", "there", "does", "do", "you", "see", "the", "a", "an", "in",
    "video", "show", "appear", "visible", "about",
}
TARGET_PATTERNS = (
    r"是否(?:出现|看到|看见|存在|包含|有)(.+)",
    r"有没有(?:出现|看到|看见)?(.+)",
    r"能否(?:看到|看见|找到)(.+)",
    r"能(?:看到|看见)(.+)",
    r"画面(?:里|中)?(?:有|出现|是)?(.+)",
    r"视频(?:里|中)(?:有|出现)?(.+)",
    r"(?:does|is there|can you see|do you see)\s+(.+)",
)
UNCERTAIN_MARKERS = ("不知道", "无法判断", "无法确定", "不确定", "不清楚", "看不到",
                     "cannot tell", "not sure", "unknown", "can't tell")


def _dedupe(items):
    return list(dict.fromkeys(item for item in items if item))


def _fmt_ms(at_ms: int) -> str:
    total = max(0, int(at_ms)) // 1000
    return f"{total // 60:02d}:{total % 60:02d}"


def _tokens(text: str) -> list[str]:
    return [token.lower().strip() for token in jieba.lcut(text)
            if token.strip() and re.search(r"\w", token)]


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    return [str(item) for item in value if item]


@dataclass
class VideoIndex:
    """Timeline of text evidence extracted from one case manifest."""

    case_id: str
    segments: list[dict] = field(default_factory=list)
    frames: list[dict] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    case_dir: Path | None = None

    @classmethod
    def from_case(cls, case_id: str) -> "VideoIndex":
        manifest = load_case(case_id)
        return cls.from_manifest(manifest, case_dir=BASE_DIR / case_id)

    @classmethod
    def from_manifest(cls, manifest: dict, case_dir: Path | None = None) -> "VideoIndex":
        """Build a timeline from a manifest only; no video decoding required."""

        observations = manifest.get("observations") or []
        frame_samples = manifest.get("frame_samples") or []
        previews = manifest.get("previews") or []
        tool_status = manifest.get("tool_status") or {}

        frames = []
        for item in frame_samples:
            at_ms = int(item.get("at_ms") or 0)
            frame_name = item.get("file")
            frames.append({
                "at_ms": at_ms,
                "frame": frame_name,
                "path": _resolve_frame_path(case_dir, previews, frame_name, at_ms),
            })
        if not frames:
            for item in previews:
                at_ms = int(item.get("at_ms") or 0)
                frames.append({
                    "at_ms": at_ms,
                    "frame": item.get("file"),
                    "path": _resolve_frame_path(case_dir, previews, item.get("file"), at_ms),
                })
        frames.sort(key=lambda item: item["at_ms"])

        events = []
        for observation in observations:
            kind = observation.get("type")
            text = str(observation.get("text") or "").strip()
            if not text:
                continue
            if kind == "asr":
                start = int(observation.get("start_ms") or 0)
                end = int(observation.get("end_ms") or start)
                events.append(_event(start, end, text, observation, "asr"))
            elif kind == "ocr":
                start = int(observation.get("at_ms") or 0)
                events.append(_event(start, start + 1000, text, observation, "ocr"))
            elif kind in {"caption", "vlm_caption", "vision"}:
                events.append(_caption_event(observation, text, kind))
        for caption in manifest.get("captions") or []:
            text = str(caption.get("text") or "").strip()
            if text:
                events.append(_caption_event(caption, text, "caption"))

        events.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
        segments = _window_events(events, frames)

        limitations = []
        has_asr = any(event["kind"] == "asr" for event in events)
        has_ocr = any(event["kind"] == "ocr" for event in events)
        if not has_asr:
            asr_status = tool_status.get("asr") or "未运行"
            limitations.append(f"该视频无可用语音转写（ASR: {asr_status}）")
        if not has_ocr:
            limitations.append("未检测到视频文字（OCR）")
        if not segments:
            limitations.append("该视频无语音/文字线索")

        return cls(case_id=str(manifest.get("case_id") or ""), segments=segments,
                   frames=frames, limitations=limitations, case_dir=case_dir)


def _resolve_frame_path(case_dir: Path | None, previews: list[dict],
                        frame_name: str | None, at_ms: int) -> Path | None:
    """Prefer the redacted preview so optional uploads avoid raw faces."""

    if case_dir is None:
        return None
    case_dir = Path(case_dir)
    if previews:
        nearest = min(previews, key=lambda item: abs(int(item.get("at_ms") or 0) - at_ms))
        if abs(int(nearest.get("at_ms") or 0) - at_ms) <= WINDOW_MS // 2:
            candidate = case_dir / str(nearest.get("file") or "")
            if candidate.is_file():
                return candidate
    if frame_name:
        candidate = case_dir / "raw_frames" / str(frame_name)
        if candidate.is_file():
            return candidate
    return None


def _event(start: int, end: int, text: str, source: dict, kind: str) -> dict:
    evidence_ids = _as_list(source.get("evidence_id")) or _as_list(source.get("evidence_ids"))
    return {"start_ms": max(0, start), "end_ms": max(start, end), "text": text,
            "evidence_ids": evidence_ids, "kind": kind}


def _caption_event(source: dict, text: str, kind: str) -> dict:
    if source.get("start_ms") is not None:
        start = int(source.get("start_ms") or 0)
        end = int(source.get("end_ms") or start + 1000)
    else:
        start = int(source.get("at_ms") or 0)
        end = start + 1000
    return _event(start, end, text, source, kind)


def _nearest_frame(frames: list[dict], at_ms: int) -> str | None:
    if not frames:
        return None
    nearest = min(frames, key=lambda item: abs(int(item["at_ms"]) - at_ms))
    return nearest.get("frame")


def _window_events(events: list[dict], frames: list[dict]) -> list[dict]:
    """Merge events into 3-second windows, preserving evidence references."""

    buckets: dict[int, dict] = {}
    for event in events:
        start = event["start_ms"]
        bucket = start // WINDOW_MS
        window_start = bucket * WINDOW_MS
        window_end = window_start + WINDOW_MS
        clipped_start = max(window_start, start)
        clipped_end = min(window_end, max(event["end_ms"], clipped_start + 1))
        entry = buckets.setdefault(bucket, {
            "start_ms": clipped_start, "end_ms": clipped_end,
            "texts": [], "evidence_ids": [],
        })
        entry["start_ms"] = min(entry["start_ms"], clipped_start)
        entry["end_ms"] = max(entry["end_ms"], clipped_end)
        if event["text"] not in entry["texts"]:
            entry["texts"].append(event["text"])
        entry["evidence_ids"] = _dedupe(entry["evidence_ids"] + event["evidence_ids"])

    segments = []
    for bucket in sorted(buckets):
        entry = buckets[bucket]
        segment = {
            "at_ms": entry["start_ms"],
            "start_ms": entry["start_ms"],
            "end_ms": entry["end_ms"],
            "text": " ".join(entry["texts"]).strip(),
            "evidence_ids": entry["evidence_ids"],
            "frame": _nearest_frame(frames, entry["start_ms"]),
        }
        if segment["text"]:
            segments.append(segment)
    segments.sort(key=lambda item: item["start_ms"])
    return segments


def _detect_intent(question: str) -> str:
    lowered = question.lower()
    if any(word in lowered for word in SUMMARY_WORDS):
        return "SUMMARY"
    if any(word in lowered for word in EXISTS_WORDS):
        return "EXISTS"
    return "DETAIL"


def _extract_target(question: str) -> str:
    cleaned = question.strip()
    for pattern in TARGET_PATTERNS:
        match = re.search(pattern, cleaned, re.I)
        if match:
            cleaned = match.group(1)
            break
    cleaned = re.sub(r"[？?！!。，,、；;：:\s]+$", "", cleaned)
    return cleaned.strip()


def _query_terms(question: str, intent: str) -> list[str]:
    source = _extract_target(question) if intent == "EXISTS" else question
    terms = []
    for token in _tokens(source):
        if token in STOP_TERMS or not re.search(r"[\w一-鿿]", token):
            continue
        terms.append(token)
    return _dedupe(terms)


def _bm25_rank(segments: list[dict], terms: list[str]) -> list[int]:
    """Return segment indexes ordered by descending BM25 score (ties by time)."""

    if not segments or not terms:
        return []
    documents = [_tokens(segment["text"]) for segment in segments]
    count = len(documents)
    average_length = sum(len(words) for words in documents) / max(count, 1)
    document_frequency = Counter(token for words in documents for token in set(words))
    ranked = []
    for index, words in enumerate(documents):
        frequencies = Counter(words)
        length = max(len(words), 1)
        score = 0.0
        for term in set(terms):
            frequency = frequencies.get(term, 0)
            if not frequency:
                continue
            df = document_frequency.get(term, 0)
            inverse = math.log(1 + (count - df + 0.5) / (df + 0.5))
            score += inverse * frequency * 2.2 / (
                frequency + 1.2 * (0.25 + 0.75 * length / average_length))
        if score > 0:
            ranked.append((score, segments[index]["start_ms"], index))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [index for _, _, index in ranked]


def _public_segment(segment: dict) -> dict:
    return {"start_ms": segment["start_ms"], "end_ms": segment["end_ms"],
            "text": segment["text"], "evidence_ids": list(segment["evidence_ids"])}


def _select_frames(frames: list[dict], limit: int = 4) -> list[dict]:
    usable = [frame for frame in frames if frame.get("path")]
    if len(usable) <= limit:
        return usable
    step = (len(usable) - 1) / (limit - 1)
    return [usable[round(index * step)] for index in range(limit)]


def _uncertain(answer: str) -> bool:
    """优先看模型是否按“结论：是/否/不确定”作答；没有格式时退回关键词判断。

    早期实现只要出现“不知道”就判为不确定，会把
    “不知道。画面中未显示现金”这种带结论的回答误杀，所以这里区分
    纯不确定与“先说不确定、后面仍给出具体判断”的情况。
    """
    text = (answer or "").strip()
    compact = text.replace(" ", "")
    if "结论：不确定" in compact or "结论:不确定" in compact:
        return True
    if any(marker in compact for marker in ("结论：是", "结论：否", "结论:是", "结论:否")):
        return False
    lowered = text.lower()
    if not any(marker in lowered for marker in UNCERTAIN_MARKERS):
        return False
    concrete = ("未出现", "没有出现", "没有看到", "未看到", "未显示", "没有显示",
                "出现了", "可以看到", "画面中", "画面里")
    return not any(marker in text for marker in concrete)


class VideoAnalyst:
    """Answer questions about one case video without inventing facts."""

    def __init__(self, vision: VisionBackend | None = None) -> None:
        self.vision = vision if vision is not None else get_vision_backend()

    def ask(self, case_id: str, question: str) -> dict:
        return self.ask_index(VideoIndex.from_case(case_id), question)

    def ask_index(self, index: VideoIndex, question: str) -> dict:
        question = (question or "").strip()
        intent = _detect_intent(question)
        limitations = list(index.limitations)
        if not getattr(self.vision, "available", False):
            configured = bool(getattr(self.vision, "api_key", "") and getattr(self.vision, "base_url", ""))
            if configured and not getattr(self.vision, "allow_upload", False):
                limitations.append("视觉后端已配置但未允许上传（JINJING_VLM_ALLOW_UPLOAD != 1），仅使用本地线索")
            else:
                limitations.append("视觉语义未配置，仅使用本地 OCR/ASR 线索")

        if not question:
            return self._result(intent, "UNKNOWN", "UNKNOWN：问题为空，无法检索视频。",
                                [], limitations + ["问题为空"])

        if intent == "SUMMARY":
            if not index.segments:
                # 没有语音/文字时，允许视觉后端描述抽样帧（显式开启才可用）。
                if getattr(self.vision, "available", False):
                    frames = _select_frames(index.frames)
                    vision_result = self.vision.describe(
                        frames,
                        "用一两句话描述这段视频的画面内容。人脸可能被去敏模糊，"
                        "请描述可见的场景、物体和动作，不要因为看不清人脸就整体回答不确定。")
                    limitations += list(vision_result.get("limitations") or [])
                    answer = str(vision_result.get("answer") or "").strip()
                    answer = re.sub(r"^结论\s*[:：]\s*(是|否|不确定)\s*", "", answer)
                    if vision_result.get("status") == "HIT" and answer and not _uncertain(answer):
                        limitations.append("该描述仅基于抽样帧，不是对整段视频的完整理解。")
                        limitations.append("视觉后端仅接收去敏预览帧，细节可能被遮挡。")
                        return self._result(intent, "HIT", answer, [], limitations)
                    if answer:
                        limitations.append("视觉描述不确定，仅作为参考，不作为结论。")
                        limitations.append("视觉后端仅接收去敏预览帧，细节可能被遮挡。")
                        return self._result(intent, "UNKNOWN",
                                            f"UNKNOWN：视觉无法确定。{answer}", [], limitations)
                return self._result(intent, "UNKNOWN",
                                    "UNKNOWN：该视频无语音/文字线索。", [], limitations)
            selected = index.segments[:MAX_SUMMARY_SEGMENTS]
            parts = [f"{_fmt_ms(segment['start_ms'])}–{_fmt_ms(segment['end_ms'])} {segment['text']}"
                     for segment in selected]
            answer = "视频内容时间线：" + "；".join(parts)
            if len(answer) > MAX_ANSWER_CHARS:
                answer = answer[:MAX_ANSWER_CHARS].rstrip() + "…"
                limitations.append("摘要已截断，完整内容见命中片段")
            return self._result(intent, "HIT", answer,
                                [_public_segment(segment) for segment in selected], limitations)

        terms = _query_terms(question, intent)
        if not terms:
            return self._result(intent, "UNKNOWN",
                                "UNKNOWN：未能从问题中提取可检索关键词，未做猜测。",
                                [], limitations + ["问题中没有可用于检索的关键词"])

        ranked = _bm25_rank(index.segments, terms)
        if ranked:
            selected = [index.segments[position] for position in ranked[:TOP_K]]
            parts = [f"{_fmt_ms(segment['start_ms'])}–{_fmt_ms(segment['end_ms'])}："
                     f"{segment['text']}"
                     f"（证据 {'、'.join(segment['evidence_ids']) or '无'}）"
                     for segment in selected]
            answer = "命中视频线索：" + "；".join(parts)
            return self._result(intent, "HIT", answer,
                                [_public_segment(segment) for segment in selected], limitations)

        # No text hit: only an explicitly enabled VLM may look at frames.
        if getattr(self.vision, "available", False):
            frames = _select_frames(index.frames)
            vision_result = self.vision.describe(frames, question)
            limitations += list(vision_result.get("limitations") or [])
            if vision_result.get("status") == "HIT" and vision_result.get("answer"):
                answer = str(vision_result["answer"]).strip()
                if not _uncertain(answer):
                    limitations.append("视觉答案仅基于画面，未与本地 OCR/ASR 交叉验证。")
                    limitations.append("视觉后端仅接收去敏预览帧，画面细节可能被遮挡。")
                    return self._result(intent, "HIT", answer, [], limitations)
                limitations.append("视觉后端表示无法确定，未做猜测。")
                return self._result(intent, "UNKNOWN",
                                    f"UNKNOWN：视觉后端无法确定。{answer}", [], limitations)
            limitations.append("视觉后端不可用，未做猜测。")
            return self._result(intent, "UNKNOWN",
                                "UNKNOWN：本地 OCR/ASR 未命中，视觉后端不可用。", [], limitations)

        return self._result(intent, "UNKNOWN",
                            "UNKNOWN：本地 OCR/ASR 未命中，且视觉语义未配置，未做猜测。",
                            [], limitations)

    @staticmethod
    def _result(intent: str, status: str, answer: str,
                segments: list[dict], limitations: list[str]) -> dict:
        return {"answer": answer, "intent": intent, "status": status,
                "segments": segments, "limitations": _dedupe(limitations)}
