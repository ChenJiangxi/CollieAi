"""谁懂什么：从已结案的工单里算出每个人处理过哪些设备、件号、工序。

用在三处：没人认领时建议负责人；@Collie「谁懂 540T」「李明擅长什么」；看板上的关键人风险（某类问题几乎都压在一个人身上）。
设备、件号的写法常不统一（「B线」「冲压 B 线」），比较时去掉空格和符号，再看谁包含谁。
按人汇总（identity.py）：同一个人在飞书、钉钉、企业微信上处理的单算在一起；结果里的 open_id 是他最近处理那张单用的账号。
"""

import re
from collections import defaultdict

from . import db, identity
from . import timeutil as tu


def norm(s: str | None) -> str:
    return re.sub(r"[\s·\-_/（）()]+", "", (s or "")).lower()


def same(a: str | None, b: str | None) -> bool:
    """同一个设备或件号。名字入库前已经统一成标准名（entities），这里按去掉空格符号后相等来比：
    用包含关系会把「冲压 B 线」（整条线）和「冲压 B 线 540T」（其中一台）算成同一个。"""
    na, nb = norm(a), norm(b)
    return bool(na and nb and na == nb)


async def variants(field: str, value: str) -> list[str]:
    """工单的 equipment 或 part 列里，和 value 是同一个东西（same() 为真）的各种写法。
    先取这些写法再在 SQL 里按它们筛，比把单全取出来逐张 same() 快：不同写法只有几百种，取这一列走索引。"""
    if field not in ("equipment", "part") or not norm(value):
        return []
    rows = await db.fetchall(f"SELECT DISTINCT {field} AS v FROM tickets WHERE {field}!=''")
    return [r["v"] for r in rows if same(value, r["v"])]


async def _closed(chat_ids: list[str] | None, days: int, where: str = "", extra: list | tuple = ()) -> list[dict]:
    """近 days 天结案、有处理人的单。where 是追加的条件（以 AND 开头，参数放 extra）。"""
    params: list = [tu.now() - days * 86400]
    scope = ""
    if chat_ids is not None:
        if not chat_ids:
            return []
        scope = f" AND chat_id IN ({','.join('?' * len(chat_ids))})"
        params += chat_ids
    return await db.fetchall(
        "SELECT id, chat_id, title, assignee_open_id, equipment, part, process, category, result, created_at,"
        " confirmed_at, resolved_at, closed_at FROM tickets WHERE status='closed' AND assignee_open_id!=''"
        f" AND closed_at>?{scope}{where} ORDER BY closed_at DESC", [*params, *extra])


async def experts_for(equipment: str = "", part: str = "", process: str = "", category: str = "",
                      chat_ids: list[str] | None = None, days: int = 365) -> list[dict]:
    """按同设备、同件号、同工序打分，返回 [{open_id, count, score, examples}]，分高的在前。"""
    if not (equipment or part or process):
        return []
    # 只按工序相同不算懂，所以只取同设备或同件号的单（以前把一年的结案单全取出来再逐张比）
    cond, extra = [], []
    for field, value in (("equipment", equipment), ("part", part)):
        if names := await variants(field, value):
            cond.append(f"{field} IN ({','.join('?' * len(names))})")
            extra += names
    if not cond:
        return []
    people: dict[str, dict] = {}
    for t in await _closed(chat_ids, days, f" AND ({' OR '.join(cond)})", extra):
        score = 0.0
        if equipment and same(equipment, t["equipment"]):
            score += 3
        if part and same(part, t["part"]):
            score += 3
        if score == 0:
            continue  # 只按工序或类别相同不算懂这件事
        if process and same(process, t["process"]):
            score += 1
        if category and category == t["category"]:
            score += 0.5
        p = people.setdefault(identity.key(t["assignee_open_id"]), {"open_id": t["assignee_open_id"], "count": 0,
                                                                    "score": 0.0, "examples": []})
        p["count"] += 1
        p["score"] += score
        if len(p["examples"]) < 3:
            p["examples"].append({"id": t["id"], "title": t["title"]})
    return sorted(people.values(), key=lambda p: (-p["score"], -p["count"]))


async def suggest_assignee(t: dict, chat_ids: list[str] | None) -> tuple[str, int]:
    """没人认领的新单：处理过两次以上同类问题、而且在这个群里的人（返回他在这个群里的账号）。"""
    members = {r["open_id"] for r in await db.fetchall("SELECT open_id FROM members WHERE chat_id=?", (t["chat_id"],))}
    for p in await experts_for(t.get("equipment") or "", t.get("part") or "", t.get("process") or "",
                               t.get("category") or "", chat_ids):
        here = identity.pick_in(p["open_id"], members)
        if p["count"] >= 2 and here:
            return here, p["count"]
    return "", 0


async def find(topic: str, chat_ids: list[str] | None, days: int = 365) -> list[dict]:
    """「谁懂 540T」：标题、设备、件号、工序、处理结果里提到这个词的已结案工单，按处理人汇总。"""
    key = norm(topic)
    if not key:
        return []
    people: dict[str, dict] = {}
    for t in await _closed(chat_ids, days):
        hay = norm(" ".join(str(t[k] or "") for k in ("title", "equipment", "part", "process", "result")))
        if key not in hay:
            continue
        p = people.setdefault(identity.key(t["assignee_open_id"]), {"open_id": t["assignee_open_id"], "count": 0,
                                                                    "examples": []})
        p["count"] += 1
        if len(p["examples"]) < 3:
            p["examples"].append({"id": t["id"], "title": t["title"], "date": tu.fmt_model(t["closed_at"])[:10]})
    return sorted(people.values(), key=lambda p: -p["count"])


def _top(counter: dict[str, int], n: int = 5) -> list[dict]:
    return [{"name": k, "count": v} for k, v in sorted(counter.items(), key=lambda x: -x[1])[:n]]


async def profile(open_id: str, chat_ids: list[str] | None, days: int = 365) -> dict:
    """一个人处理过什么（他各平台的账号合在一起）：总数、近 90 天、常碰的设备/件号/工序/类别、处理用时中位数。"""
    mine = list(dict.fromkeys(identity.aliases(open_id)))
    rows = await _closed(chat_ids, days, f" AND assignee_open_id IN ({','.join('?' * len(mine))})", mine)
    by = {k: defaultdict(int) for k in ("equipment", "part", "process", "category")}
    spans = []
    for t in rows:
        for k in by:
            if t[k]:
                by[k][t[k]] += 1
        start = t["confirmed_at"] or t["created_at"]
        end = t["resolved_at"] or t["closed_at"]
        if end and start:
            spans.append(end - start)
    spans.sort()
    recent = [t for t in rows if t["closed_at"] > tu.now() - 90 * 86400]
    return {
        "closed": len(rows), "closed_90d": len(recent),
        "median_seconds": spans[len(spans) // 2] if spans else None,
        "equipment": _top(by["equipment"]), "part": _top(by["part"]), "process": _top(by["process"]),
        "category": _top(by["category"]),
        "recent": [{"id": t["id"], "title": t["title"], "date": tu.fmt_model(t["closed_at"])[:10]} for t in rows[:5]],
    }


async def concentration(chat_ids: list[str] | None, days: int = 90, min_cases: int = 4,
                        share: float = 0.75) -> list[dict]:
    """关键人风险：同一设备或件号的问题够多、而且大部分是同一个人处理的。"""
    groups: dict[str, dict] = {}
    latest: dict[str, str] = {}  # 人 -> 他最近处理时用的账号
    for t in await _closed(chat_ids, days):
        latest.setdefault(identity.key(t["assignee_open_id"]), t["assignee_open_id"])
        for kind in ("equipment", "part"):
            if not t[kind]:
                continue
            k = f"{kind}:{norm(t[kind])}"
            g = groups.setdefault(k, {"label": t[kind], "kind": "设备" if kind == "equipment" else "件号",
                                      "total": 0, "by": defaultdict(int)})
            g["total"] += 1
            g["by"][identity.key(t["assignee_open_id"])] += 1
    out = []
    for g in groups.values():
        if g["total"] < min_cases:
            continue
        who, n = max(g["by"].items(), key=lambda x: x[1])
        if n / g["total"] >= share:
            out.append({"label": g["label"], "kind": g["kind"], "total": g["total"], "open_id": latest.get(who, who),
                        "count": n})
    return sorted(out, key=lambda x: -x["total"])
