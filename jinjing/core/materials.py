"""结束调查后生成的"报案 / 银行查询"材料合集。

输入是已脱敏的案件 manifest 与报告；输出一份可直接复制/下载的 Markdown。
全部确定性生成，不调用模型；金额、渠道等只取自主张事实，缺失就写"未确认"。
"""

from __future__ import annotations

from typing import Any

from .disposition import build_disposition


def _evidence_rows(manifest: dict[str, Any], limit: int = 40) -> list[dict[str, str]]:
    rows = []
    for fact in manifest.get("observations", [])[:limit]:
        rows.append({"id": str(fact.get("evidence_id", "")),
                     "type": str(fact.get("type", "")),
                     "time": str(fact.get("at_ms", fact.get("start_ms", ""))),
                     "text": str(fact.get("text", ""))[:120]})
    return rows


def build_materials(manifest: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    disposition = report.get("disposition") or build_disposition(manifest, report)
    facts = {item["label"]: item["value"] for item in disposition.get("confirmed_facts", [])}
    evidence = _evidence_rows(manifest)
    case_id = manifest.get("case_id", "")
    lines: list[str] = [
        "# 反诈调查材料合集",
        "",
        f"- 案件编号：{case_id}",
        f"- 风险等级：规则 {disposition.get('rule_level')} / 模型 {disposition.get('model_level')}"
        f" → **{disposition.get('severity')}**",
        f"- 结论：{disposition.get('verdict', '')}",
        "",
        "## 一、已确认事实",
    ]
    if disposition.get("confirmed_facts"):
        for item in disposition["confirmed_facts"]:
            ids = "、".join(item.get("evidence_ids") or []) or "无编号"
            lines.append(f"- {item['label']}：{item['value']}（依据 {ids}，来源：{item.get('source')}）")
    else:
        lines.append("- 暂无已确认事实；以下均为待核实信息。")
    if disposition.get("unknown_facts"):
        lines += ["", "**仍待确认**：" + "；".join(disposition["unknown_facts"])]

    lines += ["", "## 二、证据清单（已脱敏）", "",
              "| 编号 | 类型 | 时间(ms) | 内容 |", "|---|---|---|---|"]
    for row in evidence:
        lines.append(f"| {row['id']} | {row['type']} | {row['time']} | {row['text']} |")
    if not evidence:
        lines.append("| - | - | - | 无 |")

    lines += ["", "## 三、报案材料（交给警方）"]
    for item in disposition.get("reporting", {}).get("details_to_prepare", []):
        lines.append(f"- {item}")
    lines += ["", "## 四、银行 / 支付机构材料（查询与止付）"]
    lines.append("- 开户机构与卡号：请出示原始银行卡/支付账户凭证（本材料已脱敏，不含完整卡号）。")
    for label in ("转账时间", "转账金额", "支付渠道"):
        if label in facts:
            lines.append(f"- {label}：{facts[label]}")
    lines.append("- 请求事项：查询该笔交易的收款账户/商户信息，并按机构流程申请紧急止付、挂失或冻结。")
    lines.append("- 说明：止付与追回由银行和公安机关处理，本材料不构成任何保证。")

    lines += ["", "## 五、需保留的原始材料"]
    for item in disposition.get("reporting", {}).get("preserve_originals", []):
        lines.append(f"- {item}")

    lines += ["", "## 六、报告处置步骤"]
    for action in disposition.get("actions", [])[:1]:
        lines.append(f"**{action.get('scenario', '')}**（{action.get('condition', '')}）")
        for step in action.get("steps", []):
            lines.append(f"- {step}")
        for source in action.get("sources", []):
            lines.append(f"  - 出处：{source}")

    lines += ["", "## 七、说明"]
    lines.append("- 本材料由确定性规则与官方指引生成，证据文本已脱敏；不替代警方、银行或医院的判断。")
    lines.append("- 证据编号可在系统内回查原文与时间戳；原始文件请妥善保存。")

    return {"case_id": case_id,
            "filename": f"反诈材料_{case_id[:8]}.md",
            "markdown": "\n".join(lines) + "\n",
            "sections": {"disposition": disposition, "evidence": evidence}}
