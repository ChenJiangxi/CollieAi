"""脱敏：手机号、身份证号、银行卡号、邮箱，以及配置里列出的敏感词（客户名、价格代号等）换成打码。

用在：外部群里的回复和预警一律脱敏；MASK_LLM_INPUT=1 时，发给模型服务的内容也先脱敏（模型就看不到这些号码了）。
"""

import os
import re

PATTERNS = [
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), lambda m: m.group(0)[:3] + "****" + m.group(0)[-4:]),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), lambda m: m.group(0)[:4] + "**********" + m.group(0)[-4:]),
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), lambda m: "****" + m.group(0)[-4:]),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), lambda m: m.group(0)[0] + "***@" + m.group(0).split("@")[1]),
]


def terms() -> list[str]:
    return [t.strip() for t in os.environ.get("SENSITIVE_TERMS", "").split(",") if t.strip()]


def mask(text: str) -> str:
    if not text:
        return text
    for pat, fn in PATTERNS:
        text = pat.sub(fn, text)
    for t in terms():
        text = text.replace(t, "*" * min(len(t), 4))
    return text


def llm_input_enabled() -> bool:
    return os.environ.get("MASK_LLM_INPUT") == "1"
