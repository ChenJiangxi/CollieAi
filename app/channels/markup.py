"""文字里的 @ 和颜色：业务代码统一用飞书的写法，其他平台发之前换成自己的。

- 文字消息里的 @：<at user_id="编号"></at>（at）；卡片 lark_md 里的 @：<at id=编号></at>（card_at）。
  编号是带前缀的（钉钉的人是 ding:…），飞书的是 open_id。
- 颜色：<font color='grey'>…</font>（grey、red、green 等）。
- 加粗 **…**、链接 [文字](地址) 是普通 markdown，各平台大多认。
"""

from __future__ import annotations

import re

AT_TEXT = re.compile(r'<at user_id="([^"]*)">([^<]*)</at>')
AT_CARD = re.compile(r"<at id=([^>\s]+)>([^<]*)</at>")
FONT = re.compile(r"<font color=['\"]?([a-zA-Z#0-9-]+)['\"]?>(.*?)</font>", re.S)
TAG = re.compile(r"</?[a-zA-Z][^>]*>")


def at(user_id: str) -> str:
    """文本消息里的 @。"""
    return f'<at user_id="{user_id}"></at>' if user_id else ""


def card_at(user_id: str) -> str:
    """卡片 lark_md 里的 @。"""
    return f"<at id={user_id}></at>" if user_id else "未定"


def mentions(text: str) -> list[str]:
    """文字里 @ 到的人（按出现顺序去重；@所有人 是 all）。"""
    out: list[str] = []
    for m in list(AT_TEXT.finditer(text or "")) + list(AT_CARD.finditer(text or "")):
        if m.group(1) and m.group(1) not in out:
            out.append(m.group(1))
    return out


def render(text: str, mention=None, color=None) -> str:
    """换成别的平台的写法。mention(编号) -> 那个平台的 @ 写法（默认去掉，只留「@某某」要靠调用方给名字）；
    color(颜色, 内容) -> 那个平台的颜色写法（默认只留内容）。其余尖括号标签去掉。"""
    if not text:
        return ""
    mention = mention or (lambda _uid: "")
    color = color or (lambda _c, body: body)
    text = AT_TEXT.sub(lambda m: mention(m.group(1)), text)
    text = AT_CARD.sub(lambda m: mention(m.group(1)), text)
    for _ in range(3):  # 嵌套的颜色一层层换
        text, n = FONT.subn(lambda m: color(m.group(1), m.group(2)), text)
        if not n:
            break
    return TAG.sub("", text)


def plain(text: str, names: dict[str, str] | None = None) -> str:
    """纯文字：@ 换成「@名字」（names 是 编号 -> 名字，查不到写「@同事」），去掉颜色和加粗。"""
    names = names or {}
    out = render(text, lambda uid: "@所有人" if uid == "all" else f"@{names.get(uid) or '同事'}")
    return out.replace("**", "")
