"""主动私信：
- 每人早间待办（PERSONAL_DIGEST_TIME，默认 08:30）：你负责的单、你协办的、你代理的、等你验收的、会签的、审批的、
  你在跟学的。没有就不发。请假的人（delegations.py）开头加一句「你在请假，单子李明在跟」，
  等他验收、会签、审批的算到代理人头上，代理人多一段「你代理的」。
  按人发（identity.py）：同一个人在飞书、钉钉、企业微信的账号上的事合成一份，发到他最近常用的那个账号。
- 管理者组织体检（每周一 WEEKLY_REPORT_TIME）：管的群这一周的关键数字，加模型写的「最该关注的 3 件事」，
  以及等批准的标准做法；配了 PUBLIC_BASE_URL 就附看板链接。同一个人也只发一份。
私信要求对方在应用的可用范围里；发不出去只记日志。
"""

import hashlib
import json
import logging
from collections import defaultdict

from . import approvals, cards, channels, db, delegations, identity, llm, people, roles, signoff, tickets
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

MANAGER_SYSTEM = """你在给工厂管理者写每周「组织体检」私信里最重要的一段。根据下面这一周的数据，挑出最该关注的 3 件事，
每件一句话，写清是什么、为什么要紧、建议谁做什么。只用数据里有的事实。只输出 JSON：{"points": ["……"]}"""


def _window(hhmm: str) -> int | None:
    """今天这个时间点；已经过了一小时以上（错过）或者还没到，返回 None。"""
    if not hhmm or hhmm == "off":
        return None
    try:
        at = tu.today_at(hhmm)
    except ValueError:
        return None
    return at if at <= tu.now() < at + 3600 else None


async def _line(t: dict) -> str:
    chat = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (t["chat_id"],))
    due = ""
    if t.get("due_at"):
        due = f"｜截止 {tu.fmt(t['due_at'])}" + (" <font color='red'>已超时</font>" if t["due_at"] < tu.now() else "")
    pri = "【高】" if t.get("priority") == "高" else ""
    return f"· #{t['id']} {pri}{t['title']}（{(chat or {}).get('name') or '私聊'}）{due}"


async def personal_due() -> None:
    if _window(get_settings().personal_digest_time) is None:
        return
    today = tu.day_start()
    if (await db.kv_get("digest_day", 0)) >= today:
        return
    await db.kv_set("digest_day", today)
    open_rows = await db.fetchall("SELECT * FROM tickets WHERE status='open' ORDER BY CASE WHEN due_at IS NULL THEN 1 "
                                  "ELSE 0 END, due_at")
    waiting = await db.fetchall("SELECT * FROM tickets WHERE status='resolved'")
    people_items: dict[str, dict[str, list[dict]]] = defaultdict(
        lambda: {"mine": [], "collab": [], "proxy": [], "accept": [], "sign": [], "approve": [], "follow": []})
    for t in open_rows:
        if t["assignee_open_id"]:
            people_items[t["assignee_open_id"]]["mine"].append(t)
            stand_in = await delegations.delegate_of(t["assignee_open_id"], t["chat_id"])
            if stand_in:  # 负责人请假：代理人那里也列一份
                people_items[stand_in]["proxy"].append(t)
        for c in tickets.collaborators_of(t):
            people_items[c]["collab"].append(t)
        for f in json.loads(t.get("followers") or "[]"):
            people_items[f]["follow"].append(t)
    for t in waiting:
        if signoff.pending(t):  # 要会签的单：等没签字的人，不等提出人
            for oid, rs in (await signoff.waiting_on(t)).items():
                people_items[oid]["sign"].append((t, rs))
        elif ask := await tickets.acceptors(t):  # 提出人（没有提出人的单是验收人）请假：算到代理人头上
            for oid in await delegations.route(ask, t["chat_id"]):
                people_items[oid]["accept"].append(t)
    for oid, pairs in (await approvals.waiting_on()).items():  # 轮到他那一级的审批
        people_items[oid]["approve"].extend(pairs)
    for ids in list(identity.group(people_items).values())[:300]:
        try:  # 一个人出错（名字、卡片）不耽误后面的人
            await _send_personal(ids, _combine([people_items[x] for x in ids]))
        except Exception:
            log.exception("给 %s 发早间待办失败", ids)


def _row(x) -> dict:
    return x[0] if isinstance(x, tuple) else x


def _combine(parts: list[dict[str, list]]) -> dict[str, list]:
    """同一个人几个账号上的事合在一起，同一张单（同一个审批）只列一次。"""
    out: dict[str, list] = {}
    for items in parts:
        for k, lst in items.items():
            have = out.setdefault(k, [])
            seen = {_row(x)["id"] for x in have}
            for x in lst:
                if _row(x)["id"] not in seen:
                    have.append(x)
                    seen.add(_row(x)["id"])
    return out


async def _send_personal(ids: list[str], items: dict[str, list]) -> None:
    """给一个人（ids 是他有事的那几个账号）发早间待办。"""
    sections = []
    if items["mine"]:
        sections.append("**今天要处理的**\n" + "\n".join([await _line(t) for t in items["mine"][:10]]))
    if items["collab"]:
        lines = []
        for t in items["collab"][:10]:
            owner = await people.name_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else "未定"
            lines.append(f"{await _line(t)}｜负责人 {owner}")
        sections.append("**你协办的**\n" + "\n".join(lines))
    if items["proxy"]:
        lines = []
        for t in items["proxy"][:10]:
            lines.append(f"{await _line(t)}｜代 {await people.name_of(t['assignee_open_id'], t['chat_id'])}")
        sections.append("**你代理的**（负责人请假，提醒和验收会找你）\n" + "\n".join(lines))
    if items["accept"]:
        sections.append("**等你验收的**\n" + "\n".join([await _line(t) for t in items["accept"][:10]]))
    if items["sign"]:
        sections.append("**等你会签的**\n" + "\n".join([f"{await _line(t)}｜签 {'、'.join(rs)}"
                                                      for t, rs in items["sign"][:10]]))
    if items["approve"]:
        lines = []
        for a, role in items["approve"][:10]:
            req = await people.name_of(a["requester"], a["chat_id"]) if a.get("requester") else "群里"
            lines.append(f"· {approvals.code(a['id'])} {a['kind']}：{a['title']}｜{req} 申请｜你批 {role}")
        sections.append("**等你审批的**\n" + "\n".join(lines))
    if items["follow"]:
        sections.append("**你在跟学的**\n" + "\n".join([await _line(t) for t in items["follow"][:5]]))
    if not sections:
        return
    for x in ids:
        leave = await delegations.leave_line(x)
        if leave:  # 他自己在请假：开头说一句谁在跟
            sections.insert(0, f"<font color='grey'>{leave}</font>")
            break
    to = await identity.preferred(ids)
    name = await people.name_of(to)
    card = cards.plain_card("\n\n".join(sections) + "\n\n<font color='grey'>处理完在群里的卡片上点「处理完了」，"
                                                      "或者在群里说一声。</font>", f"早上好，{name}", "blue")
    try:
        await channels.send_card_to_user(to, card)
    except channels.ChannelError as e:
        log.info("给 %s 发早间待办失败（可能不在应用可用范围里）：%s", name, e)


async def managers_due() -> None:
    s = get_settings()
    if tu.local().weekday() != 0 or _window(s.weekly_report_time) is None:
        return
    week = tu.day_start()
    if (await db.kv_get("manager_digest_day", 0)) >= week:
        return
    await db.kv_set("manager_digest_day", week)
    managers: set[str] = set(s.admin_open_ids)
    for c in await db.fetchall("SELECT * FROM chats"):
        if c.get("owner_open_id"):
            managers.add(c["owner_open_id"])
    managers.update(await roles.anyone_with(*roles.MANAGER_ROLES))
    for ids in list(identity.group(sorted(managers)).values())[:100]:  # 同一个人只发一份，发到常用的账号
        oid = await identity.preferred(ids)
        try:
            await send_manager_digest(oid)
        except Exception:
            log.exception("给 %s 发组织体检失败", oid)


# 同样的数据一小时内只让模型写一次：全局管理员和全厂主管看到的范围一样，周一一轮发下来数据完全相同
_points_cache: dict[str, tuple[int, list[str]]] = {}


async def build_manager_digest(oid: str) -> dict | None:
    from .admin.api import overview
    from .admin.auth import scope_for

    role, chats = await scope_for(oid)
    if chats is not None and not chats:
        return None
    d = await overview(days=7, user={"open_id": oid, "name": "", "role": role, "chats": chats})
    if not d["teams"]:
        return None
    k, v = d["kpis"], d["value"]
    facts = {
        "关键数字": {"新建": k["created"], "结案": k["closed"], "处理用时中位": k["median_handle"], "按时完成": k["on_time"],
                   "超时未结": k["overdue"], "以前做法被采用": k["reuse"]},
        "各团队": [{"群": t["name"], "处理中": t["open"], "超时": t["overdue"], "识别准确": t.get("precision")} for t in d["teams"]],
        "反复出问题": [{"对象": g["label"], "次数": g["count"], "有没有标准做法": bool(g["standard"])} for g in d["recurring"][:5]],
        "关键人风险": [{"对象": r["label"], "人": r["name"], "占比": f"{r['count']}/{r['total']}"} for r in d["risks"][:5]],
        "规矩没照做": [{"规矩": x["content"], "次数": x["breaches"]} for x in d["decisions"] if x["breaches"]],
        "等批准的标准做法": [s["title"] for s in d["standards"] if s["status"] == "draft"],
        "超时最久": [{"单": t["title"], "群": t["chat"], "超时": t["late"]} for t in d["overdue"][:5]],
        "Collie 做了": {"自动建单": v["auto_tickets"], "提醒": v["reminders"], "新经验": v["new_experiences"]},
    }
    body = json.dumps(facts, ensure_ascii=False)
    key = hashlib.sha1(body.encode()).hexdigest()
    for k_ in [k_ for k_, (at, _) in _points_cache.items() if tu.now() - at >= 3600]:
        _points_cache.pop(k_, None)
    points: list[str] = list(_points_cache[key][1]) if key in _points_cache else []
    if not points and llm.enabled():
        try:
            data = await llm.json_call(MANAGER_SYSTEM, body, purpose="digest")
            points = [str(x) for x in (data.get("points") or [])][:3]
            if points:
                _points_cache[key] = (tu.now(), points)
        except llm.LLMError as e:
            log.warning("写组织体检失败：%s", e)
    lines = [f"**这一周** 新建 {k['created']}　结案 {k['closed']}　超时未结 "
             + (f"<font color='red'>{k['overdue']}</font>" if k["overdue"] else "0")
             + f"　按时完成 {k['on_time']}　处理用时中位 {k['median_handle']}"]
    if points:
        lines.append("\n**最该关注的**\n" + "\n".join(f"{i + 1}. {p}" for i, p in enumerate(points)))
    pending = [s for s in d["standards"] if s["status"] == "draft"]
    if pending:
        lines.append("\n**等你批准的标准做法**\n" + "\n".join(f"· S-{s['id']} {s['title']}（{s['chat']}）" for s in pending))
    base = get_settings().public_base_url
    if base:
        lines.append(f"\n[打开管理者看板]({base.rstrip('/')}/admin)")
    return cards.plain_card("\n".join(lines), "本周组织体检", "purple")


async def send_manager_digest(oid: str) -> bool:
    card = await build_manager_digest(oid)
    if not card:
        return False
    try:
        await channels.send_card_to_user(oid, card)
        return True
    except channels.ChannelError as e:
        log.info("给 %s 发组织体检失败：%s", oid, e)
        return False
