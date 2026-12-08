"""隐私同意/拒绝/撤回的领域判定。

用户消息在进入 AI 前会先经过这里；判定必须尽量“窄”，避免把普通对话
（如“同意退款吗”“拒绝推销”）误判为隐私授权操作。
"""
import re

# 明确同意：只接受完整、无歧义表达
_CONSENT_EXACT = {
    "同意",
    "我同意",
    "已同意",
    "同意啊",
    "同意并继续",
    "同意授权",
    "同意并授权",
    "同意隐私政策",
    "同意处理",
}
_CONSENT_RE = re.compile(
    r"^(?:我)?同意(?:并(?:继续|授权)|隐私政策|处理|授权)?(?:啊)?$"
)

# 明确拒绝：同样只接受完整表达，避免“拒绝推销”之类误判
_DECLINE_EXACT = {
    "不同意",
    "拒绝",
    "不授权",
    "不同意隐私政策",
    "不同意处理",
    "不同意授权",
}
_DECLINE_RE = re.compile(r"^(?:我)?不同意(?:隐私政策|处理|授权)?$")

_WITHDRAW_PHRASES = (
    "撤回同意",
    "取消同意",
    "撤回授权",
    "取消授权",
    "撤回隐私",
    "撤回处理",
)


def normalize(text: str) -> str:
    """去掉首尾空白与常见语气标点，用于精确匹配。"""
    return (text or "").strip().strip("。！!，,；;：: 　")


def is_consent(text: str) -> bool:
    value = normalize(text)
    return value in _CONSENT_EXACT or bool(_CONSENT_RE.fullmatch(value))


def is_decline(text: str) -> bool:
    value = normalize(text)
    return value in _DECLINE_EXACT or bool(_DECLINE_RE.fullmatch(value))


def is_withdraw(text: str) -> bool:
    value = normalize(text)
    if value in {"不同意", "拒绝"}:
        return True
    return any(phrase in value for phrase in _WITHDRAW_PHRASES)
