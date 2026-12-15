"""看板的岗位助手页：每个助手管哪些事（类别、关键字、设备、件号）、管哪几项巡检、岗位说明、用哪个飞书应用发言，
能改、能停用；还能看到它最近说过的话（巡检提醒和每天小结）和它整理的知识（经验、标准做法），都只算看板范围里的群。
页面上方按 7/30/90 天比各助手的工作量、建议被采纳的比例和会商次数（`/admin/api/agents/stats`，见 _stats）。

岗位助手是全厂通用的：谁能打开看板谁就能看，改动只给全局管理员。
飞书应用只显示环境变量名和有没有配上，不显示值。
"""

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .. import agents, db, knowledge, tickets
from .. import timeutil as tu
from ..config import get_settings
from ..cards import span
from .api import _chats, _in, _median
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


# 「建议被采纳」由五类建议合起来算，每类只数有了结果的（还在等的、没人管过期收起的不算）
ADOPT_PARTS = {
    "drafts": ("提出的待确认单", "确认建单", "有人点了不用建单"),
    "methods": ("推荐的以前做法", "用上了", "没用上"),
    "people": ("推荐的负责人", "派给了推荐的人", "派给了别人"),
    "standards": ("起草的标准做法", "批准了", "不采用"),
    "consults": ("会商给的做法", "选了其中一个", "另写了结论"),
}
# agent_findings 里不算「巡检提醒」的：会商、起草标准做法、接手单各有自己的统计
NOT_REMINDERS = ("consult", "standard", "handoff")


def _blank() -> dict:
    return {"open": 0, "overdue": 0, "new": 0, "handoff": 0, "closed": 0, "spans": [], "due": 0, "on_time": 0,
            "asked": 0, "reminders": 0, "briefs": 0,
            "consult": {"lead": 0, "joined": 0, "decided": 0, "waiting": 0},
            "adopt": {k: [0, 0] for k in ADOPT_PARTS}}  # 每类 [采纳, 有结果]


async def _stats(user: dict, days: int) -> dict[str, dict]:
    """各助手（加上 Collie 自己，key 为空串）在最近 days 天的工作量、建议被采纳的情况和会商次数，只算看板范围里的群。
    工单按现在归谁算（改过类别、点名换过助手的单算到接手的助手）；已删除的自定义助手的旧单不算进任何一行。"""
    out = {a["key"]: _blank() for a in agents.all_agents()}
    out[""] = _blank()
    ids = [c["chat_id"] for c in await _chats(user)]
    if not ids:
        return out
    now = tu.now()
    since = now - days * 86400
    q = f"chat_id IN ({_in(ids)})"

    def row(key: str | None) -> dict | None:
        return out.get(key or "")

    # 工作量：在跟、超时、新接、结案、用时、按时
    for t in await db.fetchall(f"SELECT agent, status, due_at, created_at, confirmed_at, resolved_at, closed_at FROM tickets "
                               f"WHERE {q} AND (created_at>=? OR closed_at>=? OR "
                               "status IN ('draft','open','resolved'))", [*ids, since, since]):
        r = row(t["agent"])
        if r is None:
            continue
        if t["status"] in ("draft", "open", "resolved"):
            r["open"] += 1
            r["overdue"] += 1 if t["status"] == "open" and t["due_at"] and t["due_at"] < now else 0
        if t["created_at"] >= since and t["status"] != "dropped":
            r["new"] += 1
        if t["status"] == "closed" and (t["closed_at"] or 0) >= since:
            r["closed"] += 1
            r["spans"].append(span(t))
            if t["due_at"]:
                r["due"] += 1
                r["on_time"] += 1 if (t["resolved_at"] or t["closed_at"]) <= t["due_at"] else 0

    # 群里 @ 的问题由它答了几次；巡检提醒、接手、每天小结
    for m in await db.fetchall(f"SELECT agent, COUNT(*) AS n FROM messages WHERE {q} AND mentions_bot=1 "
                               "AND sender_type='user' AND created_at>=? GROUP BY agent", [*ids, since]):
        if (r := row(m["agent"])) is not None:
            r["asked"] += m["n"]
    for f in await db.fetchall(f"SELECT agent, kind, COUNT(*) AS n FROM agent_findings WHERE {q} AND created_at>=? "
                               "GROUP BY agent, kind", [*ids, since]):
        r = row(f["agent"])
        if r is None:
            continue
        if f["kind"] == "handoff":
            r["handoff"] += f["n"]
        elif f["kind"] not in NOT_REMINDERS:
            r["reminders"] += f["n"]
    for b in await db.fetchall(f"SELECT agent, COUNT(*) AS n FROM agent_briefs WHERE {q} AND created_at>=? "
                               "AND text!='' GROUP BY agent", [*ids, since]):
        if (r := row(b["agent"])) is not None:
            r["briefs"] += b["n"]

    # 采纳 1：识别出的待确认单，确认了算采纳，有人点「不用建单」算没采纳（和总览的识别准确率同一个口径）
    drafts = [t for t in await db.fetchall(
        f"SELECT t.id, t.agent, t.confirmed_at, e.detail FROM tickets t JOIN ticket_events e ON e.ticket_id=t.id "
        f"AND e.kind='create' WHERE t.{q} AND t.created_at>=?", [*ids, since])
        if db.json_dict(t["detail"]).get("status") == "draft"]
    dropped = {e["ticket_id"] for e in await db.fetchall(
        f"SELECT e.ticket_id FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id WHERE t.{q} AND t.created_at>=? "
        "AND e.kind='drop' AND e.actor!='bot'", [*ids, since])}
    for t in drafts:
        r = row(t["agent"])
        if r is not None and (t["confirmed_at"] or t["id"] in dropped):
            r["adopt"]["drafts"][1] += 1
            r["adopt"]["drafts"][0] += 1 if t["confirmed_at"] else 0

    # 采纳 2：建单时推荐的以前做法、标准做法，结案时判断用没用上（experience_uses），按单数
    used: dict[int, list] = {}
    for u in await db.fetchall(f"SELECT u.ticket_id, u.used, t.agent FROM experience_uses u JOIN tickets t "
                               f"ON t.id=u.ticket_id WHERE t.{q} AND u.created_at>=?", [*ids, since]):
        x = used.setdefault(u["ticket_id"], [u["agent"], 0])
        x[1] = x[1] or u["used"]
    for agent, ok in used.values():
        if (r := row(agent)) is not None:
            r["adopt"]["methods"][1] += 1
            r["adopt"]["methods"][0] += 1 if ok else 0

    # 采纳 3：卡片上「可能合适的人」：建单时没负责人、后来第一次定的负责人是不是推荐的那个
    sug = {t["id"]: t for t in await db.fetchall(
        f"SELECT id, agent, suggested_assignee FROM tickets WHERE {q} AND created_at>=? AND suggested_assignee!=''",
        [*ids, since])}
    if sug:
        first: dict[int, str] = {}
        for e in await db.fetchall(
                f"SELECT ticket_id, detail FROM ticket_events WHERE kind='update' AND undone=0 "
                f"AND ticket_id IN ({_in(list(sug))}) ORDER BY id", list(sug)):
            d = db.json_dict(e["detail"])
            before, after = d.get("before"), d.get("after")
            if (isinstance(before, dict) and before.get("assignee_open_id") == ""
                    and isinstance(after, dict) and after.get("assignee_open_id")):
                first.setdefault(e["ticket_id"], after["assignee_open_id"])
        for tid, a in first.items():
            t = sug[tid]
            if (r := row(t["agent"])) is not None:
                r["adopt"]["people"][1] += 1
                r["adopt"]["people"][0] += 1 if a == t["suggested_assignee"].partition("|")[0] else 0

    # 采纳 4：它起草的标准做法，批准过（后来被新版替换、停用的也算）算采纳，「不采用」算没采纳
    for s in await db.fetchall(f"SELECT agent, status, approved_at FROM standards WHERE {q} AND created_at>=? "
                               "AND (approved_at IS NOT NULL OR status='rejected')", [*ids, since]):
        if (r := row(s["agent"])) is not None:
            r["adopt"]["standards"][1] += 1
            r["adopt"]["standards"][0] += 1 if s["approved_at"] else 0

    # 会商：主持、参加的次数；定了的会商里，选了会商卡片上的做法算采纳（每个参加的助手都算一次），自己另写结论算没采纳
    for c in await db.fetchall(f"SELECT lead, agents, status, option FROM consults WHERE {q} AND created_at>=? "
                               "AND status!='failed'", [*ids, since]):
        try:
            keys = [str(k) for k in json.loads(c["agents"] or "[]")]
        except ValueError:
            keys = []
        for k in dict.fromkeys([c["lead"], *keys]):
            r = row(k) if k else None
            if r is None:
                continue
            r["consult"]["lead" if k == c["lead"] else "joined"] += 1
            if c["status"] == "decided":
                r["consult"]["decided"] += 1
                r["adopt"]["consults"][1] += 1
                r["adopt"]["consults"][0] += 1 if (c["option"] if c["option"] is not None else -1) >= 0 else 0
            elif c["status"] in ("running", "open"):
                r["consult"]["waiting"] += 1
    return out


def _stat_view(key: str, name: str, enabled: bool, r: dict) -> dict:
    parts = [{"key": k, "label": label, "yes": yes, "no": no, "adopted": r["adopt"][k][0], "judged": r["adopt"][k][1]}
             for k, (label, yes, no) in ADOPT_PARTS.items()]
    adopted = sum(p["adopted"] for p in parts)
    judged = sum(p["judged"] for p in parts)
    return {
        "key": key, "name": name, "enabled": enabled,
        "open": r["open"], "overdue": r["overdue"], "new": r["new"], "handoff": r["handoff"], "closed": r["closed"],
        "median": tu.duration(_median(r["spans"])) if r["closed"] else "—",
        "on_time": f"{r['on_time']}/{r['due']}" if r["due"] else "—",
        "asked": r["asked"], "reminders": r["reminders"], "briefs": r["briefs"], "consult": r["consult"],
        "adopt": {"rate": round(adopted / judged * 100) if judged else None, "adopted": adopted, "judged": judged,
                  "parts": parts},
    }


@router.get("/api/agents/stats")
async def agent_stats(days: int = 30, user: dict = Depends(current)):
    """工作量、建议被采纳的比例、会商次数：每个助手一行，最后一行是 Collie 自己跟的单（对照用）。"""
    days = max(1, min(days, 365))
    data = await _stats(user, days)
    rows = [_stat_view(a["key"], a["name"], bool(a["enabled"]), data[a["key"]]) for a in agents.all_agents()]
    rows.append(_stat_view("", get_settings().bot_name, True, data[""]))
    return {"days": days, "rows": rows}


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
