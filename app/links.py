"""跨群联动：一张单牵涉到别的团队（冲压隔离了一批件，总装可能缺件），就在对方群里挂一张同步卡片。

工单还是在原来的群里处理；同步卡片跟着原卡片一起更新，结案时在对方群里说一声。
只在内部群之间联动，外部群（有企业外的人）不会被自动关联。
抢修群（warroom.py）也记在 ticket_links 里，kind='war_room'：那边挂的是完整的工单卡片，按钮照常能点。
"""

import logging

from . import agents, cards, channels, db, delegations, people
from . import timeutil as tu

log = logging.getLogger(__name__)


async def linked(ticket_id: int) -> list[dict]:
    return await db.fetchall("SELECT * FROM ticket_links WHERE ticket_id=?", (ticket_id,))


async def ticket_ids_for(chat_id: str) -> list[int]:
    return [r["ticket_id"] for r in await db.fetchall("SELECT ticket_id FROM ticket_links WHERE chat_id=?", (chat_id,))]


async def internal_chats(exclude: str = "") -> list[dict]:
    """可以联动的群：内部、经验共享的群。"""
    rows = await db.fetchall("SELECT * FROM chats WHERE chat_id!=? ORDER BY name", (exclude,))
    # 私聊会话也可能进 chats 表（ID 同样以 oc_ 开头），它们没有群名，靠这个排除；抢修群只管自己那张单，也不算
    return [r for r in rows if people.knowledge_scope(r) == "shared" and not r.get("external") and r.get("name")
            and not people.settings_of(r).get("war_room_of")]


async def link(ticket_id: int, chat_id: str, reason: str = "", actor: str = "bot") -> tuple[bool, str]:
    from . import tickets

    t = await tickets.get(ticket_id)
    if not t or t["status"] not in ("draft", "open", "resolved"):
        return False, "这张单已经结束了"
    if chat_id == t["chat_id"]:
        return False, "就是本群的单"
    if await db.fetchone("SELECT 1 FROM ticket_links WHERE ticket_id=? AND chat_id=?", (ticket_id, chat_id)):
        return False, "已经同步过这个群了"
    target = await people.ensure_chat(chat_id)
    origin = await people.ensure_chat(t["chat_id"])
    if not target or not target.get("name") or target.get("external") or people.knowledge_scope(target) != "shared" \
            or people.knowledge_scope(origin) != "shared":
        return False, "只在内部群之间同步工单"
    if people.settings_of(target).get("war_room_of"):
        return False, "抢修群只跟进拉它的那张单，不往里同步别的单"
    await db.execute("INSERT INTO ticket_links(ticket_id, chat_id, reason, created_by, created_at) VALUES(?,?,?,?,?)",
                     (ticket_id, chat_id, reason[:200], actor, tu.now()))
    try:
        with agents.speaking(t):  # 同步卡片也由这张单的岗位助手发
            mid = await channels.send_card(chat_id, cards.linked_card(t, (origin or {}).get("name") or "", reason))
        await db.execute("UPDATE ticket_links SET card_message_id=? WHERE ticket_id=? AND chat_id=?",
                         (mid, ticket_id, chat_id))
    except channels.ChannelError as e:
        log.warning("同步 #%s 到群 %s 失败：%s", ticket_id, chat_id, e)
    await tickets.log_event(ticket_id, actor, "link", {"chat_id": chat_id, "reason": reason})
    return True, f"已同步到「{(target or {}).get('name') or chat_id}」"


async def unlink(ticket_id: int, chat_id: str, actor: str) -> tuple[bool, str]:
    from . import tickets

    row = await db.fetchone("SELECT * FROM ticket_links WHERE ticket_id=? AND chat_id=?", (ticket_id, chat_id))
    if not row:
        return False, "没有这个同步"
    await db.execute("DELETE FROM ticket_links WHERE ticket_id=? AND chat_id=?", (ticket_id, chat_id))
    await tickets.log_event(ticket_id, actor, "unlink", {"chat_id": chat_id})
    if row.get("card_message_id"):
        who = await people.name_of(actor, chat_id)
        try:
            await channels.patch_card(row["card_message_id"], cards.plain_card(
                f"<font color='grey'>#{ticket_id} {who} 标记为和本群无关，不再同步</font>"))
        except channels.ChannelError:
            pass
    return True, "不再同步到本群"


async def refresh(t: dict, footer: str = "") -> None:
    """原卡片变了，同步卡片跟着变（抢修群里那张是完整的工单卡片）。"""
    rows = await linked(t["id"])
    if not rows:
        return
    origin = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (t["chat_id"],))
    for r in rows:
        if not r.get("card_message_id"):
            continue
        if r.get("kind") == "war_room":
            card = cards.ticket_card(t, footer, in_war_room=True, proxy=await delegations.for_ticket(t))
        else:
            card = cards.linked_card(t, (origin or {}).get("name") or "", r["reason"])
        if t["status"] == "dropped" and r.get("kind") != "war_room":  # 原群标记不建单：同步卡片收成一行
            card = cards.plain_card(f"<font color='grey'>#{t['id']}「{t['title']}」原群标记为不建单，已撤销同步</font>")
        try:
            with agents.speaking(t):
                await channels.patch_card(r["card_message_id"], card)
        except channels.ChannelError as e:
            log.warning("更新同步卡片失败：%s", e)


async def announce_closed(t: dict) -> None:
    """结案时在同步过的群里说一声（只调一次）。抢修群另发处理小结（warroom.wrap_up），这里跳过。"""
    for r in await linked(t["id"]):
        if r.get("card_message_id") and r.get("kind") != "war_room":
            try:
                with agents.speaking(t):
                    await channels.reply_text(r["card_message_id"],
                                            f"#{t['id']}「{t['title']}」已经在原群结案：{t.get('result') or '已处理'}")
            except channels.ChannelError:
                pass
