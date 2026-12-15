"""岗位助手的主动巡检和每天的一句话小结。

每个助手管几项巡检（agents.DUTIES，看板岗位助手页勾选），内置的分工：
- 质量助手 rules 规矩：识别时发现有人没按规矩做（decisions.breach），由它提醒；
         quality_recurrence 质量复发：件号或同类质量问题反复出现的提醒（learning.check_recurrence）由它说；
- 设备助手 equipment_recurrence 设备复发：同一台设备反复出问题的提醒由它说；
         key_person 关键人：每天早上看一遍各群近 90 天的单，某台设备、某个件号七成五以上靠同一个人，
         提醒群负责人安排人跟学（同一件事 30 天提醒一次，已经有人跟着学就不提）；
- 计划助手 delivery 交付风险：交付类风险监控由它发；每 15 分钟看一遍处理中、一天内到期的单，
         按以往同类用时可能赶不上的，提前提醒负责人（每张单每个截止只提一次）；
- 物料助手 inventory 库存监控：库存、缺料类风险监控由它发（datasources.run_watches，归谁见 agents.watch_owner）；
- 安全助手 safety 安全：安全类的单半小时没人确认，催群负责人；处理中一天没进展，催负责人和协办人。

已有的提醒（规矩、复发、风险监控）没人管这一项时照旧由 Collie 或这张单的助手说；
关键人、交付风险、安全三项是新加的巡检，没有在用的助手管它就不跑。
巡检发现的事记进 agent_findings：去重、每天小结、看板统计都读它。

每天小结：到 AGENT_BRIEF_TIME（默认 17:30；群设置 agent_brief 可改时间或 off）后一小时内，每个在用的助手
给它负责的群各说一句：今天新接、结案几张，还在跟几张（哪几张超时），等验收的，巡检发现了什么。
今天没新动静、没超时、巡检也没发现什么的，不发。外部群（有企业外的人）、抢修群、私聊不发。
"""

import logging

from . import agents, cards, channels, db, delegations, entities, identity, people, report, tickets, warroom
from . import timeutil as tu
from .config import get_settings
from .expertise import concentration, norm

log = logging.getLogger(__name__)

SAFETY_CONFIRM_AFTER = 30 * 60   # 安全类草稿多久没人确认就催
SAFETY_STALE_AFTER = 24 * 3600   # 安全类的单处理中多久没进展就催（之后每天最多催一次）
DELIVERY_EVERY = 15 * 60         # 交付风险巡检间隔
DELIVERY_HORIZON = 24 * 3600     # 只看这么久之内到期的单
KEY_PERSON_AT = "09:00"          # 关键人巡检每天几点跑
KEY_PERSON_COOLDOWN = 30 * 86400
KEY_PERSON_PER_CHAT = 2          # 每个群每天最多提几件
RULE_REPEAT_DAYS = 7             # 一条规矩这么多天内被提醒 RULE_REPEAT_COUNT 次以上，写进小结
RULE_REPEAT_COUNT = 3
BRIEF_LEN = 160

# 小结里巡检发现的说法：kind -> （一件时怎么说, 多件时怎么说），{n} 是件数，{s} 是第一件的摘要
FINDING_WORDS = {
    "breach": ("提醒了一次没按规矩做（{s}）", "提醒了 {n} 次没按规矩做"),
    "recurrence": ("{s}，已提醒安排根治", "{n} 处反复出问题（{s} 等），已提醒安排根治"),
    "key_person": ("{s}，已提醒安排人跟学", "{n} 类问题大多靠同一个人，已提醒安排人跟学"),
    "delivery": ("{s}可能赶不上截止，已提醒负责人", "{n} 张单可能赶不上截止，已提醒负责人"),
    "watch": ("风险监控{s}", "风险监控报了 {n} 次（{s}等）"),
    "safety_draft": ("{s}没人确认，已催群负责人", "{n} 张安全单没人确认，已催群负责人"),
    "safety_stale": ("{s}一天没进展，已催负责人", "{n} 张安全单一天没进展，已催负责人"),
    "consult": ("发起了一次会商（{s}）", "发起了 {n} 次会商（{s}等）"),
    "standard": ("起草了标准做法 {s}，等批准", "起草了 {n} 份标准做法（{s}等），等批准"),
    "handoff": ("接手了 {s}", "接手了 {n} 张单（{s}等）"),
}


# ---------- 记录 ----------

async def record(agent: str, chat_id: str, kind: str, key: str = "", ticket_id: int | None = None,
                 summary: str = "") -> None:
    """记一件巡检发现的事（谁发现的、在哪个群、什么事）。发现了但没说出口的（比如一小时内重复的规矩提醒）不记。"""
    try:
        await db.execute("INSERT INTO agent_findings(agent, chat_id, kind, key, ticket_id, summary, created_at) "
                         "VALUES(?,?,?,?,?,?,?)", (agent or "", chat_id, kind, key, ticket_id, summary[:120], tu.now()))
    except Exception:
        log.exception("记巡检发现出错")


async def _seen(kind: str, key: str, chat_id: str, within: int | None = None) -> bool:
    if within is None:
        row = await db.fetchone("SELECT 1 FROM agent_findings WHERE kind=? AND key=? AND chat_id=? LIMIT 1",
                                (kind, key, chat_id))
    else:
        row = await db.fetchone("SELECT 1 FROM agent_findings WHERE kind=? AND key=? AND chat_id=? AND created_at>? "
                                "LIMIT 1", (kind, key, chat_id, tu.now() - within))
    return bool(row)


async def _say(agent: str, t: dict, text: str) -> str:
    """关于这张单说一句：回在卡片下面（拉了抢修群的发在抢修群），由管这项巡检的助手说。返回消息号。"""
    mid, chat_id = await warroom.target(t)
    try:
        with channels.speaking_as(agent):
            return await (channels.reply_text(mid, text) if mid else channels.send_text(chat_id, text))
    except channels.ChannelError as e:
        log.warning("#%s 巡检提醒发送失败：%s", t["id"], e)
        return ""


def _quiet_chat(chat: dict | None) -> bool:
    """不主动说话的群：私聊（没有群名）、外部群、抢修群。"""
    return not chat or not chat.get("name") or bool(chat.get("external")) or warroom.is_war_room(chat)


# ---------- 每轮入口 ----------

async def due() -> None:
    """worker 每轮调一次。每项各自接住异常，一项出错不耽误别的。"""
    for name, step in (("安全", _safety), ("交付风险", _delivery), ("关键人", _key_person), ("每天小结", briefs_due)):
        try:
            await step()
        except Exception:
            log.exception("岗位助手巡检（%s）出错", name)


# ---------- 安全 ----------

async def _safety() -> None:
    owner = agents.duty_owner("safety")
    if not owner:
        return
    now = tu.now()
    owned = agents.get(owner)
    cats = list(dict.fromkeys(["安全", *((owned or {}).get("domains") or {}).get("categories", [])]))
    where = f"(category IN ({','.join('?' * len(cats))}) OR agent=?)"
    # 1. 安全类草稿半小时没人确认：催群负责人（每张只催一次）
    for t in await db.fetchall(f"SELECT * FROM tickets WHERE status='draft' AND created_at<? AND {where} ORDER BY id",
                               (now - SAFETY_CONFIRM_AFTER, *cats, owner)):
        key = str(t["id"])
        if await _seen("safety_draft", key, t["chat_id"]):
            continue
        await record(owner, t["chat_id"], "safety_draft", key, t["id"], f"#{t['id']}「{t['title']}」")
        targets = await people.escalation_targets(t["chat_id"], route=False)
        who = await delegations.mentions(targets, t["chat_id"]) or "大家"
        await _say(owner, t, f"{who} #{t['id']}「{t['title']}」是安全类的事，提出来 {tu.duration(now - t['created_at'])}"
                             f"了还没人确认。安全的事不往后拖：确认后派给负责人；不用建单就在卡片上点掉。")
        await tickets.log_event(t["id"], "bot", "remind", {"patrol": "safety_draft", "agent": owner})
    # 2. 处理中的安全单一天没进展：催负责人和协办人（之后每天最多一次）。最后进展一起查出来（以前每轮逐张查）
    for t in await db.fetchall(f"SELECT t.*, (SELECT MAX(e.created_at) FROM ticket_events e WHERE e.ticket_id=t.id "
                               f"AND e.kind!='remind') AS last_at FROM tickets t WHERE status='open' AND {where} ORDER BY id",
                               (*cats, owner)):
        since = max(t.pop("last_at") or 0, t.get("confirmed_at") or t["created_at"])
        key = str(t["id"])
        if now - since < SAFETY_STALE_AFTER or await _seen("safety_stale", key, t["chat_id"], SAFETY_STALE_AFTER):
            continue
        await record(owner, t["chat_id"], "safety_stale", key, t["id"], f"#{t['id']}「{t['title']}」")
        ids = [x for x in [t["assignee_open_id"], *tickets.collaborators_of(t)] if x]
        who = await delegations.mentions(ids, t["chat_id"]) if ids else "（还没定负责人）"
        await _say(owner, t, f"{who} #{t['id']}「{t['title']}」是安全类的单，{tu.duration(now - since)}没有新进展了。"
                             f"处理到哪一步在群里说一声；卡住了说卡在哪，需要停线或找人就直接提。")
        await tickets.log_event(t["id"], "bot", "remind", {"patrol": "safety_stale", "agent": owner})


# ---------- 交付风险 ----------

async def _delivery() -> None:
    owner = agents.duty_owner("delivery")
    if not owner:
        return
    now = tu.now()
    if now - (await db.kv_get("patrol_delivery_at", 0) or 0) < DELIVERY_EVERY:
        return
    await db.kv_set("patrol_delivery_at", now)
    # 到期前 REMIND_BEFORE_MINUTES 以内的交给到期前提醒（worker），这里只管更早的，好留出调整的时间
    before = get_settings().remind_before_minutes * 60
    rows = await db.fetchall("SELECT * FROM tickets WHERE status='open' AND due_at IS NOT NULL AND due_at>? AND due_at<=? "
                             "ORDER BY due_at", (now + before, now + DELIVERY_HORIZON))
    late: dict[str, list[tuple[dict, int, str]]] = {}  # 在哪个群说（拉了抢修群的在抢修群）-> [(单, 同类用时, 卡片消息)]
    for t in rows:
        key = f"{t['id']}:{t['due_at']}"
        if await _seen("delivery", key, t["chat_id"]):
            continue
        median = await report.typical_span(t)
        if median is None:
            continue
        elapsed = now - (t.get("confirmed_at") or t["created_at"])
        if median - elapsed <= t["due_at"] - now:
            continue
        mid, where = await warroom.target(t)
        late.setdefault(where, []).append((t, median, mid))
    for chat_id, items in late.items():
        lines = []
        for t, median, _ in items[:8]:
            ids = [x for x in [t["assignee_open_id"], *tickets.collaborators_of(t)] if x]
            who = await delegations.mentions(ids, t["chat_id"]) if ids else "（还没定负责人）"
            lines.append(f"· #{t['id']}「{t['title']}」{who}：截止 {tu.fmt(t['due_at'])}，还剩 {tu.duration(t['due_at'] - now)}，"
                         f"以往同类一般要 {tu.duration(median)}")
            await record(owner, t["chat_id"], "delivery", f"{t['id']}:{t['due_at']}", t["id"], f"#{t['id']}「{t['title']}」")
            await tickets.log_event(t["id"], "bot", "remind", {"patrol": "delivery", "agent": owner})
        head = "提前看了一下交付：下面这几张按以往同类问题的用时，可能赶不上截止——" if len(items) > 1 else \
            "提前看了一下交付：这张按以往同类问题的用时，可能赶不上截止——"
        text = head + "\n" + "\n".join(lines) + "\n需要的话早点调整截止时间、找人帮忙，或者在群里说一下卡在哪。"
        try:
            with channels.speaking_as(owner):  # 只有一张就回在它的卡片下面
                await (channels.reply_text(items[0][2], text) if len(items) == 1 and items[0][2]
                       else channels.send_text(chat_id, text))
        except channels.ChannelError as e:
            log.warning("群 %s 交付风险提醒发送失败：%s", chat_id, e)


# ---------- 关键人 ----------

async def _mentored(chat_id: str, mentor: str, label: str) -> bool:
    """已经安排了人跟着这个人学这一类：不用再提。"""
    for m in await db.fetchall("SELECT topic FROM mentorships WHERE chat_id=? AND mentor=? AND active=1", (chat_id, mentor)):
        a, b = norm(m["topic"]), norm(label)
        if a and b and (a in b or b in a):
            return True
    return False


async def _key_person() -> None:
    owner = agents.duty_owner("key_person")
    if not owner:
        return
    try:
        at = tu.today_at(KEY_PERSON_AT)
    except ValueError:
        return
    today = tu.day_start()
    if tu.now() < at or (await db.kv_get("patrol_key_person_day", 0) or 0) >= today:
        return
    await db.kv_set("patrol_key_person_day", today)
    bot = get_settings().bot_name
    for chat in await db.fetchall("SELECT * FROM chats ORDER BY created_at"):
        if _quiet_chat(chat):
            continue
        chat_id, said = chat["chat_id"], 0
        for r in await concentration([chat_id], 90):
            if said >= KEY_PERSON_PER_CHAT:
                break
            if r["kind"] == "设备" and entities.AREA.search(r["label"].strip()):
                continue  # 写的是整条线、整个车间：线上各种问题都算进去了，说「靠同一个人」没意义
            r = {**r, "open_id": identity.local_id(r["open_id"], chat_id)}  # @ 他用本群所在平台的账号
            key = f"{'equipment' if r['kind'] == '设备' else 'part'}:{norm(r['label'])}:{r['open_id']}"
            if await _seen("key_person", key, chat_id, KEY_PERSON_COOLDOWN) or await _mentored(chat_id, r["open_id"], r["label"]):
                continue
            name = await people.name_of(r["open_id"], chat_id) if r["open_id"] else "同一个人"
            away = await delegations.away(r["open_id"], chat_id) if r["open_id"] else False
            targets = await people.escalation_targets(chat_id, route=False)
            who = await delegations.mentions(targets, chat_id)
            text = (f"{who + ' ' if who else ''}{r['kind']}「{r['label']}」近 90 天的 {r['total']} 张单里，"
                    f"{r['count']} 张是{name}处理的，"
                    + (f"{name}这几天请假，这类问题现在没人接得住。" if away else f"{name}不在时这类问题没人接得住。")
                    + f"建议安排一位同事跟着学，比如 @{bot}「让某某跟{name}学{r['label']}」，"
                      f"之后{name}接这类单时会拉上他一起看。")
            await record(owner, chat_id, "key_person", key, None, f"{r['kind']}「{r['label']}」的单大多靠{name}")
            try:
                with channels.speaking_as(owner):
                    await channels.send_text(chat_id, text)
            except channels.ChannelError as e:
                log.warning("群 %s 关键人提醒发送失败：%s", chat_id, e)
            said += 1


# ---------- 每天小结 ----------

def brief_time(chat: dict) -> str:
    """这个群的小结时间：群设置 agent_brief 优先，没设用 AGENT_BRIEF_TIME；off 表示不发。"""
    return (people.settings_of(chat).get("agent_brief") or get_settings().agent_brief_time or "off").strip()


async def facts(agent: dict, chat_id: str, since: int) -> dict:
    """这个助手在这个群里从 since 起的事。"""
    key = agent["key"]
    now = tu.now()
    rows = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND agent=? AND (status IN ('draft','open','resolved') "
                             "OR created_at>=? OR closed_at>=?) ORDER BY id", (chat_id, key, since, since))
    new = [t for t in rows if t["created_at"] >= since and t["status"] != "dropped" and t["status"] != "draft"]
    closed = [t for t in rows if t["status"] == "closed" and (t.get("closed_at") or 0) >= since]
    opened = [t for t in rows if t["status"] == "open"]
    overdue = [t for t in opened if t.get("due_at") and t["due_at"] < now]
    waiting = [t for t in rows if t["status"] == "resolved"]
    drafts = [t for t in rows if t["status"] == "draft"]
    # 巡检发现的事从上次小结以后算（小结发完到半夜发现的，第二天一起说）
    last = await db.fetchone("SELECT MAX(created_at) AS at FROM agent_briefs WHERE agent=? AND chat_id=? AND day<?",
                             (key, chat_id, tu.day_start()))
    found_since = min(since, max((last or {}).get("at") or 0, since - 86400))
    found = await db.fetchall("SELECT * FROM agent_findings WHERE agent=? AND chat_id=? AND created_at>=? ORDER BY id",
                              (key, chat_id, found_since))
    repeats = []
    if "rules" in (agent.get("duties") or []):
        repeats = await db.fetchall(
            "SELECT b.decision_id AS id, d.content, COUNT(*) AS n FROM decision_breaches b JOIN decisions d "
            "ON d.id=b.decision_id WHERE b.chat_id=? AND b.created_at>=? AND d.status='active' GROUP BY b.decision_id "
            "HAVING COUNT(*)>=? ORDER BY n DESC LIMIT 2", (chat_id, now - RULE_REPEAT_DAYS * 86400, RULE_REPEAT_COUNT))
    return {"new": new, "closed": closed, "open": opened, "overdue": overdue, "waiting": waiting, "drafts": drafts,
            "findings": found, "repeats": repeats}


def _ids(ts: list[dict], n: int = 3) -> str:
    return "、".join(f"#{t['id']}" for t in ts[:n]) + ("等" if len(ts) > n else "")


def compose(f: dict) -> str:
    """把当天的事写成一句话；没什么可说的（没新动静、没超时、巡检没发现什么）返回空串。"""
    if not (f["new"] or f["closed"] or f["overdue"] or f["findings"] or f["repeats"]):
        return ""
    parts = []
    head = "、".join(x for x in (f"新接 {len(f['new'])} 张" if f["new"] else "",
                                 f"结案 {len(f['closed'])} 张" if f["closed"] else "") if x)
    if head:
        parts.append("今天" + head)
    if f["open"]:
        late = f"（{_ids(f['overdue'])} 超时）" if f["overdue"] else ""
        parts.append(f"还在跟 {len(f['open'])} 张{late}")
    if f["waiting"]:
        signing = len([t for t in f["waiting"] if cards.signoff_pending(t)])
        plain = len(f["waiting"]) - signing
        parts.append("、".join(x for x in (f"{plain} 张等验收" if plain else "", f"{signing} 张等会签" if signing else "") if x))
    if f["drafts"]:
        parts.append(f"{len(f['drafts'])} 张等确认")
    seen: dict[str, list[dict]] = {}
    for x in f["findings"]:
        seen.setdefault(x["kind"], []).append(x)
    for kind, xs in seen.items():
        one, many = FINDING_WORDS.get(kind, ("{s}", "{n} 件{s}等"))
        parts.append((one if len(xs) == 1 else many).format(n=len(xs), s=xs[0]["summary"] or kind))
    for r in f["repeats"]:
        content = r["content"] if len(r["content"]) <= 16 else r["content"][:15] + "…"
        parts.append(f"规矩 D-{r['id']}「{content}」这周被提醒 {r['n']} 次，要不要再讲一遍或者改改")
    text = "；".join(parts)
    if not head:
        text = "今天" + text
    return (text if len(text) <= BRIEF_LEN else text[:BRIEF_LEN - 1] + "…") + "。"


async def briefs_due() -> None:
    on = agents.enabled()
    if not on:
        return
    now, today = tu.now(), tu.day_start()
    for chat in await db.fetchall("SELECT * FROM chats ORDER BY created_at"):
        if _quiet_chat(chat):
            continue
        hhmm = brief_time(chat)
        if hhmm == "off":
            continue
        try:
            at = tu.today_at(hhmm)
        except ValueError:
            continue
        if not (at <= now < at + 3600):  # 错过一小时就不补
            continue
        for a in on:
            # 先占住今天这一格：每轮都会走到这里，占到的才往下做，没事不发的也占（text 为空）
            if not await db.insert_ignore("INSERT OR IGNORE INTO agent_briefs(agent, chat_id, day, created_at) "
                                          "VALUES(?,?,?,?)", (a["key"], chat["chat_id"], today, now)):
                continue
            text = compose(await facts(a, chat["chat_id"], today))
            if not text:
                continue
            mid = ""
            try:
                with channels.speaking_as(a["key"]):
                    mid = await channels.send_text(chat["chat_id"], text)
            except channels.ChannelError as e:
                log.warning("%s 给群 %s 的小结发送失败：%s", a["name"], chat["chat_id"], e)
            await db.execute("UPDATE agent_briefs SET text=?, message_id=? WHERE agent=? AND chat_id=? AND day=?",
                             (text, mid or "", a["key"], chat["chat_id"], today))


async def brief_now(agent_key: str, chat_id: str) -> str:
    """现在这个助手在这个群会怎么说（@Collie 问「质量助手今天怎么样」、看板预览用），不发、不记。"""
    a = agents.get(agent_key)
    if not a:
        return ""
    return compose(await facts(a, chat_id, tu.day_start()))
