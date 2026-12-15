"""看板的人员页：按人（identity.py）看每个人在各平台的账号、在哪些群、担任什么角色、手上的活、擅长什么。

- 看得到谁：全局管理员看所有登记过的人；群主和群负责人看自己管的群里的人（他在别的平台的账号也列出来）。
- 合并、拆开只有全局管理员能做：合并后两个人的单、角色、权限都按一个人算；拆出来的账号单独算一个人，
  以后不再按手机号邮箱自动并回去（绑定码、再合并仍可以）。
- 「可能是同一个人」：名字一样、但账号在不同平台上的两个人（同一个平台上的同名多半是两个人，不提示）。
"""

import logging
import re
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .. import channels, db, delegations, identity, people, tickets
from .. import timeutil as tu
from ..cards import span
from .api import _chats, _in, _median
from .auth import current
from .pages import _me, _page

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")
MAX_PEOPLE = 300
DAYS = 90


@router.get("/people", response_class=HTMLResponse)
async def people_page(request: Request):
    return await _page(request, "people.html")


def _norm(name: str) -> str:
    return re.sub(r"[\s·\-_（）()]+", "", name or "").lower()


@router.get("/api/persons")
async def persons(chat: str = "", q: str = "", user: dict = Depends(current)) -> dict:
    chats = await _chats(user)
    chat_names = {c["chat_id"]: c["name"] for c in chats}
    if chat and chat not in chat_names:
        raise HTTPException(404, "没有这个群，或者你不管这个群")
    ids = [chat] if chat else list(chat_names)
    everyone = user["chats"] is None and not chat
    now = tu.now()

    members = await db.fetchall(f"SELECT chat_id, open_id, name FROM members WHERE chat_id IN ({_in(ids)})", ids)
    rows = await db.fetchall("SELECT * FROM identities")
    acct = {r["user_id"]: r for r in rows}
    pnames = {r["id"]: r["name"] for r in await db.fetchall("SELECT id, name FROM persons")}

    # 要列的人：范围内群里的成员；看全部时再加上登记过、但不在任何群里的（比如私聊绑定的账号）
    seen = [m["open_id"] for m in members] + ([r["user_id"] for r in rows] if everyone else [])
    groups = identity.group(x for x in seen if x not in identity.SYSTEM)
    in_chats: dict[str, set] = defaultdict(set)
    member_name: dict[str, str] = {}
    for m in members:
        in_chats[identity.key(m["open_id"])].add(m["chat_id"])
        if m["name"]:
            member_name[m["open_id"]] = m["name"]

    # 角色（本群和全厂的）
    role_rows = await db.fetchall(f"SELECT chat_id, role, open_id FROM roles WHERE chat_id IN ({_in(ids)}) OR chat_id='*' "
                                  "ORDER BY created_at", ids)
    roles_of: dict[str, list[str]] = defaultdict(list)
    for r in role_rows:
        where = "全厂" if r["chat_id"] == "*" else chat_names.get(r["chat_id"], "")
        label = f"{r['role']}（{where}）"
        k = identity.key(r["open_id"])
        if label not in roles_of[k]:
            roles_of[k].append(label)

    # 手上的活、最近结案、擅长的设备件号
    load: dict[str, dict] = defaultdict(lambda: {"own": 0, "overdue": 0, "collab": 0})
    for t in await db.fetchall(f"SELECT assignee_open_id, due_at, collaborators FROM tickets WHERE chat_id IN ({_in(ids)}) "
                               "AND status='open'", ids):
        if t["assignee_open_id"]:
            L = load[identity.key(t["assignee_open_id"])]
            L["own"] += 1
            L["overdue"] += 1 if t["due_at"] and t["due_at"] < now else 0
        for c in tickets.collaborators_of(t):
            load[identity.key(c)]["collab"] += 1
    done: dict[str, list[dict]] = defaultdict(list)
    for t in await db.fetchall(f"SELECT assignee_open_id, equipment, part, created_at, confirmed_at, resolved_at, closed_at "
                               f"FROM tickets WHERE chat_id IN ({_in(ids)}) AND status='closed' "
                               "AND assignee_open_id!='' AND closed_at>?", [*ids, now - DAYS * 86400]):
        done[identity.key(t["assignee_open_id"])].append(t)

    away: dict[str, str] = {}
    for d in await delegations.in_effect():
        if d["start_at"] <= now:
            away.setdefault(identity.key(d["open_id"]), d["delegate"])

    out = []
    for k, accts in groups.items():
        all_ids = identity.aliases(accts[0])
        pid = identity.person_id(accts[0])
        names = [acct[x]["name"] for x in all_ids if x in acct and acct[x]["name"]] + \
                [member_name[x] for x in all_ids if x in member_name]
        name = (pnames.get(pid) if pid else "") or (names[0] if names else "某同事")
        if q and not any(q in n for n in [name, *names]):
            continue
        areas: dict[str, int] = defaultdict(int)
        for t in done.get(k, []):
            for f in ("equipment", "part"):
                if t[f]:
                    areas[t[f]] += 1
        L = load.get(k) or {"own": 0, "overdue": 0, "collab": 0}
        out.append({
            "key": k, "pid": pid, "id": identity.canonical(accts[0]), "name": name,
            "accounts": [{"user_id": x, "label": channels.label_of(x), "platform": channels.platform_of(x),
                          "name": (acct.get(x) or {}).get("name") or member_name.get(x, ""),
                          "mobile": bool((acct.get(x) or {}).get("mobile_hash")),
                          "email": bool((acct.get(x) or {}).get("email_hash")),
                          "how": identity.HOW.get((acct.get(x) or {}).get("linked_by") or "", ""),
                          "at": tu.fmt((acct.get(x) or {}).get("linked_at")) if (acct.get(x) or {}).get("linked_at") else ""}
                         for x in all_ids],
            "chats": sorted(chat_names[c] for c in in_chats.get(k, ()) if c in chat_names),
            "roles": roles_of.get(k, []),
            "own": L["own"], "overdue": L["overdue"], "collab": L["collab"],
            "closed": len(done.get(k, [])), "median": tu.duration(_median([span(t) for t in done.get(k, [])])),
            "areas": [a for a, _ in sorted(areas.items(), key=lambda x: -x[1])[:3]],
            "away": await people.name_of(away[k]) if k in away else "",
        })
    out.sort(key=lambda p: (-(p["own"] + p["collab"]), -p["closed"], p["name"]))

    # 可能是同一个人：名字一样、账号在不同平台上（各自只算一个平台集合，有重叠就不提示）
    by_name: dict[str, list[dict]] = defaultdict(list)
    for p in out:
        by_name[_norm(p["name"])].append(p)
    suggest = []
    for n, ps in by_name.items():
        if not n or len(ps) < 2:
            continue
        for i, a in enumerate(ps):
            for b in ps[i + 1:]:
                pa, pb = {x["platform"] for x in a["accounts"]}, {x["platform"] for x in b["accounts"]}
                if not pa & pb:
                    suggest.append({"name": a["name"], "a": a["id"], "b": b["id"],
                                    "labels": ["、".join(sorted(channels.label_of(x) for x in pa)),
                                               "、".join(sorted(channels.label_of(x) for x in pb))]})
    return {
        "user": _me(user), "chat": chat, "can_merge": user["role"] == "admin", "days": DAYS,
        "chats": [{"chat_id": c["chat_id"], "name": c["name"], "platform": channels.label_of(c["chat_id"])} for c in chats],
        "persons": out[:MAX_PEOPLE], "more": max(0, len(out) - MAX_PEOPLE), "suggest": suggest[:20],
        "multi": sum(1 for p in out if len(p["accounts"]) > 1),
    }


class Merge(BaseModel):
    keep: str  # 保留谁的名字：他的一个账号
    drop: str


class Split(BaseModel):
    user_id: str


def _admin(user: dict) -> None:
    if user["role"] != "admin":
        raise HTTPException(403, "合并、拆开身份会改变一个人能看的群和权限，只有全局管理员能做")


@router.post("/api/persons/merge")
async def merge(body: Merge, user: dict = Depends(current)) -> dict:
    _admin(user)
    known = {r["user_id"] for r in await db.fetchall("SELECT user_id FROM identities WHERE user_id IN (?, ?)",
                                                     (body.keep, body.drop))}
    known |= {r["open_id"] for r in await db.fetchall("SELECT DISTINCT open_id FROM members WHERE open_id IN (?, ?)",
                                                      (body.keep, body.drop))}
    if body.keep not in known or body.drop not in known:
        raise HTTPException(404, "没有这个人")
    if identity.same(body.keep, body.drop):
        raise HTTPException(400, "这两个已经是同一个人了")
    keep, drop = await identity.observe(body.keep), await identity.observe(body.drop)
    await identity.merge(keep, drop, user["open_id"])
    name = await identity.name_of_person(keep)
    log.info("看板上合并了身份：%s ← %s（%s 操作）", body.keep, body.drop, user.get("name") or user["open_id"])
    labels = "、".join(channels.label_of(x) for x in identity.aliases(body.keep))
    return {"ok": True, "message": f"已合并：{name}的{labels}账号算同一个人"}


@router.post("/api/persons/split")
async def split(body: Split, user: dict = Depends(current)) -> dict:
    _admin(user)
    if len(identity.aliases(body.user_id)) <= 1:
        raise HTTPException(400, "这个人只有这一个账号，不用拆")
    await identity.split(body.user_id, user["open_id"])
    log.info("看板上拆开了身份：%s（%s 操作）", body.user_id, user.get("name") or user["open_id"])
    return {"ok": True, "message": f"已拆开：这个{channels.label_of(body.user_id)}账号单独算一个人，以后不再按手机号邮箱自动并回去"}
