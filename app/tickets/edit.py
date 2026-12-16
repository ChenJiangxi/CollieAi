"""建单、改单（改派、改截止、改类别……）、记进展、延后提醒、撤销。"""

import json
import logging

from .. import agents, bg, bitable, cards, channels, db, entities, identity, jobs, people, transfer, warroom
from .. import timeutil as tu
from .core import (ACTIVE, EDITABLE, REMIND_RESET, SYSTEM_ACTORS, _moved_text, say, _update_footer,
                   at_collaborators, collaborators_of, get, local, log_event, post_card, refresh)
from .assign import _agent_takeover, _bring_team, _collab_clause, _proxy_clause, bring_in

log = logging.getLogger(__package__)


async def create(chat_id: str, *, title: str, detail: str = "", priority: str = "中", category: str = "",
                 equipment: str = "", part: str = "", process: str = "", assignee: str = "", reporter: str = "",
                 due_at: int | None = None, status: str = "draft", source: str = "chat",
                 source_message_ids: list[str] | None = None, actor: str = "bot", reply_to: str = "",
                 post: bool = True, instructions: str = "", collaborators: list[str] | None = None,
                 photos: list[tuple[str, str, int]] | None = None) -> dict:
    """post=False：先不发单张卡片（会议待办在汇总卡上确认，确认时 confirm 再发）。
    instructions：设备告警自动派单时的处置要求，有它的单卡片按维修工单的样式画（见 alarms.py）。
    collaborators：协办人 open_id（「@赵磊 你也一起看下」），去掉负责人本人和重复的。
    photos：手机工作台报问题时拍的照片 [(mime, base64, 字节数)]，发卡片前存好（卡片上写照片几张、带打开工作台的链接）。"""
    now = tu.now()
    priority = priority if priority in ("高", "中", "低") else "中"
    equipment = await entities.canonical("设备", equipment)  # 同一台设备不同写法，统一成标准名
    part = await entities.canonical("件号", part)
    assignee = local(chat_id, assignee)
    collabs = [local(chat_id, x) for x in dict.fromkeys(collaborators or []) if x and x not in SYSTEM_ACTORS]
    collabs = [x for x in dict.fromkeys(collabs) if not identity.same(x, assignee)]
    agent = agents.route(category, title, detail, equipment, part, process)  # 归哪个岗位助手跟，空是 Collie 自己
    tid = await db.execute(
        "INSERT INTO tickets(chat_id, status, source, title, detail, priority, category, equipment, part, process,"
        " assignee_open_id, reporter_open_id, due_at, source_message_ids, instructions, collaborators, agent, created_at,"
        " confirmed_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (chat_id, status, source, title[:80], detail, priority, category, equipment, part, process, assignee,
         reporter, due_at, json.dumps(source_message_ids or []), instructions, json.dumps(collabs), agent, now,
         now if status == "open" else None, now))
    await log_event(tid, actor, "create", {"status": status, "source": source, "msgs": source_message_ids or [],
                                           **({"agent": agent} if agent else {})})
    if photos:
        for mime, data, size in photos:
            await db.execute("INSERT INTO ticket_photos(ticket_id, mime, data, size, created_by, created_at) "
                             "VALUES(?,?,?,?,?,?)", (tid, mime, data, size, reporter or actor, now))
        await db.execute("UPDATE tickets SET photos=? WHERE id=?", (len(photos), tid))
        await log_event(tid, actor, "photo", {"n": len(photos)})
    t = await get(tid)
    if post:
        await post_card(t, reply_to)
        t = await get(tid)
    pulled = ""
    if status == "open" and (assignee or collabs):
        pulled = await _bring_team(t, actor)
        cproxy = await _proxy_clause(t, collaborators_of(t), actor, "协办人")  # 请假的协办人：同时 @ 代理人
        if assignee:
            proxy = await _proxy_clause(t, [assignee], actor)
            await say(t, f"{channels.at(assignee)} #{tid}「{t['title']}」交给你了{proxy}{_collab_clause(t)}{cproxy}，"
                          f"截止 {tu.fmt(due_at)}。" + (f"{pulled}。" if pulled else ""))
        else:
            await say(t, f"{at_collaborators(t)} #{tid}「{t['title']}」请你们一起协办{cproxy}，还没定负责人，"
                          f"截止 {tu.fmt(due_at)}。" + (f"{pulled}。" if pulled else ""))
    jobs.later("similar", tid, tid, name=f"similar_{tid}")  # 找以前类似的要调模型，不挡着发卡片
    bg.spawn(bitable.sync_ticket(t), f"sync_ticket_{tid}")
    if status == "open":
        bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")
        from .. import consult
        bg.spawn(consult.maybe_auto(tid), f"consult_auto_{tid}")  # 跨领域的高优先级单：按群设置自动会商
    # pulled：负责人、协办人进群的情况（拉进来了、拉不进私信了、不在这个平台上私信到别的平台），问答工具原样告诉模型
    return {**t, "pulled": pulled}


async def update(tid: int, changes: dict, actor: str = "bot", reason: str = "", notify: bool = True,
                 quote: str = "", requester: str = "", gate: bool = True) -> int | None:
    """改字段。返回事件号（可以撤销），没改动返回 None。
    reason 是模型或调用方写的依据，quote 是群里的原话（「孙浩：……」），卡片上优先引原话。
    截止往后推太多（approvals.gate_due）时截止先不改，转延期审批，批准后再由审批模块改（gate=False）；
    requester 是谁要改的（群聊识别时 actor 是 bot，这里传说话的人），审批的发起人记他。"""
    t = await get(tid)
    if not t or t["status"] not in ACTIVE:
        return None
    for k, kind in (("equipment", "设备"), ("part", "件号")):
        if changes.get(k):
            changes[k] = await entities.canonical(kind, changes[k])
    if changes.get("assignee_open_id"):
        changes["assignee_open_id"] = local(t["chat_id"], changes["assignee_open_id"])
        if identity.same(changes["assignee_open_id"], t.get("assignee_open_id") or ""):
            changes.pop("assignee_open_id")  # 同一个人换了个平台的账号说：不算改派
    changes = {k: v for k, v in changes.items() if k in EDITABLE and v is not None and v != t.get(k)}
    if gate and changes.get("due_at"):
        from .. import approvals
        if await approvals.gate_due(t, changes["due_at"], actor, requester, reason, quote):
            changes.pop("due_at")  # 审批卡和 @ 已经发了
    if not changes:
        return None
    before = {k: t.get(k) for k in changes}
    sets = ", ".join(f"{k}=?" for k in changes)
    extra = REMIND_RESET if "due_at" in changes else ""
    detail = {"before": before, "after": changes, "reason": reason, "quote": quote}
    if requester and requester != actor:  # 群聊识别时 actor 是 bot，记下说这话的人（会签按谁改的级别判断）
        detail["by"] = requester
    old_owner = t.get("assignee_open_id") or ""
    raw = json.loads(t.get("collaborators") or "[]")
    if "assignee_open_id" in changes and old_owner in raw:
        # 原负责人以前是协办人（协办转成负责人，再转给别人）：交出去就不再挂协办，要继续配合另说「我来配合」。
        # 记在事件里，撤销这次改派时放回去
        extra += ", collaborators=?"
        changes_sql = [*changes.values(), json.dumps([x for x in raw if x != old_owner])]
        detail["collab_removed"] = [old_owner]
    else:
        changes_sql = list(changes.values())
    await db.execute(f"UPDATE tickets SET {sets}{extra}, updated_at=? WHERE id=?", [*changes_sql, tu.now(), tid])
    old_agent = t.get("agent") or ""
    new_agent = agents.reroute(t, changes) if "category" in changes else old_agent
    if new_agent != old_agent:  # 改了类别，归属跟着移交；记在这次改动里，撤销时一起改回
        await db.execute("UPDATE tickets SET agent=? WHERE id=?", (new_agent, tid))
        detail["agent"] = [old_agent, new_agent]
    eid = await log_event(tid, actor, "update", detail)
    if new_agent != old_agent:
        await log_event(tid, actor, "agent", {"from": old_agent, "to": new_agent, "why": "category",
                                              "category": changes["category"], "event": eid})
    t = await get(tid)
    pulled, pulled_ok = "", True
    if changes.get("assignee_open_id") and t["status"] != "draft":  # 新负责人不在群里就拉进来（待确认的单等确认时再拉）
        pulled, pulled_ok = await bring_in(t, changes["assignee_open_id"], actor=actor)
        if pulled:
            detail.update(pulled=pulled, pulled_ok=pulled_ok)
            await db.execute("UPDATE ticket_events SET detail=? WHERE id=?", (json.dumps(detail, ensure_ascii=False), eid))
    await refresh(t)
    if notify and t["status"] != "draft":
        notice = cards.update_card(t, before, changes, quote or reason, await _update_footer(actor, t["chat_id"], t), eid,
                                   pulled=pulled, pulled_ok=pulled_ok, moved=_moved_text(detail.get("agent")))
        mid, chat_id = await warroom.target(t)  # 拉了抢修群就发在抢修群里
        try:
            with agents.speaking(t):
                if mid:
                    await channels.reply_card(mid, notice)
                else:
                    await channels.send_card(chat_id, notice)
        except channels.ChannelError as e:
            log.warning("发改动说明失败：%s", e)
        new_owner = changes.get("assignee_open_id") or ""
        proxy = await _proxy_clause(t, [new_owner], actor) if new_owner else ""  # 新负责人请假：同时 @ 代理人
        if new_owner and transfer.wants(t, old_owner, new_owner):
            # 转交：后台写交接摘要（现象、已做、卡在哪、下一步），写好了连同「现在由你负责」一起 @ 新负责人
            jobs.later("transfer", f"{tid}_{eid}", tid, eid, old_owner, new_owner, actor, proxy, name=f"transfer_{tid}_{eid}")
        elif new_owner:
            await say(t, f"{channels.at(new_owner)} #{tid}「{t['title']}」现在由你负责{proxy}，"
                          f"截止 {tu.fmt(t.get('due_at'))}。")
        if new_agent != old_agent:  # 新助手接手时说一句
            await _agent_takeover(t, old_agent, f"类别改成了「{changes['category']}」")
    if changes.get("assignee_open_id"):
        from .. import mentoring
        bg.spawn(mentoring.attach(await get(tid)), f"mentor_{tid}")
    if "due_at" in changes or "assignee_open_id" in changes:  # 会议待办写进了日程：日程跟着改
        from .. import minutes
        bg.spawn(minutes.calendar_follow(tid), f"calendar_{tid}")
    if t["status"] == "open" and ("priority" in changes or "category" in changes):  # 升成高优先级：可能要拉抢修群、会商
        bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")
        from .. import consult
        bg.spawn(consult.maybe_auto(tid), f"consult_auto_{tid}")
    return eid


async def add_note(tid: int, text: str, actor: str = "bot", limit: int = 200, kind: str = "note",
                   detail: dict | None = None) -> None:
    """记一条进展。kind、detail 给特殊的进展用（转交时的交接摘要记 transfer 事件，看板转交记录读它）。"""
    t = await get(tid)
    if not t or not text:
        return
    notes = json.loads(t.get("notes") or "[]")
    notes.append({"at": tu.now(), "by": actor, "text": text[:limit]})
    await db.execute("UPDATE tickets SET notes=?, updated_at=? WHERE id=?",
                     (json.dumps(notes[-20:], ensure_ascii=False), tu.now(), tid))
    await log_event(tid, actor, kind, detail or {"text": text})
    await refresh(await get(tid))


async def snooze(tid: int, until: int, actor: str) -> tuple[bool, str]:
    t = await get(tid)
    if not t or t["status"] != "open":
        return False, "只有处理中的单能延后"
    from .. import approvals
    held = await approvals.gate_due(t, until, actor)  # 往后推太多：转延期审批
    if held:
        return True, held
    await update(tid, {"due_at": until}, actor, notify=False, gate=False)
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
    d = json.loads(ev["detail"] or "{}")
    before = {k: v for k, v in (d.get("before") or {}).items() if k in EDITABLE}
    back = [x for x in d.get("collab_removed") or [] if x not in json.loads(t.get("collaborators") or "[]")]
    if back:  # 改派时从协办名单里拿掉的原负责人放回去
        before["collaborators"] = json.dumps(json.loads(t.get("collaborators") or "[]") + back)
    held = ""
    if before.get("due_at") and before["due_at"] != t.get("due_at"):
        # 撤销「把截止提前」等于往后推：推得多照样要延期审批（转了审批这次撤销就不改截止，批了再改）
        from .. import approvals
        held = await approvals.gate_due(t, before["due_at"], actor)
        if held:
            before.pop("due_at")
    moved = d.get("agent") or []
    if len(moved) == 2 and (t.get("agent") or "") == moved[1]:  # 这次改类别换了助手：归属一起改回（之后又点名换过的不动）
        before["agent"] = moved[0]
    if held and not before:  # 只改了截止、转了审批：这次改动先不算撤销（卡片上的撤销还能点，审批没批不会改）
        return True, held
    if before:
        sets = ", ".join(f"{k}=?" for k in before)
        extra = REMIND_RESET if "due_at" in before else ""
        await db.execute(f"UPDATE tickets SET {sets}{extra}, updated_at=? WHERE id=?",
                         [*before.values(), tu.now(), t["id"]])
    await db.execute("UPDATE ticket_events SET undone=1 WHERE id=?", (event_id,))
    await log_event(t["id"], actor, "undo", {"event": event_id, **({"held": held} if held else {})})
    if "due_at" in before or "assignee_open_id" in before:
        from .. import minutes
        bg.spawn(minutes.calendar_follow(t["id"]), f"calendar_{t['id']}")
    if "agent" in before:
        await log_event(t["id"], actor, "agent", {"from": moved[1], "to": moved[0], "why": "undo", "event": event_id})
    await refresh(await get(t["id"]))
    return True, "已撤销" + (f"；{held}" if held else "")
