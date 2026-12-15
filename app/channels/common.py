"""钉钉、企业微信渠道共用的部分：共同父类 ApiChannel，以及查名字、内容摘要、卡片上的字。"""

from __future__ import annotations

import hashlib
import json
import logging

import httpx

from ..config import get_settings
from . import card as card_model
from . import markup
from .base import Channel, ChannelError

log = logging.getLogger(__name__)

REPLY_WINDOW = 3 * 86400  # 「回复 1」找最近 3 天里这个群（或单聊）的卡片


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


# ---------- 别的平台的账号（跨平台的单） ----------

def _foreign_possible(s: str, platform: str) -> bool:
    """粗查：文字里可能 @ 了别的平台的账号（只用一个平台时直接跳过，行为不变）。"""
    if platform == "feishu":
        return "ding:" in s or "wecom:" in s
    return "<at " in s


def localize(text: str, platform: str) -> str:
    """文字里 @ 的别的平台的账号，换成这个人在 platform 上的账号（统一身份）；那个平台上没有他的账号就原样。"""
    if not text or not _foreign_possible(text, platform):
        return text
    from .. import identity

    def local(uid: str) -> str:
        return uid if uid == "all" else identity.local_id(uid, platform)

    text = markup.AT_TEXT.sub(lambda m: markup.at(local(m.group(1))), text)
    return markup.AT_CARD.sub(lambda m: markup.card_at(local(m.group(1))), text)


def localize_card(c: card_model.Card, platform: str) -> card_model.Card:
    """卡片里的 @ 同上（返回新的 Card，按钮不变）。"""
    def fix(b):
        if isinstance(b, card_model.Markdown):
            return card_model.Markdown(localize(b.text, platform), b.button)
        if isinstance(b, card_model.Note):
            return card_model.Note(localize(b.text, platform))
        if isinstance(b, card_model.Fields):
            return card_model.Fields([(localize(k, platform), localize(v, platform)) for k, v in b.items])
        return b
    return card_model.Card(c.title, c.color, [fix(b) for b in c.blocks], c.wide, c.shared)


async def plain_foreign(text: str, platform: str) -> str:
    """飞书用：先 localize；还剩下的别的平台的账号（这个人在飞书上没有账号）写成「@名字」——飞书不认别的平台的编号。"""
    text = localize(text, platform)
    if not _foreign_possible(text, platform):
        return text
    from . import platform_of
    ids = [x for x in markup.mentions(text) if x != "all" and platform_of(x) != platform]
    if not ids:
        return text
    n = await names(ids)

    def sub(m):
        uid = m.group(1)
        return f"@{n.get(uid) or '同事'}" if uid in ids else m.group(0)

    return markup.AT_CARD.sub(sub, markup.AT_TEXT.sub(sub, text))


def reply_target(rows: list[dict]) -> dict | None:
    """「回复 1」点哪张卡片：rows 是这个会话里带按钮的卡片，最近发出或更新过的在前（卡片被更新时 created_at 也改成
    更新的时刻）。只有「撤销」按钮的（工单更新卡片）跳过：撤销要在那张卡片上点，不能被一个「1」误点。"""
    for r in rows:
        bs = json.loads(r.get("buttons") or "[]")
        if any(((b.get("v") or {}).get("a") or "") != "undo" for b in bs):
            return r
    return None


class ApiChannel(Channel):
    """钉钉、企业微信共用：自己调 HTTP 接口（子类 __init__ 里设 self._http = None），发出的消息和卡片按钮记在
    channel_messages，卡片放不了输入框时教人「@Collie 回复 编号 意见」。"""

    _http: httpx.AsyncClient | None = None

    def bot_name(self) -> str:
        return get_settings().bot_name

    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0))
        return self._http

    def _err(self, code: int, msg: str, path: str) -> ChannelError:
        return ChannelError(code, msg, path, self.platform)

    async def _row(self, message_id: str) -> dict | None:
        from .. import db
        return await db.fetchone("SELECT * FROM channel_messages WHERE message_id=?", (message_id,))

    def _buttons(self, c: card_model.Card) -> list[dict]:
        inputs = [i.name for i in c.inputs()]
        return [{"v": b.value, "t": b.text, **({"f": inputs} if b.submit and inputs else {})} for b in c.buttons()]

    def _hint(self, c: card_model.Card, group: bool) -> str:
        """卡片里放不了输入框：告诉大家怎么带着意见点按钮。"""
        if not c.inputs():
            return ""
        n = next((i for i, b in enumerate(c.buttons(), 1) if b.submit), 1)
        lead = f"@{self.bot_name()} " if group else ""
        return f"要写意见：{lead}回复「编号 意见」，比如「{lead}{n} 同意，注意二次确认」"

    async def _answer(self, message_id: str, text: str) -> None:
        try:
            await self.reply_text(message_id, text)
        except ChannelError as e:
            log.warning("%s回复没发出去：%s", self.label, e)
