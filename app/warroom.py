"""抢修群：设备停了、产线停了，Collie 临时建一个群，把负责人、提出人、协办人和本群的班长、设备拉进来，
进展和验收都在新群里同步；原群的卡片跟着变，结案后在抢修群发处理小结、群名前加「[已结案]」，不解散。

触发：
- 自动：工单进入处理中（确认建单、直接建单）或级别、类别改了以后，按群设置 war_room 判断
  （off 不自动拉；high 默认，高优先级的设备单和停线单；all 设备单和停线单不论级别）；
  设备告警自动派的单（alarms.py）只在停线时自动拉，其余的点卡片上的按钮手动拉；
- 手动：@Collie「拉个抢修群」，或者点工单卡片上的「拉抢修群」。手动的不看 war_room 设置。

新群由 Collie 当群主（建群时不指定群主，飞书默认建群的机器人是群主），所以结案后能改群名。
同步关系记在 ticket_links（kind='war_room'），tickets.war_room 记抢修群的群号（卡片据此不再显示按钮）。
抢修群里的消息照常识别：同步过来的单在识别上下文里本来就有（extractor 读 ticket_links）。
"""

import json
import logging
import re

from . import agents, cards, channels, db, delegations, feishu, people, roles
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

MODES = ("off", "high", "all")
STOP_LINE = re.compile(r"停线|停产|断线|全线停|整线停|线停了|产线停")  # 单台设备「停机」不算停线
PULL_ROLES = ("班长", "设备")  # 除了负责人、提出人、协办人，再拉本群这两个角色的人
MAX_MEMBERS = 50  # 飞书建群一次最多拉 50 人
CLOSED_PREFIX = {"closed": "[已结案] ", "dropped": "[已撤单] "}


def mode_of(chat: dict | None) -> str:
    m = people.settings_of(chat).get("war_room") or "high"
    return m if m in MODES else "high"


# 「下午可能要停线」「怕停产」「避免停线」「停线风险」「或致 S5 停线」说的是还没停：去掉这些说法再看。
# 中间可以夹一个短的线名（「可能 B 线停线」「或致S5停线」）；「导致停线」是已经停了，不算
MAYBE_STOP = re.compile(r"(可能|也许|或许|会不会|担心|怕|避免|防止|以免|免得|不至于|不会|没有|没|不|未|或致|或将|恐|"
                        r"即将|快要|将)[要会得]?[\sA-Za-z0-9号线]{0,4}(停线|停产|断线)|(停线|停产|断线)(的)?风险")


def is_stop_line(t: dict) -> bool:
    text = MAYBE_STOP.sub("", f"{t.get('title') or ''} {t.get('detail') or ''}")
    return bool(STOP_LINE.search(text))


def wants(t: dict, mode: str) -> str:
    """按群设置这张单该不该自动拉抢修群，该拉就返回原因。"""
    if mode == "off" or t.get("war_room") or t["status"] != "open":
        return ""
    if is_stop_line(t):
        return "停线"
    if t.get("source") == "alarm" and t.get("instructions"):  # 设备告警自动派的单已经有处理人，不停线就不另拉群
        return ""
    if t.get("category") == "设备" and (mode == "all" or t.get("priority") == "高"):
        return "高优先级设备故障" if t.get("priority") == "高" else "设备故障"
    return ""


def is_war_room(chat: dict | None) -> bool:
    return bool(people.settings_of(chat).get("war_room_of"))


async def offer_button(t: dict) -> bool:
    """工单卡片上要不要放「拉抢修群」按钮：已经拉过的、外部群的、本身就在抢修群里的单不放（点了也拉不成）；
    所在平台不能建群的（钉钉、企业微信群）也不放。"""
    if t.get("war_room") or t.get("status") != "open" or not channels.supports(t["chat_id"], "create_chat"):
        return False
    chat = await db.fetchone("SELECT external, settings FROM chats WHERE chat_id=?", (t["chat_id"],))
    return not (chat and (chat.get("external") or is_war_room(chat)))


async def link_of(t: dict) -> dict | None:
    if not t.get("war_room"):
        return None
    return await db.fetchone("SELECT * FROM ticket_links WHERE ticket_id=? AND chat_id=? AND kind='war_room'",
                             (t["id"], t["war_room"]))


async def target(t: dict) -> tuple[str, str]:
    """这张单的事在哪儿说：拉了抢修群就回在抢修群的卡片下面，否则回在原卡片下面。返回（回复哪条消息, 群）。"""
    link = await link_of(t)
    if link:
        return link.get("card_message_id") or "", link["chat_id"]
    return t.get("card_message_id") or "", t["chat_id"]


def _name(t: dict) -> str:
    base = (t.get("equipment") or t["title"]).strip()[:30]
    return f"{base}抢修组"


async def _members(t: dict, actor: str) -> list[str]:
    from . import tickets

    ids = [t.get("assignee_open_id") or "", t.get("reporter_open_id") or ""]
    ids += tickets.collaborators_of(t)  # 协办人
    for role in PULL_ROLES:
        ids += await roles.holders(t["chat_id"], role)
    ids += list((await delegations.cover(ids, t["chat_id"])).values())  # 请假的人的代理人也拉进来
    ids.append(tickets.person(actor))  # 点按钮或 @Collie 要求拉群的人
    out: list[str] = []
    for x in ids:
        if x and x not in out and x not in tickets.SYSTEM_ACTORS:
            out.append(x)
    return out[:MAX_MEMBERS]


def _fail_text(e: channels.ChannelError) -> str:
    if isinstance(e, channels.Unsupported):
        return f"{channels.label_of(e.platform)}群里不能由 {get_settings().bot_name} 建抢修群，进展就在本群跟"
    if e.code in (99991672, 230027):
        return "应用还没开通建群权限（im:chat 或 im:chat:create），开通后再试"
    if e.code in (232024, 232043, 232030):
        return f"有人不在应用的可用范围里，或者编号不对，建群失败：{e.msg}"
    return f"建群失败：{e.msg or e.code}"


async def maybe_auto(tid: int) -> None:
    """工单进入处理中、级别或类别变了以后调：按群设置判断要不要自动拉抢修群。"""
    from . import tickets

    t = await tickets.get(tid)
    if not t or t.get("war_room") or t["status"] != "open" or not channels.supports(t["chat_id"], "create_chat"):
        return
    chat = await people.ensure_chat(t["chat_id"])
    if not chat or chat.get("external") or is_war_room(chat):
        return
    why = wants(t, mode_of(chat))
    if not why:
        return
    ok, msg = await open_for(tid, "bot", f"{why}，按群设置自动拉群")
    if not ok:
        log.warning("#%s 自动拉抢修群没成：%s", tid, msg)


async def open_for(tid: int, actor: str, reason: str = "", tell_origin: bool = True) -> tuple[bool, str]:
    """给一张处理中的单拉抢修群。返回（成没成, 说明）。
    tell_origin=False：@Collie 要求拉群时，Collie 的回答就在原群里，不再在原卡片下另说一遍。"""
    from . import tickets

    t = await tickets.get(tid)
    if not t:
        return False, "找不到这张单"
    if t.get("war_room"):
        row = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (t["war_room"],))
        return False, f"已经有抢修群「{(row or {}).get('name') or ''}」了"
    if t["status"] != "open":
        return False, "先确认建单，再拉抢修群" if t["status"] == "draft" else "处理中的单才能拉抢修群"
    origin = await people.ensure_chat(t["chat_id"])
    if (origin or {}).get("external"):
        return False, "外部群的单不拉抢修群（群里有企业外的人）"
    if is_war_room(origin):
        return False, "这里已经是抢修群了"
    key = f"war_room:{tid}"
    if not await db.claim(key):  # 按钮连点、自动和手动同时触发：只建一个
        return False, "抢修群正在建，稍等"
    members = await _members(t, actor)
    if not members:
        await db.release(key)
        return False, "没有可以拉进群的人：这张单还没有负责人和提出人"
    name = _name(t)
    bot = get_settings().bot_name
    desc, uuid = f"#{tid} {t['title']}（{bot} 临时组建的抢修群）", f"collie-wr-{tid}-{t['created_at']}"
    # 跟这张单的助手有自己的飞书机器人：一起拉进群，卡片由它发（只有飞书群有这回事）
    own = feishu.OWN_APPS.get(t.get("agent") or "") if channels.platform_of(t["chat_id"]) == "feishu" else None
    try:
        try:
            info = await channels.create_chat(t["chat_id"], name, members, desc, uuid=uuid,
                                              bot_ids=[own.app_id] if own else None)
        except channels.ChannelError as e:
            if not own:
                raise
            # 它的机器人拉不进（应用没发布、可用范围不含建群的人……）：不带它再建一次，群里由主机器人替它说
            log.warning("#%s 建抢修群时拉不进%s的机器人（%s），只拉人", tid, own.name, e)
            info = await channels.create_chat(t["chat_id"], name, members, desc, uuid=uuid + "-n")
    except channels.ChannelError as e:
        await db.release(key)
        log.warning("#%s 建抢修群失败：%s", tid, e)
        return False, _fail_text(e)
    chat_id = info.get("chat_id") or ""
    if not chat_id:
        await db.release(key)
        return False, "建群接口没返回群号"
    now = tu.now()
    await db.execute("INSERT OR REPLACE INTO ticket_links(ticket_id, chat_id, kind, reason, created_by, created_at) "
                     "VALUES(?,?,?,?,?,?)", (tid, chat_id, "war_room", reason[:200], actor, now))
    await db.execute("UPDATE tickets SET war_room=?, updated_at=? WHERE id=?", (chat_id, now, tid))
    # 新群的设置（顺带建 chats 行、读群名和成员）：说明是哪张单的抢修群，不发日报，
    # 经验共享范围跟原群一样，群里的单不再拉抢修群
    await people.update_settings(chat_id, {
        "role": f"#{tid}「{t['title']}」的临时抢修群，从「{(origin or {}).get('name') or ''}」拉出来的",
        "report_time": "off", "agent_brief": "off", "knowledge_scope": people.knowledge_scope(origin), "war_room": "off",
        "war_room_of": tid})
    await tickets.log_event(tid, actor, "war_room", {"chat_id": chat_id, "name": name, "members": members,
                                                      "reason": reason})
    t = await tickets.get(tid)

    pulled = " ".join(channels.at(x) for x in members)
    try:
        await channels.send_text(chat_id, f"这个群由 {bot} 临时组建，跟进 #{tid}「{t['title']}」，已拉入 {pulled}，"
                                        f"进度和验收都在本群同步。")
    except channels.ChannelError as e:
        log.warning("抢修群 %s 发说明失败：%s", chat_id, e)
    try:
        with agents.speaking(t):
            mid = await channels.send_card(chat_id, cards.ticket_card(t, in_war_room=True,
                                                                    proxy=await delegations.for_ticket(t)))
        await db.execute("UPDATE ticket_links SET card_message_id=? WHERE ticket_id=? AND chat_id=?", (mid, tid, chat_id))
    except channels.ChannelError as e:
        log.warning("抢修群 %s 发工单卡片失败：%s", chat_id, e)
    if tell_origin:
        try:
            text = f"已拉抢修群「{name}」，#{tid} 的进展在那边同步。"
            with agents.speaking(t):
                if t.get("card_message_id"):
                    await channels.reply_text(t["card_message_id"], text)
                else:
                    await channels.send_text(t["chat_id"], text)
        except channels.ChannelError as e:
            log.warning("#%s 在原群说明抢修群失败：%s", tid, e)
    await tickets.refresh(t)  # 原卡片去掉「拉抢修群」按钮，写上进展在抢修群同步
    names = [await people.name_of(x, t["chat_id"]) for x in members]
    return True, f"已拉抢修群「{name}」，拉入 {'、'.join(names)}"


async def wrap_up(t: dict, experience_id: int | None = None) -> None:
    """结案或撤单以后：在抢修群发处理小结，群名前加「[已结案]」或「[已撤单]」。群不解散。"""
    link = await link_of(t)
    if not link or t["status"] not in CLOSED_PREFIX:
        return
    if not await db.claim(f"war_room_done:{t['id']}"):
        return
    chat_id = link["chat_id"]
    owner = await people.name_of(t["assignee_open_id"], t["chat_id"]) if t.get("assignee_open_id") else ""
    try:
        with agents.speaking(t):
            await channels.send_card(chat_id, cards.war_room_summary_card(t, owner, experience_id))
    except channels.ChannelError as e:
        log.warning("抢修群 %s 发处理小结失败：%s", chat_id, e)
    row = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (chat_id,))
    name = (row or {}).get("name") or _name(t)
    # 原群：卡片改了不会有提醒，回一句让原群的人知道结果（比如停线已恢复）
    if t.get("card_message_id"):
        done = (f"已在抢修群「{name}」结案：{(t.get('result') or '已处理').strip()[:120]}" if t["status"] == "closed"
                else f"已撤单，抢修群「{name}」保留")
        try:
            with agents.speaking(t):
                await channels.reply_text(t["card_message_id"], f"#{t['id']}「{t['title']}」{done}")
        except channels.ChannelError as e:
            log.warning("#%s 在原群说结案失败：%s", t["id"], e)
    prefix = CLOSED_PREFIX[t["status"]]
    if any(name.startswith(p) for p in CLOSED_PREFIX.values()):
        return
    try:
        await channels.rename_chat(chat_id, prefix + name)
        await db.execute("UPDATE chats SET name=? WHERE chat_id=?", (prefix + name, chat_id))
    except channels.ChannelError as e:
        log.warning("抢修群 %s 改群名失败：%s", chat_id, e)
