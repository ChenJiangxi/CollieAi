"""设备告警自动派单：告警接口（POST /api/alarm）、风险监控（watches 里标了 "alarm": true 的）、
其他机器人发进群的告警消息，都走 receive()。

- 群设置 auto_dispatch：off 不自动派（接口和监控来的告警照旧出待确认卡，其他机器人发的告警当普通群消息识别）；
  high（默认）只对高优先级的告警直接派单；all 不论级别都直接派。没命中的出待确认卡。
- 处理人：本群里担任「设备」角色的人（懂这台设备的排前面）→ 本群里处理过这台设备的人（expertise）。
  请假、代理（第 17 项）还没做，暂不看。接口指定了 assignee_open_id 就用它。都找不到照样建成处理中的单，@ 班长定人。
- 处置要求（tickets.instructions）：从已批准的标准做法、最相关的经验里，由模型写一句能照着做的要求，再接上完成时限。
- 要求完成：群设了班次就到这一班交班为止，写「本班次内」（离交班不到半小时顺延到下一班）；没设默认 4 小时内。
- 群里：先发一句告警摘要「⚠️ 设备数据异常：……」，再把维修工单卡片回在它下面。其他机器人发的告警本来就在群里，
  卡片直接回在那条消息下面，不再重复发摘要。
- 同一台设备已经有一张告警单没结：不再建新单，记进那张单（「又报警」），半小时内重复的只记不说。
- 告警派的单不自动拉抢修群（停线除外，见 warroom.wants），要拉就点卡片上的「拉抢修群」。

收其他机器人的消息要应用开通「获取群组中用户和机器人消息」（im:message.group_msg.include_bot:read），
事件里 sender_type 是 bot（历史消息接口里叫 app）；自定义机器人（Webhook）发的算不算，官方文档没写，未实测。
"""

import asyncio
import json
import logging
import re

from . import (agents, channels, db, delegations, entities, expertise, handover, identity, knowledge, learning, llm,
               people, roles, tickets, usage)
from . import timeutil as tu

log = logging.getLogger(__name__)

MODES = ("off", "high", "all")
DEFAULT_DUE_HOURS = 4
MIN_SHIFT_LEFT = 30 * 60  # 离交班不到半小时，「本班次内」来不及，顺延到下一班
REPEAT_QUIET = 30 * 60    # 同一张单又报警：半小时内只记进单子，不在群里再说
MAX_ALARMS = 5
BOT_SENDERS = ("bot", "app")  # 事件里叫 bot，历史消息接口里叫 app
_locks: dict[str, asyncio.Lock] = {}  # 每个群一把：查「这台设备有没有没结的告警单」到建单之间要调模型写处置要求，
                                      # 设备连着报两条时不排队会建出两张单
LOOKS_LIKE = re.compile(r"告警|报警|预警|警报|异常|超限|超阈值|阈值|超温|过载|过流|跳闸|故障|停机|宕机|alarm|alert|fault", re.I)

PARSE_SYSTEM = """你在读工厂里设备监控系统、MES 或其他机器人发进群的消息，判断是不是设备告警，是就拆成字段。只输出 JSON，键名照这个示例：
{"alarms": [{"equipment": "540T 压力机", "title": "540T 滑块温度连续超阈值",
 "summary": "540T 压力机滑块温度 63.2℃，连续 3 个周期超过阈值 60℃",
 "detail": "告警编号 ALM-0388，23:41 起", "priority": "高", "part": "", "process": ""}]}
- 不是设备告警（构建通知、日报、审批提醒、天气……）就输出 {"alarms": []}；「已恢复」「告警解除」也不算，输出空
- equipment：设备或产线名，照消息里的写法
- title：20 字以内，设备加什么异常
- summary：一句话，照原文写清设备、测点、数值、阈值和持续情况，不加推测
- detail：summary 里没写到的其他信息（告警编号、时间、其他测点），summary 已经有的不要重复，没有就空字符串，不编造
- priority：高 = 已停机、停线、跳闸、有安全风险，或持续、连续多次超过上限；中 = 单次超限、趋势异常、偏离预警值；低 = 提示类
- part、process：件号、工序，消息里没有就空字符串
- 一条消息里几台设备分别告警就分开写，最多 5 条"""

INSTRUCT_SYSTEM = """你在给一张设备维修工单写「处置要求」：一句话、现场能照着做的动作，40 字以内，比如「先降速运行，补油检查导轨」。
依据的先后：已批准的标准做法（S-）> 以前同设备同类问题的处理经验（E-）> 告警本身。候选里和这台设备、这类问题对不上的不要用。
只写依据里有的做法，或者稳妥的通用动作（到现场确认告警、降速或停机检查、排查原因），不编造参数。
不要写完成时限，时限会另外接上。只输出 JSON：{"instructions": "……", "basis": "S-2"}
basis 填依据的编号（S-2、E-5），只按告警本身写的填空字符串。"""


def mode_of(chat: dict | None) -> str:
    m = people.settings_of(chat).get("auto_dispatch") or "high"
    return m if m in MODES else "high"


# 「告警解除」「已恢复」这类：去掉以后不再像告警的，不拿去让模型解析（解析提示本来就要求这类返回空）
RECOVERED = re.compile(r"(?:告警|报警|警报|预警|故障|异常)已?(?:解除|消除|清除|恢复)|已恢复|恢复正常|recovered|resolved|cleared", re.I)


def looks_like(text: str) -> bool:
    return len(text or "") >= 6 and bool(LOOKS_LIKE.search(RECOVERED.sub("", text)))


def _span(seconds: int) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes} 分钟内" if minutes < 120 else f"{round(minutes / 60)} 小时内"


def due_for(chat: dict | None, due_minutes: int | None = None) -> tuple[int, str]:
    """要求完成的时间和写在处置要求里的说法（本班次内 / 4 小时内）。"""
    now = tu.now()
    if due_minutes:
        return now + due_minutes * 60, _span(due_minutes * 60)
    ends = handover.upcoming(people.settings_of(chat).get("shifts") or [], now)
    if ends:
        if ends[0] - now >= MIN_SHIFT_LEFT or len(ends) < 2:
            return ends[0], "本班次内"
        return ends[1], "下一班次内"
    return now + DEFAULT_DUE_HOURS * 3600, f"{DEFAULT_DUE_HOURS} 小时内"


async def _members(chat_id: str) -> set[str] | None:
    """本群现在有谁（现查飞书，查不了用缓存；缓存也没有返回 None，表示不按群成员筛）。"""
    try:
        return {m.get("member_id") for m in await channels.chat_members(chat_id) if m.get("member_id")}
    except channels.ChannelError as e:
        log.warning("查群 %s 成员失败，用缓存：%s", chat_id, e)
    rows = await db.fetchall("SELECT open_id FROM members WHERE chat_id=?", (chat_id,))
    return {r["open_id"] for r in rows} or None


async def pick_handler(chat_id: str, equipment: str, part: str = "", process: str = "") -> tuple[str, str]:
    """选处理人：本群的「设备」角色（懂这台设备的排前面），没有再找本群处理过这台设备的人；在请假的往后放。
    返回（open_id, 为什么选他）；找不到返回 ("", "")。
    合适的人都在请假时仍派给第一个（派单时会同时 @ 他的代理人，见 delegations.on_assign）。"""
    here = await _members(chat_id)
    scope = await people.knowledge_chats(chat_id)
    experts = await expertise.experts_for(equipment, part, process, "设备", scope) if (equipment or part) else []
    # 按人比（identity.py）：他在别的平台处理过的也算，派单用他在本群的账号
    count = {identity.key(p["open_id"]): p["count"] for p in experts}
    order = {identity.key(p["open_id"]): i for i, p in enumerate(experts)}
    picks: list[tuple[str, str]] = []
    for oid in sorted(await roles.holders(chat_id, "设备"), key=lambda o: order.get(identity.key(o), len(experts))):
        if here is None or oid in here:
            n = count.get(identity.key(oid))
            picks.append((oid, "本群设备" + (f"，处理过 {n} 次这台设备的问题" if n else "")))
    for p in experts:
        oid = p["open_id"] if here is None else identity.pick_in(p["open_id"], here)
        if oid and not any(identity.same(oid, x) for x, _ in picks):
            picks.append((oid, f"处理过 {p['count']} 次这台设备的问题"))
    for oid, why in picks:
        if not await delegations.away(oid, chat_id):
            return oid, why
    if picks:
        oid, why = picks[0]
        return oid, why + "（合适的人都在请假，由代理人跟）"
    return "", ""


async def write_instructions(chat_id: str, a: dict) -> tuple[str, str]:
    """处置要求（不含时限）和依据的编号。模型用不了时取标准做法第一步或经验里的处理办法。"""
    scope = await people.knowledge_chats(chat_id)
    eq = a.get("equipment") or ""
    q = " ".join(x for x in (a.get("title"), eq, a.get("part"), a.get("detail")) if x)
    # 全文检索按字面撞上的标准做法可能是别的设备的（扭矩扳手的步骤不能拿来修压力机），有设备名就只认同一台
    stds = [x for x in await learning.search_standards(q, scope, 4) if not eq or expertise.same(eq, x.get("equipment"))][:2]
    exps = await knowledge.search(q, 8, scope)
    same_eq = [e for e in exps if eq and expertise.same(eq, e.get("equipment"))]
    exps = (same_eq or exps)[:3]
    if stds:
        fallback, basis = (json.loads(stds[0].get("steps") or "[]") or [stds[0]["title"]])[0], f"S-{stds[0]['id']}"
    elif same_eq:
        fallback, basis = re.split(r"[；;。]", same_eq[0].get("action") or "")[0], f"E-{same_eq[0]['id']}"
    else:
        fallback, basis = "", ""
    fallback = fallback.strip() or "到现场确认告警，排查原因"
    if not llm.enabled() or await usage.paused():
        return fallback, basis
    listing = [f"S-{s['id']}｜标准做法｜{s['title']}｜步骤 {'；'.join(json.loads(s.get('steps') or '[]'))[:300]}" for s in stds]
    listing += [f"E-{e['id']}｜{e['title']}｜设备 {e.get('equipment') or '—'}｜现象 {(e.get('symptom') or '')[:80]}"
                f"｜原因 {(e.get('cause') or '')[:60]}｜处理 {(e.get('action') or '')[:150]}" for e in exps]
    user = (f"告警：{a.get('summary') or a.get('title')}\n设备：{a.get('equipment') or '—'}\n{a.get('detail') or ''}\n\n"
            "依据：\n" + ("\n".join(listing) or "（没有相关的标准做法和经验）"))
    try:
        data = await llm.json_call(INSTRUCT_SYSTEM, user, purpose="dispatch")
    except llm.LLMError as e:
        log.warning("写处置要求失败：%s", e)
        return fallback, basis
    text = str(data.get("instructions") or "").strip().rstrip("。；;，,. ")
    ref = str(data.get("basis") or "").strip().upper().replace(" ", "")
    known = {f"S-{s['id']}" for s in stds} | {f"E-{e['id']}" for e in exps}
    return (text[:60], ref if ref in known else "") if text else (fallback, basis)


async def _open_alarm(chat_id: str, equipment: str, title: str) -> dict | None:
    """同一台设备还没结的告警单（没有设备名时按标题一样算）。"""
    for t in await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND source='alarm' "
                               "AND status IN ('draft','open','resolved') ORDER BY id DESC", (chat_id,)):
        if equipment and expertise.same(equipment, t["equipment"]):
            return t
        if not equipment and not t["equipment"] and t["title"] == title:
            return t
    return None


async def _repeat(t: dict, summary: str, reply_to: str) -> None:
    """又报警：记进那张单；半小时内重复的只记不说。处理完等验收的单又报警，提醒验收前再确认。"""
    await tickets.add_note(t["id"], f"又报警：{summary}")
    key = f"alarm_repeat:{t['id']}"
    st = await db.kv_get(key) or {}
    n = int(st.get("n") or 1) + 1
    say = tu.now() - int(st.get("said") or 0) >= REPEAT_QUIET
    await db.kv_set(key, {"n": n, "said": tu.now() if say else int(st.get("said") or 0)})
    if not say:
        return
    who = await delegations.mentions([t.get("assignee_open_id") or ""], t["chat_id"])  # 处理人请假：@ 代理人
    text = (f"{who} {t.get('equipment') or t['title']} 又报警（这张单第 {n} 次）：{summary}，已记进 #{t['id']}。".lstrip()
            + ("这张单已标处理完，验收前请再确认现场。" if t["status"] == "resolved" else ""))
    try:
        if reply_to:  # 其他机器人发的：回在那条告警下面
            with agents.speaking(t):
                await channels.reply_text(reply_to, text)
        else:
            await tickets._say(t, text)
    except channels.ChannelError as e:
        log.warning("说 #%s 又报警失败：%s", t["id"], e)


async def receive(chat_id: str, alarm: dict, *, via: str, reply_to: str = "", assignee: str = "",
                  due_minutes: int | None = None, message_ids: list[str] | None = None) -> dict:
    """处理一条设备告警。alarm：equipment、title、summary、detail、priority、part、process。
    via：api（告警接口）/ watch（风险监控）/ bot（其他机器人发进群的，reply_to 是那条消息）。
    返回 {"ticket": 单号, "dispatched": 是否直接派单, "repeat": 是否记进了已有的单, "card_message_id": ...}。"""
    chat = await people.ensure_chat(chat_id)
    equipment = await entities.canonical("设备", str(alarm.get("equipment") or ""))
    title = (str(alarm.get("title") or "").strip() or f"{equipment}告警")[:40]
    detail = str(alarm.get("detail") or "").strip()
    summary = str(alarm.get("summary") or "").strip() or "，".join(
        x for x in (title if equipment in title else f"{equipment} {title}".strip(), detail[:80]) if x)
    priority = alarm.get("priority") if alarm.get("priority") in ("高", "中", "低") else "中"
    part, process = str(alarm.get("part") or ""), str(alarm.get("process") or "")
    reply_to = reply_to if via == "bot" else ""
    async with _locks.setdefault(chat_id, asyncio.Lock()):
        return await _receive(chat, chat_id, alarm, via, reply_to, assignee, due_minutes, message_ids,
                              equipment, title, detail, summary, priority, part, process)


async def _receive(chat: dict | None, chat_id: str, alarm: dict, via: str, reply_to: str, assignee: str,
                   due_minutes: int | None, message_ids: list[str] | None, equipment: str, title: str, detail: str,
                   summary: str, priority: str, part: str, process: str) -> dict:
    old = await _open_alarm(chat_id, equipment, title)
    if old:
        await _repeat(old, summary, reply_to)
        return {"ticket": old["id"], "dispatched": False, "repeat": True, "card_message_id": old.get("card_message_id") or ""}

    body = summary if not detail or detail in summary else f"{summary}\n{detail}"
    mode = mode_of(chat)
    if mode == "off" or (mode == "high" and priority != "高"):  # 没命中：和以前一样出待确认卡
        due = tu.now() + due_minutes * 60 if due_minutes else None
        t = await tickets.create(chat_id, title=title, detail=body, priority=priority, category="设备",
                                 equipment=equipment, part=part, process=process, assignee=assignee, due_at=due,
                                 status="draft", source="alarm", source_message_ids=message_ids, reply_to=reply_to)
        return {"ticket": t["id"], "dispatched": False, "repeat": False, "card_message_id": t.get("card_message_id") or ""}

    handler, why = (assignee, "告警里指定的") if assignee else await pick_handler(chat_id, equipment, part, process)
    due, phrase = due_for(chat, due_minutes)
    action, basis = await write_instructions(chat_id, {**alarm, "equipment": equipment, "title": title})
    instructions = f"{action.rstrip('。；;，,. ')}，{phrase}完成"
    if not reply_to:  # 告警接口、风险监控：先在群里说一句告警摘要，卡片回在它下面
        try:
            # 告警摘要由要接这张单的岗位助手说（一般是设备助手），和随后的维修工单卡片一个口径
            with channels.speaking_as(agents.route("设备", title, body, equipment, part, process)):
                reply_to = await channels.send_text(chat_id, f"⚠️ 设备数据异常：{summary}")
        except channels.ChannelError as e:
            log.warning("发告警摘要失败：%s", e)
    t = await tickets.create(chat_id, title=title, detail=body, priority=priority, category="设备",
                             equipment=equipment, part=part, process=process, assignee=handler, due_at=due,
                             status="open", source="alarm", source_message_ids=message_ids, reply_to=reply_to,
                             instructions=instructions)
    await tickets.log_event(t["id"], "bot", "dispatch", {"via": via, "handler": handler, "why": why, "basis": basis,
                                                         "summary": summary, "phrase": phrase})
    if not handler:
        ask = (await roles.holders(chat_id, "班长")) or await people.escalation_targets(chat_id)
        await tickets._say(t, " ".join(channels.at(x) for x in ask[:3]) + f" #{t['id']} 设备告警已建单，但本群没设「设备」角色，"
                              f"也没找到处理过{equipment or '这台设备'}的人，请指定处理人（比如「#{t['id']} 交给某某」）。")
    return {"ticket": t["id"], "dispatched": True, "repeat": False, "card_message_id": t.get("card_message_id") or ""}


async def parse(text: str, chat_id: str) -> list[dict]:
    """让模型判断一段消息或监控数据是不是设备告警，拆成字段。不是告警返回 []。"""
    chat = await db.fetchone("SELECT settings FROM chats WHERE chat_id=?", (chat_id,))
    role = people.settings_of(chat).get("role") or ""
    try:
        data = await llm.json_call(PARSE_SYSTEM, (f"这个群是：{role}\n\n" if role else "") + f"消息：\n{text[:3000]}",
                                   purpose="alarm")
    except llm.LLMError as e:
        log.warning("解析设备告警失败：%s", e)
        return []
    out = []
    for a in (data.get("alarms") or [])[:MAX_ALARMS]:
        if isinstance(a, dict) and (a.get("title") or a.get("summary")):
            out.append({k: str(a.get(k) or "").strip() for k in
                        ("equipment", "title", "summary", "detail", "priority", "part", "process")})
    return out


async def from_bot_message(chat_id: str, message_id: str, text: str) -> bool:
    """其他机器人发进群的消息：像设备告警就解析、派单，返回 True（这条不再走群聊识别）。
    群设置 auto_dispatch=off、外部群、抢修群、超了模型预算，都返回 False，照普通消息处理。"""
    if not looks_like(text):
        return False
    chat = await people.ensure_chat(chat_id)
    if not chat or chat.get("external") or mode_of(chat) == "off" or people.settings_of(chat).get("war_room_of"):
        return False
    if not llm.enabled() or await usage.paused():  # 群里的告警消息要模型拆字段；没有就照普通消息处理
        return False
    found = await parse(text, chat_id)
    for a in found:
        await receive(chat_id, a, via="bot", reply_to=message_id, message_ids=[message_id])
    return bool(found)


async def from_watch(w: dict, rows: list[dict]) -> bool:
    """风险监控里标了 "alarm": true 的：查出来的数据当设备告警。返回 False 时调用方照旧发风险预警卡片。"""
    chat_id = w.get("chat") or ""
    if not rows or not chat_id or not llm.enabled() or await usage.paused():
        return False
    lines = [f"监控：{w.get('name')}（{w.get('hint') or ''}）"]
    lines += ["；".join(f"{k} {v}" for k, v in r.items()) for r in rows[:10]]
    found = await parse("\n".join(lines), chat_id)
    for a in found:
        await receive(chat_id, a, via="watch")
    return bool(found)
