"""交接班摘要：群设置了班次（比如 08:00、20:00），到点把这一班的情况交给下一班。

内容：本班重点（模型从这一班的群消息里写 2–4 条）、交给下一班的单、等验收和待确认的、本班结案的、本班新定的规矩。
设了班次的群默认不再发日报（除非另外设了日报时间）。
"""

import logging
from datetime import timedelta

from . import cards, channels, db, llm, people
from . import timeutil as tu

log = logging.getLogger(__name__)

SYSTEM = """你在写工厂交接班摘要里的「本班重点」。根据这一班的群消息，用 2–4 条写清下一班需要知道的事：现场现在是什么状态、已经做了哪些处置、还有哪些风险要盯。
只写消息里有的事实，不推测；工单列表会另外列出，不用重复每张单。只输出 JSON：{"points": ["……"]}"""


def boundaries(shifts: list[str], now: int) -> tuple[int, int] | None:
    """最近一次交班时间，以及它之前的那一次（这一班的开始）。"""
    times = []
    base = tu.local(now)
    for day in (-2, -1, 0):
        d = base + timedelta(days=day)
        for hhmm in shifts:
            try:  # 旧数据里可能有「24:00」这种：跳过，不让整轮 worker 出错
                times.append(int(d.replace(hour=int(hhmm.split(":")[0]), minute=int(hhmm.split(":")[1]),
                                           second=0, microsecond=0).timestamp()))
            except (ValueError, IndexError, AttributeError):
                continue
    past = sorted(t for t in set(times) if t <= now)
    if len(past) < 2:
        return None
    return past[-1], past[-2]


def upcoming(shifts: list[str], now: int, n: int = 2) -> list[int]:
    """接下来的 n 次交班时间（设备告警派单的「本班次内」取第一个）。没设班次返回 []。"""
    times = set()
    base = tu.local(now)
    for day in (0, 1, 2):
        d = base + timedelta(days=day)
        for hhmm in shifts:
            try:
                times.add(int(d.replace(hour=int(hhmm.split(":")[0]), minute=int(hhmm.split(":")[1]),
                                        second=0, microsecond=0).timestamp()))
            except (ValueError, IndexError, AttributeError):
                continue
    return sorted(t for t in times if t > now)[:n]


async def _points(chat_id: str, since: int, until: int) -> list[str]:
    from .extractor import is_trivial
    msgs = await db.fetchall("SELECT * FROM messages WHERE chat_id=? AND created_at>=? AND created_at<? "
                             "AND sender_type='user' ORDER BY id LIMIT 200", (chat_id, since, until))
    msgs = [m for m in msgs if not is_trivial(m["text"])]  # 「收到」「好的」不算这一班说过的事
    if len(msgs) < 3 or not llm.enabled():
        return []
    lines = []
    for m in msgs:
        lines.append(f"{tu.fmt(m['created_at'], with_date=False)} {await people.name_of(m['sender_open_id'], chat_id)}："
                     f"{(m['text'] or '')[:200]}")
    try:
        data = await llm.json_call(SYSTEM, "\n".join(lines)[-12000:], purpose="handover")
    except llm.LLMError as e:
        log.warning("写本班重点失败：%s", e)
        return []
    return [str(x) for x in (data.get("points") or []) if str(x).strip()][:4]


async def build(chat_id: str, since: int, until: int) -> tuple[str, bool]:
    created = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND created_at>=? AND created_at<? "
                                "AND status!='dropped' ORDER BY id", (chat_id, since, until))
    closed = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND status='closed' AND closed_at>=? AND closed_at<? "
                               "ORDER BY id", (chat_id, since, until))
    active = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND status IN ('draft','open','resolved') "
                               "ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, due_at, id", (chat_id,))
    rules = await db.fetchall("SELECT * FROM decisions WHERE chat_id=? AND created_at>=? AND created_at<? "
                              "AND status='active' ORDER BY id", (chat_id, since, until))
    points = await _points(chat_id, since, until)
    if not (created or closed or active or rules or points):
        return "", False

    async def who(oid: str) -> str:
        return await people.name_of(oid, chat_id) if oid else "未定"

    now = tu.now()
    opened = [t for t in active if t["status"] == "open"]
    out = [f"**{tu.local(since).strftime('%m-%d %H:%M')} – {tu.local(until).strftime('%H:%M')}**　"
           f"本班新建 {len(created)}　结案 {len(closed)}　交给下一班 {len(opened)}"]
    if points:
        out.append("\n**本班重点**\n" + "\n".join(f"· {p}" for p in points))
    if opened:
        out.append("\n**交给下一班**")
        for t in opened[:15]:
            late = " <font color='red'>已超时</font>" if t.get("due_at") and t["due_at"] < now else ""
            pri = "【高】" if t.get("priority") == "高" else ""
            out.append(f"· #{t['id']} {pri}{t['title']}｜{await who(t['assignee_open_id'])}｜截止 {tu.fmt(t.get('due_at'))}{late}")
    waiting = [t for t in active if t["status"] == "resolved"]
    if waiting:
        from . import signoff, tickets

        async def waits(t: dict) -> str:  # 会签的单写还差哪些角色；没有提出人的单等的是验收人
            if signoff.pending(t):
                return "会签还差 " + "、".join(signoff.pending(t))
            ask = await tickets.acceptors(t)
            return "等 " + ("、".join([await who(x) for x in ask]) if ask else "未定")
        out.append("\n**等验收**\n" + "\n".join(
            [f"· #{t['id']} {t['title']}｜{await waits(t)}" for t in waiting[:8]]))
    drafts = [t for t in active if t["status"] == "draft"]
    if drafts:
        out.append("\n**还没确认的**\n" + "\n".join(f"· #{t['id']} {t['title']}" for t in drafts[:8]))
    if closed:
        out.append("\n**本班结案**\n" + "\n".join(f"· #{t['id']} {t['title']}" for t in closed[:10]))
    if rules:
        out.append("\n**本班新定的规矩**\n" + "\n".join(f"· D-{d['id']} {d['content']}" for d in rules))
    return "\n".join(out), True


async def due() -> None:
    """worker 每轮调用：哪个群到了交班时间就发。错过一小时不补发。"""
    now = tu.now()
    for chat in await db.fetchall("SELECT * FROM chats"):
        shifts = people.settings_of(chat).get("shifts") or []
        if not shifts or not people.is_active(chat):
            continue
        b = boundaries(shifts, now)
        if not b:
            continue
        at, start = b
        if (chat.get("last_handover_at") or 0) >= at or now - at > 3600:
            continue
        await db.execute("UPDATE chats SET last_handover_at=? WHERE chat_id=?", (at, chat["chat_id"]))
        text, has = await build(chat["chat_id"], start, at)
        if not has:
            continue
        try:
            await channels.send_card(chat["chat_id"], cards.plain_card(text, f"交接班 · {chat.get('name') or ''}".strip(" ·"),
                                                                     "orange"))
        except channels.ChannelError as e:
            log.warning("群 %s 交接班摘要发送失败：%s", chat["chat_id"], e)
