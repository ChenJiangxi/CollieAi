"""会议待办：会开完自动整理（妙记生成事件），或者群里有人发了妙记链接，读妙记的总结、待办和带时间点的逐字稿，
把会上定下要跟进的事整理成一张汇总卡「{会议名} · 待办已提取」：每项写标题、责任人、节点、来源（会议里的时间点）。

- 自动触发：订阅「妙记生成」事件（minutes.minute.generated_v1），妙记标题命中哪个群设置的会议关键字（群设置 meetings，
  比如 ["班前会"]），就整理进哪个群。发妙记链接的老方式保留。
- 卡片上「全部确认建单」一次建好，逐项可以「不用建」。没确认前每项是一张不单独发卡片的待确认单（tickets.source='meeting'），
  过期、识别准确率照常算；确认后每张单的卡片回在汇总卡下面，再发一句带 @ 的汇总。
- 会上说的是本群已经在处理的单，不新建：确认时把会上的说法记进那张单，卡片写「已关联进行中工单 #12，验收结果自动回填」，
  那张单的状态变了汇总卡跟着更新（tickets.refresh 调 refresh_for）。
- 配置 CALENDAR_SYNC=1 时，建好的单按截止时间写进责任人的飞书日程（机器人主日历上建日程，责任人加成参与人）。

需要应用有妙记读取权限，并且这条妙记对应用可见（妙记所有者把它分享给应用，或企业开了相应的权限范围）。
"""

import logging
import re

from . import cards, channels, db, feishu, jobs, llm, people, tickets, warroom
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

LINK = re.compile(r"https?://[\w.-]+\.(?:feishu\.cn|larksuite\.com)/minutes/([A-Za-z0-9]+)")
MAX_ITEMS = 8
AT = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
CAL_SCOPE = 99991672, 230027  # 缺权限的错误码

SYSTEM = """你在整理一场会议（飞书妙记）里定下来、会后要跟进的事。只输出 JSON，键名照这个示例：
{"items": [{"title": "540T 导轨油路检查补油", "detail": "后半夜滑块温度到 63 度，先查导轨油路、补油，弄完在群里说一声",
 "assignee": "P3", "due": "2026-12-14 10:30", "priority": "中", "category": "设备", "equipment": "540T",
 "part": "", "process": "", "at": "00:03", "ticket": null}]}
每一项的字段：
- title：15 字以内，写清对象和要做的事
- detail：一两句，要做什么、为什么、标准是什么，只写会上说过的
- assignee：会上明确由谁负责时填 P 编号，对不上群成员就留空
- due：会上说了时间才填，格式「YYYY-MM-DD HH:MM」，「两个小时内」「下班前」「明早」按那句话在会上说出的时刻推算
- priority：高 / 中 / 低
- category：质量 / 设备 / 物料 / 安全 / 工艺 / 其他
- equipment、part、process：设备或产线、件号或零件名、工序或位置，没有就空字符串
- at：这件事在会上定下来的时间点，照抄逐字稿里那一段开头的时间（比如「03:41」），找不到就空字符串
- ticket：会上说的事就是「本群在处理的工单」里的某一张（同一个设备或件号上的同一个问题），填它的编号数字，不新建；否则填 null
只收会上明确定下、需要会后有人去做的事。讨论过但没定的、当场已经办完的、说「再想想」「以后再说」的，都不收。
最多 8 项。不编造人名、时间和编号。"""


def find_tokens(text: str) -> list[str]:
    out: list[str] = []
    for tok in LINK.findall(text or ""):
        if tok not in out:
            out.append(tok)
    return out[:2]


async def _claim(token: str, chat_id: str) -> bool:
    """同一条妙记在同一个群只整理一次。"""
    return bool(await db.insert_ignore(
        "INSERT OR IGNORE INTO minutes_seen(minute_token, chat_id, created_at) VALUES(?,?,?)", (token, chat_id, tu.now())))


async def handle(chat_id: str, message_id: str, text: str, sender: str = "") -> bool:
    """消息里有妙记链接就接手处理，返回 True。"""
    tokens = find_tokens(text)
    if tokens and not llm.enabled():  # 没配模型整理不了；不记已整理，配好模型后再发一次链接还能整理
        await _say(chat_id, message_id, "妙记链接收到了，但还没接上模型，整理不了会上的待办。")
        return True
    for tok in tokens:
        if await _claim(tok, chat_id):
            jobs.later("minutes", f"{tok}_{chat_id}", chat_id, tok, message_id=message_id, requester=sender,
                       name=f"minutes_{tok}")
    return bool(tokens)


MAX_KEYWORDS, KEYWORD_LEN = 10, 20


def clean_keywords(raw: list) -> list[str] | None:
    """群设置 meetings 的写入检查（@Collie 和看板共用）：去空格、去重；超过个数或长度不对返回 None。
    一个字的关键字（「会」）几乎所有会都命中，所以至少两个字。"""
    out: list[str] = []
    for k in raw:
        k = re.sub(r"\s+", "", str(k))
        if k and k not in out:
            out.append(k)
    if len(out) > MAX_KEYWORDS or any(not 2 <= len(k) <= KEYWORD_LEN for k in out):
        return None
    return out


def keywords(chat: dict | None) -> list[str]:
    """群设置 meetings：会议标题关键字。"""
    raw = people.settings_of(chat).get("meetings") or []
    return [k.strip() for k in raw if isinstance(k, str) and k.strip()] if isinstance(raw, list) else []


async def chats_for(title: str) -> list[str]:
    """妙记标题命中哪些群的会议关键字（抢修群不算）。比的时候两边都去掉空格。"""
    flat = re.sub(r"\s+", "", title or "")
    if not flat:
        return []
    out = []
    for c in await db.fetchall("SELECT * FROM chats WHERE settings LIKE '%\"meetings\"%'"):
        if not warroom.is_war_room(c) and people.is_active(c) and any(re.sub(r"\s+", "", k) in flat for k in keywords(c)):
            out.append(c["chat_id"])
    return out


async def on_generated(ev: dict) -> None:
    """妙记生成事件（会开完、妙记出来了）。按 SDK 的 P2MinutesMinuteGeneratedV1，事件里有 minute_token、
    minute_source{source_type, source_entity_id}、subscriber_ids；标题要再读妙记信息才有。"""
    token = str(ev.get("minute_token") or "")
    if not token:
        return
    if not llm.enabled():
        log.info("妙记 %s 生成了，但没配模型，不整理", token)
        return
    try:
        info = await feishu.minute_info(token)
    except channels.ChannelError as e:
        log.warning("妙记 %s 生成了，但读不到妙记信息：%s", token, e)
        return
    title = info.get("title") or ""
    chats = await chats_for(title)
    if not chats:
        log.info("妙记「%s」没有命中任何群的会议关键字，不整理", title)
        return
    owner = info.get("owner_id") or ""
    for chat_id in chats:
        if await _claim(token, chat_id):
            jobs.later("minutes", f"{token}_{chat_id}", chat_id, token, requester=owner, info=info, auto=True,
                       name=f"minutes_{token}_{chat_id}")


def _clip(text: str, head: int = 5000, tail: int = 10000) -> str:
    """逐字稿太长时留开头和结尾（结论和分工多在后面）。"""
    if len(text) <= head + tail:
        return text
    return text[:head] + "\n……（中间省略）……\n" + text[-tail:]


def _at(value) -> str:
    """会议里的时间点：逐字稿可能写「00:03:41」，一小时以内的会显示成「03:41」。"""
    at = str(value or "").strip()
    if not AT.fullmatch(at):
        return ""
    parts = at.split(":")
    return ":".join(parts[1:]) if len(parts) == 3 and int(parts[0]) == 0 else at


def _ticket_ref(value, allowed: set[int]) -> int:
    m = re.search(r"\d+", str(value or ""))
    tid = int(m.group()) if m else 0
    return tid if tid in allowed else 0


async def process(chat_id: str, token: str, message_id: str = "", requester: str = "", info: dict | None = None,
                  auto: bool = False) -> None:
    """读妙记、调模型整理，发汇总卡。auto=True（事件触发）时，没整理出事项就不在群里说话。"""
    title, summary, transcript, created = "", "", "", 0
    todos: list[dict] = []
    errors: list[str] = []
    try:
        info = info or await feishu.minute_info(token)
        title = info.get("title") or ""
        created = int(int(info.get("create_time") or 0) / 1000)
    except channels.ChannelError as e:
        errors.append(str(e))
    try:
        art = await feishu.minute_artifacts(token)
        summary = art.get("summary") or ""
        todos = [t for t in (art.get("minute_todos") or []) if not t.get("is_done")]
    except channels.ChannelError as e:
        errors.append(str(e))
    try:
        transcript = await feishu.minute_transcript(token)
    except channels.ChannelError as e:
        errors.append(str(e))
    if not (summary or todos or transcript):
        log.warning("读妙记 %s 失败：%s", token, "；".join(errors))
        await _say(chat_id, message_id, (f"「{title}」的妙记我打不开。" if title else "这条妙记我打不开。")
                   + "需要妙记所有者把它分享给我，或者管理员给应用开通妙记读取权限。")
        return

    await people.ensure_chat(chat_id)
    members = (await people.members(chat_id))[:120]
    code_of = {m["open_id"]: f"P{i + 1}" for i, m in enumerate(members)}
    oid_of = {v: k for k, v in code_of.items()}
    active = [t for t in await tickets.active_in_chat(chat_id) if t["status"] in ("open", "resolved")][-30:]
    ticket_lines = []
    for t in active:
        who = await people.name_of(t["assignee_open_id"], chat_id) if t["assignee_open_id"] else "未定"
        ticket_lines.append(f"#{t['id']} {t['title']}（{cards.status_label(t)}，负责人 {who}"
                            + (f"，设备 {t['equipment']}" if t.get("equipment") else "") + "）")
    todo_lines = "\n".join(f"· {t.get('content', '')}（妙记标的负责人：{'、'.join(t.get('assignees') or []) or '无'}）"
                           for t in todos) or "（无）"
    user = "\n".join([
        f"现在：{tu.now_for_model()}",
        f"会议：{title or '（无标题）'}，开始于 {tu.fmt_model(created) if created else '未知'}",
        "群成员：",
        *[f"{code_of[m['open_id']]} {m['name']}" for m in members],
        "",
        "本群在处理的工单：",
        *(ticket_lines or ["（无）"]),
        "",
        f"妙记总结：{summary or '（无）'}",
        f"妙记识别的待办：\n{todo_lines}",
        "",
        "逐字稿（每段开头是「说话人 时间点」，时间点从会议开始算）：",
        _clip(transcript) or "（无）",
    ])
    try:
        data = await llm.json_call(SYSTEM, user, purpose="minutes")
    except llm.LLMError as e:
        log.error("整理妙记 %s 出错：%s", token, e)
        await _say(chat_id, message_id, f"「{title or '这场会'}」的妙记读到了，但整理待办时模型出错"
                   + ("，稍后再发一次链接试试。" if message_id else "，在群里发一次妙记链接可以重来。"))
        await db.execute("DELETE FROM minutes_seen WHERE minute_token=? AND chat_id=?", (token, chat_id))
        return
    items = [x for x in (data.get("items") or []) if isinstance(x, dict) and x.get("title")][:MAX_ITEMS]
    if not items:
        if auto:
            log.info("妙记「%s」没整理出会后要跟进的事", title)
        else:
            await _say(chat_id, message_id, f"看完了「{title or '这场会'}」，没找到会后需要跟进的事。")
        return

    now = tu.now()
    mid = await db.execute(
        "INSERT INTO meetings(chat_id, minute_token, title, started_at, source, message_id, requester, created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (chat_id, token, title[:80], created or None, "event" if auto else "link", message_id, requester, now))
    allowed = {t["id"] for t in active}
    linked: set[int] = set()
    for idx, x in enumerate(items):
        at = _at(x.get("at"))
        ref = _ticket_ref(x.get("ticket"), allowed)
        if ref:
            if ref in linked:  # 同一张单会上说了两次，只记一项
                continue
            linked.add(ref)
            note = str(x.get("detail") or x.get("title"))[:200]
            await db.execute("INSERT INTO meeting_items(meeting_id, idx, kind, ticket_id, at, note) VALUES(?,?,?,?,?,?)",
                             (mid, idx, "link", ref, at, note))
            continue
        due = tu.parse(x.get("due"))
        t = await tickets.create(
            chat_id, title=str(x["title"]), detail=str(x.get("detail") or ""), priority=str(x.get("priority") or "中"),
            category=str(x.get("category") or ""), equipment=str(x.get("equipment") or ""),
            part=str(x.get("part") or ""), process=str(x.get("process") or ""),
            assignee=oid_of.get(str(x.get("assignee") or ""), ""), reporter=tickets.person(requester),
            due_at=due if due and due > now else None,  # 会上说的时间已经过了就不填
            status="draft", source="meeting", source_message_ids=[message_id] if message_id else [], post=False)
        await db.execute("INSERT INTO meeting_items(meeting_id, idx, kind, ticket_id, at) VALUES(?,?,?,?,?)",
                         (mid, idx, "new", t["id"], at))
    card = await card_for(mid)
    cmid = ""
    try:
        if message_id:
            try:
                cmid = await channels.reply_card(message_id, card)
            except channels.ChannelError:  # 链接那条消息撤回了等：直接发在群里
                cmid = await channels.send_card(chat_id, card)
        else:
            cmid = await channels.send_card(chat_id, card)
    except channels.ChannelError as e:
        log.error("发会议待办卡片失败：%s", e)
    if cmid:
        await db.execute("UPDATE meetings SET card_message_id=? WHERE id=?", (cmid, mid))
        return
    # 汇总卡没发出去：这些草稿群里看不到（补发不发会议待办的单张卡片），撤掉；放掉「整理过」的记录，再发一次链接能重来
    for r in await db.fetchall("SELECT ticket_id FROM meeting_items WHERE meeting_id=? AND kind='new'", (mid,)):
        await tickets.drop(r["ticket_id"], "bot", "会议待办卡片没发出去")
    await db.execute("DELETE FROM minutes_seen WHERE minute_token=? AND chat_id=?", (token, chat_id))
    await _say(chat_id, message_id, f"「{title or '这场会'}」的待办整理好了，但卡片没发出去，再发一次妙记链接试试。")


# ---------- 汇总卡 ----------

async def get(mid: int) -> dict | None:
    return await db.fetchone("SELECT * FROM meetings WHERE id=?", (mid,))


def _state(item: dict, t: dict) -> str:
    """新建的项还挂着 pending，但那张待确认单已经在别处确认、否掉或过期了，按工单现状算。"""
    if item["state"] != "pending" or item["kind"] == "link":
        return item["state"]
    if t["status"] == "draft":
        return "pending"
    return "skipped" if t["status"] == "dropped" else "done"


async def _line(item: dict, t: dict, state: str, chat_id: str) -> str:
    if item["kind"] == "link":
        if state == "skipped":
            return f"{await tickets.actor_name(item['decided_by'], chat_id)} 标了不关联" if item["decided_by"] else "不关联"
        if state == "pending":
            return f"本群在处理的 #{t['id']}，确认后把会上的说法记进这张单，不新建"
        line = f"已关联进行中工单 #{t['id']}，验收结果自动回填"
        if t["status"] == "closed":
            line = f"已关联工单 #{t['id']}，已验收结案" + (f"：{t['result'][:60]}" if t.get("result") else "")
        elif t["status"] == "resolved":
            line += "（处理完了，等验收）"
        return line
    if state == "skipped":
        ev = await db.fetchone("SELECT actor, detail FROM ticket_events WHERE ticket_id=? AND kind='drop' "
                               "ORDER BY id DESC LIMIT 1", (t["id"],))
        if ev and ev["actor"] == "bot":
            return "没人确认，已自动收起"
        if ev:
            return f"{await tickets.actor_name(ev['actor'], chat_id)} 标了不用建"
    if state == "done" and t["status"] == "closed" and t.get("result"):
        return f"结果：{t['result'][:60]}"
    return ""


async def card_for(mid: int) -> dict | None:
    m = await get(mid)
    if not m:
        return None
    items = []
    for r in await db.fetchall("SELECT * FROM meeting_items WHERE meeting_id=? ORDER BY idx", (mid,)):
        t = await tickets.get(r["ticket_id"])
        if not t:
            continue
        state = _state(r, t)
        items.append({**r, "ticket": t, "state": state, "line": await _line(r, t, state, m["chat_id"])})
    bot = get_settings().bot_name
    via = "妙记生成后自动整理" if m["source"] == "event" else "已读妙记"
    footer = f"{bot} · {via} · 自动提取待办"
    if m.get("decided_by"):
        footer += f" · {await tickets.actor_name(m['decided_by'], m['chat_id'])} 确认建单"
    return cards.meeting_card(m, items, footer)


async def refresh(mid: int) -> None:
    m = await get(mid)
    if not m or not m.get("card_message_id"):
        return
    card = await card_for(mid)
    if card:
        try:
            await channels.patch_card(m["card_message_id"], card)
        except channels.ChannelError as e:
            log.warning("更新会议待办卡片失败：%s", e)


async def refresh_for(ticket_id: int) -> None:
    """工单变了（确认、改负责人、结案……），它所在的会议汇总卡跟着更新。"""
    for r in await db.fetchall("SELECT DISTINCT meeting_id FROM meeting_items WHERE ticket_id=?", (ticket_id,)):
        await refresh(r["meeting_id"])


async def card_message_of(ticket_id: int) -> str:
    """这张单所在会议汇总卡的消息号（单张工单卡片回在它下面）。"""
    row = await db.fetchone("SELECT m.card_message_id FROM meeting_items i JOIN meetings m ON m.id=i.meeting_id "
                            "WHERE i.ticket_id=? AND i.kind='new' ORDER BY m.id DESC LIMIT 1", (ticket_id,))
    return (row or {}).get("card_message_id") or ""


# ---------- 卡片按钮 ----------

async def confirm_all(mid: int, operator: str) -> tuple[bool, str]:
    """「全部确认建单」：还没定的新项建单，关联项把会上的说法记进那张单；然后发一句带 @ 的汇总，按设置写日程。"""
    m = await get(mid)
    if not m:
        return False, "找不到这次会议的待办"
    key = f"meeting_ok_{mid}"
    if not await db.claim(key):  # 连点、飞书重推
        return False, "已经在建了，稍等"
    try:
        created: list[tuple[dict, str, str]] = []  # (工单, 拉人说明, 会议时间点)
        linked: list[dict] = []
        for r in await db.fetchall("SELECT * FROM meeting_items WHERE meeting_id=? AND state='pending' ORDER BY idx",
                                   (mid,)):
            t = await tickets.get(r["ticket_id"])
            if not t:
                continue
            if r["kind"] == "new" and t["status"] != "draft":
                continue  # 已经在别处确认、否掉或过期了
            if not await db.update("UPDATE meeting_items SET state='done', decided_by=? "
                                   "WHERE meeting_id=? AND idx=? AND state='pending'", (operator, mid, r["idx"])):
                continue  # 同时有人点了这一项的「不用建」
            if r["kind"] == "new":
                ok, pulled = await tickets.confirm(t["id"], operator, announce=False)
                if ok:
                    created.append((await tickets.get(t["id"]), pulled, r["at"]))
            elif t["status"] in tickets.ACTIVE:
                src = f"会议 {r['at']}" if r["at"] else "会议"
                await tickets.add_note(t["id"], f"「{m['title'] or '会议'}」（{src}）：{r['note']}", operator)
                linked.append(await tickets.get(t["id"]))
        if not created and not linked:
            await refresh(mid)
            return False, "没有要确认的项了"
        await db.execute("UPDATE meetings SET decided_by=?, decided_at=? WHERE id=?", (operator, tu.now(), mid))
        cal = ""
        if get_settings().calendar_sync and created:
            cal = await _schedule(m, created)
        await refresh(mid)
        await _announce(m, created, linked, cal)
        return True, f"已建 {len(created)} 张单" + (f"，{len(linked)} 项记进了在处理的单" if linked else "")
    except Exception:
        await db.release(key)
        raise


async def skip_item(mid: int, idx: int, operator: str) -> tuple[bool, str]:
    """逐项「不用建」（关联项是「不关联」）。"""
    r = await db.fetchone("SELECT * FROM meeting_items WHERE meeting_id=? AND idx=?", (mid, idx))
    if not r:
        return False, "找不到这一项"
    t = await tickets.get(r["ticket_id"])
    if r["kind"] == "new" and (not t or t["status"] != "draft"):
        await refresh(mid)
        return False, "这一项已经建单或收起了"
    if not await db.update("UPDATE meeting_items SET state='skipped', decided_by=? "
                           "WHERE meeting_id=? AND idx=? AND state='pending'", (operator, mid, idx)):
        return False, "这一项已经处理过了"
    if r["kind"] == "new":
        await tickets.drop(r["ticket_id"], operator, "会上提的这项不用建")  # 会触发 refresh_for，汇总卡跟着改
    await refresh(mid)
    return True, "好的，这项不建" if r["kind"] == "new" else "好的，不关联"


async def _announce(m: dict, created: list[tuple[dict, str, str]], linked: list[dict], cal: str) -> None:
    """确认后在汇总卡下面发一句文字（文字里的 @ 一定会通知到人）。"""
    lines = []
    for t, pulled, _at in created:
        who = channels.at(t["assignee_open_id"]) if t.get("assignee_open_id") else "负责人未定"
        lines.append(f"#{t['id']} {t['title']} → {who}，截止 {tu.fmt(t['due_at']) if t.get('due_at') else '未定'}"
                     + (f"（{pulled}）" if pulled else ""))
    for t in linked:
        lines.append(f"#{t['id']} {t['title']}：会上的说法已记进这张单，结案后汇总卡上自动回填")
    tail = []
    if cal:
        tail.append(cal)
    else:
        tail.append("到期前我会在群里提醒，完成后直接在群里回一声。")
    if any(not t.get("assignee_open_id") for t, _p, _a in created):
        tail.append("没定负责人的，谁接手在群里说一声，我来改。")
    text = f"「{m['title'] or '会议'}」的待办已确认：\n" + "\n".join(lines) + "\n" + "".join(tail)
    await _say(m["chat_id"], m.get("card_message_id") or "", text)


async def calendar_follow(tid: int) -> None:
    """会议待办写进了日程以后，工单改了截止、换了负责人、结案、撤单：删掉旧日程；还在处理、有负责人和截止的，按新的重建
    （换了负责人时旧负责人的日历上不留）。tickets 在这些地方用 bg.spawn 调；没写过日程的单直接返回。"""
    rows = await db.fetchall("SELECT * FROM meeting_items WHERE ticket_id=? AND calendar_event_id!=''", (tid,))
    if not rows:
        return
    t = await tickets.get(tid)
    try:
        cal = await feishu.calendar_primary()
    except channels.ChannelError as e:
        log.warning("#%s 日程没跟着改：%s", tid, _cal_error(e))
        return
    keep = t and t["status"] in ("open", "resolved") and t.get("assignee_open_id") and t.get("due_at")
    for r in rows:
        # 先占住这一行：同一张单连着改两次，两个后台任务不会都去删、都去建
        if not await db.update("UPDATE meeting_items SET calendar_event_id='' WHERE meeting_id=? AND idx=? "
                               "AND calendar_event_id=?", (r["meeting_id"], r["idx"], r["calendar_event_id"])):
            continue
        try:
            await feishu.calendar_delete_event(cal, r["calendar_event_id"])
        except channels.ChannelError as e:
            log.warning("#%s 删旧日程失败：%s", tid, _cal_error(e))
        if not keep:
            continue
        m = await get(r["meeting_id"]) or {}
        src = f"会议 {r['at']}" if r.get("at") else "会议"
        desc = (f"「{m.get('title') or '会议'}」（{src}）定的待办，工单 #{tid}。\n{t.get('detail') or ''}\n"
                f"完成后在群里回一声，{get_settings().bot_name} 会更新工单。")
        try:
            eid = await feishu.calendar_create_event(
                cal, f"#{tid} {t['title']}", desc, t["due_at"] - 1800, t["due_at"],
                idempotency_key=f"collie-ticket-{tid}-due-{t['due_at']}-at-{tu.now()}-calendar")
            if eid:
                await feishu.calendar_add_attendees(cal, eid, [t["assignee_open_id"]])
                await db.execute("UPDATE meeting_items SET calendar_event_id=? WHERE meeting_id=? AND idx=?",
                                 (eid, r["meeting_id"], r["idx"]))
        except channels.ChannelError as e:
            log.warning("#%s 重建日程失败：%s", tid, _cal_error(e))


async def _schedule(m: dict, created: list[tuple[dict, str, str]]) -> str:
    """CALENDAR_SYNC=1：按截止时间在机器人主日历上建日程（截止前半小时到截止），把责任人加成参与人。
    返回给群里的一句话；日程号记在 meeting_items.calendar_event_id。"""
    todo = [(t, at) for t, _p, at in created if t.get("assignee_open_id") and t.get("due_at")]
    if not todo:
        return ""
    done, err = 0, ""
    try:
        cal = await feishu.calendar_primary()
    except channels.ChannelError as e:
        return f"待办没写进日程：{_cal_error(e)}。到期前我会在群里提醒，完成后直接在群里回一声。"
    for t, at in todo:
        src = f"会议 {at}" if at else "会议"
        desc = (f"「{m['title'] or '会议'}」（{src}）定的待办，工单 #{t['id']}。\n{t.get('detail') or ''}\n"
                f"完成后在群里回一声，{get_settings().bot_name} 会更新工单。")
        try:
            eid = await feishu.calendar_create_event(
                cal, f"#{t['id']} {t['title']}", desc, t["due_at"] - 1800, t["due_at"],
                idempotency_key=f"collie-ticket-{t['id']}-due-{t['due_at']}-calendar")
            if eid:
                await feishu.calendar_add_attendees(cal, eid, [t["assignee_open_id"]])
                await db.execute("UPDATE meeting_items SET calendar_event_id=? WHERE meeting_id=? AND ticket_id=?",
                                 (eid, m["id"], t["id"]))
                done += 1
        except channels.ChannelError as e:
            log.warning("#%s 写日程失败：%s", t["id"], e)
            err = _cal_error(e)
    result = f"写进日程 {done} 张" + (f"，{len(todo) - done} 张没写进去：{err}" if done < len(todo) else "")
    await db.execute("UPDATE meetings SET calendar=? WHERE id=?", (result, m["id"]))
    if done == len(todo):
        return "待办已排入各位日程，到期前会收到提醒，完成后直接在群里回一声。"
    if done:
        return f"待办已排入日程（{len(todo) - done} 张没写进去：{err}），到期前会收到提醒，完成后直接在群里回一声。"
    return f"待办没写进日程：{err}。到期前我会在群里提醒，完成后直接在群里回一声。"


def _cal_error(e: channels.ChannelError) -> str:
    if e.code in CAL_SCOPE:
        return "应用还没开通日历权限（calendar:calendar，或者读主日历和建、改日程的三项细分权限）"
    return f"{e.code} {e.msg or ''}".strip()


async def _say(chat_id: str, message_id: str, text: str) -> None:
    try:
        await (channels.reply_text(message_id, text) if message_id else channels.send_text(chat_id, text))
    except channels.ChannelError as e:
        log.warning("会议待办发消息失败：%s", e)
