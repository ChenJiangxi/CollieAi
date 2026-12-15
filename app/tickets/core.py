"""工单的读取、事件记录、卡片刷新、在单下说话；状态、可改字段等常量。"""

import json
import logging

from .. import (agents, bg, bitable, cards, channels, db, delegations, identity, knowledge, learning, links, logsetup,
                people, warroom)
from .. import timeutil as tu
from ..config import get_settings

log = logging.getLogger(__package__)

EDITABLE = ("title", "detail", "priority", "category", "equipment", "part", "process", "assignee_open_id", "due_at")
ACTIVE = ("draft", "open", "resolved")
CATEGORIES = ("质量", "设备", "物料", "安全", "工艺", "计划", "其他")  # 群聊识别和 @Collie 能改成的类别（「改进」只给根治单）
SYSTEM_ACTORS = identity.BOTS  # 不是人：不能当提出人、负责人，也没有名字
RACE = "单子刚被别人改过，请看最新的卡片"  # 带状态条件的更新没改到：别人刚改了状态
# 改了截止：处理中的单从头提醒；待验收的单 remind_state=4 表示验收提醒发过了，不能清
REMIND_RESET = ", remind_state=CASE WHEN status='open' THEN 0 ELSE remind_state END"
LABELS = {"assignee_open_id": "负责人", "due_at": "截止", "priority": "级别", "title": "标题", "detail": "描述",
          "equipment": "设备", "part": "件号", "process": "工序", "category": "类别"}


async def get(tid: int) -> dict | None:
    return await db.fetchone("SELECT * FROM tickets WHERE id=?", (tid,))


collaborators_of = cards.collaborators  # 协办人 open_id 列表（不含现任负责人），卡片和这里共用一份判断


def at_collaborators(t: dict) -> str:
    """文本消息里 @ 全部协办人（到期提醒、退回、交给你了这些地方和负责人一起 @）。"""
    return " ".join(channels.at(x) for x in collaborators_of(t))


async def active_in_chat(chat_id: str) -> list[dict]:
    return await db.fetchall(
        "SELECT * FROM tickets WHERE chat_id=? AND status IN ('draft','open','resolved') ORDER BY id", (chat_id,))


def person(actor: str) -> str:
    """操作人是真人就原样返回 open_id，机器人或多维表返回空。"""
    return "" if actor in SYSTEM_ACTORS else (actor or "")


def local(chat_id: str, uid: str) -> str:
    """派到 chat_id 这个群的人换成他在这个群所在平台上的账号（李明在飞书群里说「交给李明」找到的是钉钉账号时，
    换成他的飞书账号，@ 和拉群才对）；那个平台上没有他的账号就原样（跨平台私信找他，见 reach.py）。"""
    return identity.local_id(uid, chat_id) if uid and uid not in SYSTEM_ACTORS else uid


async def actor_name(actor: str, chat_id: str = "") -> str:
    if actor == "bot":
        return "机器人"
    if actor == "bitable":
        return "多维表"
    return await people.name_of(actor, chat_id)


async def log_event(tid: int, actor: str, kind: str, detail: dict | None = None) -> int:
    logsetup.ticket(tid)  # 这件事接下来的日志带上工单号（建单、改单、结案都会走到这里）
    return await db.execute("INSERT INTO ticket_events(ticket_id, actor, kind, detail, created_at) VALUES(?,?,?,?,?)",
                            (tid, actor or "bot", kind, json.dumps(detail or {}, ensure_ascii=False), tu.now()))


async def refresh(t: dict, footer: str = "") -> None:
    """把群里那张卡片改成最新状态，并同步多维表。"""
    if t.get("card_message_id"):
        try:
            with agents.speaking(t):
                await channels.patch_card(t["card_message_id"], cards.ticket_card(
                    t, footer, war_room_button=await warroom.offer_button(t), proxy=await delegations.for_ticket(t)))
        except channels.ChannelError as e:
            log.warning("更新 #%s 卡片失败：%s", t["id"], e)
    bg.spawn(bitable.sync_ticket(t), f"sync_ticket_{t['id']}")
    bg.spawn(links.refresh(t, footer), f"links_{t['id']}")
    from .. import minutes
    bg.spawn(minutes.refresh_for(t["id"]), f"meeting_card_{t['id']}")  # 会议待办和关联的单：汇总卡跟着更新


async def say(t: dict, text: str, origin: bool = False) -> None:
    """在工单卡片下面回一条文字（文字里的 @ 一定会通知到人）。
    拉了抢修群的单说在抢修群里；origin=True 时（比如超时找群负责人）仍说在原群。"""
    mid, chat_id = (t.get("card_message_id") or "", t["chat_id"]) if origin else await warroom.target(t)
    try:
        with agents.speaking(t):
            if mid:
                await channels.reply_text(mid, text)
            else:
                await channels.send_text(chat_id, text)
    except channels.ChannelError as e:
        log.warning("在 #%s 下发消息失败：%s", t["id"], e)


async def post_card(t: dict, reply_to: str = "") -> bool:
    """把工单卡片发到群里（优先回复在原消息下面）。失败记一次尝试，worker 会补发。"""
    card = cards.ticket_card(t, war_room_button=await warroom.offer_button(t), proxy=await delegations.for_ticket(t))
    mid = ""
    try:
        with agents.speaking(t):
            if reply_to:
                try:
                    mid = await channels.reply_card(reply_to, card)
                except channels.ChannelError:
                    mid = await channels.send_card(t["chat_id"], card)
            else:
                mid = await channels.send_card(t["chat_id"], card)
    except channels.ChannelError as e:
        log.error("发 #%s 卡片失败：%s", t["id"], e)
    if mid:
        await db.execute("UPDATE tickets SET card_message_id=? WHERE id=?", (mid, t["id"]))
        return True
    await db.execute("UPDATE tickets SET card_attempts=card_attempts+1 WHERE id=?", (t["id"],))
    return False


async def _add_similar(tid: int) -> None:
    """建单后在后台找参考：标准做法、以前类似的、相关规矩、可能合适的人；找到了就改卡片。"""
    t = await get(tid)
    if not t:
        return
    try:
        sug = await knowledge.suggest_for(t)
    except Exception:
        log.exception("找参考出错")
        return
    if sug["text"] or sug["assignee"]:
        await db.execute("UPDATE tickets SET similar=?, similar_ids=?, suggested_assignee=? WHERE id=?",
                         (sug["text"], json.dumps(sug["ids"]), sug["assignee"], tid))
    t = await get(tid)  # 找参考要调模型，这期间可能确认了、换了负责人：后面按现在的单办
    if sug["text"] or sug["assignee"]:
        if t and t["status"] in ("draft", "open"):
            await refresh(t)
    if t and t["status"] == "open" and t.get("category") != "改进":
        await learning.check_recurrence(t)
    if t:
        from .. import mentoring
        await mentoring.attach(t)


async def _update_footer(actor: str, chat_id: str, t: dict | None = None) -> str:
    """工单更新卡片底部的来源小字；单归了岗位助手的，用助手的名字（「质量助手 · 已读群聊 · 自动更新工单」）。"""
    bot = agents.name_of((t or {}).get("agent") or "") or get_settings().bot_name
    if actor == "bot":
        return f"{bot} · 已读群聊 · 自动更新工单"
    if actor == "bitable":
        return f"{bot} · 多维表有改动 · 同步更新工单"
    return f"{bot} · 按 {await actor_name(actor, chat_id)} 的指令更新工单"


async def update_card_for(event_id: int, undone_by: str = "") -> dict | None:
    """按一条 update 事件重新画「工单更新」卡片（撤销后把原卡片改成已撤销）。"""
    ev = await db.fetchone("SELECT * FROM ticket_events WHERE id=?", (event_id,))
    if not ev or ev["kind"] != "update":
        return None
    t = await get(ev["ticket_id"])
    if not t:
        return None
    d = json.loads(ev["detail"] or "{}")
    held = ""
    if undone_by:  # 撤销时截止改回转了延期审批：卡片上写明截止还没改回
        for u in await db.fetchall("SELECT detail FROM ticket_events WHERE ticket_id=? AND kind='undo' AND detail LIKE ? "
                                   "ORDER BY id DESC", (t["id"], '%"held"%')):
            u = json.loads(u["detail"] or "{}")
            if u.get("event") == event_id:
                held = u.get("held") or ""
                break
    return cards.update_card(t, d.get("before") or {}, d.get("after") or {}, d.get("quote") or d.get("reason") or "",
                             await _update_footer(ev["actor"], t["chat_id"], t), event_id, undone_by, held=held,
                             pulled=d.get("pulled") or "", pulled_ok=d.get("pulled_ok", True),
                             moved=_moved_text(d.get("agent")))


def _moved_text(pair) -> str:
    """改类别后跟进的助手换了：「设备助手 → 物料助手」（没归属写 Collie 的名字）。"""
    if not pair or len(pair) != 2:
        return ""
    bot = get_settings().bot_name
    return f"{agents.name_of(pair[0]) or bot} → {agents.name_of(pair[1]) or bot}"
