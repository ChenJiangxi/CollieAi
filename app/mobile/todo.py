"""手机工作台 · 我的待办和操作。

GET  /m/api/todo                    待我处理（负责的）、我代理的、我协办的、待我验收、待我会签、待我审批、我在跟学
GET  /m/api/reported?done=0|1       我提的：进行中 / 已结束
GET  /m/api/tickets/{tid}/people    转交时能选的人：这张单所在群的成员
POST /m/api/tickets/{tid}/act       {action, ...}：处理完了、记进展、延后、转交、验收通过、退回、签字、不同意、确认建单、不建（撤单）
POST /m/api/approvals/{aid}/act     {action: ok|no, comment, step}：同意、驳回

找人和早间私信（digest.py）、看板协作页是同一套：负责、协办、跟学看工单上的人；验收按 tickets.acceptors，
会签按 signoff.waiting_on，审批按 approvals.waiting_on，请假的人的事算到代理人头上（delegations.route）。
都按人算（identity.aliases）：一个人在几个平台的账号上的事合在一起。

操作一律调现有的业务函数（tickets.resolve / add_note / snooze / update / accept / reject / confirm / drop、
signoff.sign / refuse、approvals.decide），谁能验收、签字、审批、撤单在这些函数里判断。先查一遍这张单他看不看得到：
和私聊里让 Collie 办一样的范围（assistant.context.Ctx.sees_ticket：他在的群的单，派给他、他协办、他提的单），
再加上他代理负责人的单；只因为等他验收、会签、审批才看得到的单（全厂的验收人、会签角色、审批人、代理人不一定在那个群里）
只能验收、退回、签字、不同意（详情看得到，见 detail.py）。看不到、不让做的一律回「没有这张单」。
操作人用他在这张单所在平台上的账号（identity.local_id），群里的 @、卡片上的名字才对。
"""

import logging
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import approvals, cards, channels, db, delegations, identity, people, signoff, tickets
from .. import timeutil as tu
from ..assistant.context import Ctx
from . import current

log = logging.getLogger(__name__)
router = APIRouter(prefix="/m")

LIMIT = 50  # 每一段最多列几条
SCAN = 500  # 待验收、待会签的单最多看多少张（按处理完的先后）
BY_DUE = "CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, due_at, id"  # 有截止的按截止先后，没截止的排后面


def _marks(ids) -> str:
    return ",".join("?" * len(ids))


def _like(col: str, ids: list[str]) -> tuple[str, list[str]]:
    """JSON 数组列（协办人、跟学）里有没有这些账号：先用 LIKE 粗筛，取出来再逐张核对。"""
    return "(" + " OR ".join([f"{col} LIKE ?"] * len(ids)) + ")", [f'%"{x}"%' for x in ids]


def _clean(text: str, limit: int) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


async def _chat_names() -> dict[str, str]:
    return {r["chat_id"]: r["name"] or "" for r in await db.fetchall("SELECT chat_id, name FROM chats")}


async def _ticket(t: dict, chats: dict[str, str], actions: list[str], **extra) -> dict:
    """列表里的一张单：页面照 actions 画按钮（服务端照样再查权限）。"""
    chat = t["chat_id"]
    now = tu.now()
    due = t.get("due_at") or 0
    late = t["status"] == "open" and due and due < now
    out = {"kind": "ticket", "id": t["id"], "code": f"#{t['id']}", "title": t["title"],
           "chat": chats.get(chat) or "私聊", "platform": channels.label_of(chat),
           "status": cards.status_label(t), "state": "signing" if signoff.pending(t) else t["status"],
           "priority": t.get("priority") or "", "due": tu.fmt(due) if due else "",
           "late": f"超时 {tu.duration(now - due)}" if late else "",
           "assignee": await people.name_of(t["assignee_open_id"], chat) if t.get("assignee_open_id") else "",
           "result": t.get("result") or "", "actions": actions, **extra}
    if "snooze" in actions:  # 延后的两个快捷选项，按服务器的时间算（演示里时间可能快进过）
        out["snooze"] = {"1h": tu.fmt(max(now, due) + 3600), "morning": tu.fmt(tu.next_morning(9))}
    return out


async def _principals(uid: str) -> list[str]:
    """现在有代理的人（不含他自己）的全部账号：缩小「我代理的」「等我验收」要看的范围，逐张再按 delegate_of 核对。"""
    now = tu.now()
    rows = await db.fetchall("SELECT DISTINCT open_id FROM delegations WHERE cancelled_at=0 AND start_at<=? AND end_at>?",
                             (now, now))
    return list(dict.fromkeys(a for r in rows if not identity.same(r["open_id"], uid)
                              for a in identity.aliases(r["open_id"])))


async def _acceptor(uid: str, t: dict) -> bool:
    """等他验收（提出人、没有提出人时本群的验收人；请假的算代理人），和早间私信一样。"""
    ask = await tickets.acceptors(t)
    return bool(ask) and identity.among(uid, await delegations.route(ask, t["chat_id"]))


async def _sign_roles(uid: str, t: dict) -> list[str]:
    """待会签的单上等他签的角色。"""
    out: list[str] = []
    for oid, rs in (await signoff.waiting_on(t)).items():
        if identity.same(oid, uid):
            out += [r for r in rs if r not in out]
    return out


async def _ctx(uid: str) -> Ctx:
    """和私聊 Collie 一样的可见范围。私聊的「所在群」是空串，去掉：群号为空的单不能因此谁都看得到。"""
    ctx = await Ctx("", "p2p", uid, {}).load()
    if ctx.visible is not None:
        ctx.visible = [c for c in ctx.visible if c]
    return ctx


FULL, DECIDE = "full", "decide"
DECIDE_ACTS = ("accept", "reject", "sign", "sign_no")  # 只是等他验收、会签的单：只能办这几样


async def _access(uid: str, t: dict) -> str:
    """他对这张单能做什么：FULL 看得到、能办（私聊 Collie 的范围，或者他在代理负责人）；
    DECIDE 只因为等他验收、会签、审批才看得到（全厂的验收人、会签角色、审批人、提出人的代理人可能不在那个群），
    只能验收、退回、签字、不同意（审批走 /approvals/{aid}/act，在那边另查），详情里看得到这张单（审批前要看清楚）；
    空串是看不到。"""
    if await (await _ctx(uid)).sees_ticket(t):
        return FULL
    if t.get("assignee_open_id") and identity.same(await delegations.delegate_of(t["assignee_open_id"], t["chat_id"]), uid):
        return FULL
    if t["status"] == "resolved":
        waiting = bool(await _sign_roles(uid, t)) if signoff.pending(t) else await _acceptor(uid, t)
        if waiting:
            return DECIDE
    for a in await db.fetchall("SELECT * FROM approvals WHERE ticket_id=? AND status='pending' ORDER BY id", (t["id"],)):
        _, s = approvals.current(a)
        if s and await approvals.can_approve(a, identity.local_id(uid, a["chat_id"]), s["role"], t):
            return DECIDE
    return ""


@router.get("/api/todo")
async def todo(request: Request) -> dict:
    user = await current(request)
    uid = user["uid"]
    ids = identity.aliases(uid)
    chats = await _chat_names()
    seen: set[int] = set()

    def fresh(rows: list[dict]) -> list[dict]:
        out = [t for t in rows if t["id"] not in seen][:LIMIT]
        seen.update(t["id"] for t in out)
        return out

    mine = fresh(await db.fetchall(f"SELECT * FROM tickets WHERE status='open' AND assignee_open_id IN ({_marks(ids)}) "
                                   f"ORDER BY {BY_DUE} LIMIT {LIMIT}", ids))
    owners = await _principals(uid)
    proxied: list[dict] = []
    if owners:
        for t in await db.fetchall(f"SELECT * FROM tickets WHERE status='open' AND assignee_open_id IN ({_marks(owners)}) "
                                   f"ORDER BY {BY_DUE} LIMIT {SCAN}", owners):
            if identity.same(await delegations.delegate_of(t["assignee_open_id"], t["chat_id"]), uid):
                proxied.append(t)
    proxied = fresh(proxied)
    like, lp = _like("collaborators", ids)
    collab = fresh([t for t in await db.fetchall(f"SELECT * FROM tickets WHERE status='open' AND {like} "
                                                 f"ORDER BY {BY_DUE} LIMIT {SCAN}", lp)
                    if identity.among(uid, tickets.collaborators_of(t))])

    # 处理完的单：要会签的看等不等他签；其余看提出人（没有提出人的看验收人）是不是他、是不是他代理的人。
    # 各取最近处理完的 SCAN 张（积压很多时不会把新的漏掉），列出来时等得久的在前
    sign = []
    for t in await db.fetchall(f"SELECT * FROM tickets WHERE status='resolved' AND signoff!='' "
                               f"ORDER BY resolved_at DESC, id DESC LIMIT {SCAN}"):
        if signoff.pending(t) and (rs := await _sign_roles(uid, t)):
            sign.append((t, rs))
    who = [*ids, *owners, *identity.SYSTEM]
    accept = [t for t in await db.fetchall(
        f"SELECT * FROM tickets WHERE status='resolved' AND (signoff='' OR signoff IS NULL) AND reporter_open_id IN "
        f"({_marks(who)}) ORDER BY resolved_at DESC, id DESC LIMIT {SCAN}", who) if await _acceptor(uid, t)]
    sign, accept = sign[::-1][:LIMIT], accept[::-1][:LIMIT]

    waiting: dict[int, tuple[dict, str]] = {}
    for oid, pairs in (await approvals.waiting_on()).items():
        if identity.same(oid, uid):
            for a, role in pairs:
                waiting.setdefault(a["id"], (a, role))

    like, lp = _like("followers", ids)
    ctx = await _ctx(uid)  # 跟学名单不随退群去掉：退了群的不再列那个群的单
    follow = fresh([t for t in await db.fetchall(f"SELECT * FROM tickets WHERE status='open' AND {like} "
                                                 f"ORDER BY {BY_DUE} LIMIT {SCAN}", lp)
                    if identity.among(uid, db.json_list(t.get("followers"))) and await ctx.sees_ticket(t)])

    async def owner_of(t: dict) -> dict:
        return {"for": await people.name_of(t["assignee_open_id"], t["chat_id"])}

    sections = [
        {"key": "mine", "title": "待我处理",
         "items": [await _ticket(t, chats, ["resolve", "note", "snooze", "transfer"]) for t in mine]},
        {"key": "proxy", "title": "我代理的",
         "items": [await _ticket(t, chats, ["resolve", "note", "snooze", "transfer"], **await owner_of(t)) for t in proxied]},
        {"key": "collab", "title": "我协办的", "items": [await _ticket(t, chats, ["resolve", "note"]) for t in collab]},
        {"key": "accept", "title": "待我验收", "items": [
            await _ticket(t, chats, ["accept", "reject"], waited=tu.duration(tu.now() - (t["resolved_at"] or tu.now())))
            for t in accept]},
        {"key": "sign", "title": "待我会签", "items": [
            await _ticket(t, chats, ["sign", "sign_no"], roles=rs, waited=tu.duration(tu.now() - (t["resolved_at"] or tu.now())))
            for t, rs in sign]},
        {"key": "approve", "title": "待我审批",
         "items": [await _approval(a, role, chats) for a, role in list(waiting.values())[:LIMIT]]},
        {"key": "follow", "title": "我在跟学", "items": [await _ticket(t, chats, []) for t in follow]},
    ]
    return {"leave": await delegations.leave_line(uid), "now": tu.local().strftime("%Y-%m-%dT%H:%M"),
            "count": sum(len(s["items"]) for s in sections if s["key"] != "follow"), "sections": sections}


async def _approval(a: dict, role: str, chats: dict[str, str]) -> dict:
    i, s = approvals.current(a)
    chat = a["chat_id"]
    done = []
    for x in approvals.steps_of(a):
        if x.get("status") == "approved":
            done.append(f"{x['role']} {await people.name_of(x.get('by') or '', chat)}" + (f"（{x['as']}）" if x.get("as") else ""))
    p = approvals.payload_of(a)
    change = f"截止 {tu.fmt(p.get('old_due'))} → {tu.fmt(p['due_at'])}" if p.get("due_at") else ""
    return {"kind": "approval", "id": a["id"], "code": approvals.code(a["id"]), "type": a["kind"], "title": a["title"],
            "detail": a.get("detail") or "", "change": change, "chat": chats.get(chat) or "私聊",
            "platform": channels.label_of(chat), "role": role, "step": i,
            "requester": await people.name_of(a["requester"], chat) if a.get("requester") else "",
            "ticket": f"#{a['ticket_id']}" if a.get("ticket_id") else "", "done": done,
            "waited": tu.duration(tu.now() - ((s or {}).get("since") or a["created_at"])), "actions": ["ap_ok", "ap_no"]}


@router.get("/api/reported")
async def reported(request: Request, done: int = 0) -> dict:
    user = await current(request)
    uid = user["uid"]
    ids = identity.aliases(uid)
    if done:
        cond, order = "status IN ('closed','dropped')", "COALESCE(closed_at, updated_at) DESC, id DESC"
    else:
        cond, order = "status IN ('draft','open','resolved')", "id DESC"
    rows = await db.fetchall(f"SELECT * FROM tickets WHERE reporter_open_id IN ({_marks(ids)}) AND {cond} "
                             f"ORDER BY {order} LIMIT {LIMIT}", ids)
    chats = await _chat_names()
    items = []
    for t in rows:
        acts: list[str] = []
        extra: dict = {}
        if t["status"] == "draft":
            acts = ["confirm", "drop"]
        elif t["status"] == "open":
            acts = ["drop"]
        elif t["status"] == "resolved":
            if signoff.pending(t):
                extra["roles_left"] = signoff.pending(t)
            else:  # 提出人自己随时能验收（请假时待办里算到代理人那里，这里照样能点）
                acts = ["accept", "reject"]
        else:
            extra["ended"] = tu.fmt(t.get("closed_at") or t.get("updated_at"))
        items.append(await _ticket(t, chats, acts, **extra))
    return {"now": tu.local().strftime("%Y-%m-%dT%H:%M"), "items": items}


async def _visible(uid: str, tid: int, action: str = "") -> dict:
    """看得到才给；只因为等他验收、会签才看得到的，只能做 DECIDE_ACTS 里的事。不存在和不让做一样回 404。"""
    t = await tickets.get(tid)
    level = await _access(uid, t) if t else ""
    if level != FULL and not (level == DECIDE and action in DECIDE_ACTS):
        if action in DECIDE_ACTS:  # 多半是列表旧了：别人刚验收、签完或退回了（不说是哪种，看不到的人也是这句）
            raise HTTPException(404, "这张单现在不等你验收或签字了（可能刚被别人办了），或者你看不到它")
        raise HTTPException(404, "没有这张单，或者它不在你所在的群里")
    return t


@router.get("/api/tickets/{tid}/people")
async def candidates(tid: int, request: Request) -> dict:
    """转交给谁：这张单所在群的成员（退了群的不算），去掉现在的负责人。"""
    user = await current(request)
    t = await _visible(user["uid"], tid)
    owner = t.get("assignee_open_id") or ""
    rows = await people.members(t["chat_id"])
    return {"people": [{"id": r["open_id"], "name": r["name"], "me": identity.same(r["open_id"], user["uid"])}
                       for r in rows if r["name"] and r["open_id"] not in identity.SYSTEM
                       and not identity.same(r["open_id"], owner)]}


class TicketAct(BaseModel):
    action: str
    text: str = ""  # 处理结果、进展、验收或签字意见、退回或不同意的原因、转交说明
    cause: str = ""  # 处理完了：原因（选填）
    preset: str = ""  # 延后：1h（一小时）/ morning（明早 9 点）；空就用 until
    until: str = ""  # 延后到 YYYY-MM-DD HH:MM（或 datetime-local 的 YYYY-MM-DDTHH:MM），服务器所在时区
    to: str = ""  # 转交给谁：这个群里成员的账号
    keep: bool = False  # 转交后原负责人继续协办（自己转出去的单：「我继续协办」）
    role: str = ""  # 签哪个角色；空就签掉他能签的全部


def _out(ok: bool, msg: str) -> dict:
    return {"ok": ok, "msg": msg}


@router.post("/api/tickets/{tid}/act")
async def ticket_act(tid: int, body: TicketAct, request: Request) -> dict:
    user = await current(request)
    uid = user["uid"]
    a = body.action
    t = await _visible(uid, tid, a)
    actor = identity.local_id(uid, t["chat_id"])
    if a == "resolve":
        ok, msg = await tickets.resolve(tid, actor, _clean(body.text, 500), _clean(body.cause, 200))
    elif a == "note":
        text = _clean(body.text, 200)
        if not text:
            return _out(False, "写一句进展")
        if t["status"] not in tickets.ACTIVE:
            return _out(False, f"这张单已经是「{cards.status_label(t)}」了，不用再记进展")
        await tickets.add_note(tid, text, actor)
        ok, msg = True, "已记下"
    elif a == "snooze":
        now = tu.now()
        if body.preset == "1h":  # 和卡片上的按钮一样：从截止和现在里晚的那个往后推
            until = max(now, t.get("due_at") or 0) + 3600
        elif body.preset == "morning":
            until = tu.next_morning(9)
        else:
            until = tu.parse(body.until) or 0
            if not until:
                return _out(False, "选一个时间")
            if until <= now:
                return _out(False, "要延到现在以后的时间")
        ok, msg = await tickets.snooze(tid, until, actor)
    elif a == "transfer":
        ok, msg = await _transfer(t, actor, body)
    elif a == "accept":
        comment = _clean(body.text, 200)
        if comment and t["status"] == "resolved" and not signoff.pending(t) and await tickets._can_accept(t, actor):
            # 普通验收不带意见（会签时意见记在签字上）：有意见就先记一条进展，验收不成也只是一条意见
            await tickets.add_note(tid, f"{await people.name_of(actor, t['chat_id'])} 验收意见：{comment}", actor)
        ok, msg = await tickets.accept(tid, actor, comment)
    elif a == "reject":  # 待会签的单这里就是「不同意」
        ok, msg = await tickets.reject(tid, actor, _clean(body.text, 200))
    elif a == "sign":
        ok, msg = await signoff.sign(tid, actor, _clean(body.role, 20), _clean(body.text, 200))
    elif a == "sign_no":
        ok, msg = await signoff.refuse(tid, actor, _clean(body.text, 200))
    elif a == "confirm":
        ok, msg = await tickets.confirm(tid, actor)
    elif a == "drop":
        ok, msg = await tickets.drop(tid, actor, _clean(body.text, 200))
    else:
        raise HTTPException(400, "不认识的操作")
    return _out(ok, msg)


async def _transfer(t: dict, actor: str, body: TicketAct) -> tuple[bool, str]:
    """转交：和私聊 @Collie「转给某某」一样（assistant 的 transfer_ticket），只能转给这个群里的人。"""
    tid = t["id"]
    if t["status"] not in tickets.ACTIVE:
        return False, f"这张单已经是「{cards.status_label(t)}」了，不能转"
    if not any(r["open_id"] == body.to for r in await people.members(t["chat_id"])):
        return False, "只能转给这个群里的人"
    old = t.get("assignee_open_id") or ""
    if identity.same(body.to, old):
        return False, "本来就是他负责"
    note = _clean(body.text, 120)
    quote = f"{await people.name_of(actor, t['chat_id'])}：{note}" if note else ""
    eid = await tickets.update(tid, {"assignee_open_id": body.to}, actor, reason="在手机工作台上转交", notify=True, quote=quote)
    if not eid:
        return False, "没改成，单子可能刚结束"
    msg = f"已转给 {await people.name_of(body.to, t['chat_id'])}"
    if t["status"] == "draft":
        msg += "，单子还在待确认，确认建单时会通知他"
    if body.keep and old:  # 页面上只在自己负责的单上给这个选项（「我继续协办」）；别人照协办的权限判断
        ok, said = await tickets.set_collaborators(tid, [old], [], actor, quote=quote, notify=False)
        if ok:
            msg += "；原负责人继续协办"
        elif said:
            msg += f"；{said}"
    return True, msg


class ApprovalAct(BaseModel):
    action: str  # ok / no
    comment: str = ""
    step: int | None = None  # 页面上看到的是第几级：这一级已经批过了就不算数（和卡片按钮一样）


@router.post("/api/approvals/{aid}/act")
async def approval_act(aid: int, body: ApprovalAct, request: Request) -> dict:
    user = await current(request)
    uid = user["uid"]
    if body.action not in ("ok", "no"):
        raise HTTPException(400, "不认识的操作")
    a = await approvals.get(aid)
    if not a:
        raise HTTPException(404, "没有这条审批，或者现在不归你批")
    actor = identity.local_id(uid, a["chat_id"])
    _, s = approvals.current(a)
    # 能批这一级的人（含代理、没人担任时代批的管理者），或者发起人、各级审批人（列表旧了、刚被别人批掉时要告诉他结果）；
    # 别人只说没有，不把审批状态、等谁告诉他（approvals.decide 的提示里有）
    related = [a.get("requester") or "", *(x for st in approvals.steps_of(a) for x in [*(st.get("who") or []), st.get("by") or ""])]
    if not identity.among(uid, related) and not (s and await approvals.can_approve(a, actor, s["role"], await approvals._ticket(a))):
        raise HTTPException(404, "没有这条审批，或者现在不归你批")
    ok, msg = await approvals.decide(aid, actor, body.action == "ok", _clean(body.comment, 200), body.step)
    return _out(ok, msg)
