"""确定性的上下文压缩：给规划器一个“够用且不会无限增长”的案件视图。

为什么需要它：Agent 循环里每一轮都会把工具观察重新喂给规划器。观察越多，
prompt 越长，既慢又容易淹没关键线索；而真正重要的通常只是最近几条。
这里只做纯文本摘要，不调用模型，因此可复现、可测试，也不引入额外网络依赖。

压缩策略：
  * 最近 3 条工具观察原样保留（规划器需要看到最新结果细节）；
  * 更早的观察按工具聚合成一行摘要（次数、最近状态、证据编号）；
  * 同工具较早的 ERROR/DUPLICATE_BLOCKED，如果之后同工具成功（HIT/UNKNOWN），
    视为“已被覆盖”，只计数并标注，不当作仍然存在的错误；
  * 摘要有字符上限，超出时按“最近优先”丢弃较早的工具行；
  * facts 只保留最近 8 条，每条最多 120 字；
  * 最后按 JINJING_CONTEXT_CHARS（默认 4000）截断总上下文。

边界：这里只负责“压缩展示”，不决定动作、不新增事实，也不调用模型；
真正的决策仍由 Planner 基于压缩后的 view 做出。
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:  # 仅类型检查时导入，避免 context <-> agent 的运行时循环依赖
    from .agent import InvestigationState

RECENT_KEEP = 3
MAX_FACTS = 8
FACT_CHARS = 120
NOTES_CHARS = 600
DEFAULT_CONTEXT_CHARS = 4000
ERROR_STATUSES = {"ERROR", "DUPLICATE_BLOCKED"}
SUCCESS_STATUSES = {"HIT", "UNKNOWN"}


class ContextStats(TypedDict):
    """压缩统计，供报告 metrics.context 原样引用。"""

    total_observations: int
    compacted: int
    superseded: int
    context_chars: int


class CompactedView(TypedDict):
    """`compact_state` 的返回结构；键名是 Planner 视图的公开契约，不可增删。"""

    facts: list[dict[str, Any]]
    recent_observations: list[dict[str, Any]]
    context_notes: str
    stats: ContextStats


def _env_int(name: str, default: int) -> int:
    """从环境变量读正整数；配置非法时回退默认值，避免压缩逻辑把调查拖垮。"""
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _truncate(text: str, limit: int) -> str:
    """硬截断到 limit 个字符；limit <= 0 时返回空串。"""
    return text if len(text) <= limit else text[:limit]


def _facts_view(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只保留最近 8 条事实，并截断单条文本，避免长证据撑爆上下文。"""
    return [{"evidence_id": fact.get("evidence_id"),
             "text": _truncate(str(fact.get("text", "")), FACT_CHARS)}
            for fact in facts[-MAX_FACTS:]]


def _superseded_flags(observations: list[dict[str, Any]], older_count: int) -> list[bool]:
    """标记较早的错误观察是否已被同工具后续成功结果覆盖。

    “覆盖”只认同工具的 HIT/UNKNOWN：工具换了就不能拿另一个工具的成功
    为这个工具的失败背书。
    """
    flags = [False] * older_count
    for index in range(older_count):
        observation = observations[index]
        if observation.get("status") not in ERROR_STATUSES:
            continue
        tool = observation.get("tool")
        # 只在“同一工具”后续成功时算覆盖；别的工具成功不能替它背书。
        if any(later.get("tool") == tool and later.get("status") in SUCCESS_STATUSES
               for later in observations[index + 1:]):
            flags[index] = True
    return flags


def _tool_line(tool: str, group: list[tuple[int, dict[str, Any]]],
               superseded: list[bool]) -> tuple[str, int]:
    """把一个工具的多条旧观察压成一行；返回（文本，覆盖的观察条数）。"""
    latest_status = group[-1][1].get("status", "UNKNOWN")
    evidence_ids: list[str] = []
    for _, observation in group:
        for evidence_id in observation.get("evidence_ids") or []:
            if evidence_id not in evidence_ids:
                evidence_ids.append(str(evidence_id))
    error_counts: dict[str, int] = {}
    superseded_count = 0
    for index, observation in group:
        status = observation.get("status")
        if status not in ERROR_STATUSES:
            continue
        if superseded[index]:
            superseded_count += 1
        else:
            error_counts[status] = error_counts.get(status, 0) + 1
    parts = [f"{tool} × {len(group)}", f"最近 {latest_status}"]
    if evidence_ids:
        shown = ",".join(evidence_ids[:8])
        if len(evidence_ids) > 8:
            shown += "…"
        parts.append(f"证据 {shown}")
    if error_counts:
        parts.append("错误 " + "/".join(f"{status}×{count}"
                                       for status, count in error_counts.items()))
    line = " · ".join(parts)
    if superseded_count:
        line += f" · {superseded_count} 条错误已由后续结果覆盖"
    return line, len(group)


def _fit_notes(entries: list[tuple[str, int]], limit: int) -> str:
    """把工具摘要行裁到字符上限内；entries 按最近优先排列，丢弃时从最旧开始。"""
    kept = list(entries)
    omitted = 0

    def render() -> str:
        body = "\n".join(line for line, _ in kept)
        if omitted:
            suffix = f"…（已省略 {omitted} 条）"
            return f"{body}\n{suffix}" if body else suffix
        return body

    text = render()
    while kept and len(text) > limit:
        _, count = kept.pop()  # 最旧的一组
        omitted += count
        text = render()
    if len(text) > limit:
        # 单行仍然过长时硬截断，但保留“已省略”提示，利于排查。
        suffix = f"…（已省略 {omitted} 条）" if omitted else ""
        budget = max(0, limit - len(suffix))
        text = _truncate("\n".join(line for line, _ in kept), budget) + suffix
    return text


def _notes_view(older: list[dict[str, Any]], superseded: list[bool]) -> str:
    """按工具聚合旧观察，最近活跃的工具排在前，便于预算不足时先丢最旧的。"""
    groups: dict[str, list[tuple[int, dict]]] = {}
    for index, observation in enumerate(older):
        tool = str(observation.get("tool") or "UNKNOWN")
        groups.setdefault(tool, []).append((index, observation))
    # 工具最后一次出现越晚，越靠前；预算不足时从列表尾部（最旧）丢弃。
    ordered: list[tuple[str, int]] = []
    for tool, group in sorted(groups.items(), key=lambda kv: kv[1][-1][0], reverse=True):
        ordered.append(_tool_line(tool, group, superseded))
    return _fit_notes(ordered, NOTES_CHARS)


def _context_chars(facts: list[dict[str, Any]], notes: str,
                   recent: list[dict[str, Any]]) -> int:
    """总上下文长度：facts/recent 按 JSON 计长，notes 按纯文本计长。"""
    return (len(json.dumps(facts, ensure_ascii=False))
            + len(notes)
            + len(json.dumps(recent, ensure_ascii=False)))


def compact_state(state: InvestigationState) -> CompactedView:
    """把整案状态压成规划器视图。纯函数：同样的 state 得到同样的结果。

    输入：InvestigationState，只读取 facts / observations 等字段，不修改入参。
    输出：含 facts、recent_observations、context_notes、stats 的 CompactedView。
    失败模式：不抛异常；缺失字段按空列表处理，环境变量非法时回退默认上限。
    """
    observations = list(state.get("observations") or [])
    recent = observations[-RECENT_KEEP:]
    older = observations[:-RECENT_KEEP]
    superseded = _superseded_flags(observations, len(older))
    notes = _notes_view(older, superseded)
    facts = _facts_view(list(state.get("facts") or []))

    limit = _env_int("JINJING_CONTEXT_CHARS", DEFAULT_CONTEXT_CHARS)
    # 截断顺序固定为“先摘要 → 再事实 → 最后最近观察”：
    # 旧摘要信息密度最低，最近观察是规划器做下一步判断的直接依据，应最后牺牲。
    if _context_chars(facts, notes, recent) > limit:
        base = (len(json.dumps(facts, ensure_ascii=False))
                + len(json.dumps(recent, ensure_ascii=False)))
        notes = _truncate(notes, max(0, limit - base))
    while facts and _context_chars(facts, notes, recent) > limit:
        facts.pop(0)  # 从最旧的事实开始丢
    while recent and _context_chars(facts, notes, recent) > limit:
        recent.pop(0)  # 最后才动最近观察
    if notes and _context_chars(facts, notes, recent) > limit:
        overflow = _context_chars(facts, notes, recent) - limit
        notes = notes[:max(0, len(notes) - overflow)]

    stats = {
        "total_observations": len(observations),
        "compacted": len(older),
        "superseded": sum(superseded),
        "context_chars": _context_chars(facts, notes, recent),
    }
    return {"facts": facts, "recent_observations": recent,
            "context_notes": notes, "stats": stats}
