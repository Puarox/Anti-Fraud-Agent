"""最终处理结果：把"风险等级 + 已确认事实 + 建议动作"拼成一份可执行结论。

为什么单独一层：
- 规则等级只说"多危险"，不说"现在该做什么"；
- Agent 的轨迹很长，用户需要的是最后一屏：确认了什么、还缺什么、先做哪三步；
- 全部由确定性代码从证据和官方指引生成，不调用模型，可复现、可审计。
"""

from __future__ import annotations

import re
from typing import Any

from ..tools.response_tools import build_response_playbook, prepare_reporting_checklist

AMOUNT = re.compile(r"(\d+(?:\.\d+)?)\s*(万|元|块)")
TIME_HINT = re.compile(r"(今天|昨天|前天|刚才|上周|\d+\s*天前|\d+\s*小时前)")
CHANNELS = {"银行卡": "银行卡", "支付宝": "支付宝", "微信": "微信", "云闪付": "云闪付"}
CREDENTIAL_MARKERS = ("验证码", "密码", "银行卡", "卡号", "屏幕共享", "远程控制")
CONTACT_MARKERS = ("仍在联系", "还在通话", "还在聊", "没挂", "对方还在")
VERIFIED_MARKERS = ("官方客服", "官方渠道", "官网核实", "原平台", "打银行电话")
PAID_MARKERS = ("转账", "汇款", "打款", "付款", "充值", "垫付", "已支付")


def _facts_with(manifest: dict[str, Any], markers: tuple[str, ...]) -> list[dict[str, Any]]:
    return [fact for fact in manifest.get("observations", [])
            if any(marker in str(fact.get("text", "")) for marker in markers)]


def _amount(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """只在包含转账/付款语境的事实里找金额。

    截图里出现“100000元”“送3%”不代表发生了转账；没有付款动词的金额
    不能当成转账金额，否则会把博彩页面误报成资金损失。
    """
    best: dict[str, Any] | None = None
    for fact in manifest.get("observations", []):
        text = str(fact.get("text", ""))
        if not any(marker in text for marker in PAID_MARKERS):
            continue
        for value, unit in AMOUNT.findall(text):
            amount = float(value) * (10000 if unit == "万" else 1)
            if best is None or amount > best["amount"]:
                best = {"amount": amount, "evidence_id": fact.get("evidence_id")}
    return best


def _channels(manifest: dict[str, Any]) -> list[str]:
    text = " ".join(str(fact.get("text", "")) for fact in manifest.get("observations", []))
    return [name for key, name in CHANNELS.items() if key in text]


def _verdict(severity: str, paid: bool, credentials: bool, contact: bool,
             verified: bool) -> str:
    if paid and (credentials or contact):
        return "已发生资金转出，且存在凭据泄露或仍在与对方接触，属于紧急资金风险。"
    if paid:
        return "已发生资金转出，应立即联系银行尝试止付，并保留交易凭证。"
    if credentials and not verified:
        return "凭据可能已泄露，账户存在被盗用风险，应尽快修改密码并挂失相关卡片。"
    if contact:
        return "仍在与对方接触，存在继续被骗的风险，建议立即停止沟通并从官方渠道核实。"
    if severity in {"HIGH", "CRITICAL"}:
        return "线索具备高风险特征，但关键事实仍缺失，建议补充原始证据后再判断。"
    if severity == "MEDIUM":
        return "线索存在可疑特征，但缺少转账、凭据或联系方式等关键事实，建议先核实平台与对方身份。"
    return "现有证据不足以判断是否诈骗，建议补充原始截图、录音或对方账号信息。"


def build_disposition(manifest: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    """给 manifest（及可选 report.model_risk）生成最终处理结果。"""
    report = report or {}
    observations = manifest.get("observations", [])
    paid_facts = _facts_with(manifest, PAID_MARKERS)
    credential_facts = _facts_with(manifest, CREDENTIAL_MARKERS)
    contact_facts = _facts_with(manifest, CONTACT_MARKERS)
    verified_facts = _facts_with(manifest, VERIFIED_MARKERS)
    paid = bool(paid_facts)
    credentials = bool(credential_facts)
    contact = bool(contact_facts)
    verified = bool(verified_facts)

    rule_level = str((report.get("fraud_risk") or {}).get("level")
                     or manifest.get("risk_indicators", {}).get("level", "UNKNOWN"))
    model_level = str((report.get("model_risk") or {}).get("level", "UNKNOWN"))
    order = {"UNKNOWN": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
    severity = max([rule_level, model_level], key=lambda item: order.get(item, 0))
    if paid and credentials:
        severity = "CRITICAL" if order[severity] < 4 else severity

    confirmed: list[dict[str, Any]] = []
    amount = _amount(manifest)
    if amount:
        confirmed.append({"label": "转账金额", "value": f"{amount['amount']:g} 元",
                          "evidence_ids": [amount["evidence_id"]], "source": "原文"})
    channels = _channels(manifest)
    if channels:
        confirmed.append({"label": "支付渠道", "value": "、".join(channels),
                          "evidence_ids": [f.get("evidence_id") for f in paid_facts], "source": "原文"})
    time_hint = next((m.group(0) for f in paid_facts for m in [TIME_HINT.search(str(f.get("text", "")))] if m), None)
    if time_hint:
        confirmed.append({"label": "转账时间", "value": time_hint,
                          "evidence_ids": [f.get("evidence_id") for f in paid_facts], "source": "原文"})
    if credential_facts:
        confirmed.append({"label": "凭据暴露", "value": "已提到验证码/密码/银行卡或屏幕共享",
                          "evidence_ids": [f.get("evidence_id") for f in credential_facts], "source": "原文"})
    if contact_facts:
        confirmed.append({"label": "仍在接触", "value": "用户表示仍与对方联系",
                          "evidence_ids": [f.get("evidence_id") for f in contact_facts], "source": "原文"})
    if verified_facts:
        confirmed.append({"label": "官方核实", "value": "已通过官方渠道核实",
                          "evidence_ids": [f.get("evidence_id") for f in verified_facts], "source": "原文"})

    unknown = []
    if not paid:
        unknown.append("是否已转账")
    if not credentials:
        unknown.append("是否泄露验证码/密码/银行卡或被屏幕共享")
    if not contact:
        unknown.append("是否仍在与对方联系")
    if not verified:
        unknown.append("是否已通过官方渠道核实")

    playbook = build_response_playbook(observations)
    selected = [branch for branch in playbook.get("branches", []) if branch.get("evidence_ids")]
    if not selected:
        # 没有命中任何场景时，只给通用的“停止操作并独立核实”，不硬套转账处置。
        selected = [{
            "scenario": "尚不能确定具体场景",
            "condition": "在补充信息确认前：",
            "steps": ["停止按对方指引操作，不提供验证码、密码或银行卡信息。",
                      "通过自己找到的官方 App、官网或客服电话核实对方身份。",
                      "保留原始截图、聊天与链接，便于后续核查。"],
            "source_urls": playbook.get("sources", []) and [playbook["sources"][0].get("url", "")] or [],
        }]
    actions = [{"scenario": branch.get("scenario"),
                "condition": branch.get("condition"),
                "steps": branch.get("steps", [])[:3],
                "sources": branch.get("source_urls", [])} for branch in selected[:2]]

    checklist = prepare_reporting_checklist(
        observations, manifest.get("risk_indicators", {}),
        manifest.get("url_checks", []), manifest.get("media_sha256"))

    next_steps = []
    if paid:
        next_steps.append("立即联系开户银行/支付机构尝试止付，保留交易回执")
        next_steps.append("拨打 110 或到就近派出所报案，说明时间、金额和收款信息")
    if credentials:
        next_steps.append("修改相关账户密码，必要时挂失银行卡")
    if contact:
        next_steps.append("停止与对方沟通，不按对方指引继续操作")
    next_steps.append("保存原始聊天、通话、网址与媒体文件，不要只保留脱敏预览")

    evidence_ids = sorted({eid for item in confirmed for eid in item.get("evidence_ids", []) if eid})
    return {
        "severity": severity,
        "rule_level": rule_level,
        "model_level": model_level,
        "verdict": _verdict(severity, paid, credentials, contact, verified),
        "confirmed_facts": confirmed,
        "unknown_facts": unknown,
        "actions": actions,
        "reporting": {
            "details_to_prepare": checklist.get("details_to_prepare", [])[:4],
            "preserve_originals": checklist.get("preserve_originals", [])[:2],
        },
        "next_steps": next_steps[:4],
        "evidence_ids": evidence_ids,
        "limitations": ["处理结果由确定性规则与官方指引生成，不替代医生/警察/银行的判断。"],
    }
