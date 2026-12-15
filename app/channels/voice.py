"""发言身份：这段代码里发的消息算谁说的（Collie 自己，还是某个岗位助手，见 agents.py）。

agents.speaking(t) / speaking_as(key) 设好 SPEAKER，各渠道发消息时照它发：
飞书上助手配了自己的应用就用它自己的机器人发（channels/feishu.py → app/feishu.py），
否则、以及其他平台，都用主机器人发，标题前加「质量助手 · 」，文字前加「【质量助手】」（label_text、label_title）。
原来写在 app/feishu.py 里，搬到这里给各渠道共用；app.feishu 仍导出同名对象（同一个对象，agents 原地改）。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class Voice:
    key: str
    name: str             # 「质量助手」
    app_id: str = ""      # 它自己的飞书应用；空表示没配，用主机器人发
    app_secret: str = ""


VOICES: dict[str, Voice] = {}  # 在用的岗位助手（agents.reload 写入）；自己的应用暂时用不了的，app_id 为空
OWN_APPS: dict[str, Voice] = {}  # 配了自己飞书应用的助手（不管现在长连接通不通），更新它发过的卡片要用
SPEAKER: ContextVar[str] = ContextVar("collie_speaker", default="")


@contextmanager
def speaking_as(key: str):
    """这段代码里发的消息算谁说的（岗位助手的 key；空串是 Collie 自己）。"""
    tok = SPEAKER.set(key or "")
    try:
        yield
    finally:
        SPEAKER.reset(tok)


def current_voice() -> Voice | None:
    k = SPEAKER.get()
    return VOICES.get(k) if k else None


def label_text(text: str, v: Voice | None = None) -> str:
    """主机器人替岗位助手说话：文字前加「【质量助手】」。v 不传就看当前身份。"""
    v = v if v is not None else current_voice()
    if not v or (text or "").startswith(f"【{v.name}】"):
        return text
    return f"【{v.name}】{text}"


def label_title(title: str, v: Voice | None = None) -> str:
    """卡片标题前加「质量助手 · 」；没有标题的不动。"""
    v = v if v is not None else current_voice()
    if not v or not title or title.startswith(f"{v.name} · "):
        return title
    return f"{v.name} · {title}"[:100]
