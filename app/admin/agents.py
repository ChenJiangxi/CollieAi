"""看板的岗位助手页：每个助手管哪些事（类别、关键字、设备、件号）、管哪几项巡检、岗位说明、用哪个飞书应用发言，
能改、能停用；还能看到它最近说过的话（巡检提醒和每天小结）和它整理的知识（经验、标准做法），都只算看板范围里的群。

岗位助手是全厂通用的：谁能打开看板谁就能看，改动只给全局管理员。
飞书应用只显示环境变量名和有没有配上，不显示值。
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .. import agents, db, knowledge, tickets
from .. import timeutil as tu
from ..config import get_settings
from .api import _chats, _in
from .auth import current
from .pages import _me, _page

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")
CATEGORIES = list(tickets.CATEGORIES)  # 群聊识别给工单定的类别，外加计划
APP_STATES = {"none": "用主机器人发言，卡片标题前加助手名字", "missing": "用主机器人发言，卡片标题前加助手名字",
              "partial": "App ID 和 App Secret 只配了一个，先用主机器人发言", "ready": "用自己的机器人发言"}


@router.get("/agents", response_class=HTMLResponse)
async def agents_page(request: Request):
    return await _page(request, "agents.html")


def _admin(user: dict) -> None:
    if user["role"] != "admin":
        raise HTTPException(403, "只有全局管理员能改岗位助手")


async def _open_counts(user: dict) -> dict[str, int]:
    """各助手在跟的单（待确认、处理中、待验收），只数看板范围里的群。"""
    ids = [c["chat_id"] for c in await _chats(user)]
    if not ids:
        return {}
    rows = await db.fetchall(f"SELECT agent, COUNT(*) AS n FROM tickets WHERE status IN ('draft','open','resolved') "
                             f"AND chat_id IN ({_in(ids)}) GROUP BY agent", ids)
    return {r["agent"] or "": r["n"] for r in rows}


RECENT_DAYS = 7
RECENT_LIMIT = 8


async def _recent(user: dict) -> dict[str, list[dict]]:
    """各助手最近 7 天说过的话：巡检提醒和每天小结（没事没发的小结不列），新的在前，每个最多 8 条。"""
    chats = await _chats(user)
    ids = [c["chat_id"] for c in chats]
    if not ids:
        return {}
    names = {c["chat_id"]: c.get("name") or "" for c in chats}
    since = tu.now() - RECENT_DAYS * 86400
    rows = await db.fetchall(
        f"SELECT agent, chat_id, kind, summary AS text, created_at FROM agent_findings WHERE created_at>=? "
        f"AND chat_id IN ({_in(ids)}) UNION ALL SELECT agent, chat_id, 'brief' AS kind, text, created_at FROM agent_briefs "
        f"WHERE created_at>=? AND text!='' AND chat_id IN ({_in(ids)}) ORDER BY created_at DESC", [since, *ids, since, *ids])
    out: dict[str, list[dict]] = {}
    for r in rows:
        xs = out.setdefault(r["agent"] or "", [])
        if len(xs) < RECENT_LIMIT:
            xs.append({"kind": r["kind"], "label": KINDS.get(r["kind"], r["kind"]), "text": r["text"],
                       "chat": names.get(r["chat_id"], ""), "at": tu.fmt(r["created_at"])})
    return out


async def _knowledge(user: dict) -> dict[str, dict]:
    """各助手整理的知识（知识署名）：在用的标准做法、草稿、经验条数和最近几条。全局管理员不限群。"""
    ids = None if user["chats"] is None else [c["chat_id"] for c in await _chats(user)]
    out = {}
    for a in agents.all_agents():
        d = await knowledge.domain(a["key"], ids, 5)
        out[a["key"]] = {
            "standards": [{"id": x["id"], "title": x["title"], "version": x["version"] or 1} for x in d["standards"]],
            "standard_count": d["standard_count"], "drafts": d["drafts"], "experiences": d["experiences"],
            "recent": [{"id": x["id"], "title": x["title"], "ticket": x["ticket_id"] or 0,
                        "what": " · ".join(v for v in (x["equipment"], x["part"]) if v)} for x in d["recent"]]}
    return out


KINDS = {"brief": "每天小结", "breach": "规矩", "recurrence": "复发", "key_person": "关键人", "delivery": "交付风险",
         "watch": "风险监控", "safety_draft": "安全", "safety_stale": "安全", "consult": "会商",
         "standard": "标准做法", "handoff": "接手"}


def _view(a: dict, counts: dict[str, int], recent: dict[str, list[dict]] | None = None,
          known: dict[str, dict] | None = None) -> dict:
    d = a.get("domains") or {}
    default = agents.builtin_default(a["key"])
    state = agents.app_state(a)
    return {
        "key": a["key"], "name": a["name"], "role": a.get("role") or "", "enabled": a["enabled"],
        "builtin": a["builtin"], "persona": a.get("persona") or "", "tools": a.get("tools") or [],
        "duties": a.get("duties") or [], "recent": (recent or {}).get(a["key"], []),
        "knowledge": (known or {}).get(a["key"]),
        "categories": d.get("categories") or [], "keywords": d.get("keywords") or [],
        "equipment": d.get("equipment") or [], "parts": d.get("parts") or [],
        "app_id_env": a.get("app_id_env") or "", "app_secret_env": a.get("app_secret_env") or "",
        "app_state": state, "app_text": APP_STATES[state] if a["enabled"] else "已停用，它跟的单由 Collie 发言",
        "app_down": agents._down.get(a["key"], ""),
        "open": counts.get(a["key"], 0),
        "modified": bool(default) and (a["name"] != default["name"] or (a.get("role") or "") != default["role"]
                                       or (a.get("persona") or "") != default["persona"]
                                       or {k: d.get(k) or [] for k in ("categories", "keywords")} !=
                                       {k: default["domains"].get(k) or [] for k in ("categories", "keywords")}
                                       or bool(d.get("equipment")) or bool(d.get("parts"))
                                       or (a.get("duties") or []) != default.get("duties", [])),
    }


@router.get("/api/agents")
async def list_agents(user: dict = Depends(current)):
    counts = await _open_counts(user)
    recent = await _recent(user)
    known = await _knowledge(user)
    s = get_settings()
    return {"user": _me(user), "can_edit": user["role"] == "admin", "bot": s.bot_name,
            "categories": CATEGORIES, "collie_open": counts.get("", 0),
            "duties": [{"key": k, "name": n, "desc": d} for k, (n, d) in agents.DUTIES.items()],
            "brief_time": s.agent_brief_time,
            "agents": [_view(a, counts, recent, known) for a in agents.all_agents()]}


@router.get("/api/agents/route")
async def try_route(text: str = "", category: str = "", user: dict = Depends(current)):
    """试试归属：一句话（再选个类别）会归哪个助手，各助手得几分。"""
    ranked = agents.ranking(category=category, title=text[:200])
    top = agents.route(category=category, title=text[:200])
    return {"agent": agents.name_of(top) or get_settings().bot_name, "key": top,
            "scores": [{"name": a["name"], "score": n} for n, a in ranked[:5]]}


class AgentBody(BaseModel):
    name: str | None = None
    role: str | None = None
    persona: str | None = None
    enabled: bool | None = None
    categories: list[str] | None = None
    keywords: list[str] | None = None
    equipment: list[str] | None = None
    parts: list[str] | None = None
    tools: list[str] | None = None
    duties: list[str] | None = None
    app_id_env: str | None = None
    app_secret_env: str | None = None


def _fields(body: AgentBody, current_domains: dict | None = None) -> dict:
    data = body.model_dump(exclude_none=True)
    dom_keys = ("categories", "keywords", "equipment", "parts")
    if any(k in data for k in dom_keys):
        base = dict(current_domains or {})
        for k in dom_keys:
            if k in data:
                base[k] = data.pop(k)
        data["domains"] = base
    return data


@router.put("/api/agents/{key}")
async def save_agent(key: str, body: AgentBody, user: dict = Depends(current)):
    _admin(user)
    a = agents.get(key)
    if not a:
        raise HTTPException(404, "没有这个助手")
    ok, msg = await agents.update(key, _fields(body, a.get("domains")), user["open_id"])
    if not ok:
        raise HTTPException(400, msg)
    log.info("%s 改了岗位助手 %s", user["open_id"], key)
    return {"ok": True, "msg": msg}


@router.post("/api/agents")
async def add_agent(body: AgentBody, user: dict = Depends(current)):
    _admin(user)
    ok, msg, key = await agents.add(_fields(body), user["open_id"])
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "msg": msg, "key": key}


@router.delete("/api/agents/{key}")
async def delete_agent(key: str, user: dict = Depends(current)):
    _admin(user)
    ok, msg = await agents.remove(key, user["open_id"])
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "msg": msg}


@router.post("/api/agents/{key}/reset")
async def reset_agent(key: str, user: dict = Depends(current)):
    _admin(user)
    ok, msg = await agents.reset(key, user["open_id"])
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "msg": msg}
