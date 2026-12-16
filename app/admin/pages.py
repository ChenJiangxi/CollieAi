"""看板的工单查询页和群设置页。

权限和总览一样：全局管理员看全部群，群主和群里的负责人、主管、厂长只看自己管的群；别的群的单当作不存在（404）。
"""

import base64
import json
import logging
import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel

from .. import (agents, alarms, approvals, channels, consult, db, identity, minutes, people, roles, signoff, tickets,
                transfer, warroom)
from .. import timeutil as tu
from ..cards import STATUS, status_label
from ..config import get_settings
from .api import _chats, _in
from .auth import COOKIE, current, verify

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")
STATIC = Path(__file__).parent / "static"
ASSETS = {"base.css": "text/css; charset=utf-8"}
PAGE_SIZE = 50

SOURCES = {"chat": "群聊里识别", "meeting": "会议纪要", "alarm": "系统告警", "ask": "@机器人 建的", "mobile": "手机工作台报的"}
REMINDS = {1: "快到期了，提醒负责人", 2: "到期了，提醒负责人", 3: "超时没处理完，找了群负责人",
           4: "处理完一直没人验收，提醒提出人（要会签的提醒没签字的人）"}
PATROL_REMINDS = {"safety_draft": "安全类的事半小时没人确认，催了群负责人", "safety_stale": "安全类的单一天没进展，催了负责人",
                  "delivery": "按以往同类用时可能赶不上截止，提前提醒了负责人"}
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
    elif assignee:  # 按人：他各平台的账号负责的都算
        ids_a = identity.aliases(assignee)
        where.append(f"assignee_open_id IN ({_in(ids_a)})")
        args += ids_a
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
        if hit:  # 人名：负责人、提出人或协办人（连同他在别的平台的账号）
            people_ids = list(dict.fromkeys(x for r in hit for x in identity.aliases(r["open_id"])))
            conds.append(f"assignee_open_id IN ({_in(people_ids)}) OR reporter_open_id IN ({_in(people_ids)})")
            args_q += people_ids * 2
            conds += ["collaborators LIKE ?"] * len(people_ids)
            args_q += [f'%"{x}"%' for x in people_ids]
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
        "status_label": status_label(t), "priority": t["priority"], "category": t["category"], "equipment": t["equipment"], "part": t["part"],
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
        # 同一个人几个平台的账号只列一次（筛选时会展开成他全部账号）
        "assignees": sorted(({"open_id": x, "name": _who(names, x)}
                             for x in dict.fromkeys(identity.canonical(r["id"]) for r in assignees)),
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
        who = agents.name_of(d.get("agent") or "")
        return text + ("，等人确认" if d.get("status") == "draft" else "") + (f"，归{who}跟进" if who else "")
    if kind == "confirm":
        return "确认建单"
    if kind == "agent":  # 跟进的岗位助手换了：改类别、点名交给某个助手、撤销改类别
        to, frm = agents.name_of(d.get("to") or "") or "Collie", agents.name_of(d.get("from") or "") or "Collie"
        if d.get("why") == "category":
            return f"类别改成「{d.get('category') or ''}」，改由{to}跟进（之前是{frm}）"
        if d.get("why") == "undo":
            return f"撤销了改类别，改回{to}跟进"
        return f"点名交给{to}跟进（之前是{frm}）"
    if kind == "update":
        before, after = d.get("before") or {}, d.get("after") or {}
        parts = [f"{tickets.LABELS.get(k, k)}：{await _value(k, before.get(k), names)} → {await _value(k, v, names)}"
                 for k, v in after.items()]
        why = d.get("quote") or d.get("reason")  # 优先群里的原话
        return "改了" + "；".join(parts) + (f"。依据：{why}" if why else "")
    if kind == "note":
        return f"进展：{d.get('text', '')}"
    if kind == "photo":  # 手机工作台报问题时附的照片
        return f"附了 {d.get('n') or 0} 张照片"
    if kind == "step":  # 手机工作台上按标准做法勾的步骤
        head = f"标准做法 S-{d.get('standard')} 第 {int(d.get('idx') or 0) + 1} 步"
        return (f"做完{head}" if d.get("done") else f"取消勾选{head}") + (f"：{d['text']}" if d.get("text") else "")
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
        if d.get("patrol"):  # 岗位助手巡检时催的（patrol.py）
            who = agents.name_of(d.get("agent") or "") or "Collie"
            return f"{who}巡检：" + PATROL_REMINDS.get(d["patrol"], "提醒了一次")
        return REMINDS.get(d.get("state"), "提醒")
    if kind == "bitable_pull":
        editor = (d.get("editor") or {}).get("name") or ""
        text = f"多维表里{editor + ' ' if editor else ''}把{d.get('field')}改成「{d.get('value')}」"
        return text + ("，已同步" if d.get("applied") else f"，没改成：{d.get('why') or '原因未知'}")
    if kind == "link":
        return f"同步到「{chat_names.get(d.get('chat_id'), '其他群')}」" + (f"：{d['reason']}" if d.get("reason") else "")
    if kind == "unlink":
        return f"不再同步到「{chat_names.get(d.get('chat_id'), '其他群')}」"
    if kind == "war_room":
        who = "、".join(_who(names, x) or "?" for x in d.get("members") or [])
        return f"拉抢修群「{d.get('name') or ''}」" + (f"，拉入 {who}" if who else "") + (f"（{d['reason']}）" if d.get("reason") else "")
    if kind == "dispatch":  # 设备告警自动派单
        who = _who(names, d.get("handler") or "")
        via = {"api": "告警接口", "watch": "风险监控", "bot": "群里其他机器人"}.get(d.get("via"), "设备告警")
        if who:
            text = f"{via}报警，自动派给 {who}" + (f"（{d['why']}）" if d.get("why") else "")
        else:
            text = f"{via}报警，没找到处理人，请班长指定"
        return text + (f"；处置要求依据 {d['basis']}" if d.get("basis") else "")
    if kind == "collab":  # 加、去协办人
        bits = []
        if d.get("add"):
            bits.append("加协办人 " + "、".join(_who(names, x) or "?" for x in d["add"]))
        if d.get("remove"):
            bits.append("去掉协办人 " + "、".join(_who(names, x) or "?" for x in d["remove"]))
        text = "；".join(bits) or "协办人没变"
        return text + (f"。依据：{d['quote']}" if d.get("quote") else "")
    if kind == "signoff":  # 处理完，按会签规则开始会签
        rnd = f"第 {d['round']} 轮" if (d.get("round") or 1) > 1 else ""
        return f"开始{rnd}会签：要 {'、'.join(d.get('roles') or [])} 签字"
    if kind == "sign":  # 会签签字或不同意
        roles_ = "、".join(d.get("roles") or [])
        if d.get("ok"):
            return f"会签签字（{roles_}）" + (f"：{d['comment']}" if d.get("comment") else "")
        return f"会签不同意（{roles_}），退回处理中" + (f"：{d['comment']}" if d.get("comment") else "")
    if kind == "approval":  # 审批：发起、逐级同意或驳回、通过、撤回
        head = f"审批 A-{d.get('approval')}（{d.get('kind') or ''}）"
        act = d.get("action")
        if act == "request":
            return f"{head}发起：{d.get('title') or ''}，按 {' → '.join(d.get('chain') or [])} 逐级审批"
        if act == "auto":
            return f"{head}{'、'.join(d.get('roles') or [])}这一级是发起人本人，直接通过"
        if act == "step":
            verdict = "同意" if d.get("ok") else "驳回"
            return f"{head}{d.get('role') or ''}{verdict}" + (f"：{d['comment']}" if d.get("comment") else "")
        if act == "approved":
            return f"{head}全部通过（{d.get('by') or ''}）"
        if act == "rejected":
            return f"{head}被驳回（{d.get('role') or ''}）" + (f"：{d['comment']}" if d.get("comment") else "")
        if act == "cancelled":
            return f"{head}已撤回" + (f"：{d['reason']}" if d.get("reason") else "")
        return head
    if kind == "consult":  # 跨领域会商（见 consult.py）
        act = d.get("action")
        if act == "start":
            names = [agents.name_of(k) or k for k in d.get("agents") or []]
            how = "自动" if d.get("trigger") == "auto" else "按要求"
            return (f"{how}发起会商：{names[0] if names else ''}主责，{'、'.join(names[1:])}参加"
                    + (f"，商量「{d['focus']}」" if d.get("focus") else ""))
        if act == "done":
            opts = "、".join(d.get("options") or [])
            return "会商意见出来了" + (f"：{d['consensus']}" if d.get("consensus") else "") + (f"（可选做法：{opts}）" if opts else "")
        if act == "decide":
            return f"定了会商结论：{d.get('conclusion') or ''}"
        if act == "failed":
            return f"会商没做成：{d.get('why') or ''}"
        return "会商"
    if kind == "transfer":  # 换负责人时写的交接摘要
        head = f"交接摘要（{_who(names, d.get('from') or '') or '?'} → {_who(names, d.get('to') or '') or '?'}）"
        return head + "：" + "；".join(transfer.lines(d.get("summary") or {}))
    if kind == "proxy":  # 负责人或协办人在请假：同时 @ 代理人（见 delegations.py）
        until = f"，到 {tu.fmt(d['until'])}" if d.get("until") else ""
        return (f"{d.get('as') or '负责人'} {_who(names, d.get('for') or '') or '?'} 在请假，"
                f"由 {_who(names, d.get('delegate') or '') or '?'} 代理{until}")
    if kind == "pull_in":  # 派给不在群里的人：拉进群，或者拉不进私信通知
        who = _who(names, d.get("open_id") or "")
        out = []
        for r in d.get("chats") or []:
            where = chat_names.get(r.get("chat_id"), r.get("name") or "工单群")
            if r.get("result") == "pulled":
                out.append(f"把{d.get('as') or '负责人'} {who} 拉进「{where}」")
            elif r.get("result") == "pending":
                out.append(f"申请拉 {who} 进「{where}」，等群主审批")
            else:
                out.append(f"拉 {who} 进「{where}」没成：{r.get('why') or '原因未知'}")
        if len(out) > len([r for r in d.get("chats") or [] if r.get("result") == "pulled"]):
            out.append("已私信通知本人" if d.get("dm") else "私信也没发出去")
        return "；".join(out) or "拉人进群"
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

    events, transfers, briefs = [], [], {}
    rows = await db.fetchall("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id", (tid,))
    for e in rows:
        if e["kind"] == "transfer":  # 交接摘要挂在对应的那次改派下面
            d = json.loads(e["detail"] or "{}")
            briefs[d.get("update")] = d.get("summary") or {}
    for e in rows:
        who = bot if e["actor"] == "bot" else await tickets.actor_name(e["actor"], t["chat_id"])
        events.append({"at": _stamp(e["created_at"]), "who": who, "kind": e["kind"], "undone": bool(e["undone"]),
                       "text": await _describe(e, names, chat_names)})
        d = json.loads(e["detail"] or "{}") if e["kind"] == "update" else {}
        if "assignee_open_id" in (d.get("after") or {}):  # 转交记录：每次换负责人，谁转的、依据、交接摘要
            brief = briefs.get(e["id"]) or {}
            transfers.append({
                "at": _stamp(e["created_at"]), "by": who, "undone": bool(e["undone"]),
                "from": _who(names, (d.get("before") or {}).get("assignee_open_id") or "") or "未定",
                "to": _who(names, d["after"]["assignee_open_id"] or "") or "未定",
                "why": d.get("quote") or d.get("reason") or "",
                "brief": [{"label": label, "text": brief[k]} for k, label in transfer.KEYS if brief.get(k)]})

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
    photos = await db.fetchall("SELECT id FROM ticket_photos WHERE ticket_id=? ORDER BY id", (tid,))
    links = await db.fetchall("SELECT * FROM ticket_links WHERE ticket_id=? ORDER BY created_at", (tid,))
    return {
        "ticket": {
            "id": t["id"], "title": t["title"], "detail": t["detail"], "status": t["status"],
            "status_label": status_label(t), "priority": t["priority"], "category": t["category"],
            "agent": agents.name_of(t.get("agent") or ""),
            "equipment": t["equipment"], "part": t["part"], "process": t["process"],
            "result": t["result"], "cause": t["cause"], "instructions": t.get("instructions") or "",
            "chat": chat["name"], "chat_id": t["chat_id"],
            "external": bool(chat.get("external")), "source": SOURCES.get(t["source"], t["source"] or "手动"),
            "assignee": _who(names, t["assignee_open_id"]) or "未定", "reporter": _who(names, t["reporter_open_id"]),
            "collaborators": [_who(names, x) for x in tickets.collaborators_of(t)],
            "followers": [_who(names, x) for x in json.loads(t.get("followers") or "[]")],
            "due": _stamp(t["due_at"]), "overdue": t["status"] == "open" and bool(t["due_at"]) and t["due_at"] < now,
            "created": _stamp(t["created_at"]), "confirmed": _stamp(t["confirmed_at"]),
            "resolved": _stamp(t["resolved_at"]), "closed": _stamp(t["closed_at"]),
        },
        "messages": messages, "events": events, "transfers": transfers, "refs": refs,
        "photos": [f"/admin/api/photos/{p['id']}" for p in photos],
        "consults": await consult.for_ticket(t["id"]),
        "approvals": [{
            "code": approvals.code(a["id"]), "kind": a["kind"], "title": a["title"],
            "status": approvals.STATUS.get(a["status"], a["status"]), "requester": _who(names, a.get("requester") or ""),
            "at": _stamp(a["created_at"]),
            "steps": [{"role": x["role"], "state": {"approved": "同意", "rejected": "驳回"}.get(
                x.get("status"), "待审批" if x.get("since") and a["status"] == "pending" else "—"),
                "by": _who(names, x.get("by") or "") or "、".join(_who(names, o) for o in x.get("who") or []),
                "comment": x.get("comment") or ""} for x in approvals.steps_of(a)],
        } for a in await db.fetchall("SELECT * FROM approvals WHERE ticket_id=? ORDER BY id", (t["id"],))],
        "signoff": [{"role": x["role"], "signed": x.get("status") == "signed", "by": _who(names, x.get("by") or ""),
                     "at": _stamp(x.get("at")), "comment": x.get("comment") or "",
                     "who": [_who(names, o) for o in x.get("who") or []]} for x in signoff.steps_of(t)],
        "experience": {"code": f"E-{exp['id']}", "title": exp["title"]} if exp else None,
        "links": [chat_names.get(r["chat_id"], "其他群") + ("（抢修群）" if r.get("kind") == "war_room" else "")
                  for r in links],
    }


@router.get("/api/photos/{pid}")
async def ticket_photo(pid: int, user: dict = Depends(current)) -> Response:
    """手机工作台报问题时拍的照片：和工单详情一样，只给管这个群的人看。"""
    p = await db.fetchone("SELECT ticket_id, mime, data FROM ticket_photos WHERE id=?", (pid,))
    t = await tickets.get(p["ticket_id"]) if p else None
    if not t or t["chat_id"] not in {c["chat_id"] for c in await _chats(user)}:
        raise HTTPException(404, "没有这张照片")
    return Response(base64.b64decode(p["data"]), media_type=p["mime"],
                    headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})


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
    return {"user": _me(user), "chats": [{"chat_id": c["chat_id"], "name": c["name"], "external": bool(c.get("external")),
                                          "platform": channels.label_of(c["chat_id"]), "active": people.is_active(c)}
                                         for c in await _chats(user)]}


@router.get("/api/chats/{chat_id}")
async def chat_settings(chat_id: str, user: dict = Depends(current)) -> dict:
    c = await _chat_in_scope(chat_id, user)
    s = people.settings_of(c)
    chat_roles = await roles.in_chat(chat_id)
    members = [m for m in await people.members(chat_id) if m["name"]]
    known = {m["open_id"] for m in members}
    for oid in [x for ids in chat_roles.values() for x in ids]:  # 已经退群的人也要显示名字
        if oid not in known:
            members.append({"open_id": oid, "name": await people.name_of(oid) + "（不在群里）"})
            known.add(oid)
    external = bool(c.get("external"))
    return {
        "chat_id": chat_id, "name": c["name"], "external": external, "platform": channels.label_of(chat_id),
        "owner": await people.name_of(c["owner_open_id"]) if c.get("owner_open_id") else "",
        "settings": {**{k: s[k] for k in ("active", "role", "report_time", "agent_brief", "auto_extract", "extract_level",
                                          "knowledge_scope", "shifts", "war_room", "auto_dispatch", "consult")},
                     "meetings": minutes.keywords(c),
                     "signoff_rules": signoff.rules_of(c),
                     "approval_chains": approvals.chains_of(c),
                     "roles": chat_roles},
        "members": members,
        "global_roles": {r: [await people.name_of(x) for x in ids] for r, ids in (await roles.in_chat(roles.GLOBAL)).items()},
        **_role_names(),
        "defaults": {"report_time": get_settings().daily_report_time, "agent_brief": get_settings().agent_brief_time,
                     "knowledge_scope": "private" if external else "shared",
                     "approval_chains": approvals.DEFAULT_CHAINS, "snooze_hours": get_settings().approval_snooze_hours},
        "can_share": not external or user["role"] == "admin",
    }


def _role_names() -> dict:
    return {"builtin_roles": roles.BUILTIN, "manager_roles": list(roles.MANAGER_ROLES)}


def _role_changes(current: dict[str, list[str]], wanted: dict[str, list[str]], allowed: set[str]) -> dict[str, list[str]]:
    """wanted 是改完后的完整名单（角色 -> open_id 列表），没出现的角色当作去掉。返回真正变了的角色。"""
    if len(wanted) > 30 or any(len(ids) > 50 for ids in wanted.values()):
        raise HTTPException(400, "角色太多了")
    merged: dict[str, list[str]] = {}
    for name, ids in wanted.items():
        r = roles.clean(name)
        if not r:
            raise HTTPException(400, "角色名不能为空")
        merged.setdefault(r, []).extend(x for x in ids if x)
    if any(x not in allowed for ids in merged.values() for x in ids):
        raise HTTPException(400, "只能从成员里选")
    full = {**{r: [] for r in current}, **{r: list(dict.fromkeys(ids)) for r, ids in merged.items()}}
    return {r: ids for r, ids in full.items() if set(ids) != set(current.get(r, []))}


class ChatSettings(BaseModel):
    active: bool | None = None  # 上线（只有全局管理员能改）
    role: str | None = None
    roles: dict[str, list[str]] | None = None  # 改完后本群完整的角色名单
    report_time: str | None = None
    agent_brief: str | None = None  # 岗位助手每天小结的时间；空串用全局默认，off 不发
    auto_extract: bool | None = None
    extract_level: str | None = None
    knowledge_scope: str | None = None
    shifts: list[str] | None = None
    war_room: str | None = None
    auto_dispatch: str | None = None
    consult: str | None = None  # 跨领域自动会商：off、high、all
    meetings: list[str] | None = None  # 会议标题关键字的完整名单
    signoff_rules: list[dict] | None = None  # 会签规则的完整名单
    approval_chains: dict[str, list[str]] | None = None  # 审批链的完整名单（类型 -> 逐级角色），没出现的类型算去掉


@router.put("/api/chats/{chat_id}")
async def save_chat_settings(chat_id: str, body: ChatSettings, user: dict = Depends(current)) -> dict:
    c = await _chat_in_scope(chat_id, user)
    old = people.settings_of(c)
    changes: dict = {}
    if body.active is not None and body.active != people.is_active(c):
        if user["role"] != "admin":
            raise HTTPException(403, "群上线、暂停只有全局管理员能改")
        changes["active"] = body.active
    if body.role is not None:
        changes["role"] = body.role.strip()[:300]
    me = user["open_id"]
    role_changes: dict[str, list[str]] = {}
    if body.roles is not None:
        current = await roles.in_chat(chat_id)
        allowed = {m["open_id"] for m in await people.members(chat_id)} | {x for ids in current.values() for x in ids}
        role_changes = _role_changes(current, body.roles, allowed)
        if role_changes and user["role"] != "admin" and c.get("owner_open_id") != me \
                and not await roles.would_keep_manager(chat_id, me, role_changes):
            raise HTTPException(400, "去掉自己以后你就管不了这个群了，请让群主或管理员来改")
    if body.report_time is not None:
        rt = body.report_time.strip()
        if rt not in ("", "off"):
            rt = _hhmm(rt)
            if not rt:
                raise HTTPException(400, "日报时间要写成 HH:MM")
        changes["report_time"] = rt
    if body.agent_brief is not None:
        ab = body.agent_brief.strip()
        if ab not in ("", "off"):
            ab = _hhmm(ab)
            if not ab:
                raise HTTPException(400, "岗位助手小结时间要写成 HH:MM")
        changes["agent_brief"] = ab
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
    if body.war_room is not None:
        if body.war_room not in warroom.MODES:
            raise HTTPException(400, "自动拉抢修群只能是 off、high、all")
        changes["war_room"] = body.war_room
    if body.auto_dispatch is not None:
        if body.auto_dispatch not in alarms.MODES:
            raise HTTPException(400, "设备告警派单只能是 off、high、all")
        changes["auto_dispatch"] = body.auto_dispatch
    if body.consult is not None:
        if body.consult not in consult.MODES:
            raise HTTPException(400, "自动会商只能是 off、high、all")
        changes["consult"] = body.consult
    if body.shifts is not None:
        shifts = [_hhmm(x) for x in body.shifts]
        if any(x is None for x in shifts):
            raise HTTPException(400, "交班时间要写成 HH:MM")
        changes["shifts"] = sorted(set(shifts))
    if body.meetings is not None:
        kws = minutes.clean_keywords(body.meetings)
        if kws is None:
            raise HTTPException(400, f"会议关键字最多 {minutes.MAX_KEYWORDS} 个，每个 2–{minutes.KEYWORD_LEN} 个字")
        changes["meetings"] = kws
    if body.signoff_rules is not None:
        rules, err = signoff.clean_rules(body.signoff_rules)
        if rules is None:
            raise HTTPException(400, err)
        changes["signoff_rules"] = rules
    if body.approval_chains is not None:
        chains, err = approvals.clean_chains(body.approval_chains)
        if chains is None:
            raise HTTPException(400, err)
        changes["approval_chains"] = chains
    changes = {k: v for k, v in changes.items() if v != old.get(k)}
    if changes:
        await people.update_settings(chat_id, changes)
        log.info("看板上改了群设置：%s（%s 改的）%s", c["name"], user.get("name") or me, changes)
    for r, ids in role_changes.items():
        await roles.replace(chat_id, r, ids, me)
    if role_changes:
        log.info("看板上改了角色：%s（%s 改的）%s", c["name"], user.get("name") or me, role_changes)
    return await chat_settings(chat_id, user)


# ---------- 全厂通用的角色（只有全局管理员） ----------

class GlobalRoles(BaseModel):
    roles: dict[str, list[str]]


async def _everyone() -> list[dict]:
    rows = await db.fetchall("SELECT open_id, name FROM members WHERE name!='' ORDER BY updated_at")
    by_id = {r["open_id"]: r["name"] for r in rows}  # 同一个人在几个群里，用最近的名字
    return sorted(({"open_id": k, "name": v} for k, v in by_id.items()), key=lambda m: m["name"])


@router.get("/api/roles/global")
async def global_roles(user: dict = Depends(current)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "全厂通用的角色只有全局管理员能看和改")
    members = await _everyone()
    current = await roles.in_chat(roles.GLOBAL)
    known = {m["open_id"] for m in members}
    for oid in [x for ids in current.values() for x in ids]:
        if oid not in known:
            members.append({"open_id": oid, "name": await people.name_of(oid)})
            known.add(oid)
    return {"chat_id": roles.GLOBAL, "settings": {"roles": current}, "members": members, **_role_names()}


@router.put("/api/roles/global")
async def save_global_roles(body: GlobalRoles, user: dict = Depends(current)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "全厂通用的角色只有全局管理员能改")
    current = await roles.in_chat(roles.GLOBAL)
    allowed = {m["open_id"] for m in await _everyone()} | {x for ids in current.values() for x in ids}
    changes = _role_changes(current, body.roles, allowed)
    for r, ids in changes.items():
        await roles.replace(roles.GLOBAL, r, ids, user["open_id"])
    if changes:
        log.info("看板上改了全厂角色（%s 改的）%s", user.get("name"), changes)
    return await global_roles(user)
