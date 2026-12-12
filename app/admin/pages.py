"""看板的工单查询页和群设置页。

权限和总览一样：全局管理员看全部群，群主、群负责人只看自己管的群；别的群的单当作不存在（404）。
"""

import json
import logging
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel

from .. import db, people, tickets
from .. import timeutil as tu
from ..cards import STATUS
from ..config import get_settings
from .api import _chats, _in
from .auth import COOKIE, current, verify

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")
STATIC = Path(__file__).parent / "static"
ASSETS = {"base.css": "text/css; charset=utf-8"}
PAGE_SIZE = 50

SOURCES = {"chat": "群聊里识别", "meeting": "会议纪要", "alarm": "系统告警", "ask": "@机器人 建的"}
REMINDS = {1: "快到期了，提醒负责人", 2: "到期了，提醒负责人", 3: "超时没处理完，找了群负责人", 4: "处理完一直没人验收，提醒提出人"}
SEARCH_FIELDS = ("title", "detail", "result", "cause", "equipment", "part", "process", "category")


async def _page(request: Request, name: str):
    if not verify(request.cookies.get(COOKIE)):
        return RedirectResponse("/admin/login", status_code=302)
    return HTMLResponse((STATIC / name).read_text(encoding="utf-8"))


@router.get("/tickets", response_class=HTMLResponse)
async def tickets_page(request: Request):
    return await _page(request, "tickets.html")


@router.get("/chats", response_class=HTMLResponse)
async def chats_page(request: Request):
    return await _page(request, "chats.html")


@router.get("/assets/{name}")
async def asset(name: str):
    if name not in ASSETS:
        raise HTTPException(404)
    return FileResponse(STATIC / name, media_type=ASSETS[name])


def _me(user: dict) -> dict:
    return {"name": user.get("name"), "role": user["role"]}


async def _names() -> dict[str, str]:
    rows = await db.fetchall("SELECT open_id, name FROM members WHERE name!='' ORDER BY updated_at")
    return {r["open_id"]: r["name"] for r in rows}


def _who(names: dict, open_id: str) -> str:
    return names.get(open_id, "某同事") if open_id else ""


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _stamp(ts: int | None) -> str:
    return tu.local(ts).strftime("%m-%d %H:%M") if ts else ""


# ---------- 工单查询 ----------

async def ticket_filter(user: dict, chat: str, status: str, assignee: str, q: str) -> tuple[str, list, list[dict]]:
    """（WHERE 片段, 参数, 能看的群）。工单列表和导出共用，筛选结果完全一致。"""
    chats = await _chats(user)
    chat_names = {c["chat_id"]: c["name"] for c in chats}
    ids = [chat] if chat in chat_names else list(chat_names)
    where, args = [f"chat_id IN ({_in(ids)})"], list(ids)
    now = tu.now()
    if status == "active":
        where.append("status IN ('draft','open','resolved')")
    elif status == "overdue":
        where.append("status='open' AND due_at IS NOT NULL AND due_at<?")
        args.append(now)
    elif status in STATUS:
        where.append("status=?")
        args.append(status)
    else:  # 全部：不含「不建单」
        where.append("status!='dropped'")
    if assignee == "none":
        where.append("assignee_open_id=''")
    elif assignee:
        where.append("assignee_open_id=?")
        args.append(assignee)
    q = q.strip()[:60]
    if q:
        conds = [f"{f} LIKE ? ESCAPE '\\'" for f in SEARCH_FIELDS]
        args_q = [_like(q)] * len(SEARCH_FIELDS)
        m = re.fullmatch(r"#?(\d+)", q)
        if m:  # 单号
            conds.append("id=?")
            args_q.append(int(m[1]))
        hit = await db.fetchall(f"SELECT DISTINCT open_id FROM members WHERE name LIKE ? ESCAPE '\\' "
                                f"AND chat_id IN ({_in(ids)})", [_like(q), *ids])
        if hit:  # 人名：负责人或提出人
            people_ids = [r["open_id"] for r in hit]
            conds.append(f"assignee_open_id IN ({_in(people_ids)}) OR reporter_open_id IN ({_in(people_ids)})")
            args_q += people_ids * 2
        where.append("(" + " OR ".join(conds) + ")")
        args += args_q
    return " AND ".join(where), args, chats


@router.get("/api/tickets")
async def list_tickets(chat: str = "", status: str = "", assignee: str = "", q: str = "", offset: int = 0,
                       user: dict = Depends(current)) -> dict:
    sql_where, args, chats = await ticket_filter(user, chat, status, assignee, q)
    chat_names = {c["chat_id"]: c["name"] for c in chats}
    now = tu.now()
    total = (await db.fetchone(f"SELECT COUNT(*) AS n FROM tickets WHERE {sql_where}", args) or {}).get("n", 0)
    offset = max(0, offset)
    rows = await db.fetchall(f"SELECT * FROM tickets WHERE {sql_where} ORDER BY id DESC LIMIT ? OFFSET ?",
                             [*args, PAGE_SIZE, offset])

    names = await _names()
    items = [{
        "id": t["id"], "title": t["title"], "chat": chat_names.get(t["chat_id"], ""), "status": t["status"],
        "priority": t["priority"], "category": t["category"], "equipment": t["equipment"], "part": t["part"],
        "assignee": _who(names, t["assignee_open_id"]), "due": tu.fmt(t["due_at"]) if t["due_at"] else "",
        "overdue": t["status"] == "open" and bool(t["due_at"]) and t["due_at"] < now,
        "created": tu.fmt(t["created_at"]),
    } for t in rows]

    all_ids = list(chat_names)
    assignees = await db.fetchall(f"SELECT DISTINCT assignee_open_id AS id FROM tickets WHERE chat_id IN ({_in(all_ids)}) "
                                  "AND assignee_open_id!=''", all_ids)
    return {
        "user": _me(user), "total": total, "offset": offset, "page_size": PAGE_SIZE, "items": items,
        "chats": [{"chat_id": c["chat_id"], "name": c["name"], "external": bool(c.get("external"))} for c in chats],
        "assignees": sorted(({"open_id": r["id"], "name": _who(names, r["id"])} for r in assignees),
                            key=lambda x: x["name"]),
        "status_labels": {k: v[0] for k, v in STATUS.items()},
    }


async def _value(field: str, v, names: dict) -> str:
    if field == "assignee_open_id":
        return _who(names, v) or "未定"
    if field == "due_at":
        return _stamp(v) or "未定"
    return str(v) if v not in (None, "") else "空"


async def _describe(e: dict, names: dict, chat_names: dict) -> str:
    """把一条处理记录写成一句话。"""
    d = json.loads(e["detail"] or "{}")
    kind = e["kind"]
    if kind == "create":
        text = f"建单（{SOURCES.get(d.get('source'), d.get('source') or '手动')}）"
        return text + ("，等人确认" if d.get("status") == "draft" else "")
    if kind == "confirm":
        return "确认建单"
    if kind == "update":
        before, after = d.get("before") or {}, d.get("after") or {}
        parts = [f"{tickets.LABELS.get(k, k)}：{await _value(k, before.get(k), names)} → {await _value(k, v, names)}"
                 for k, v in after.items()]
        return "改了" + "；".join(parts) + (f"。依据：{d['reason']}" if d.get("reason") else "")
    if kind == "note":
        return f"进展：{d.get('text', '')}"
    if kind == "drop":
        return "标记不建单" + (f"：{d['reason']}" if d.get("reason") else "")
    if kind in ("resolve", "result"):
        bits = [x for x in (d.get("result") or "", f"原因：{d['cause']}" if d.get("cause") else "") if x]
        return ("处理完" if kind == "resolve" else "补了处理结果") + ("：" + "；".join(bits) if bits else "")
    if kind == "close":
        return "结案"
    if kind == "reject":
        return "退回返工" + (f"：{d['reason']}" if d.get("reason") else "")
    if kind == "undo":
        return "撤销了一次改动"
    if kind == "remind":
        return REMINDS.get(d.get("state"), "提醒")
    if kind == "bitable_pull":
        editor = (d.get("editor") or {}).get("name") or ""
        text = f"多维表里{editor + ' ' if editor else ''}把{d.get('field')}改成「{d.get('value')}」"
        return text + ("，已同步" if d.get("applied") else f"，没改成：{d.get('why') or '原因未知'}")
    if kind == "link":
        return f"同步到「{chat_names.get(d.get('chat_id'), '其他群')}」" + (f"：{d['reason']}" if d.get("reason") else "")
    if kind == "unlink":
        return f"不再同步到「{chat_names.get(d.get('chat_id'), '其他群')}」"
    return kind


@router.get("/api/tickets/{tid}")
async def ticket_detail(tid: int, user: dict = Depends(current)) -> dict:
    t = await tickets.get(tid)
    chats = await _chats(user)
    chat_names = {c["chat_id"]: c["name"] for c in chats}
    if not t or t["chat_id"] not in chat_names:
        raise HTTPException(404, "没有这张单，或者它不在你管的群里")
    names = await _names()
    bot = get_settings().bot_name
    now = tu.now()
    chat = next(c for c in chats if c["chat_id"] == t["chat_id"])

    msg_ids = json.loads(t["source_message_ids"] or "[]")
    msgs = await db.fetchall(f"SELECT * FROM messages WHERE message_id IN ({_in(msg_ids)}) ORDER BY id", msg_ids)
    messages = [{"who": _who(names, m["sender_open_id"]) or bot, "at": _stamp(m["created_at"]),
                 "text": (m["text"] or "")[:500]} for m in msgs]

    events = []
    for e in await db.fetchall("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id", (tid,)):
        who = bot if e["actor"] == "bot" else await tickets.actor_name(e["actor"], t["chat_id"])
        events.append({"at": _stamp(e["created_at"]), "who": who, "kind": e["kind"], "undone": bool(e["undone"]),
                       "text": await _describe(e, names, chat_names)})

    # 卡片上给过的参考，和结案后判断的用没用上
    sim = json.loads(t["similar_ids"] or "{}")
    uses = await db.fetchall("SELECT * FROM experience_uses WHERE ticket_id=?", (tid,))
    use_e = {u["experience_id"]: u for u in uses if u["experience_id"]}
    use_s = {u["standard_id"]: u for u in uses if u["standard_id"]}
    refs = []
    for prefix, table, key, used in (("S", "standards", "s", use_s), ("E", "experiences", "e", use_e)):
        ref_ids = [int(x) for x in sim.get(key) or [] if str(x).isdigit()] + [int(x) for x in used if x not in (sim.get(key) or [])]
        for r in await db.fetchall(f"SELECT id, title FROM {table} WHERE id IN ({_in(ref_ids)})", ref_ids):
            u = used.get(r["id"])
            verdict = "" if not u else ("用上了，管用" if u["used"] and u["worked"] else
                                        "用上了，没管用" if u["used"] and u["worked"] == 0 else
                                        "用上了" if u["used"] else "没用上")
            refs.append({"code": f"{prefix}-{r['id']}", "title": r["title"], "verdict": verdict})

    exp = await db.fetchone("SELECT id, title FROM experiences WHERE ticket_id=? ORDER BY id DESC LIMIT 1", (tid,))
    links = await db.fetchall("SELECT * FROM ticket_links WHERE ticket_id=? ORDER BY created_at", (tid,))
    return {
        "ticket": {
            "id": t["id"], "title": t["title"], "detail": t["detail"], "status": t["status"],
            "status_label": STATUS[t["status"]][0], "priority": t["priority"], "category": t["category"],
            "equipment": t["equipment"], "part": t["part"], "process": t["process"],
            "result": t["result"], "cause": t["cause"], "chat": chat["name"], "chat_id": t["chat_id"],
            "external": bool(chat.get("external")), "source": SOURCES.get(t["source"], t["source"] or "手动"),
            "assignee": _who(names, t["assignee_open_id"]) or "未定", "reporter": _who(names, t["reporter_open_id"]),
            "followers": [_who(names, x) for x in json.loads(t.get("followers") or "[]")],
            "due": _stamp(t["due_at"]), "overdue": t["status"] == "open" and bool(t["due_at"]) and t["due_at"] < now,
            "created": _stamp(t["created_at"]), "confirmed": _stamp(t["confirmed_at"]),
            "resolved": _stamp(t["resolved_at"]), "closed": _stamp(t["closed_at"]),
        },
        "messages": messages, "events": events, "refs": refs,
        "experience": {"code": f"E-{exp['id']}", "title": exp["title"]} if exp else None,
        "links": [chat_names.get(r["chat_id"], "其他群") for r in links],
    }


# ---------- 群设置 ----------

def _hhmm(x: str) -> str | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(x).strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return None
    return f"{int(m[1]):02d}:{m[2]}"


async def _chat_in_scope(chat_id: str, user: dict) -> dict:
    for c in await _chats(user):
        if c["chat_id"] == chat_id:
            return c
    raise HTTPException(404, "没有这个群，或者你不管这个群")


@router.get("/api/chats")
async def chat_list(user: dict = Depends(current)) -> dict:
    return {"user": _me(user), "chats": [{"chat_id": c["chat_id"], "name": c["name"], "external": bool(c.get("external"))}
                                         for c in await _chats(user)]}


@router.get("/api/chats/{chat_id}")
async def chat_settings(chat_id: str, user: dict = Depends(current)) -> dict:
    c = await _chat_in_scope(chat_id, user)
    s = people.settings_of(c)
    members = [m for m in await people.members(chat_id) if m["name"]]
    known = {m["open_id"] for m in members}
    for oid in [*s["supervisors"], *s["acceptors"]]:  # 已经退群的负责人、验收人也要显示名字
        if oid not in known:
            members.append({"open_id": oid, "name": await people.name_of(oid) + "（不在群里）"})
            known.add(oid)
    external = bool(c.get("external"))
    return {
        "chat_id": chat_id, "name": c["name"], "external": external,
        "owner": await people.name_of(c["owner_open_id"]) if c.get("owner_open_id") else "",
        "settings": {k: s[k] for k in ("role", "supervisors", "acceptors", "report_time", "auto_extract",
                                         "extract_level", "knowledge_scope", "shifts")},
        "members": members,
        "defaults": {"report_time": get_settings().daily_report_time, "knowledge_scope": "private" if external else "shared"},
        "can_share": not external or user["role"] == "admin",
    }


class ChatSettings(BaseModel):
    role: str | None = None
    supervisors: list[str] | None = None
    acceptors: list[str] | None = None
    report_time: str | None = None
    auto_extract: bool | None = None
    extract_level: str | None = None
    knowledge_scope: str | None = None
    shifts: list[str] | None = None


@router.put("/api/chats/{chat_id}")
async def save_chat_settings(chat_id: str, body: ChatSettings, user: dict = Depends(current)) -> dict:
    c = await _chat_in_scope(chat_id, user)
    old = people.settings_of(c)
    changes: dict = {}
    if body.role is not None:
        changes["role"] = body.role.strip()[:300]
    allowed = {m["open_id"] for m in await people.members(chat_id)} | set(old["supervisors"]) | set(old["acceptors"])
    for key in ("supervisors", "acceptors"):
        picked = getattr(body, key)
        if picked is None:
            continue
        picked = list(dict.fromkeys(x for x in picked if x))
        if any(x not in allowed for x in picked):
            raise HTTPException(400, "只能从本群成员里选")
        changes[key] = picked
    me = user["open_id"]
    if "supervisors" in changes and me in old["supervisors"] and me not in changes["supervisors"] \
            and user["role"] != "admin" and c.get("owner_open_id") != me:
        raise HTTPException(400, "去掉自己以后你就管不了这个群了，请让群主或管理员来改")
    if body.report_time is not None:
        rt = body.report_time.strip()
        if rt not in ("", "off"):
            rt = _hhmm(rt)
            if not rt:
                raise HTTPException(400, "日报时间要写成 HH:MM")
        changes["report_time"] = rt
    if body.auto_extract is not None:
        changes["auto_extract"] = body.auto_extract
    if body.extract_level is not None:
        if body.extract_level not in ("strict", "normal", "loose"):
            raise HTTPException(400, "建单松紧只能是 strict、normal、loose")
        changes["extract_level"] = body.extract_level
    if body.knowledge_scope is not None:
        if body.knowledge_scope not in ("", "shared", "private"):
            raise HTTPException(400, "经验共享范围不对")
        if body.knowledge_scope == "shared" and old["knowledge_scope"] != "shared" and c.get("external") \
                and user["role"] != "admin":
            raise HTTPException(403, "外部群里有企业外的人，改成和内部群互通要全局管理员来改")
        changes["knowledge_scope"] = body.knowledge_scope
    if body.shifts is not None:
        shifts = [_hhmm(x) for x in body.shifts]
        if any(x is None for x in shifts):
            raise HTTPException(400, "交班时间要写成 HH:MM")
        changes["shifts"] = sorted(set(shifts))
    changes = {k: v for k, v in changes.items() if v != old.get(k)}
    if changes:
        await people.update_settings(chat_id, changes)
        log.info("看板上改了群设置：%s（%s 改的）%s", c["name"], user.get("name") or me, changes)
    return await chat_settings(chat_id, user)
