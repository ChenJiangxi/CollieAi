"""群日报：今天新建、结案、处理中（含超时）、待验收、待确认。用名字，不 @ 人。"""

from . import cards, db, people
from . import timeutil as tu


async def build(chat_id: str) -> tuple[str, bool]:
    """返回（lark_md 文本, 今天有没有内容）。"""
    start = tu.day_start()
    now = tu.now()
    created = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND created_at>=? AND status!='dropped'",
                                (chat_id, start))
    closed = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND status='closed' AND closed_at>=? ORDER BY closed_at",
                               (chat_id, start))
    active = await db.fetchall(
        "SELECT * FROM tickets WHERE chat_id=? AND status IN ('open','resolved','draft') "
        "ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, due_at, id", (chat_id,))
    opened = [t for t in active if t["status"] == "open"]
    overdue = [t for t in opened if t.get("due_at") and t["due_at"] < now]
    resolved = [t for t in active if t["status"] == "resolved"]
    drafts = [t for t in active if t["status"] == "draft"]
    if not (created or closed or active):
        return "", False

    async def who(oid: str) -> str:
        return await people.name_of(oid, chat_id) if oid else "未定"

    out = [f"**今天新建** {len(created)}　**今天结案** {len(closed)}　**处理中** {len(opened)}"
           + (f"（<font color='red'>超时 {len(overdue)}</font>）" if overdue else "")
           + f"　**待验收** {len(resolved)}　**待确认** {len(drafts)}"]
    if opened:
        out.append("\n**处理中**")
        for t in opened[:20]:
            late = " <font color='red'>超时</font>" if t in overdue else ""
            out.append(f"· #{t['id']} {t['title']}｜{await who(t['assignee_open_id'])}｜截止 {tu.fmt(t.get('due_at'))}{late}")
    if resolved:
        out.append("\n**待验收**")
        for t in resolved[:10]:
            left = cards.signoff_pending(t)
            if not left:
                from .tickets import acceptors  # 没有提出人的单等的是验收人
                ask = await acceptors(t)
            out.append(f"· #{t['id']} {t['title']}｜" + (f"会签还差 {'、'.join(left)}" if left else
                                                         f"等 {'、'.join([await who(x) for x in ask]) or '未定'} 验收"))
    if drafts:
        out.append("\n**待确认**（没人点确认就不会跟进）")
        for t in drafts[:10]:
            out.append(f"· #{t['id']} {t['title']}")
    if closed:
        out.append("\n**今天结案**")
        for t in closed[:20]:
            spent = (t.get("resolved_at") or t["closed_at"]) - (t.get("confirmed_at") or t["created_at"])
            out.append(f"· #{t['id']} {t['title']}｜{await who(t['assignee_open_id'])}｜用时 {tu.duration(spent)}")
    return "\n".join(out), True


async def typical_span(t: dict) -> int | None:
    """以往同类问题（同设备，没有就同件号、同类别）从确认到处理完的用时中位数；同类结案不到 3 张返回 None。
    worker 的到期前提醒和 patrol 的交付风险巡检都用它判断「按现在的进度会不会来不及」。"""
    scope = await people.knowledge_chats(t["chat_id"])
    for field in ("equipment", "part", "category"):
        if not t.get(field):
            continue
        rows = await db.fetchall(
            f"SELECT confirmed_at, created_at, resolved_at, closed_at FROM tickets WHERE status='closed' AND {field}=? "
            f"AND id!=? AND chat_id IN ({','.join('?' * len(scope))}) ORDER BY closed_at DESC LIMIT 30",
            [t[field], t["id"], *scope])
        spans = sorted(((r["resolved_at"] or r["closed_at"]) - (r["confirmed_at"] or r["created_at"])) for r in rows)
        if len(spans) >= 3:
            return spans[len(spans) // 2]
    return None


def _median(xs: list[int]) -> int | None:
    xs = sorted(x for x in xs if x is not None and x >= 0)
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) // 2


async def build_stats(chat_id: str, days: int = 7) -> tuple[str, bool]:
    """最近几天的统计（周报和 @Collie 统计都用这个）。用时取中位数，不受个别特别久的单影响。"""
    now = tu.now()
    since = now - days * 86400
    rows = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND (created_at>=? OR closed_at>=?)",
                             (chat_id, since, since))
    if not rows:
        return "", False
    created = [t for t in rows if t["created_at"] >= since]
    drafts_from_chat = [t for t in created if t["source"] in ("chat", "alarm", "meeting")]
    confirmed = [t for t in drafts_from_chat if t["confirmed_at"]]
    dropped = [t for t in drafts_from_chat if t["status"] == "dropped"]
    closed = [t for t in rows if t["status"] == "closed" and (t["closed_at"] or 0) >= since]
    confirm_wait = _median([t["confirmed_at"] - t["created_at"] for t in confirmed])
    handle = _median([(t["resolved_at"] or t["closed_at"]) - (t["confirmed_at"] or t["created_at"]) for t in closed])
    accept_wait = _median([t["closed_at"] - t["resolved_at"] for t in closed if t["resolved_at"]])
    with_due = [t for t in closed if t["due_at"]]
    late = [t for t in with_due if (t["resolved_at"] or t["closed_at"]) > t["due_at"]]
    open_overdue = await db.fetchone(
        "SELECT COUNT(*) AS n FROM tickets WHERE chat_id=? AND status='open' AND due_at IS NOT NULL AND due_at<?",
        (chat_id, now))
    reused = [t for t in created if t.get("similar")]

    out = [f"**最近 {days} 天** 新建 {len([t for t in created if t['status'] != 'dropped'])}　结案 {len(closed)}"
           f"　现在超时未结 {open_overdue['n'] if open_overdue else 0}"]
    if drafts_from_chat:
        out.append(f"自动识别 {len(drafts_from_chat)} 张：确认建单 {len(confirmed)}，标记不用建 {len(dropped)}"
                   + (f"，从识别到确认中位用时 {tu.duration(confirm_wait)}" if confirm_wait is not None else ""))
    if closed:
        parts = [f"处理用时中位 {tu.duration(handle)}"] if handle is not None else []
        if accept_wait is not None:
            parts.append(f"等验收中位 {tu.duration(accept_wait)}")
        if with_due:
            parts.append(f"按时完成 {len(with_due) - len(late)}/{len(with_due)}")
        out.append("，".join(parts))
    if reused:
        out.append(f"有 {len(reused)} 张新单在建单时给出了以前的处理办法")

    # 反复出现的问题：最近 30 天同一设备或件号出了两次以上
    month = await db.fetchall("SELECT equipment, part FROM tickets WHERE chat_id=? AND created_at>=? AND status!='dropped'",
                              (chat_id, now - 30 * 86400))
    counts: dict[str, int] = {}
    for t in month:
        for key in (t["equipment"], t["part"]):
            if key:
                counts[key] = counts.get(key, 0) + 1
    repeats = sorted(((k, n) for k, n in counts.items() if n >= 2), key=lambda x: -x[1])[:5]
    if repeats:
        out.append("\n**最近 30 天反复出问题的**")
        out += [f"· {k}：{n} 次" for k, n in repeats]

    by_person: dict[str, int] = {}
    for t in closed:
        if t["assignee_open_id"]:
            by_person[t["assignee_open_id"]] = by_person.get(t["assignee_open_id"], 0) + 1
    if by_person:
        top = sorted(by_person.items(), key=lambda x: -x[1])[:5]
        names = [f"{await people.name_of(oid, chat_id)} {n} 张" for oid, n in top]
        out.append("\n**结案最多**　" + "　".join(names))
    return "\n".join(out), True
