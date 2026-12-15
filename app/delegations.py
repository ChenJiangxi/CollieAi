"""代理：请假、出差期间，把一个人在群里的事交给代理人跟。

表 delegations：open_id（请假的人）、delegate（代理人）、chat_id（哪个群的事，* 表示所有群）、start_at、
end_at（不含，到点自动失效）、reason、created_by、created_in（在哪个群设的，私聊设的为空）、cancelled_at / by、
started / ended（worker 到点做过没有）。
谁能设：本人（「我明天到周五请假，单子交给李明」）；群负责人（有管理权限的人）给本群的人设、只管本群；
给别人设所有群的，要全局管理员或全厂的负责人、主管、厂长。同一个人同一范围时间重叠的旧代理被新的替换。

代理期内：
- 派单照常派给他，同时 @ 代理人、代理人不在群里就拉进来，卡片负责人旁标「（李明代理）」，工单上记 proxy 事件；
- 到期提醒、超时上报、验收提醒、会签、审批要 @ 他的，改 @ 代理人（「@李明（代 孙浩）」）；
- 代理人在代理期内有他在验收、会签、审批上的资格；代理人自己发起的审批，不能替被代理人批；
- 设备告警自动派单优先选不在请假的人；
- 早间私信：他的加一句「你请假，单子李明在跟」，代理人多一段「你代理的」。
代理人自己也请假了，就顺着再找他的代理人（最多三层，绕回来就停）。
都按人算（identity.py）：在飞书上设的请假，他在钉钉、企业微信群里的单也算；代理人换成那个群所在平台上他的账号，
那个平台上没有代理人的账号就跨平台私信找他（reach.py）。
开始时（设好时已经开始，或 worker 到点）把代理人拉进相关工单的群、刷新卡片；设好时 @ 代理人说明交接了哪些事；
结束（到期或提前取消）后刷新卡片，私信本人这期间代理人跟了哪些单。
"""

import logging
from datetime import timedelta

from . import channels, db, identity, people, roles
from . import timeutil as tu

log = logging.getLogger(__name__)

GLOBAL = "*"
MAX_DAYS = 90
MAX_HOPS = 3
SYSTEM = ("bot", "bitable")
LIST_LIMIT = 8


# ---------- 查：谁在请假、谁替谁 ----------

async def active(open_id: str, chat_id: str, at: int | None = None) -> dict | None:
    """他这个时刻在这个群有没有代理：本群单独设的优先，其次所有群的；同一范围最新设的优先。"""
    if not open_id or open_id in SYSTEM:
        return None
    at = at or tu.now()
    ids = identity.aliases(open_id)  # 按人：在哪个平台设的都算
    rows = await db.fetchall(
        f"SELECT * FROM delegations WHERE open_id IN ({','.join('?' * len(ids))}) AND chat_id IN (?, ?) "
        "AND cancelled_at=0 AND start_at<=? AND end_at>? ORDER BY CASE WHEN chat_id=? THEN 0 ELSE 1 END, id DESC LIMIT 1",
        (*ids, chat_id or GLOBAL, GLOBAL, at, at, chat_id or GLOBAL))
    return rows[0] if rows else None


async def delegate_of(open_id: str, chat_id: str) -> str:
    """现在替他跟的人（换成这个群所在平台上他的账号）；代理人也请假了就顺着找下去。没请假返回空串。"""
    seen = {identity.key(open_id)}
    cur, out = open_id, ""
    for _ in range(MAX_HOPS):
        d = await active(cur, chat_id)
        if not d or identity.key(d["delegate"]) in seen:
            break
        out = cur = d["delegate"]
        seen.add(identity.key(cur))
    return identity.local_id(out, chat_id) if out and chat_id and chat_id != GLOBAL else out


async def away(open_id: str, chat_id: str) -> bool:
    return bool(await delegate_of(open_id, chat_id))


async def cover(ids, chat_id: str) -> dict[str, str]:
    """这些人里请假的：本人 -> 代理人。"""
    out: dict[str, str] = {}
    for x in dict.fromkeys(i for i in ids if i):
        d = await delegate_of(x, chat_id)
        if d:
            out[x] = d
    return out


async def route(ids, chat_id: str, exclude=()) -> list[str]:
    """要 @ 的人：请假的换成代理人（代理人在 exclude 里时还是找本人，比如审批的发起人不能替别人批自己的申请）。"""
    out: list[str] = []
    for x in ids:
        if not x:
            continue
        d = await delegate_of(x, chat_id)
        y = d if d and not identity.among(d, exclude) else x
        if y not in out:
            out.append(y)
    return out


async def mentions(ids, chat_id: str, exclude=()) -> str:
    """文字里 @ 这些人：请假的改 @ 代理人并写明代谁（「@李明（代 孙浩）」），同一个代理人合在一起。"""
    order: list[str] = []
    whom: dict[str, list[str]] = {}
    for x in dict.fromkeys(i for i in ids if i):
        d = await delegate_of(x, chat_id)
        y = d if d and not identity.among(d, exclude) else x
        if y not in whom:
            whom[y] = []
            order.append(y)
        if y != x:
            whom[y].append(x)
    parts = []
    for y in order:
        names = "、".join([await people.name_of(x, chat_id) for x in whom[y]])
        parts.append(channels.at(y) + (f"（代 {names}）" if names else ""))
    return " ".join(parts)


async def principals(actor: str, chat_id: str) -> list[str]:
    """actor 现在在这个群替谁跟（谁请假交给了他，包括顺下来的）。"""
    if not actor or actor in SYSTEM:
        return []
    now = tu.now()
    rows = await db.fetchall("SELECT DISTINCT open_id FROM delegations WHERE chat_id IN (?, ?) AND cancelled_at=0 "
                             "AND start_at<=? AND end_at>?", (chat_id or GLOBAL, GLOBAL, now, now))
    return [r["open_id"] for r in rows if not identity.same(r["open_id"], actor)
            and identity.same(await delegate_of(r["open_id"], chat_id), actor)]


async def acts_for(actor: str, ids, chat_id: str) -> bool:
    """actor 是不是这些人里某个请假的人的代理人。"""
    ids = [i for i in ids if i]
    return bool(ids) and any(identity.among(p, ids) for p in await principals(actor, chat_id))


async def for_ticket(t: dict) -> dict[str, str]:
    """卡片上要标代理的：负责人、协办人里请假的 -> 代理人。结束的单不标。"""
    from .cards import collaborators
    if t.get("status") not in ("draft", "open", "resolved"):
        return {}
    return await cover([t.get("assignee_open_id") or "", *collaborators(t)], t["chat_id"])


def _when(ts: int, end: bool = False) -> str:
    """整天的写日期（结束时间 00:00 写前一天），否则写到分钟。"""
    d = tu.local(ts)
    if d.hour or d.minute:
        return tu.fmt(ts)
    day = tu.local(ts - 1).date() if end else d.date()
    today = tu.local().date()
    if day == today:
        return "今天"
    if day == today + timedelta(days=1):
        return "明天"
    if day == today - timedelta(days=1):
        return "昨天"
    return day.strftime("%m-%d")


def span(d: dict) -> str:
    """「12-16 到 12-19」「从现在到明天 18:00」。"""
    if d["start_at"] <= tu.now():
        return f"从现在到 {_when(d['end_at'], end=True)}"
    return f"{_when(d['start_at'])} 到 {_when(d['end_at'], end=True)}"


async def scope_name(d: dict) -> str:
    if d["chat_id"] == GLOBAL:
        return "所有群"
    row = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (d["chat_id"],))
    return f"「{(row or {}).get('name') or '本群'}」"


async def describe(d: dict, chat_id: str = "") -> str:
    """「孙浩 12-16 到 12-19 请假（所有群），李明代理」。"""
    who = await people.name_of(d["open_id"], chat_id)
    by = await people.name_of(d["delegate"], chat_id)
    state = "（已取消）" if d.get("cancelled_at") else "（已结束）" if d["end_at"] <= tu.now() else ""
    reason = f"，{d['reason']}" if d.get("reason") else ""
    return f"{who} {span(d)} 请假（{await scope_name(d)}{reason}），{by}代理{state}"


async def in_effect(chat_id: str | None = None, open_id: str = "") -> list[dict]:
    """现在和以后的代理（没取消、没到期）。chat_id 给了就只要管这个群的（本群的和所有群的）。"""
    sql = "SELECT * FROM delegations WHERE cancelled_at=0 AND end_at>?"
    params: list = [tu.now()]
    if chat_id:
        sql += " AND chat_id IN (?, ?)"
        params += [chat_id, GLOBAL]
    if open_id:  # 按人：他在别的平台的账号设的、被托付的也算
        ids = identity.aliases(open_id)
        marks = ",".join("?" * len(ids))
        sql += f" AND (open_id IN ({marks}) OR delegate IN ({marks}))"
        params += [*ids, *ids]
    return await db.fetchall(sql + " ORDER BY start_at, id", params)


# ---------- 派单时 ----------

async def on_assign(t: dict, open_id: str, what: str = "负责人", actor: str = "bot") -> str:
    """派给请假的人：照常派，返回补在「交给你了」后面的一句（@ 代理人；代理人不在群里就拉进来），工单上记 proxy 事件。
    没请假返回空串。"""
    from . import tickets

    d = await active(open_id, t["chat_id"])
    who = await delegate_of(open_id, t["chat_id"]) if d else ""
    if not who:
        return ""
    name = await people.name_of(open_id, t["chat_id"])
    pulled, _ = await tickets.bring_in(t, who, what="代理人", actor=actor)
    await tickets.log_event(t["id"], actor, "proxy", {"for": open_id, "delegate": who, "as": what,
                                                      "until": d["end_at"], "delegation": d["id"]})
    return f"{name}请假到 {_when(d['end_at'], end=True)}，{channels.at(who)} 代理" + (f"；{pulled}" if pulled else "")


# ---------- 设置、取消 ----------

async def check_permission(actor: str, open_id: str, chat_id: str) -> str:
    """能不能给 open_id 设或取消 chat_id（* 是所有群）的代理。返回错误说明，能就返回空串。"""
    if identity.same(actor, open_id) or people.is_admin(actor):
        return ""
    if chat_id == GLOBAL:
        if await roles.has(GLOBAL, actor, *roles.MANAGER_ROLES):
            return ""
        return "给别人设所有群的代理要全局管理员或全厂的负责人、主管；只管本群的，在那个群里由群负责人设"
    if await people.is_manager(chat_id, actor):
        return ""
    return "只有本人或群负责人（群主、负责人、主管、厂长）能设代理"


async def create(open_id: str, delegate: str, start_at: int, end_at: int, chat_id: str = GLOBAL, by: str = "",
                 created_in: str = "", reason: str = "") -> tuple[dict | None, str]:
    """设代理。返回（代理, 一句说明）；不成返回 (None, 原因)。权限由调用方先查（check_permission）。"""
    now = tu.now()
    if not open_id or not delegate or delegate in SYSTEM or open_id in SYSTEM:
        return None, "要说清谁请假、交给谁"
    if identity.same(delegate, open_id):
        return None, "代理人不能是自己"
    start_at = max(start_at or now, now - 60)
    if not end_at or end_at <= max(start_at, now):
        return None, "结束时间要在开始时间和现在之后"
    if end_at - start_at > MAX_DAYS * 86400:
        return None, f"代理最长 {MAX_DAYS} 天"
    back = await active(delegate, chat_id, at=start_at)
    if back and identity.same(back["delegate"], open_id):
        return None, f"{await people.name_of(delegate)}那时也请假，交给了{await people.name_of(open_id)}，不能互相代理"
    # 同一个人、同一范围、时间重叠的旧代理：被新的替换（「改成交给赵磊」）
    ids = identity.aliases(open_id)
    old = await db.fetchall(f"SELECT * FROM delegations WHERE open_id IN ({','.join('?' * len(ids))}) AND chat_id=? "
                            "AND cancelled_at=0 AND end_at>? AND start_at<?", (*ids, chat_id, start_at, end_at))
    for o in old:
        if identity.same(o["delegate"], delegate):  # 还是同一个代理人（只是改了时间）：悄悄换成新的，不发「代理结束」
            await db.execute("UPDATE delegations SET cancelled_at=?, cancelled_by=?, ended=1 WHERE id=?",
                             (now, by or "bot", o["id"]))
        else:  # 换了代理人：照取消处理，已经开始的走结束交接（卡片去掉代理标记、私信本人和原代理人）
            await cancel(o, by)
    did = await db.execute(
        "INSERT INTO delegations(open_id, delegate, chat_id, start_at, end_at, reason, created_by, created_in, created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (open_id, delegate, chat_id or GLOBAL, start_at, end_at, str(reason or "")[:60], by, created_in, now))
    d = await db.fetchone("SELECT * FROM delegations WHERE id=?", (did,))
    who, by_name = await people.name_of(open_id), await people.name_of(delegate)
    notes = []
    if old:
        notes.append("替换了原来的代理（" + "、".join([await people.name_of(o["delegate"]) for o in old]) + "）")
    if back:
        notes.append(f"{by_name}那时也请假，到时会顺着交给{await people.name_of(back['delegate'])}")
    await _announce(d)
    if d["start_at"] <= now:
        await start(d)
    msg = f"已设好：{who} {span(d)} 请假（{await scope_name(d)}），{by_name}代理，到期自动交回"
    return d, msg + ("；" + "；".join(notes) if notes else "")


async def cancel(d: dict, by: str) -> bool:
    """取消一条代理（提前回来了、设错了）。已经开始的照结束处理：刷新卡片、告诉代理人。"""
    n = await db.update("UPDATE delegations SET cancelled_at=?, cancelled_by=? WHERE id=? AND cancelled_at=0",
                        (tu.now(), by or "bot", d["id"]))
    if not n:
        return False
    d = await db.fetchone("SELECT * FROM delegations WHERE id=?", (d["id"],))
    if d["started"] and not d["ended"]:
        await finish(d, early=True)
    else:
        await db.execute("UPDATE delegations SET ended=1 WHERE id=?", (d["id"],))
    return True


async def can_cancel(actor: str, d: dict) -> bool:
    if identity.among(actor, (d["open_id"], d["created_by"])):
        return True
    return not await check_permission(actor, d["open_id"], d["chat_id"])


# ---------- 交接：设好时、开始时、结束时 ----------

async def _affected(d: dict) -> list[dict]:
    """这条代理管到的、没结束的单：他负责或协办的。"""
    ids = identity.aliases(d["open_id"])  # 他在各个平台上的账号负责、协办的单
    sql = ("SELECT * FROM tickets WHERE status IN ('draft','open','resolved') AND (assignee_open_id IN ("
           + ",".join("?" * len(ids)) + ") OR " + " OR ".join(["collaborators LIKE ?"] * len(ids)) + ")")
    params: list = [*ids, *(f'%"{x}"%' for x in ids)]
    if d["chat_id"] != GLOBAL:
        sql += " AND chat_id=?"
        params.append(d["chat_id"])
    return await db.fetchall(sql + " ORDER BY id", params)


def _in_scope(d: dict, *chat_ids: str) -> bool:
    return d["chat_id"] == GLOBAL or d["chat_id"] in chat_ids


async def _handoff_lines(d: dict) -> list[str]:
    """交给代理人的事：负责的单、协办的单、等他审批的、等他会签的。"""
    from . import approvals, signoff, tickets

    oid = d["open_id"]
    mine, collab, sign = [], [], []
    for t in await _affected(d):
        due = f"，截止 {tu.fmt(t['due_at'])}" if t.get("due_at") and t["status"] == "open" else ""
        line = f"#{t['id']}「{t['title']}」{due}"
        if identity.same(t.get("assignee_open_id") or "", oid):
            mine.append(line)
        elif identity.among(oid, tickets.collaborators_of(t)):
            collab.append(line)
    for t in await db.fetchall("SELECT * FROM tickets WHERE status='resolved' AND signoff!=''"):
        if not _in_scope(d, t["chat_id"]) or not signoff.pending(t):
            continue
        waits = await signoff.waiting_on(t, route_proxy=False)
        rs = next((v for k, v in waits.items() if identity.same(k, oid)), None)
        if rs:
            sign.append(f"#{t['id']}「{t['title']}」（{'、'.join(rs)}）")
    aps = []
    for a in await db.fetchall("SELECT * FROM approvals WHERE status='pending' ORDER BY id"):
        _, s = approvals.current(a)
        if s and identity.among(oid, s.get("who") or []) and _in_scope(d, a["chat_id"], a.get("post_chat") or ""):
            aps.append(f"{approvals.code(a['id'])} {a['kind']}：{a['title']}（{s['role']}）")
    out = []
    for label, items in (("负责的", mine), ("协办的", collab), ("等他审批的", aps), ("等他会签的", sign)):
        if items:
            more = f" 等 {len(items)} 项" if len(items) > LIST_LIMIT else ""
            out.append(f"· {label}：" + "；".join(items[:LIST_LIMIT]) + more)
    return out


async def _announce(d: dict) -> None:
    """设好时 @ 代理人：这期间交给他哪些事。在哪个群设的就发在哪个群，私聊设的私信代理人。"""
    who = await people.name_of(d["open_id"], d.get("created_in") or "")
    lines = await _handoff_lines(d)
    start = "" if d["start_at"] <= tu.now() else f"（{_when(d['start_at'])}起生效）"
    head = f"{who} {span(d)} 请假{start}，这期间{await scope_name(d)}里他的事由你代理"
    body = ("：\n" + "\n".join(lines)) if lines else "。现在他手上没有没结束的单。"
    tail = ("\n这期间新派给他的单会同时 @ 你，提醒、验收、会签、审批直接找你，你可以替他点。"
            f"到期自动交回{'；提前回来了跟我说「取消代理」' if d['start_at'] <= tu.now() else ''}。")
    try:
        if d.get("created_in"):
            await channels.send_text(d["created_in"], f"{channels.at(d['delegate'])} {head}{body}{tail}")
        else:
            await channels.send_text_to_user(await identity.preferred(d["delegate"]), f"{head}{body}{tail}")
    except channels.ChannelError as e:
        log.warning("代理 %s 交接通知失败：%s", d["id"], e)


async def start(d: dict) -> None:
    """代理开始：代理人不在相关工单的群里就拉进来，卡片标上代理。"""
    from . import tickets

    n = await db.update("UPDATE delegations SET started=1 WHERE id=? AND started=0", (d["id"],))
    if not n:
        return
    for t in (await _affected(d))[:30]:
        who = await delegate_of(d["open_id"], t["chat_id"])
        if not who:
            continue
        what = "负责人" if identity.same(t.get("assignee_open_id") or "", d["open_id"]) else "协办人"
        if t["status"] != "draft":
            await tickets.bring_in(t, who, what="代理人", actor="bot")
            await tickets.log_event(t["id"], "bot", "proxy", {"for": d["open_id"], "delegate": who, "as": what,
                                                              "until": d["end_at"], "delegation": d["id"]})
        await tickets.refresh(await tickets.get(t["id"]))


async def finish(d: dict, early: bool = False) -> None:
    """代理结束（到期或提前取消）：卡片去掉代理标记，私信本人这期间代理人跟了哪些单；提前取消的告诉代理人一声。"""
    from . import tickets
    from .cards import status_label

    n = await db.update("UPDATE delegations SET ended=1 WHERE id=? AND ended=0", (d["id"],))
    if not n:
        return
    for t in (await _affected(d))[:30]:
        await tickets.refresh(t)
    end = min(tu.now(), d["end_at"])
    ids = identity.aliases(d["open_id"])
    sql = (f"SELECT * FROM tickets WHERE assignee_open_id IN ({','.join('?' * len(ids))}) AND updated_at>=? "
           "AND status!='dropped'" + ("" if d["chat_id"] == GLOBAL else " AND chat_id=?") + " ORDER BY id DESC LIMIT 10")
    rows = await db.fetchall(sql, [*ids, d["start_at"]] + ([] if d["chat_id"] == GLOBAL else [d["chat_id"]]))
    by = await people.name_of(d["delegate"])
    lines = []
    for t in rows:
        due = f"，截止 {tu.fmt(t['due_at'])}" if t["status"] == "open" and t.get("due_at") else ""
        lines.append(f"· #{t['id']}「{t['title']}」{status_label(t)}{due}")
    acts = 0
    if rows:
        ids = [t["id"] for t in rows]
        by_ids = identity.aliases(d["delegate"])
        row = await db.fetchone(f"SELECT COUNT(*) AS n FROM ticket_events WHERE actor IN ({','.join('?' * len(by_ids))}) "
                                f"AND created_at BETWEEN ? AND ? AND ticket_id IN ({','.join('?' * len(ids))})",
                                [*by_ids, d["start_at"], end, *ids])
        acts = (row or {}).get("n") or 0
    head = "代理已提前结束" if early else "欢迎回来，代理到期了"
    text = f"{head}。{_when(d['start_at'])} 到 {_when(end, end=True)}，{by}代你跟了{await scope_name(d)}的事" + \
           (f"，在你的单上操作了 {acts} 次" if acts else "") + \
           ("。你名下这期间有变动的单：\n" + "\n".join(lines) if lines else "。这期间你名下的单没有变动。")
    try:  # 私信发到他常用的平台
        await channels.send_text_to_user(await identity.preferred(d["open_id"]), text)
    except channels.ChannelError as e:
        log.info("代理 %s 结束私信本人失败：%s", d["id"], e)
    if early:
        who = await people.name_of(d["open_id"])
        try:
            await channels.send_text_to_user(await identity.preferred(d["delegate"]),
                                             f"{who}的代理已取消，他的单子交回给他了，提醒和审批不再找你。")
        except channels.ChannelError as e:
            log.info("代理 %s 取消私信代理人失败：%s", d["id"], e)


async def due() -> None:
    """worker 每轮调用：到点开始的做开始交接，到期的做结束。"""
    now = tu.now()
    for d in await db.fetchall("SELECT * FROM delegations WHERE cancelled_at=0 AND started=0 AND start_at<=?", (now,)):
        try:
            if d["end_at"] <= now:  # 开始和结束都错过了（服务停过）：不补交接
                await db.execute("UPDATE delegations SET started=1, ended=1 WHERE id=?", (d["id"],))
            else:
                await start(d)
        except Exception:
            log.exception("代理 %s 开始出错", d["id"])
    for d in await db.fetchall("SELECT * FROM delegations WHERE cancelled_at=0 AND started=1 AND ended=0 AND end_at<=?",
                               (now,)):
        try:
            await finish(d)
        except Exception:
            log.exception("代理 %s 结束出错", d["id"])


# ---------- 早间私信、问答用 ----------

async def leave_line(open_id: str) -> str:
    """他自己早间私信里的一句：「你请假到 12-19，所有群的单子 李明 在跟。」没请假返回空串。"""
    ids = identity.aliases(open_id)
    rows = await db.fetchall(f"SELECT * FROM delegations WHERE open_id IN ({','.join('?' * len(ids))}) AND cancelled_at=0 "
                             "AND start_at<=? AND end_at>? ORDER BY id DESC", (*ids, tu.now(), tu.now()))
    parts = []
    for d in rows:
        who = await delegate_of(open_id, d["chat_id"] if d["chat_id"] != GLOBAL else "")
        parts.append(f"{await scope_name(d)}的单子 {await people.name_of(who or d['delegate'])} 在跟（到 {_when(d['end_at'], end=True)}）")
    return ("你在请假：" + "；".join(parts) + "。有事他会处理，不用惦记。") if parts else ""
