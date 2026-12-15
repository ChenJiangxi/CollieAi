"""看板的协作页：待审批、待会签、代理中，以及每个人手上的活（负责、协办、等他拍板的）。

权限和其他页一样：全局管理员看全部群，群主和群里的负责人、主管、厂长只看自己管的群。
审批按关联的群或申请的群算；所有群的代理（chat_id 为 *）只列请假的人或代理人在这些群里的。
「等谁」和群里 @ 的是同一批人：担任这个角色的人，没人担任时找群负责人代批、代签；请假的写成代理人。
取消代理按 delegations.can_cancel 判断（本人、设的人、群负责人），取消后照 @Collie 取消一样私信两边。
"""

import logging
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import approvals, db, delegations, identity, people, signoff, tickets
from .. import timeutil as tu
from .api import _chats, _in
from .auth import current
from .pages import _me, _names, _page, _stamp, _who

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")
SLOW = approvals.REMIND_AFTER  # 一级审批、会签放了这么久算等太久（和群里提醒的时间一样，4 小时）
SYSTEM = ("bot", "bitable")
MAX_PEOPLE = 60
MAX_ITEMS = 12  # 每个人展开后最多列几条


@router.get("/collab", response_class=HTMLResponse)
async def collab_page(request: Request):
    return await _page(request, "collab.html")


async def _scope(user: dict, chat: str) -> tuple[list[str], dict[str, str], bool]:
    """（要看的群, 群名表, 是不是不限群）。"""
    chats = await _chats(user)
    names = {c["chat_id"]: c["name"] for c in chats}
    if chat and chat not in names:
        raise HTTPException(404, "没有这个群，或者你不管这个群")
    ids = [chat] if chat else list(names)
    return ids, names, user["chats"] is None and not chat


async def _people(names: dict, ids: list[str], chat_id: str, skip=()) -> list[str]:
    """要找的人的名字；请假的写成「李明（代 孙浩）」，代理人在 skip 里（比如审批的发起人）时还写本人。"""
    cover = await delegations.cover(ids, chat_id)
    out = []
    for x in ids:
        d = cover.get(x)
        out.append(f"{_who(names, d)}（代 {_who(names, x)}）" if d and d not in skip else _who(names, x))
    return list(dict.fromkeys(out))


def _ticket_ref(t: dict | None) -> dict | None:
    return {"id": t["id"], "title": t["title"]} if t else None


# ---------- 待审批 ----------

async def _approvals(ids: list[str], names: dict, chat_names: dict, now: int) -> list[dict]:
    rows = await db.fetchall(f"SELECT * FROM approvals WHERE status='pending' AND (chat_id IN ({_in(ids)}) "
                             f"OR post_chat IN ({_in(ids)})) ORDER BY id", [*ids, *ids])
    out = []
    for a in rows:
        i, s = approvals.current(a)
        if s is None:
            continue
        t = await tickets.get(a["ticket_id"]) if a.get("ticket_id") else None
        holders = await approvals.who_for(a["chat_id"], s["role"], t)
        raw = holders or await people.escalation_targets(a["chat_id"], route=False)
        skip = {a["requester"]} if a.get("requester") else set()
        since = s.get("since") or a["created_at"]
        p = approvals.payload_of(a)
        detail = a.get("detail") or ""
        if a["kind"] == approvals.EXTEND and p.get("due_at"):
            detail = f"截止 {tu.fmt(p.get('old_due'))} → {tu.fmt(p['due_at'])}" + (f"。{detail}" if detail else "")
        steps = approvals.steps_of(a)
        out.append({
            "id": a["id"], "code": approvals.code(a["id"]), "kind": a["kind"], "title": a["title"], "detail": detail,
            "chat": chat_names.get(a.get("post_chat") or "") or chat_names.get(a["chat_id"], ""),
            "ticket": _ticket_ref(t), "requester": _who(names, a.get("requester") or ""),
            "step": i + 1, "steps_total": len(steps), "role": s["role"],
            "waiting": await _people(names, raw, a["chat_id"], skip), "stand_in": not holders,
            "steps": [{"role": x["role"], "state": x.get("status") or "pending",
                       "by": _who(names, x.get("by") or ""), "comment": x.get("comment") or ""} for x in steps],
            "since": _stamp(since), "waited": tu.duration(now - since), "slow": now - since >= SLOW, "at": since,
        })
    out.sort(key=lambda x: x["at"])
    return out


# ---------- 待会签 ----------

async def _signoffs(ids: list[str], names: dict, chat_names: dict, now: int) -> list[dict]:
    rows = await db.fetchall(f"SELECT * FROM tickets WHERE chat_id IN ({_in(ids)}) AND status='resolved' "
                             "AND signoff!='' ORDER BY resolved_at", ids)
    out = []
    for t in rows:
        if not signoff.pending(t):
            continue
        steps = []
        for s in signoff.steps_of(t):
            if s.get("status") == "signed":
                steps.append({"role": s["role"], "signed": True, "by": _who(names, s.get("by") or ""),
                              "at": _stamp(s.get("at")), "comment": s.get("comment") or ""})
                continue
            holders = await signoff.who_for(t, s["role"])
            raw = holders or await people.escalation_targets(t["chat_id"], route=False)
            steps.append({"role": s["role"], "signed": False, "waiting": await _people(names, raw, t["chat_id"]),
                          "stand_in": not holders})
        since = t.get("resolved_at") or t["updated_at"]
        out.append({"ticket": _ticket_ref(t), "chat": chat_names.get(t["chat_id"], ""), "priority": t["priority"],
                    "category": t["category"], "assignee": _who(names, t["assignee_open_id"]) or "未定",
                    "steps": steps, "since": _stamp(since), "waited": tu.duration(now - since),
                    "slow": now - since >= SLOW})
    return out


# ---------- 代理中 ----------

def _visible(d: dict, ids: list[str], members: set[str], everything: bool) -> bool:
    if everything:
        return True
    if d["chat_id"] != delegations.GLOBAL:
        return d["chat_id"] in ids
    return d["open_id"] in members or d["delegate"] in members


async def _members(ids: list[str]) -> set[str]:
    rows = await db.fetchall(f"SELECT DISTINCT open_id FROM members WHERE chat_id IN ({_in(ids)})", ids)
    return {r["open_id"] for r in rows}


async def _delegations(user: dict, ids: list[str], members: set[str], everything: bool, names: dict,
                       now: int) -> list[dict]:
    out = []
    for d in await delegations.in_effect():
        if not _visible(d, ids, members, everything):
            continue
        on = d["start_at"] <= now
        mine, collab = [], []
        affected = await delegations._affected(d)
        for t in affected:
            if t["chat_id"] not in ids and not everything:
                continue
            (mine if t["assignee_open_id"] == d["open_id"] else collab).append(_ticket_ref(t))
        acts = 0
        tids = [t["id"] for t in affected]
        if on and tids:  # 代理人在请假的人名下的单上操作了几次
            row = await db.fetchone(f"SELECT COUNT(*) AS n FROM ticket_events WHERE actor=? AND created_at>=? "
                                    f"AND ticket_id IN ({_in(tids)})", [d["delegate"], d["start_at"], *tids])
            acts = (row or {}).get("n") or 0
        out.append({
            "id": d["id"], "who": _who(names, d["open_id"]), "delegate": _who(names, d["delegate"]),
            "span": delegations.span(d), "scope": await delegations.scope_name(d), "reason": d.get("reason") or "",
            "on": on, "start": _stamp(d["start_at"]), "end": _stamp(d["end_at"]),
            "by": _who(names, d.get("created_by") or "") if d.get("created_by") not in (d["open_id"], "") else "本人",
            "tickets": mine, "collab": collab, "acts": acts,
            "can_cancel": await delegations.can_cancel(user["open_id"], d),
        })
    return out


# ---------- 每个人手上的活 ----------

async def _load(ids: list[str], names: dict, chat_names: dict, now: int) -> list[dict]:
    load: dict[str, dict] = defaultdict(lambda: {"own": [], "collab": [], "approve": [], "sign": [], "accept": []})
    rows = await db.fetchall(f"SELECT * FROM tickets WHERE chat_id IN ({_in(ids)}) AND status IN ('open','resolved') "
                             "ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, due_at, id", ids)
    # 现在谁在请假、谁在替谁（不分群：有一个群在请假就标出来）。都按人算（identity.py）
    away: dict[str, list[str]] = defaultdict(list)
    acting: dict[str, list[str]] = defaultdict(list)
    for d in await delegations.in_effect():
        if d["start_at"] <= now:
            away[identity.key(d["open_id"])].append(d["delegate"])
            acting[identity.key(d["delegate"])].append(d["open_id"])
    for t in rows:
        ref = {"id": t["id"], "title": t["title"], "chat": chat_names.get(t["chat_id"], "")}
        if t["status"] == "open":
            late = bool(t["due_at"]) and t["due_at"] < now
            note = (f"截止 {tu.fmt(t['due_at'])}" + ("，已超时" if late else "")) if t["due_at"] else "没定截止"
            if t["assignee_open_id"]:
                load[t["assignee_open_id"]]["own"].append({**ref, "note": note, "late": late})
            for c in tickets.collaborators_of(t):
                who = _who(names, t["assignee_open_id"]) or "未定"
                load[c]["collab"].append({**ref, "note": f"负责人 {who}，{note}", "late": late})
            continue
        waited = f"处理完 {tu.duration(now - (t['resolved_at'] or now))}"
        if signoff.pending(t):  # 请假的人的会签算到代理人头上
            for oid, rs in (await signoff.waiting_on(t)).items():
                load[oid]["sign"].append({**ref, "note": f"{'、'.join(rs)}签字，{waited}",
                                          "late": now - (t["resolved_at"] or now) >= SLOW})
        elif ask := await tickets.acceptors(t):  # 提出人；没有提出人的单是验收人
            # 验收的人都没请假就不用逐个查代理（以前每张等验收的单查一遍）
            routed = await delegations.route(ask, t["chat_id"]) if any(identity.key(x) in away for x in ask) \
                else list(dict.fromkeys(x for x in ask if x))
            for oid in routed:
                load[oid]["accept"].append({**ref, "note": f"等验收，{waited}",
                                            "late": now - (t["resolved_at"] or now) >= SLOW})
    for oid, items in (await approvals.waiting_on()).items():
        for a, role in items:
            if a["chat_id"] not in ids and (a.get("post_chat") or "") not in ids:
                continue
            _, s = approvals.current(a)
            since = (s or {}).get("since") or a["created_at"]
            load[oid]["approve"].append({"code": approvals.code(a["id"]), "id": a.get("ticket_id") or 0,
                                         "title": f"{a['kind']}：{a['title']}",
                                         "chat": chat_names.get(a.get("post_chat") or "") or chat_names.get(a["chat_id"], ""),
                                         "note": f"{role}审批，等了 {tu.duration(now - since)}",
                                         "late": now - since >= SLOW})

    # 同一个人在几个平台上的活合在一起
    merged: dict[str, dict] = {}
    first: dict[str, str] = {}
    for oid, L in load.items():
        if not oid or oid in SYSTEM:
            continue
        k = identity.key(oid)
        first.setdefault(k, oid)
        M = merged.setdefault(k, {"own": [], "collab": [], "approve": [], "sign": [], "accept": []})
        for kind, lst in L.items():
            M[kind] += lst

    out = []
    for k, L in merged.items():
        oid = first[k]
        decide = len(L["approve"]) + len(L["sign"]) + len(L["accept"])
        kinds = [("负责", "own"), ("协办", "collab"), ("审批", "approve"), ("会签", "sign"), ("验收", "accept")]
        items = [{"kind": label, **x} for label, k in kinds for x in L[k]]
        out.append({
            "open_id": oid, "name": _who(names, oid), "own": len(L["own"]),
            "overdue": sum(1 for x in L["own"] if x["late"]), "collab": len(L["collab"]),
            "approve": len(L["approve"]), "sign": len(L["sign"]), "accept": len(L["accept"]), "decide": decide,
            "late": sum(1 for x in items if x["late"]),
            "away": "、".join(dict.fromkeys(_who(names, x) for x in away.get(k, []))),
            "acting": "、".join(dict.fromkeys(_who(names, x) for x in acting.get(k, []))),
            "items": items[:MAX_ITEMS], "more": max(0, len(items) - MAX_ITEMS),
        })
    out.sort(key=lambda x: (-(x["own"] + x["collab"] + x["decide"]), -x["late"], x["name"]))
    return out[:MAX_PEOPLE]


@router.get("/api/collab")
async def collab(chat: str = "", user: dict = Depends(current)) -> dict:
    ids, chat_names, everything = await _scope(user, chat)
    names = await _names()
    now = tu.now()
    members = await _members(ids)
    return {
        "user": _me(user), "chat": chat,
        "chats": [{"chat_id": k, "name": v} for k, v in chat_names.items()],
        "approvals": await _approvals(ids, names, chat_names, now),
        "signoffs": await _signoffs(ids, names, chat_names, now),
        "delegations": await _delegations(user, ids, members, everything, names, now),
        "people": await _load(ids, names, chat_names, now),
        "slow": tu.duration(SLOW),
    }


@router.post("/api/delegations/{did}/cancel")
async def cancel_delegation(did: int, user: dict = Depends(current)) -> dict:
    d = await db.fetchone("SELECT * FROM delegations WHERE id=?", (did,))
    ids, _, everything = await _scope(user, "")
    if not d or not _visible(d, ids, await _members(ids), everything):
        raise HTTPException(404, "没有这条代理，或者它不在你管的群里")
    if d["cancelled_at"] or d["end_at"] <= tu.now():
        raise HTTPException(400, "这条代理已经结束了")
    if not await delegations.can_cancel(user["open_id"], d):
        raise HTTPException(403, "只有请假的本人、设代理的人或群负责人能取消")
    if not await delegations.cancel(d, user["open_id"]):
        raise HTTPException(400, "这条代理已经结束了")
    log.info("看板上取消了代理 %s（%s 取消的）", did, user.get("name") or user["open_id"])
    return {"ok": True, "message": f"已取消，{_who(await _names(), d['open_id'])}的单子交回本人，提醒和审批不再找代理人"}
