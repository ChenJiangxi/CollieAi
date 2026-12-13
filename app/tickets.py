"""工单：建单、确认、改派、记进展、处理完、验收、退回、撤销。每一步记一条 ticket_events，谁做的、依据什么都留着。

actor 是飞书 open_id，机器人按群聊自动做的记 "bot"，在多维表里改了、定时拉回来的记 "bitable"（事件里另记是谁改的）。
"""

import json
import logging

from . import bg, bitable, cards, db, entities, feishu, knowledge, learning, links, people, roles, warroom
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

EDITABLE = ("title", "detail", "priority", "category", "equipment", "part", "process", "assignee_open_id", "due_at")
ACTIVE = ("draft", "open", "resolved")
SYSTEM_ACTORS = ("bot", "bitable")  # 不是人：不能当提出人、负责人，也没有名字
LABELS = {"assignee_open_id": "负责人", "due_at": "截止", "priority": "级别", "title": "标题", "detail": "描述",
          "equipment": "设备", "part": "件号", "process": "工序", "category": "类别"}


async def get(tid: int) -> dict | None:
    return await db.fetchone("SELECT * FROM tickets WHERE id=?", (tid,))


async def active_in_chat(chat_id: str) -> list[dict]:
    return await db.fetchall(
        "SELECT * FROM tickets WHERE chat_id=? AND status IN ('draft','open','resolved') ORDER BY id", (chat_id,))


def person(actor: str) -> str:
    """操作人是真人就原样返回 open_id，机器人或多维表返回空。"""
    return "" if actor in SYSTEM_ACTORS else (actor or "")


async def actor_name(actor: str, chat_id: str = "") -> str:
    if actor == "bot":
        return "机器人"
    if actor == "bitable":
        return "多维表"
    return await people.name_of(actor, chat_id)


async def log_event(tid: int, actor: str, kind: str, detail: dict | None = None) -> int:
    return await db.execute("INSERT INTO ticket_events(ticket_id, actor, kind, detail, created_at) VALUES(?,?,?,?,?)",
                            (tid, actor or "bot", kind, json.dumps(detail or {}, ensure_ascii=False), tu.now()))


async def refresh(t: dict, footer: str = "") -> None:
    """把群里那张卡片改成最新状态，并同步多维表。"""
    if t.get("card_message_id"):
        try:
            await feishu.patch_card(t["card_message_id"], cards.ticket_card(t, footer))
        except feishu.FeishuError as e:
            log.warning("更新 #%s 卡片失败：%s", t["id"], e)
    bg.spawn(bitable.sync_ticket(t), f"sync_ticket_{t['id']}")
    bg.spawn(links.refresh(t, footer), f"links_{t['id']}")


async def _say(t: dict, text: str, origin: bool = False) -> None:
    """在工单卡片下面回一条文字（文字里的 @ 一定会通知到人）。
    拉了抢修群的单说在抢修群里；origin=True 时（比如超时找群负责人）仍说在原群。"""
    mid, chat_id = (t.get("card_message_id") or "", t["chat_id"]) if origin else await warroom.target(t)
    try:
        if mid:
            await feishu.reply_text(mid, text)
        else:
            await feishu.send_text(chat_id, text)
    except feishu.FeishuError as e:
        log.warning("在 #%s 下发消息失败：%s", t["id"], e)


async def create(chat_id: str, *, title: str, detail: str = "", priority: str = "中", category: str = "",
                 equipment: str = "", part: str = "", process: str = "", assignee: str = "", reporter: str = "",
                 due_at: int | None = None, status: str = "draft", source: str = "chat",
                 source_message_ids: list[str] | None = None, actor: str = "bot", reply_to: str = "") -> dict:
    now = tu.now()
    priority = priority if priority in ("高", "中", "低") else "中"
    equipment = await entities.canonical("设备", equipment)  # 同一台设备不同写法，统一成标准名
    part = await entities.canonical("件号", part)
    tid = await db.execute(
        "INSERT INTO tickets(chat_id, status, source, title, detail, priority, category, equipment, part, process,"
        " assignee_open_id, reporter_open_id, due_at, source_message_ids, created_at, confirmed_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (chat_id, status, source, title[:80], detail, priority, category, equipment, part, process, assignee,
         reporter, due_at, json.dumps(source_message_ids or []), now, now if status == "open" else None, now))
    await log_event(tid, actor, "create", {"status": status, "source": source, "msgs": source_message_ids or []})
    t = await get(tid)
    await post_card(t, reply_to)
    t = await get(tid)
    if status == "open" and assignee:
        await _say(t, f"{feishu.at(assignee)} #{tid}「{t['title']}」交给你了，截止 {tu.fmt(due_at)}。")
    bg.spawn(_add_similar(tid), f"similar_{tid}")  # 找以前类似的要调模型，不挡着发卡片
    bg.spawn(bitable.sync_ticket(t), f"sync_ticket_{tid}")
    if status == "open":
        bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")
    return t


async def post_card(t: dict, reply_to: str = "") -> bool:
    """把工单卡片发到群里（优先回复在原消息下面）。失败记一次尝试，worker 会补发。"""
    card = cards.ticket_card(t)
    mid = ""
    try:
        if reply_to:
            try:
                mid = await feishu.reply_card(reply_to, card)
            except feishu.FeishuError:
                mid = await feishu.send_card(t["chat_id"], card)
        else:
            mid = await feishu.send_card(t["chat_id"], card)
    except feishu.FeishuError as e:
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
        t = await get(tid)
        if t and t["status"] in ("draft", "open"):
            await refresh(t)
    if t and t["status"] == "open" and t.get("category") != "改进":
        await learning.check_recurrence(t)
    if t:
        from . import mentoring
        await mentoring.attach(t)


async def _update_footer(actor: str, chat_id: str) -> str:
    bot = get_settings().bot_name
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
    return cards.update_card(t, d.get("before") or {}, d.get("after") or {}, d.get("quote") or d.get("reason") or "",
                             await _update_footer(ev["actor"], t["chat_id"]), event_id, undone_by)


async def update(tid: int, changes: dict, actor: str = "bot", reason: str = "", notify: bool = True,
                 quote: str = "") -> int | None:
    """改字段。返回事件号（可以撤销），没改动返回 None。
    reason 是模型或调用方写的依据，quote 是群里的原话（「孙浩：……」），卡片上优先引原话。"""
    t = await get(tid)
    if not t or t["status"] not in ACTIVE:
        return None
    for k, kind in (("equipment", "设备"), ("part", "件号")):
        if changes.get(k):
            changes[k] = await entities.canonical(kind, changes[k])
    changes = {k: v for k, v in changes.items() if k in EDITABLE and v is not None and v != t.get(k)}
    if not changes:
        return None
    before = {k: t.get(k) for k in changes}
    sets = ", ".join(f"{k}=?" for k in changes)
    extra = ", remind_state=0" if "due_at" in changes else ""
    await db.execute(f"UPDATE tickets SET {sets}{extra}, updated_at=? WHERE id=?", [*changes.values(), tu.now(), tid])
    eid = await log_event(tid, actor, "update", {"before": before, "after": changes, "reason": reason,
                                                 "quote": quote})
    t = await get(tid)
    await refresh(t)
    if notify and t["status"] != "draft":
        notice = cards.update_card(t, before, changes, quote or reason, await _update_footer(actor, t["chat_id"]), eid)
        mid, chat_id = await warroom.target(t)  # 拉了抢修群就发在抢修群里
        try:
            if mid:
                await feishu.reply_card(mid, notice)
            else:
                await feishu.send_card(chat_id, notice)
        except feishu.FeishuError as e:
            log.warning("发改动说明失败：%s", e)
        if "assignee_open_id" in changes and changes["assignee_open_id"]:
            await _say(t, f"{feishu.at(changes['assignee_open_id'])} #{tid}「{t['title']}」现在由你负责，"
                          f"截止 {tu.fmt(t.get('due_at'))}。")
    if changes.get("assignee_open_id"):
        from . import mentoring
        bg.spawn(mentoring.attach(await get(tid)), f"mentor_{tid}")
    if t["status"] == "open" and ("priority" in changes or "category" in changes):  # 升成高优先级：可能要拉抢修群
        bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")
    return eid


async def add_note(tid: int, text: str, actor: str = "bot") -> None:
    t = await get(tid)
    if not t or not text:
        return
    notes = json.loads(t.get("notes") or "[]")
    notes.append({"at": tu.now(), "by": actor, "text": text[:200]})
    await db.execute("UPDATE tickets SET notes=?, updated_at=? WHERE id=?",
                     (json.dumps(notes[-20:], ensure_ascii=False), tu.now(), tid))
    await log_event(tid, actor, "note", {"text": text})
    await refresh(await get(tid))


async def confirm(tid: int, actor: str) -> tuple[bool, str]:
    t = await get(tid)
    if not t:
        return False, "找不到这张单"
    if t["status"] != "draft":
        return False, f"这张单已经是「{cards.STATUS[t['status']][0]}」了"
    now = tu.now()
    await db.execute("UPDATE tickets SET status='open', confirmed_at=?, updated_at=?, "
                     "reporter_open_id=CASE WHEN reporter_open_id='' THEN ? ELSE reporter_open_id END WHERE id=?",
                     (now, now, person(actor), tid))
    await log_event(tid, actor, "confirm")
    t = await get(tid)
    await refresh(t)
    if t.get("category") != "改进":
        bg.spawn(learning.check_recurrence(t), f"recur_{tid}")
    hint = ""
    if t.get("due_at"):
        from .worker import _estimate_hint  # 按以往同类问题的用时，看会不会来不及
        hint = await _estimate_hint(t, t["due_at"] - tu.now())
    if t.get("assignee_open_id"):
        await _say(t, f"{feishu.at(t['assignee_open_id'])} #{tid}「{t['title']}」交给你了，截止 {tu.fmt(t.get('due_at'))}。{hint}")
    else:
        await _say(t, f"#{tid} 已建单，还没定负责人。谁接手在群里说一声，我来改。")
    bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")  # 停线、高优先级设备单：按群设置拉抢修群
    return True, "已建单"


async def drop(tid: int, actor: str, reason: str = "") -> tuple[bool, str]:
    t = await get(tid)
    if not t or t["status"] not in ("draft", "open"):
        return False, "这张单不能撤了"
    # 多维表只给管理员开权限，能在表里改的人按管理员算
    if t["status"] == "open" and actor not in SYSTEM_ACTORS \
            and actor not in (t["reporter_open_id"], t["assignee_open_id"]) \
            and not await people.is_manager(t["chat_id"], actor):
        return False, "已建的单只有提出人、负责人或群负责人能撤"
    await db.execute("UPDATE tickets SET status='dropped', updated_at=? WHERE id=?", (tu.now(), tid))
    await log_event(tid, actor, "drop", {"reason": reason})
    if actor == "bot" and reason:
        footer = reason  # 比如「没人确认，自动收起」
    else:
        footer = f"{await actor_name(actor, t['chat_id'])} 标记为不建单" + (f"：{reason}" if reason else "")
    t = await get(tid)
    await refresh(t, footer)
    if t.get("war_room"):
        bg.spawn(warroom.wrap_up(t), f"war_room_done_{tid}")
    return True, "已标记不建单"


async def resolve(tid: int, actor: str, result: str = "", cause: str = "", close: bool = False) -> tuple[bool, str]:
    """处理完了。提出人自己说的或没有提出人，直接结案；否则等提出人验收。
    close=True：调用方有验收权限（多维表里直接改成已结案），处理完直接结案，不再请提出人验收。"""
    t = await get(tid)
    if not t:
        return False, "找不到这张单"
    if t["status"] == "resolved":  # 补处理结果
        if (result and result != t.get("result")) or (cause and cause != t.get("cause")):
            await db.execute("UPDATE tickets SET result=CASE WHEN ?!='' THEN ? ELSE result END, "
                             "cause=CASE WHEN ?!='' THEN ? ELSE cause END, updated_at=? WHERE id=?",
                             (result, result, cause, cause, tu.now(), tid))
            await log_event(tid, actor, "result", {"result": result, "cause": cause})
            await refresh(await get(tid))
            return True, "已补上处理结果"
        return False, "已经在等验收了"
    if t["status"] not in ("draft", "open"):
        return False, f"这张单已经是「{cards.STATUS[t['status']][0]}」了"
    now = tu.now()
    await db.execute("UPDATE tickets SET status='resolved', resolved_at=?, remind_state=0, "
                     "confirmed_at=COALESCE(confirmed_at, ?), "
                     "result=CASE WHEN ?!='' THEN ? ELSE result END, cause=CASE WHEN ?!='' THEN ? ELSE cause END, "
                     "assignee_open_id=CASE WHEN assignee_open_id='' AND ?!='' THEN ? ELSE assignee_open_id END, "
                     "updated_at=? WHERE id=?",
                     (now, now, result, result, cause, cause, person(actor), person(actor), now, tid))
    await log_event(tid, actor, "resolve", {"result": result, "cause": cause})
    t = await get(tid)
    reporter = t.get("reporter_open_id") or ""
    if not reporter or reporter == actor or close:
        return await _close(t, actor)
    await refresh(t)
    ask_result = "" if t.get("result") else "\n处理人顺手在这条下面说一句怎么处理的、原因是什么，我记进经验库。"
    await _say(t, f"{feishu.at(reporter)} #{tid}「{t['title']}」说已处理完" +
               (f"：{t['result']}" if t.get("result") else "") + "。请在单子上点「验收通过」或「退回重做」。" + ask_result)
    return True, "已标记处理完，等验收"


async def _can_accept(t: dict, actor: str) -> bool:
    if actor == "bitable" or actor == t.get("reporter_open_id"):  # 多维表只给管理员开权限
        return True
    if await roles.has(t["chat_id"], actor, "验收人"):
        return True
    return await people.is_manager(t["chat_id"], actor)


async def accept(tid: int, actor: str) -> tuple[bool, str]:
    t = await get(tid)
    if not t or t["status"] != "resolved":
        return False, "这张单不在待验收"
    if not await _can_accept(t, actor):
        return False, "只有提出人、本群验收人或群负责人能验收"
    return await _close(t, actor)


async def _close(t: dict, actor: str) -> tuple[bool, str]:
    now = tu.now()
    await db.execute("UPDATE tickets SET status='closed', closed_at=?, resolved_at=COALESCE(resolved_at, ?), "
                     "updated_at=? WHERE id=?", (now, now, now, t["id"]))
    await log_event(t["id"], actor, "close")
    t = await get(t["id"])
    await refresh(t, "正在把处理过程整理进经验库……")
    bg.spawn(links.announce_closed(t), f"links_closed_{t['id']}")
    bg.spawn(_archive(t["id"]), f"archive_{t['id']}")  # 整理经验要调模型，不挡着按钮回应
    return True, "已结案"


async def _archive(tid: int) -> None:
    t = await get(tid)
    if not t:
        return
    footer = "经验整理失败，处理结果仍保留在工单里"
    e = None
    try:
        e = await knowledge.archive(t)
        if e:
            footer = f"处理过程已存进经验库 E-{e['id']}，用时 {tu.duration(e.get('duration_seconds'))}"
    except Exception:
        log.exception("#%s 存经验失败", tid)
    learning.after_archive(t, e)  # 采纳反馈、是否该起草标准做法
    t = await get(tid)
    await refresh(t, footer)
    if t.get("war_room"):  # 抢修群：发处理小结（带上经验编号），群名标「已结案」
        try:
            await warroom.wrap_up(t, e["id"] if e else None)
        except Exception:
            log.exception("#%s 抢修群收尾出错", tid)


async def reject(tid: int, actor: str, reason: str = "") -> tuple[bool, str]:
    t = await get(tid)
    if not t or t["status"] != "resolved":
        return False, "这张单不在待验收"
    if not await _can_accept(t, actor):
        return False, "只有提出人、本群验收人或群负责人能退回"
    await db.execute("UPDATE tickets SET status='open', resolved_at=NULL, remind_state=0, updated_at=? WHERE id=?",
                     (tu.now(), tid))
    await log_event(tid, actor, "reject", {"reason": reason})
    name = await actor_name(actor, t["chat_id"])
    await add_note(tid, f"{name} 退回" + (f"：{reason}" if reason else ""), actor)
    t = await get(tid)
    if t.get("assignee_open_id"):
        await _say(t, f"{feishu.at(t['assignee_open_id'])} #{tid} 验收没通过，请继续处理。")
    return True, "已退回"


async def snooze(tid: int, until: int, actor: str) -> tuple[bool, str]:
    t = await get(tid)
    if not t or t["status"] != "open":
        return False, "只有处理中的单能延后"
    await update(tid, {"due_at": until}, actor, notify=False)
    name = await people.name_of(actor, t["chat_id"])
    await add_note(tid, f"{name} 把截止延到 {tu.fmt(until)}", actor)
    return True, f"已延到 {tu.fmt(until)}"


async def undo(event_id: int, actor: str) -> tuple[bool, str]:
    ev = await db.fetchone("SELECT * FROM ticket_events WHERE id=?", (event_id,))
    if not ev or ev["kind"] != "update":
        return False, "这条改动不能撤销"
    if ev["undone"]:
        return False, "已经撤销过了"
    t = await get(ev["ticket_id"])
    if not t or t["status"] not in ACTIVE:
        return False, "工单已结束，不能撤销"
    before = json.loads(ev["detail"]).get("before") or {}
    before = {k: v for k, v in before.items() if k in EDITABLE}
    if before:
        sets = ", ".join(f"{k}=?" for k in before)
        extra = ", remind_state=0" if "due_at" in before else ""
        await db.execute(f"UPDATE tickets SET {sets}{extra}, updated_at=? WHERE id=?",
                         [*before.values(), tu.now(), t["id"]])
    await db.execute("UPDATE ticket_events SET undone=1 WHERE id=?", (event_id,))
    await log_event(t["id"], actor, "undo", {"event": event_id})
    await refresh(await get(t["id"]))
    return True, "已撤销"
