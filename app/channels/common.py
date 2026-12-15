"""钉钉、企业微信渠道共用的小工具：查名字、内容摘要、卡片上的字。"""

from __future__ import annotations

import hashlib
import json

from . import card as card_model


def digest(obj) -> str:
    """内容摘要（channel_messages.digest）：内容没变就不再更新、不再重发。"""
    return hashlib.sha1(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


async def names(ids) -> dict[str, str]:
    """编号 -> 名字（群成员表，没有再查统一身份表）。"""
    from .. import db
    ids = [x for x in dict.fromkeys(ids) if x and x != "all"]
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    out = {r["open_id"]: r["name"] for r in await db.fetchall(
        f"SELECT open_id, name FROM members WHERE open_id IN ({q}) AND name!=''", ids)}
    rest = [x for x in ids if x not in out]
    if rest:
        q = ",".join("?" * len(rest))
        for r in await db.fetchall(f"SELECT user_id, name FROM identities WHERE user_id IN ({q}) AND name!=''", rest):
            out[r["user_id"]] = r["name"]
    return out


def card_text(c: card_model.Card) -> str:
    """卡片上所有的字（找 @ 了谁用）。"""
    out = [c.title]
    for b in c.blocks:
        if isinstance(b, (card_model.Markdown, card_model.Note)):
            out.append(b.text)
        elif isinstance(b, card_model.Fields):
            out.extend(f"{k} {v}" for k, v in b.items)
    return "\n".join(out)
