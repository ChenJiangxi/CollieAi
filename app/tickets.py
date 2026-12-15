"""工单：建单、确认、改派、记进展、处理完、验收（或会签）、退回、撤销。每一步记一条 ticket_events，谁做的、依据什么都留着。

actor 是飞书 open_id，机器人按群聊自动做的记 "bot"，在多维表里改了、定时拉回来的记 "bitable"（事件里另记是谁改的）。
派给请假的人照常派，同时 @ 代理人（delegations.on_assign）；提醒、验收找请假的人时改找代理人，代理人能替他验收。
每张单建的时候按类别、设备、件号、关键字归给一个岗位助手（tickets.agent，见 agents.py）；
卡片和关于这张单的话由它来说（agents.speaking），没有归属就是 Collie 自己说。
改了类别，归属跟着重算（agents.reroute），换了助手由新助手在单下说一句接手；也能点名交给某个助手（set_agent）。
"""

import json
import logging

from . import (agents, bg, bitable, cards, channels, db, delegations, entities, identity, knowledge, learning, links,
               people, reach, roles, signoff, transfer, warroom)
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

EDITABLE = ("title", "detail", "priority", "category", "equipment", "part", "process", "assignee_open_id", "due_at")
ACTIVE = ("draft", "open", "resolved")
CATEGORIES = ("质量", "设备", "物料", "安全", "工艺", "计划", "其他")  # 群聊识别和 @Collie 能改成的类别（「改进」只给根治单）
SYSTEM_ACTORS = ("bot", "bitable")  # 不是人：不能当提出人、负责人，也没有名字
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
    from . import minutes
    bg.spawn(minutes.refresh_for(t["id"]), f"meeting_card_{t['id']}")  # 会议待办和关联的单：汇总卡跟着更新


async def _say(t: dict, text: str, origin: bool = False) -> None:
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


async def bring_in(t: dict, open_id: str, what: str = "负责人", actor: str = "bot") -> tuple[str, bool]:
    """派给的人不在工单所在的群里（原群；拉了抢修群的，抢修群也算）就拉进来，拉不进来就私信告诉本人。
    what 是这个人在单上的身份：负责人或协办人。
    返回（写在卡片或通知里的一句话, 是不是都进群了）；本来都在群里返回 ("", True)。"""
    if not open_id or open_id in SYSTEM_ACTORS:
        return "", True
    _, here = await warroom.target(t)  # 卡片和通知发在哪个群，哪个群就叫「本群」
    chats = [t["chat_id"]] + ([t["war_room"]] if t.get("war_room") else [])
    results = []
    for c in chats:
        if reach.remote(c, open_id):  # 他在这个平台上没有账号：拉不了群，私信到他常用的平台（下面统一发）
            row = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (c,))
            results.append({"chat_id": c, "name": (row or {}).get("name") or "", "result": "remote", "why": ""})
            continue
        res, why = await people.pull_in(c, open_id)
        if res != "in":
            row = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (c,))
            results.append({"chat_id": c, "name": (row or {}).get("name") or "", "result": res, "why": why})
    if not results:
        return "", True

    def where(r: dict) -> str:
        return "本群" if r["chat_id"] == here else f"「{r['name'] or '原群'}」"

    who = await people.name_of(open_id, t["chat_id"])
    parts = []
    pulled = [where(r) for r in results if r["result"] == "pulled"]
    if pulled:
        parts.append(f"{who} 原来不在群里，已同步拉入{'和'.join(pulled)}")
    far = [r for r in results if r["result"] == "remote"]
    sent = ""
    if far:
        label = channels.label_of(far[0]["chat_id"])
        sent = await reach.send_ticket(t, open_id, what)
        parts.append(f"{who} 不在{label}上，工单已私信发到{sent}，群里 @ 的消息也会转告" if sent
                     else f"{who} 不在{label}上，私信也没发出去，请在{label}上找人跟或换人")
    stuck = [r for r in results if r["result"] not in ("pulled", "remote")]
    for r in stuck:
        head = f"已申请拉 {who} 进{where(r)}" if r["result"] == "pending" else f"{who} 不在{where(r)}，没能拉进来"
        parts.append(f"{head}（{r['why']}）")
    dm = await _dm_stuck(t, open_id, what, stuck) if stuck else False
    if stuck:
        parts.append("已私信通知本人" if dm else "私信也没发出去，请群主拉人进群")
    await log_event(t["id"], actor, "pull_in", {"open_id": open_id, "as": what, "chats": results, "dm": dm,
                                                **({"remote": sent or "failed"} if far else {})})
    return "；".join(parts), not stuck and (not far or bool(sent))


async def _dm_stuck(t: dict, open_id: str, what: str, stuck: list[dict]) -> bool:
    """拉不进群：私信告诉本人这张单交给他了、在哪个群、该找谁拉。"""
    groups = "、".join(f"「{r['name'] or '工单群'}」" for r in stuck)
    owner = ""
    row = await db.fetchone("SELECT owner_open_id FROM chats WHERE chat_id=?", (stuck[0]["chat_id"],))
    if row and row.get("owner_open_id"):
        owner = await people.name_of(row["owner_open_id"], stuck[0]["chat_id"])
    role = {"负责人": "负责", "代理人": "代理（原来的人请假）"}.get(what, "一起协办")
    text = (f"#{t['id']}「{t['title']}」现在由你{role}，截止 {tu.fmt(t.get('due_at'))}。" +
            (f"情况：{t['detail'][:120].rstrip('。.；; ')}。" if t.get("detail") else "") +
            f"这张单在群{groups}里跟进，我没能拉你进群（{stuck[0]['why']}），"
            f"请找{'群主 ' + owner if owner else '群主'}拉你进去。进群前想了解这张单，可以直接私聊问我。")
    try:
        await channels.send_text_to_user(open_id, text)
        return True
    except channels.ChannelError as e:
        log.warning("私信 %s 说明 #%s 失败：%s", open_id, t["id"], e)
        return False


def _collab_clause(t: dict) -> str:
    """「交给你了，@赵磊 协办」里的后半句；没有协办人是空串。"""
    ats = at_collaborators(t)
    return f"，{ats} 协办" if ats else ""


async def _proxy_clause(t: dict, ids: list[str], actor: str, what: str = "负责人") -> str:
    """派给的人里有请假的：「（孙浩请假到 12-19，@李明 代理）」，代理人不在群里会拉进来；都没请假是空串。"""
    parts = [x for x in [await delegations.on_assign(t, oid, what, actor) for oid in ids if oid] if x]
    return f"（{'；'.join(parts)}）" if parts else ""


async def _bring_team(t: dict, actor: str) -> str:
    """负责人和协办人不在群里的拉进来（拉不进私信），返回合在一起的说明，都在群里返回空串。"""
    parts = []
    if t.get("assignee_open_id"):
        text, _ = await bring_in(t, t["assignee_open_id"], actor=actor)
        if text:
            parts.append(text)
    for oid in collaborators_of(t):
        text, _ = await bring_in(t, oid, what="协办人", actor=actor)
        if text:
            parts.append(text)
    return "；".join(parts)


async def set_collaborators(tid: int, add: list[str] | None = None, remove: list[str] | None = None,
                            actor: str = "bot", quote: str = "", notify: bool = True) -> tuple[bool, str]:
    """加、去协办人。协办人能记进展、能点「处理完了」，到期提醒和负责人一起 @，责任仍在负责人。
    真人操作：负责人、提出人、现有协办人、群负责人能改别人；谁都能只加、去自己（「我来配合」「我不跟了」）。
    群聊自动识别（actor=bot）不查权限，加错了可以说一声或 @Collie 去掉。
    处理中的单加的人不在群里就拉进来；待确认的单等确认时再拉、再通知。返回（是否改了, 一句说明）。"""
    t = await get(tid)
    if not t or t["status"] not in ACTIVE:
        return False, "这张单已经结束，不能改协办人"
    owner = t.get("assignee_open_id") or ""
    current = collaborators_of(t)
    raw = json.loads(t.get("collaborators") or "[]")
    want_add = [local(t["chat_id"], x) for x in dict.fromkeys(add or []) if x and x not in SYSTEM_ACTORS]
    # 去掉的按人找：说的是他钉钉账号，单上记的是飞书账号，也算
    want_remove = [next((c for c in current if identity.same(c, x)), x) for x in dict.fromkeys(remove or []) if x]
    if actor not in SYSTEM_ACTORS and not all(identity.same(x, actor) for x in want_add + want_remove) \
            and not identity.among(actor, [owner, t.get("reporter_open_id") or "", *current]) \
            and not await people.is_manager(t["chat_id"], actor):
        return False, "负责人、提出人、协办人或群负责人才能改别人的协办；自己要一起处理直接说「我来配合」"
    skipped = []
    for x in want_add:
        if identity.same(x, owner):
            skipped.append(f"{await people.name_of(x, t['chat_id'])} 是负责人")
        elif identity.among(x, current):
            skipped.append(f"{await people.name_of(x, t['chat_id'])} 已经在协办")
    added = [x for x in want_add if not identity.same(x, owner) and not identity.among(x, current)]
    removed = [x for x in want_remove if x in current]
    if not added and not removed:
        return False, "；".join(skipped) or "协办人没有变化"
    new = [x for x in raw if x not in removed and x not in added] + added
    await db.execute("UPDATE tickets SET collaborators=?, updated_at=? WHERE id=?", (json.dumps(new), tu.now(), tid))
    t = await get(tid)
    detail: dict = {"add": added, "remove": removed, "quote": quote}
    pulls = []
    if t["status"] != "draft":  # 待确认的单等确认时再拉
        for oid in added:
            text, _ = await bring_in(t, oid, what="协办人", actor=actor)
            if text:
                pulls.append(text)
    if pulls:
        detail["pulled"] = "；".join(pulls)
    await log_event(tid, actor, "collab", detail)
    await refresh(t)
    if notify and added and t["status"] != "draft":
        lead = f"负责人 {await people.name_of(owner, t['chat_id'])}，" if owner else "还没定负责人，"
        proxy = await _proxy_clause(t, added, actor, "协办人")  # 加的协办人在请假：同时 @ 代理人
        await _say(t, " ".join(channels.at(x) for x in added) + f" #{tid}「{t['title']}」请你一起协办（{lead}"
                      f"截止 {tu.fmt(t.get('due_at'))}）{proxy}。有进展直接在群里说，处理完也可以点「处理完了」。" +
                   (f"{'；'.join(pulls)}。" if pulls else ""))
    out = []
    if added:
        out.append("已加协办人 " + "、".join([await people.name_of(x, t["chat_id"]) for x in added]))
    if removed:
        out.append("已去掉协办人 " + "、".join([await people.name_of(x, t["chat_id"]) for x in removed]))
    if pulls:
        out += pulls
    if skipped:
        out += skipped
    return True, "；".join(out)


async def create(chat_id: str, *, title: str, detail: str = "", priority: str = "中", category: str = "",
                 equipment: str = "", part: str = "", process: str = "", assignee: str = "", reporter: str = "",
                 due_at: int | None = None, status: str = "draft", source: str = "chat",
                 source_message_ids: list[str] | None = None, actor: str = "bot", reply_to: str = "",
                 post: bool = True, instructions: str = "", collaborators: list[str] | None = None) -> dict:
    """post=False：先不发单张卡片（会议待办在汇总卡上确认，确认时 confirm 再发）。
    instructions：设备告警自动派单时的处置要求，有它的单卡片按维修工单的样式画（见 alarms.py）。
    collaborators：协办人 open_id（「@赵磊 你也一起看下」），去掉负责人本人和重复的。"""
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
            await _say(t, f"{channels.at(assignee)} #{tid}「{t['title']}」交给你了{proxy}{_collab_clause(t)}{cproxy}，"
                          f"截止 {tu.fmt(due_at)}。" + (f"{pulled}。" if pulled else ""))
        else:
            await _say(t, f"{at_collaborators(t)} #{tid}「{t['title']}」请你们一起协办{cproxy}，还没定负责人，"
                          f"截止 {tu.fmt(due_at)}。" + (f"{pulled}。" if pulled else ""))
    bg.spawn(_add_similar(tid), f"similar_{tid}")  # 找以前类似的要调模型，不挡着发卡片
    bg.spawn(bitable.sync_ticket(t), f"sync_ticket_{tid}")
    if status == "open":
        bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")
        from . import consult
        bg.spawn(consult.maybe_auto(tid), f"consult_auto_{tid}")  # 跨领域的高优先级单：按群设置自动会商
    # pulled：负责人、协办人进群的情况（拉进来了、拉不进私信了、不在这个平台上私信到别的平台），问答工具原样告诉模型
    return {**t, "pulled": pulled}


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
        from . import mentoring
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
        from . import approvals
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
            bg.spawn(transfer.handover(tid, eid, old_owner, new_owner, actor, proxy), f"transfer_{tid}_{eid}")
        elif new_owner:
            await _say(t, f"{channels.at(new_owner)} #{tid}「{t['title']}」现在由你负责{proxy}，"
                          f"截止 {tu.fmt(t.get('due_at'))}。")
        if new_agent != old_agent:  # 新助手接手时说一句
            await _agent_takeover(t, old_agent, f"类别改成了「{changes['category']}」")
    if changes.get("assignee_open_id"):
        from . import mentoring
        bg.spawn(mentoring.attach(await get(tid)), f"mentor_{tid}")
    if "due_at" in changes or "assignee_open_id" in changes:  # 会议待办写进了日程：日程跟着改
        from . import minutes
        bg.spawn(minutes.calendar_follow(tid), f"calendar_{tid}")
    if t["status"] == "open" and ("priority" in changes or "category" in changes):  # 升成高优先级：可能要拉抢修群、会商
        bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")
        from . import consult
        bg.spawn(consult.maybe_auto(tid), f"consult_auto_{tid}")
    return eid


async def _domain_tip(t: dict, key: str) -> str:
    """接手的助手整理过的、同设备或同件号的在用标准做法，提一句。没有返回空串。"""
    from .expertise import same
    if not (t.get("equipment") or t.get("part")):
        return ""
    q = " ".join(str(t.get(k) or "") for k in ("title", "equipment", "part"))
    for x in await learning.search_standards(q, await people.knowledge_chats(t["chat_id"]), 5):
        if x.get("agent") == key and ((t.get("equipment") and same(t["equipment"], x["equipment"]))
                                      or (t.get("part") and same(t["part"], x["part"]))):
            return f"我这边整理过标准做法 S-{x['id']}「{x['title']}」，可以先照着看。"
    return ""


async def _agent_takeover(t: dict, old: str, reason: str, manual: bool = False) -> None:
    """这张单换了跟进的助手：新助手在单下说一句接手（交回 Collie 时由 Collie 说）。
    reason：类别改了是「类别改成了「质量」」，点名交过来的是「陈静」（谁交的）。"""
    new = t.get("agent") or ""
    bot = get_settings().bot_name
    before = agents.name_of(old) or bot
    head = f"#{t['id']}「{t['title']}」"
    if new:
        lead = f"{reason}交给我跟进" if manual else f"{reason}，接下来由我跟进"
        text = f"{head}{lead}（之前是{before}）。{await _domain_tip(t, new)}"
    else:
        lead = f"{reason}让 {bot} 自己跟" if manual else f"{reason}，不归哪个岗位助手，之后由 {bot} 跟进"
        text = f"{head}{lead}（之前是{before}）。"
    await _say(t, text)
    if new:  # 助手每天小结里说「接手了 #12」；第 24 项统计也读它
        from . import patrol
        title = t["title"] if len(t["title"]) <= 12 else t["title"][:11] + "…"
        await patrol.record(new, t["chat_id"], "handoff", f"#{t['id']}", t["id"], f"#{t['id']}「{title}」")


async def set_agent(tid: int, key: str, actor: str) -> tuple[bool, str]:
    """点名这张单由哪个岗位助手跟（「#12 交给设备助手跟」）；key 为空交回 Collie 自己跟。
    之后再改类别，仍按新类别重算归属。"""
    t = await get(tid)
    if not t or t["status"] not in ACTIVE:
        return False, "这张单已经结束了"
    if key and not ((a := agents.get(key)) and a["enabled"]):
        return False, "没有这个在用的岗位助手"
    old = t.get("agent") or ""
    name = agents.name_of(key) or get_settings().bot_name
    if key == old:
        return True, f"#{tid} 本来就是{name}在跟"
    await db.execute("UPDATE tickets SET agent=?, updated_at=? WHERE id=?", (key, tu.now(), tid))
    await log_event(tid, actor, "agent", {"from": old, "to": key, "why": "ask"})
    t = await get(tid)
    await refresh(t)
    if t["status"] != "draft":
        await _agent_takeover(t, old, await actor_name(actor, t["chat_id"]), manual=True)
    return True, f"#{tid} 改由{name}跟进"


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


async def confirm(tid: int, actor: str, announce: bool = True) -> tuple[bool, str]:
    """announce=False（会议待办「全部确认建单」）：不逐张说「交给你了」，由调用方汇总成一句；
    这时返回的第二项是拉人进群的说明（没有就是空字符串）。"""
    t = await get(tid)
    if not t:
        return False, "找不到这张单"
    if t["status"] != "draft":
        return False, f"这张单已经是「{cards.status_label(t)}」了"
    now = tu.now()
    # 带上状态条件：两个人同时点、群聊识别和按钮同时到，只有一个算数（下面的「交给你了」只说一遍）
    if not await db.update("UPDATE tickets SET status='open', confirmed_at=?, updated_at=?, "
                           "reporter_open_id=CASE WHEN reporter_open_id='' THEN ? ELSE reporter_open_id END "
                           "WHERE id=? AND status='draft'", (now, now, person(actor), tid)):
        return False, RACE
    await log_event(tid, actor, "confirm")
    t = await get(tid)
    if not t.get("card_message_id"):  # 会议待办没发过单张卡片，确认时发，回在会议汇总卡下面
        from . import minutes
        await post_card(t, await minutes.card_message_of(tid))
        t = await get(tid)
    await refresh(t)
    if t.get("category") != "改进":
        bg.spawn(learning.check_recurrence(t), f"recur_{tid}")
    hint = ""
    if t.get("due_at") and announce:
        from .worker import _estimate_hint  # 按以往同类问题的用时，看会不会来不及
        hint = await _estimate_hint(t, t["due_at"] - tu.now())
    pulled = await _bring_team(t, actor)  # 待确认时定的负责人、协办人可能不在群里
    proxy = await _proxy_clause(t, [t.get("assignee_open_id") or ""], actor)  # 负责人请假：同时 @ 代理人
    cproxy = await _proxy_clause(t, collaborators_of(t), actor, "协办人")  # 请假的协办人也一样
    if not announce and (proxy or cproxy):
        pulled = "；".join(x for x in (pulled, proxy.strip("（）"), cproxy.strip("（）")) if x)
    if t.get("assignee_open_id"):
        if announce:
            await _say(t, f"{channels.at(t['assignee_open_id'])} #{tid}「{t['title']}」交给你了{proxy}{_collab_clause(t)}"
                          f"{cproxy}，截止 {tu.fmt(t.get('due_at'))}。{hint}" + (f"{pulled}。" if pulled else ""))
    elif announce:
        collab = f"{at_collaborators(t)} 已在协办{cproxy}；" if collaborators_of(t) else ""
        await _say(t, f"#{tid} 已建单，{collab}还没定负责人。谁接手在群里说一声，我来改。" + (f"{pulled}。" if pulled else ""))
    bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")  # 停线、高优先级设备单：按群设置拉抢修群
    from . import consult
    bg.spawn(consult.maybe_auto(tid), f"consult_auto_{tid}")  # 跨领域的高优先级单：按群设置自动会商
    return True, "已建单" if announce else pulled


async def drop(tid: int, actor: str, reason: str = "") -> tuple[bool, str]:
    t = await get(tid)
    if not t or t["status"] not in ("draft", "open"):
        return False, "这张单不能撤了"
    if actor == "bot" and t["status"] != "draft":  # 系统只收起没人确认的草稿；已经确认的单（可能刚被人点了确认）不动
        return False, "已经确认的单不自动撤"
    # 多维表只给管理员开权限，能在表里改的人按管理员算
    if t["status"] == "open" and actor not in SYSTEM_ACTORS \
            and not identity.among(actor, (t["reporter_open_id"], t["assignee_open_id"])) \
            and not await people.is_manager(t["chat_id"], actor):
        return False, "已建的单只有提出人、负责人或群负责人能撤"
    if not await db.update("UPDATE tickets SET status='dropped', updated_at=? WHERE id=? AND status=?",
                           (tu.now(), tid, t["status"])):
        return False, RACE
    await log_event(tid, actor, "drop", {"reason": reason})
    await _after_end(await get(tid), "工单已撤单")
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
    """处理完了。命中本群会签规则的进入会签（signoff.py），谁说的都一样；
    否则提出人自己说的或没有提出人，直接结案；再否则等提出人验收。
    close=True：调用方有验收权限（多维表里直接改成已结案），处理完直接结案，不再请提出人验收（要会签的单除外）。"""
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
        return False, f"这张单已经是「{cards.status_label(t)}」了"
    now = tu.now()
    n = await db.update("UPDATE tickets SET status='resolved', resolved_at=?, remind_state=0, "
                     "confirmed_at=COALESCE(confirmed_at, ?), "
                     "result=CASE WHEN ?!='' THEN ? ELSE result END, cause=CASE WHEN ?!='' THEN ? ELSE cause END, "
                     "assignee_open_id=CASE WHEN assignee_open_id='' AND ?!='' THEN ? ELSE assignee_open_id END, "
                     "updated_at=? WHERE id=? AND status=?",
                     (now, now, result, result, cause, cause, person(actor), person(actor), now, tid, t["status"]))
    if not n:  # 同时有人点了处理完（或撤了单）：会签、请验收只发一次
        return False, RACE
    await log_event(tid, actor, "resolve", {"result": result, "cause": cause})
    t = await get(tid)
    if await signoff.start(t, actor):  # 要会签：通知签字的人，不请提出人验收
        if close:  # 多维表里直接改成已结案：会签绕不过去，同步备注里写明
            return False, f"这张单要会签（{'、'.join(signoff.pending(await get(tid)))}），已改成待会签，签完才结案"
        return True, "已标记处理完，等会签"
    reporter = person(t.get("reporter_open_id") or "")
    ask = await acceptors(t)
    if close or not ask or identity.same(reporter, actor) or (not reporter and await _can_accept(t, actor)):
        return await _close(t, actor)
    await refresh(t)
    ask_result = "" if t.get("result") else "\n处理人顺手在这条下面说一句怎么处理的、原因是什么，我记进经验库。"
    await _say(t, f"{await delegations.mentions(ask, t['chat_id'])} #{tid}「{t['title']}」说已处理完" +
               (f"：{t['result'].rstrip('。.；; ')}" if t.get("result") else "") + "。请在单子上点「验收通过」或「退回重做」。" + ask_result)
    return True, "已标记处理完，等验收"


async def acceptors(t: dict) -> list[str]:
    """等谁验收：提出人；没有提出人的单（设备告警派的）找本群的验收人（本群没设用全厂的），都没有返回空（处理完直接结案）。
    请验收、验收提醒、早间私信、看板协作页都按它找人。"""
    reporter = t.get("reporter_open_id") or ""
    if reporter and reporter not in SYSTEM_ACTORS:
        return [reporter]
    return await roles.holders(t["chat_id"], "验收人")


async def _can_accept(t: dict, actor: str) -> bool:
    """提出人、本群验收人、群负责人；他们请假时，代理人在代理期内也能验收。"""
    if actor == "bitable" or identity.same(actor, t.get("reporter_open_id") or ""):  # 多维表只给管理员开权限
        return True
    for who in [actor, *await delegations.principals(actor, t["chat_id"])]:
        if identity.same(who, t.get("reporter_open_id") or "") or await roles.has(t["chat_id"], who, "验收人") \
                or await people.is_manager(t["chat_id"], who):
            return True
    return False


async def accept(tid: int, actor: str, comment: str = "") -> tuple[bool, str]:
    """验收通过。待会签的单这里就是签字（签掉说话人能签的角色），comment 是签字意见。"""
    t = await get(tid)
    if not t or t["status"] != "resolved":
        return False, "这张单不在待验收"
    if signoff.pending(t):
        if actor in SYSTEM_ACTORS:
            return False, f"这张单要会签（还差 {'、'.join(signoff.pending(t))}），请他们在群里签字"
        return await signoff.sign(tid, actor, comment=comment)
    if not await _can_accept(t, actor):
        return False, "只有提出人、本群验收人或群负责人能验收"
    return await _close(t, actor)


async def _close(t: dict, actor: str) -> tuple[bool, str]:
    now = tu.now()
    # 结案都从待验收走过来（处理完直接结案的也先标了待验收）：带状态条件，连点、两个人同时验收只结一次、只整理一条经验
    if not await db.update("UPDATE tickets SET status='closed', closed_at=?, resolved_at=COALESCE(resolved_at, ?), "
                           "updated_at=? WHERE id=? AND status='resolved'", (now, now, now, t["id"])):
        return False, RACE
    await log_event(t["id"], actor, "close")
    t = await get(t["id"])
    await _after_end(t, "工单已结案")
    await refresh(t, "正在把处理过程整理进经验库……")
    bg.spawn(links.announce_closed(t), f"links_closed_{t['id']}")
    bg.spawn(_archive(t["id"]), f"archive_{t['id']}")  # 整理经验要调模型，不挡着按钮回应
    return True, "已结案"


async def _after_end(t: dict, why: str) -> None:
    """结案、撤单以后：等着的延期审批撤掉，会议待办写进的日程删掉。"""
    from . import approvals, minutes
    try:
        await approvals.drop_for_ticket(t, why)
    except Exception:
        log.exception("#%s 撤延期审批出错", t["id"])
    bg.spawn(minutes.calendar_follow(t["id"]), f"calendar_{t['id']}")


async def _archive(tid: int) -> None:
    t = await get(tid)
    if not t:
        return
    footer = "经验整理失败，处理结果仍保留在工单里"
    e = None
    try:
        e = await knowledge.archive(t)
        if e:
            who = agents.name_of(e.get("agent") or "")  # 知识署名：跟这张单的助手整理的
            footer = (f"{who + '已把' if who else ''}处理过程{'整理' if who else '已存'}进经验库 E-{e['id']}，"
                      f"用时 {tu.duration(e.get('duration_seconds'))}")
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
    """退回重做。待会签的单这里就是「不同意」（会签里的角色才能点）；多维表按管理员算，直接退回，会签作废。"""
    t = await get(tid)
    if not t or t["status"] != "resolved":
        return False, "这张单不在待验收"
    if signoff.pending(t) and actor != "bitable":
        return await signoff.refuse(tid, actor, reason)
    if not await _can_accept(t, actor):
        return False, "只有提出人、本群验收人或群负责人能退回"
    if not await db.update("UPDATE tickets SET status='open', resolved_at=NULL, remind_state=0, signoff='', updated_at=? "
                           "WHERE id=? AND status='resolved' AND signoff=?", (tu.now(), tid, t.get("signoff") or "")):
        return False, RACE
    await log_event(tid, actor, "reject", {"reason": reason})
    name = await actor_name(actor, t["chat_id"])
    await add_note(tid, f"{name} 退回" + (f"：{reason}" if reason else ""), actor)
    t = await get(tid)
    if t.get("assignee_open_id") or collaborators_of(t):  # 请假的改 @ 代理人
        await _say(t, await delegations.mentions([t.get("assignee_open_id") or "", *collaborators_of(t)], t["chat_id"]) +
                   f" #{tid} 验收没通过，请继续处理。")
    return True, "已退回"


async def snooze(tid: int, until: int, actor: str) -> tuple[bool, str]:
    t = await get(tid)
    if not t or t["status"] != "open":
        return False, "只有处理中的单能延后"
    from . import approvals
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
        from . import approvals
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
        from . import minutes
        bg.spawn(minutes.calendar_follow(t["id"]), f"calendar_{t['id']}")
    if "agent" in before:
        await log_event(t["id"], actor, "agent", {"from": moved[1], "to": moved[0], "why": "undo", "event": event_id})
    await refresh(await get(t["id"]))
    return True, "已撤销" + (f"；{held}" if held else "")
