"""看板的知识管理页：经验、标准做法、规矩。

权限和其他页一样：全局管理员看全部，群主、群负责人只看、只改自己管的群里沉淀下来的；范围外的一律 404。
经验标「过时」以后不再推荐、问答也查不到；标准做法停用后不再优先推荐；规矩停用后不再提醒、不再带进新单。
经验和标准做法能按整理它的岗位助手筛（agent=质量助手的 key，none 是 Collie 自己整理的）。
"""

import json
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .. import agents, db, decisions, knowledge, learning
from ..config import get_settings
from .. import timeutil as tu
from .api import _chats, _in
from .auth import current
from .pages import PAGE_SIZE, _like, _me, _names, _page, _who

router = APIRouter(prefix="/admin")

STD_LABELS = {"draft": "待批准", "approved": "在用", "retired": "已停用", "superseded": "已被新版替换", "rejected": "不采用"}
DEC_LABELS = {"active": "在用", "stopped": "已停用", "revoked": "已撤销", "superseded": "已被替换"}
FIELDS = {
    "experiences": ("title", "symptom", "cause", "action", "equipment", "part", "process", "keywords"),
    "standards": ("title", "applies", "steps", "checks", "cautions", "equipment", "part", "process"),
    "decisions": ("content", "reason", "subject", "equipment", "part", "process"),
}
PREFIX = {"experiences": "E", "standards": "S", "decisions": "D"}
# 每类的状态筛选：空串是默认（在用的）
STATES = {
    "experiences": {"": "outdated_at=0", "outdated": "outdated_at!=0", "all": "1=1"},
    "standards": {"": "status='approved'", "draft": "status='draft'", "retired": "status='retired'",
                  "old": "status IN ('superseded','rejected')", "all": "1=1"},
    "decisions": {"": "status='active'", "ended": "status!='active'", "all": "1=1"},
}


@router.get("/knowledge", response_class=HTMLResponse)
async def knowledge_page(request: Request):
    return await _page(request, "knowledge.html")


def _date(ts: int | None) -> str:
    return tu.local(ts).strftime("%Y-%m-%d") if ts else ""


def _list(v: str | None) -> list[str]:
    try:
        return [str(x) for x in json.loads(v or "[]")]
    except ValueError:
        return []


async def _scope(user: dict, chat: str) -> tuple[str, list, dict]:
    """（WHERE 片段, 参数, 群名表）。全局管理员不选群时不限群（没有群的经验也看得到）。"""
    chats = await _chats(user)
    names = {c["chat_id"]: c["name"] for c in chats}
    if chat:
        if chat not in names:
            raise HTTPException(404, "没有这个群，或者你不管这个群")
        return "chat_id=?", [chat], names
    if user["chats"] is None:
        return "1=1", [], names
    ids = list(names)
    return f"chat_id IN ({_in(ids)})", ids, names


async def _own(table: str, rid: int, user: dict) -> dict:
    row = await db.fetchone(f"SELECT * FROM {table} WHERE id=?", (rid,))
    if row and user["chats"] is None:
        return row
    if not row or row["chat_id"] not in {c["chat_id"] for c in await _chats(user)}:
        raise HTTPException(404, "没有这一条，或者它不在你管的群里")
    return row


def _check_kind(kind: str, state: str) -> str:
    if kind not in FIELDS:
        raise HTTPException(400, "kind 只能是 experiences、standards、decisions")
    return state if state in STATES[kind] else ""


AGENT_KINDS = ("experiences", "standards")  # 有知识署名的（规矩没有）


def knowledge_filter(kind: str, state: str, scope: str, args: list, q: str, agent: str = "") -> tuple[str, list]:
    """（WHERE 片段, 参数）。知识列表和导出共用，筛选结果完全一致。
    agent：整理它的岗位助手 key，none 是 Collie 自己整理的，空串不限（规矩没有署名，不看这个条件）。"""
    where, wargs = [scope, STATES[kind][state]], list(args)
    if agent and kind in AGENT_KINDS:
        where.append("agent=?")
        wargs.append("" if agent == "none" else agent)
    q = q.strip()[:60]
    if q:
        conds = [f"{f} LIKE ? ESCAPE '\\'" for f in FIELDS[kind]]
        qargs: list = [_like(q)] * len(FIELDS[kind])
        m = re.fullmatch(r"(?:[A-Za-z]-|#)?(\d+)", q)
        if m:  # 编号：E-12、S-3、D-5、#12 或纯数字
            conds.append("id=?")
            qargs.append(int(m[1]))
        where.append("(" + " OR ".join(conds) + ")")
        wargs += qargs
    return " AND ".join(where), wargs


def curator(r: dict) -> str:
    """知识署名：整理它的岗位助手名字（删掉的助手和 Collie 自己整理的都写 Collie 的名字）。"""
    return agents.name_of(r.get("agent") or "") or get_settings().bot_name


@router.get("/api/knowledge")
async def knowledge_list(kind: str = "experiences", chat: str = "", state: str = "", q: str = "", offset: int = 0,
                         agent: str = "", user: dict = Depends(current)) -> dict:
    state = _check_kind(kind, state)
    scope, args, chat_names = await _scope(user, chat)

    counts = {
        "experiences": "SELECT COUNT(*) AS n FROM experiences WHERE outdated_at=0 AND ",
        "standards": "SELECT COUNT(*) AS n FROM standards WHERE status='approved' AND ",
        "drafts": "SELECT COUNT(*) AS n FROM standards WHERE status='draft' AND ",
        "decisions": "SELECT COUNT(*) AS n FROM decisions WHERE status='active' AND ",
    }
    counts = {k: ((await db.fetchone(sql + scope, args)) or {}).get("n", 0) for k, sql in counts.items()}

    sql_where, wargs = knowledge_filter(kind, state, scope, args, q, agent)
    total = ((await db.fetchone(f"SELECT COUNT(*) AS n FROM {kind} WHERE {sql_where}", wargs)) or {}).get("n", 0)
    offset = max(0, offset)
    order = "CASE status WHEN 'draft' THEN 0 ELSE 1 END, id DESC" if kind == "standards" else "id DESC"
    rows = await db.fetchall(f"SELECT * FROM {kind} WHERE {sql_where} ORDER BY {order} LIMIT ? OFFSET ?",
                             [*wargs, PAGE_SIZE, offset])

    names = await _names()

    def chat_of(r: dict) -> str:
        return chat_names.get(r["chat_id"], "") if r.get("chat_id") else ""

    if kind == "experiences":
        stats = await learning.use_stats("experience", [r["id"] for r in rows])
        items = [{
            "id": r["id"], "title": r["title"], "chat": chat_of(r), "symptom": r["symptom"], "cause": r["cause"],
            "action": r["action"], "equipment": r["equipment"], "part": r["part"], "process": r["process"],
            "handler": _who(names, r["handler_open_id"]), "ticket": r["ticket_id"] or 0, "date": _date(r["created_at"]),
            "duration": tu.duration(r["duration_seconds"]) if r.get("duration_seconds") is not None else "",
            "stats": stats.get(r["id"], {}), "outdated": bool(r["outdated_at"]), "curator": curator(r),
            "outdated_note": _end_note(r["outdated_at"], r["outdated_by"], r["outdated_reason"], names, "标为过时"),
        } for r in rows]
    elif kind == "standards":
        stats = await learning.use_stats("standard", [r["id"] for r in rows])
        newer = {r["supersedes"]: r["id"] for r in await db.fetchall(
            f"SELECT id, supersedes FROM standards WHERE supersedes IN ({_in([r['id'] for r in rows])}) "
            "AND status IN ('approved','draft')", [r["id"] for r in rows])}
        items = [{
            "id": r["id"], "title": r["title"], "chat": chat_of(r), "status": r["status"],
            "status_label": STD_LABELS.get(r["status"], r["status"]), "version": r["version"] or 1,
            "applies": r["applies"], "steps": _list(r["steps"]), "checks": _list(r["checks"]),
            "cautions": _list(r["cautions"]), "sources": [f"E-{x}" for x in _list(r["experience_ids"])],
            "equipment": r["equipment"], "part": r["part"], "supersedes": r["supersedes"] or 0,
            "reason": r["reason"], "newer": newer.get(r["id"], 0),
            "approved": _date(r["approved_at"]), "approver": _who(names, r["approved_by"]) if r["status"] != "draft" else "",
            "stats": stats.get(r["id"], {}), "curator": curator(r),
            "retired_note": _end_note(r["retired_at"], r["retired_by"], r["retired_reason"], names, "停用"),
        } for r in rows]
    else:
        breaches = await decisions.breach_counts([r["chat_id"] for r in rows] if rows else [], 0)
        items = [{
            "id": r["id"], "content": r["content"], "chat": chat_of(r), "status": r["status"],
            "status_label": DEC_LABELS.get(r["status"], r["status"]), "reason": r["reason"],
            "subject": f"{r['subject_kind']}：{r['subject']}" if r.get("subject") else "",
            "equipment": r["equipment"], "part": r["part"], "by": _who(names, r["decided_by"]),
            "date": _date(r["created_at"]), "breaches": breaches.get(r["id"], 0),
            "superseded_by": r["superseded_by"] or 0,
            "ended_note": _end_note(r["ended_at"], r["ended_by"], r["end_reason"], names,
                                    _DEC_VERBS.get(r["status"], "结束").format(r["superseded_by"]))
            if r["status"] != "active" else "",
        } for r in rows]

    return {
        "user": _me(user), "kind": kind, "state": state, "total": total, "offset": offset, "page_size": PAGE_SIZE,
        "items": items, "counts": counts, "bot": get_settings().bot_name,
        "agents": [{"key": a["key"], "name": a["name"], "enabled": a["enabled"]} for a in agents.all_agents()],
        "chats": [{"chat_id": c["chat_id"], "name": c["name"], "external": bool(c.get("external"))}
                  for c in await _chats(user)],
    }


_DEC_VERBS = {"stopped": "停用", "revoked": "撤销", "superseded": "替换成 D-{}"}


def _end_note(at: int | None, by: str, reason: str, names: dict, verb: str) -> str:
    """「12-03 陈静标为过时：换了新扳手」这样的一行；没结束返回空串。"""
    if not at:
        return ""
    who = "Collie " if by == "bot" else _who(names, by)
    return f"{tu.local(at).strftime('%m-%d')} {who}{verb}" + (f"：{reason}" if reason else "")


class Mark(BaseModel):
    on: bool = True
    reason: str = ""


@router.post("/api/experiences/{eid}/outdated")
async def experience_outdated(eid: int, body: Mark, user: dict = Depends(current)) -> dict:
    await _own("experiences", eid, user)
    ok, msg = await knowledge.mark_outdated(eid, user["open_id"], body.on, body.reason)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}


@router.post("/api/standards/{sid}/retire")
async def standard_retire(sid: int, body: Mark, user: dict = Depends(current)) -> dict:
    await _own("standards", sid, user)
    if body.on:
        ok, msg = await learning.retire_standard(sid, user["open_id"], body.reason)
    else:
        ok, msg = await learning.restore_standard(sid, user["open_id"])
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}


@router.post("/api/decisions/{did}/stop")
async def decision_stop(did: int, body: Mark, user: dict = Depends(current)) -> dict:
    await _own("decisions", did, user)
    ok, msg = await decisions.end(did, user["open_id"], "stopped", body.reason)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}
