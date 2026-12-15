"""管理者看板的数据：跨群看积压、用时、反复出问题的地方、关键人风险、谁懂什么、标准做法和规矩。"""

import json
from collections import defaultdict
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from .. import db, decisions as decisions_mod, expertise, identity, learning, mentoring, people, usage
from .. import timeutil as tu
from ..cards import STATUS
from .auth import COOKIE, current, verify

router = APIRouter(prefix="/admin")
PAGE = Path(__file__).parent / "static" / "index.html"


@router.get("", response_class=HTMLResponse)
async def page(request: Request):
    if not verify(request.cookies.get(COOKIE)):
        return RedirectResponse("/admin/login", status_code=302)
    return HTMLResponse(PAGE.read_text(encoding="utf-8"))


def _median(xs: list[int]) -> int | None:
    xs = sorted(x for x in xs if x is not None and x >= 0)
    return xs[len(xs) // 2] if xs else None


def _span(t: dict) -> int | None:
    end = t.get("resolved_at") or t.get("closed_at")
    start = t.get("confirmed_at") or t.get("created_at")
    return end - start if end and start else None


async def _chats(user: dict) -> list[dict]:
    rows = await db.fetchall("SELECT * FROM chats ORDER BY name")
    rows = [r for r in rows if r.get("name")]  # 私聊会话没有群名
    if user["chats"] is None:
        return rows
    return [r for r in rows if r["chat_id"] in user["chats"]]


def _precision(rows: list[dict], human_drop: set, bot_drop: set) -> dict:
    confirmed = sum(1 for r in rows if r["confirmed_at"])
    rejected = sum(1 for r in rows if r["id"] in human_drop and not r["confirmed_at"])
    expired = sum(1 for r in rows if r["id"] in bot_drop and not r["confirmed_at"])
    judged = confirmed + rejected
    return {"recognized": len(rows), "confirmed": confirmed, "rejected": rejected, "expired": expired,
            "precision": f"{round(confirmed / judged * 100)}%" if judged else "—"}


def _in(ids: list[str]) -> str:
    return ",".join("?" * len(ids)) or "''"


@router.get("/api/overview")
async def overview(days: int = 30, user: dict = Depends(current)) -> dict:
    days = max(1, min(days, 365))
    chats = await _chats(user)
    ids = [c["chat_id"] for c in chats]
    names = {c["chat_id"]: c["name"] for c in chats}
    now = tu.now()
    since = now - days * 86400
    q = f"chat_id IN ({_in(ids)})"
    # 只取用到的列：近 86 天的单可能有几万张，描述、进展、同步记录这些长字段不用读
    tickets = await db.fetchall(f"SELECT id, chat_id, status, source, title, priority, category, equipment, part, "
                                f"assignee_open_id, due_at, created_at, confirmed_at, resolved_at, closed_at "
                                f"FROM tickets WHERE {q} AND status!='dropped' AND "
                                f"(created_at>=? OR closed_at>=? OR status IN ('draft','open','resolved'))",
                                [*ids, since - 56 * 86400, since])
    created = [t for t in tickets if t["created_at"] >= since]
    closed = [t for t in tickets if t["status"] == "closed" and (t["closed_at"] or 0) >= since]
    opened = [t for t in tickets if t["status"] == "open"]
    overdue = [t for t in opened if t["due_at"] and t["due_at"] < now]
    waiting = [t for t in tickets if t["status"] == "resolved"]
    with_due = [t for t in closed if t["due_at"]]
    on_time = [t for t in with_due if (t["resolved_at"] or t["closed_at"]) <= t["due_at"]]

    uses = await db.fetchall(f"SELECT u.* FROM experience_uses u JOIN tickets t ON t.id=u.ticket_id WHERE t.{q} "
                             "AND u.created_at>=?", [*ids, since])
    judged_tickets = {u["ticket_id"] for u in uses}
    used_tickets = {u["ticket_id"] for u in uses if u["used"]}
    worked_tickets = {u["ticket_id"] for u in uses if u["used"] and u["worked"]}

    kpis = {
        "created": len(created), "closed": len(closed),
        "median_handle": tu.duration(_median([_span(t) for t in closed])) if closed else "—",
        "on_time": f"{len(on_time)}/{len(with_due)}" if with_due else "—",
        "on_time_rate": round(len(on_time) / len(with_due) * 100) if with_due else None,
        "overdue": len(overdue), "waiting": len(waiting),
        "reuse": f"{len(used_tickets)}/{len(judged_tickets)}" if judged_tickets else "—",
        "reuse_rate": round(len(used_tickets) / len(judged_tickets) * 100) if judged_tickets else None,
        "reuse_worked": len(worked_tickets),
    }

    # 最近 8 周，按周一分周
    start_week = tu.local(now) - timedelta(days=tu.local(now).weekday())
    start_week = start_week.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(weeks=7)
    trend = []
    for i in range(8):
        a = int((start_week + timedelta(weeks=i)).timestamp())
        b = int((start_week + timedelta(weeks=i + 1)).timestamp())
        trend.append({"week": (start_week + timedelta(weeks=i)).strftime("%m-%d"),
                      "created": sum(1 for t in tickets if a <= t["created_at"] < b),
                      "closed": sum(1 for t in tickets if t["status"] == "closed" and a <= (t["closed_at"] or 0) < b)})

    # 识别准确率：群聊自动识别的草稿里，确认建单的占「确认 + 群里的人亲手否掉」的比例；没人管、过期收起的单独算
    drop_events = await db.fetchall(f"SELECT e.ticket_id, e.actor FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                                     f"WHERE t.{q} AND e.kind='drop' AND t.created_at>=?", [*ids, since])
    human_drop = {e["ticket_id"] for e in drop_events if e["actor"] != "bot"}
    bot_drop = {e["ticket_id"] for e in drop_events if e["actor"] == "bot"}
    recog_rows = await db.fetchall(f"SELECT id, chat_id, status, confirmed_at FROM tickets WHERE {q} AND created_at>=? "
                                   "AND source IN ('chat','meeting','alarm')", [*ids, since])

    by_chat: dict[str, list[dict]] = defaultdict(list)  # 先按群分好（以前每个群把全部单过一遍）
    for t in tickets:
        by_chat[t["chat_id"]].append(t)
    recog_by_chat: dict[str, list[dict]] = defaultdict(list)
    for r in recog_rows:
        recog_by_chat[r["chat_id"]].append(r)
    teams = []
    for c in chats:
        ct = by_chat.get(c["chat_id"], [])
        cc = [t for t in ct if t["status"] == "closed" and (t["closed_at"] or 0) >= since]
        teams.append({
            "chat_id": c["chat_id"], "name": c["name"], "external": bool(c.get("external")),
            "open": sum(1 for t in ct if t["status"] == "open"),
            "overdue": sum(1 for t in ct if t["status"] == "open" and t["due_at"] and t["due_at"] < now),
            "waiting": sum(1 for t in ct if t["status"] == "resolved"),
            "drafts": sum(1 for t in ct if t["status"] == "draft"),
            "created": sum(1 for t in ct if t["created_at"] >= since), "closed": len(cc),
            "median_handle": tu.duration(_median([_span(t) for t in cc])) if cc else "—",
            **_precision(recog_by_chat.get(c["chat_id"], []), human_drop, bot_drop),
        })
    teams.sort(key=lambda x: (-x["overdue"], -x["open"]))

    # 反复出问题：同一设备或件号在这段时间里出了两次以上
    groups: dict[str, dict] = {}
    for t in [t for t in tickets if t["created_at"] >= since]:
        for kind, label in (("equipment", "设备"), ("part", "件号")):
            if not t[kind]:
                continue
            k = f"{kind}:{expertise.norm(t[kind])}"
            g = groups.setdefault(k, {"label": t[kind], "kind": label, "tickets": []})
            g["tickets"].append({"id": t["id"], "title": t["title"], "chat": names.get(t["chat_id"], "")})
    recurring = []
    approved = await db.fetchall(f"SELECT * FROM standards WHERE status='approved' AND {q}", ids)  # 只查一次
    for g in sorted(groups.values(), key=lambda g: -len(g["tickets"])):
        if len(g["tickets"]) < 2 or len(recurring) >= 8:
            break
        def covers(sd: dict) -> bool:  # 设备常写成整条线，按设备只认同名；件号可以包含
            if g["kind"] == "设备":
                return bool(sd["equipment"]) and expertise.norm(sd["equipment"]) == expertise.norm(g["label"])
            return expertise.same(g["label"], sd["part"])
        std = [sd for sd in approved if covers(sd)]
        recurring.append({**g, "count": len(g["tickets"]), "standard": f"S-{std[0]['id']}" if std else ""})

    risks = []
    for r in await expertise.concentration(ids, 90):
        risks.append({**r, "name": await people.name_of(r["open_id"])})

    handled: dict[str, list[dict]] = defaultdict(list)  # 按人（identity.py）：几个平台的账号算一个人
    first: dict[str, str] = {}
    for t in closed:
        if t["assignee_open_id"]:
            handled[identity.key(t["assignee_open_id"])].append(t)
            first.setdefault(identity.key(t["assignee_open_id"]), t["assignee_open_id"])
    team_people = []
    for k, ts in sorted(handled.items(), key=lambda x: -len(x[1]))[:10]:
        oid = first[k]
        areas: dict[str, int] = defaultdict(int)
        for t in ts:
            for k in ("equipment", "part"):
                if t[k]:
                    areas[t[k]] += 1
        team_people.append({"name": await people.name_of(oid), "closed": len(ts),
                            "median": tu.duration(_median([_span(t) for t in ts])),
                            "areas": [a for a, _ in sorted(areas.items(), key=lambda x: -x[1])[:3]]})

    stds = await db.fetchall(f"SELECT * FROM standards WHERE {q} AND status IN ('draft','approved') ORDER BY "
                             "CASE status WHEN 'draft' THEN 0 ELSE 1 END, updated_at DESC LIMIT 20", ids)
    s_stats = await learning.use_stats("standard", [s["id"] for s in stds])
    standards = [{"id": s["id"], "title": s["title"], "status": s["status"], "version": s["version"],
                  "chat": names.get(s["chat_id"], ""), "applies": s["applies"], "steps": json.loads(s["steps"] or "[]"),
                  "sources": len(json.loads(s["experience_ids"] or "[]")), "reason": s["reason"],
                  "supersedes": s["supersedes"], "used": s_stats.get(s["id"], {}).get("used", 0)} for s in stds]

    decs = await db.fetchall(f"SELECT * FROM decisions WHERE {q} AND status='active' ORDER BY id DESC LIMIT 12", ids)
    breaches = await decisions_mod.breach_counts(ids, since)
    decisions = [{"id": d["id"], "content": d["content"], "chat": names.get(d["chat_id"], ""),
                  "by": await people.name_of(d["decided_by"]) if d["decided_by"] else "", "reason": d.get("reason") or "",
                  "breaches": breaches.get(d["id"], 0),
                  "date": tu.local(d["created_at"]).strftime("%m-%d")} for d in decs]

    # 跨团队协作：同步到别的群的单（抢修群不算跨团队）
    link_rows = await db.fetchall(f"SELECT l.chat_id AS to_chat, t.* FROM ticket_links l JOIN tickets t ON t.id=l.ticket_id "
                                  f"WHERE t.{q} AND l.created_at>=? AND l.kind='link'", [*ids, since])
    pairs: dict[tuple, dict] = {}
    for r in link_rows:
        k = (names.get(r["chat_id"], "其他群"), names.get(r["to_chat"], "其他群"))
        g = pairs.setdefault(k, {"from": k[0], "to": k[1], "count": 0, "open": 0})
        g["count"] += 1
        g["open"] += 1 if r["status"] in ("draft", "open", "resolved") else 0
    linked_ids = {r["id"] for r in link_rows}
    collab = {"pairs": sorted(pairs.values(), key=lambda x: -x["count"]),
              "linked_median": tu.duration(_median([_span(t) for t in closed if t["id"] in linked_ids]))
              if any(t["id"] in linked_ids for t in closed) else "—",
              "other_median": tu.duration(_median([_span(t) for t in closed if t["id"] not in linked_ids])) if closed else "—"}

    # Collie 帮了多少忙
    auto = [t for t in created if t["source"] in ("chat", "meeting", "alarm") and t["confirmed_at"]]
    reminders = await db.fetchone(f"SELECT COUNT(*) AS n FROM ticket_events e JOIN tickets t ON t.id=e.ticket_id "
                                  f"WHERE t.{q} AND e.kind='remind' AND e.created_at>=?", [*ids, since])
    queries = await db.fetchone(f"SELECT COUNT(*) AS n FROM data_queries WHERE chat_id IN ({_in(ids)}) AND created_at>=? "
                                "AND error=''", [*ids, since])
    value = {
        "auto_tickets": len(auto), "reminders": (reminders or {}).get("n", 0),
        # 不比「用了和没用」的处理用时：两边多半不是同一类问题，比出来会误导
        "reused": len(used_tickets), "reused_worked": len(worked_tickets),
        "rootfix": sum(1 for t in created if t["category"] == "改进"),
        "new_experiences": (await db.fetchone(f"SELECT COUNT(*) AS n FROM experiences WHERE {q} AND created_at>=?",
                                              [*ids, since]) or {}).get("n", 0),
        "new_standards": (await db.fetchone(f"SELECT COUNT(*) AS n FROM standards WHERE {q} AND status='approved' "
                                            "AND approved_at>=?", [*ids, since]) or {}).get("n", 0),
        "new_rules": (await db.fetchone(f"SELECT COUNT(*) AS n FROM decisions WHERE {q} AND created_at>=? "
                                        "AND status!='revoked'", [*ids, since]) or {}).get("n", 0),
        "data_queries": (queries or {}).get("n", 0),
    }
    mentor_rows = await mentoring.progress(ids)

    overdue_list = []
    for t in sorted(overdue, key=lambda t: t["due_at"])[:15]:
        overdue_list.append({"id": t["id"], "title": t["title"], "chat": names.get(t["chat_id"], ""),
                             "assignee": await people.name_of(t["assignee_open_id"]) if t["assignee_open_id"] else "未定",
                             "late": tu.duration(now - t["due_at"]), "priority": t["priority"]})

    exp_total = await db.fetchone(f"SELECT COUNT(*) AS n FROM experiences WHERE {q} AND outdated_at=0", ids)
    return {
        "user": {"name": user.get("name"), "role": user["role"]}, "days": days, "now": tu.fmt_model(now),
        "kpis": kpis, "trend": trend, "teams": teams, "recurring": recurring, "risks": risks, "people": team_people,
        "standards": standards, "decisions": decisions, "overdue": overdue_list,
        "collab": collab, "value": value, "mentoring": mentor_rows,
        "experiences": (exp_total or {}).get("n", 0),
        "status_labels": {k: v[0] for k, v in STATUS.items()},
        # 模型用量和费用是全公司的账，只给全局管理员
        "usage": await usage.summary(days) if user["role"] == "admin" else None,
    }


class Decide(BaseModel):
    approve: bool


@router.post("/api/standards/{sid}/decide")
async def decide(sid: int, body: Decide, user: dict = Depends(current)) -> dict:
    s = await learning.get_standard(sid)
    if not s or (user["chats"] is not None and s["chat_id"] not in user["chats"]):
        raise HTTPException(404, "没有这份标准做法")
    ok, msg = await learning.decide_standard(sid, user["open_id"], body.approve)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}
