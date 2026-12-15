"""飞书长连接：收消息（含其他机器人发的设备告警）、收卡片按钮回调、机器人进群、妙记生成。
岗位助手配了自己的飞书应用的，在同一个线程里各开一条长连接，只收它自己发的卡片的按钮回调（见 start_ws）。

SDK 的长连接跑在单独的线程里（它有自己的事件循环），这里的回调是同步函数：
收到事件就转交给主线程的事件循环处理，自己马上返回。卡片按钮要在 3 秒内回应，
最多等 2.5 秒拿到新卡片；来不及就先回一个提示，处理完再改卡片。
"""

import asyncio
import json
import logging
import threading
from concurrent.futures import TimeoutError as FutureTimeout

import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImChatMemberBotAddedV1, P2ImChatMemberUserAddedV1, P2ImMessageReceiveV1
from lark_oapi.api.minutes.v1 import P2MinutesMinuteGeneratedV1
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackCard, CallBackToast, P2CardActionTrigger, P2CardActionTriggerResponse)

from . import (agents, alarms, assistant, bg, cards, channels, db, extractor, feishu, llm, logsetup, minutes, people,
               seen, tickets, usage)
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

MAIN_LOOP: asyncio.AbstractEventLoop | None = None
BOT_OPEN_ID = ""


def _to_dict(obj) -> dict:
    return json.loads(lark.JSON.marshal(obj) or "{}")


# ---------- 消息内容转文字 ----------

def _flatten(node, out: list[str]) -> None:
    if isinstance(node, dict):
        tag = node.get("tag")
        if tag == "at":
            out.append("@" + (node.get("user_name") or node.get("user_id") or ""))
            return
        if tag == "img":
            out.append("[图片]")
            return
        for k in ("text", "content", "title"):
            v = node.get(k)
            if isinstance(v, str):
                out.append(v)
            elif v is not None:
                _flatten(v, out)
        for k, v in node.items():
            if k not in ("text", "content", "title") and isinstance(v, (dict, list)):
                _flatten(v, out)
    elif isinstance(node, list):
        for x in node:
            _flatten(x, out)


def message_text(msg_type: str, content: str, mentions: list[dict]) -> str:
    try:
        c = json.loads(content or "{}")
    except ValueError:
        return content or ""
    if msg_type == "text":
        text = c.get("text", "")
        for m in mentions:
            text = text.replace(m.get("key", "\0"), "@" + (m.get("name") or ""))
        return text.strip()
    if msg_type == "post":
        body = c if "content" in c else next((v for v in c.values() if isinstance(v, dict)), {})
        out: list[str] = []
        if body.get("title"):
            out.append(body["title"])
        for para in body.get("content") or []:
            line: list[str] = []
            _flatten(para, line)
            out.append("".join(line))
        text = "\n".join(x for x in out if x)
        for m in mentions:
            text = text.replace(m.get("key", "\0"), "@" + (m.get("name") or ""))
        return text.strip()
    simple = {"image": "[图片]", "audio": "[语音]", "media": "[视频]", "sticker": "[表情]",
              "merge_forward": "[合并转发的聊天记录]", "share_chat": "[分享的群]", "share_user": "[名片]"}
    if msg_type in simple:
        return simple[msg_type]
    if msg_type == "file":
        return f"[文件 {c.get('file_name', '')}]"
    out = []
    _flatten(c, out)  # 其他机器人发的卡片（比如设备告警）等：把文字都抽出来
    return " ".join(x.strip() for x in out if x and x.strip())[:2000] or f"[{msg_type}]"


def image_keys(msg_type: str, content: str) -> list[str]:
    try:
        c = json.loads(content or "{}")
    except ValueError:
        return []
    if msg_type == "image":
        return [c["image_key"]] if c.get("image_key") else []
    keys: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("tag") == "img" and node.get("image_key"):
                keys.append(node["image_key"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for x in node:
                walk(x)

    if msg_type == "post":
        walk(c)
    return keys[:3]


async def describe_images(message_id: str, msg_type: str, content: str, text: str) -> str:
    """配了看图模型时，把文字里的「[图片]」换成「[图片：描述]」。"""
    keys = image_keys(msg_type, content)
    if not keys or not llm.vision_enabled() or await usage.paused():  # 超了每天的模型预算就不看图
        return text
    for key in keys:
        data, mime = await channels.download_resource(message_id, key, "image")
        desc = await llm.describe_image(data, mime) if data else ""
        if desc:
            text = text.replace("[图片]", f"[图片：{desc}]", 1) if "[图片]" in text else f"{text} [图片：{desc}]"
    return text


# ---------- 处理（在主事件循环里跑） ----------

async def on_message(ev: dict) -> None:
    """收到一条群消息或私聊。飞书事件原样进来；钉钉、企业微信的消息由各自的适配层整理成同样的格式
    （channels.inbound_message，编号带平台前缀，@ 了机器人时 message.mentions_bot 为真）。
    日志请求号：适配层已经开了号就沿用，没有就开一个 m-…"""
    with logsetup.scope("m"):
        await _on_message(ev)


async def _on_message(ev: dict) -> None:
    msg = ev.get("message") or {}
    sender = ev.get("sender") or {}
    message_id = msg.get("message_id") or ""
    chat_id = msg.get("chat_id") or ""
    chat_type = msg.get("chat_type") or "group"
    if not message_id or not chat_id:
        return
    mentions = msg.get("mentions") or []
    sender_open_id = ((sender.get("sender_id") or {}).get("open_id")) or ""
    sender_type = sender.get("sender_type") or "user"
    mentions_bot = any(((m.get("id") or {}).get("open_id")) == BOT_OPEN_ID for m in mentions) if BOT_OPEN_ID else False
    mentions_bot = mentions_bot or bool(msg.get("mentions_bot"))  # 其他平台的适配层自己判断（channels.inbound_message）
    named = agents.mentioned(mentions) if chat_type != "p2p" else ""  # @ 了某个岗位助手自己的机器人：当成问它
    mentions_bot = mentions_bot or bool(named)
    text = message_text(msg.get("message_type") or "text", msg.get("content") or "", mentions)
    created = int(int(msg.get("create_time") or 0) / 1000) or tu.now()
    seen.mark(channels.platform_of(chat_id), "p2p" if chat_type == "p2p" else "bot_msg"
              if sender_type in alarms.BOT_SENDERS else "at_msg" if mentions_bot else "group_msg")

    if chat_type != "p2p" and not await people.chat_active(chat_id):
        # 暂停（没上线）的群：不记、不识别；有人 @ 就说一句，同一个群十分钟内最多一次
        if mentions_bot and sender_type == "user" and await db.once(f"paused_hint:{chat_id}", tu.now() // 600):
            try:
                await channels.reply_text(message_id, f"本群还没开通 {get_settings().bot_name}：请全局管理员在配置向导"
                                                      "（/setup）的「上线的群」或看板的群设置里开通。")
            except channels.ChannelError as e:
                log.warning("回复暂停群的提示失败：%s", e)
        return

    exists = await db.fetchone("SELECT id FROM messages WHERE message_id=?", (message_id,))
    if exists:  # 飞书可能重推
        return
    direct = mentions_bot or chat_type == "p2p"
    # 要看图的群消息先标 2（准备中）：看图要几秒，这期间别的消息触发的识别不会把它当成「[图片]」处理掉
    looking = not direct and bool(image_keys(msg.get("message_type") or "", msg.get("content") or "")) \
        and llm.vision_enabled()
    rid = await db.insert_ignore(
        "INSERT OR IGNORE INTO messages(message_id, chat_id, chat_type, sender_open_id, sender_type, msg_type, text,"
        " parent_id, root_id, mentions_bot, processed, platform, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (message_id, chat_id, chat_type, sender_open_id, sender_type, msg.get("message_type") or "", text,
         msg.get("parent_id") or "", msg.get("root_id") or "", 1 if mentions_bot else 0,
         1 if direct else 2 if looking else 0, channels.platform_of(chat_id), created))
    if not rid:
        return

    try:
        described = await describe_images(message_id, msg.get("message_type") or "", msg.get("content") or "", text)
    except Exception:  # 图片下载不了、看图模型出错：按「[图片]」照常处理，@ 了 Collie 的照样回答
        log.exception("看图失败：%s", message_id)
        described = text
    if described != text:
        text = described
        await db.execute("UPDATE messages SET text=? WHERE id=?", (text, rid))
    if looking:
        await db.execute("UPDATE messages SET processed=0 WHERE id=? AND processed=2", (rid,))

    others: dict[str, str] = {}
    for m in mentions:
        oid = (m.get("id") or {}).get("open_id") or ""
        if (m.get("name") or "") in agents.BOT_NAMES:  # 岗位助手的机器人不是人
            continue
        if oid and oid != BOT_OPEN_ID:
            others[m.get("name") or oid] = oid
            if chat_type != "p2p":  # 被 @ 的人不一定在群里（飞书能 @ 群外的人）：只记名字
                await people.remember_name(chat_id, oid, m.get("name") or "", member=False)

    if chat_type != "p2p":
        chat = await people.ensure_chat(chat_id)
        known = await db.fetchone("SELECT 1 FROM members WHERE chat_id=? AND open_id=? AND left_at=0",
                                  (chat_id, sender_open_id))
        if sender_type == "user" and not known and tu.now() - (chat or {}).get("members_synced_at", 0) > 300:
            await people.ensure_chat(chat_id, force=True)  # 新进群的人，刷新一下名字
        if sender_type == "user" and sender_open_id:  # 读不到成员列表时，至少记下发过言的人在这个群（权限判断要用）
            await db.execute("INSERT INTO members(chat_id, open_id, name, updated_at) VALUES(?,?,?,?) "
                             "ON CONFLICT(chat_id, open_id) DO UPDATE SET left_at=0", (chat_id, sender_open_id, "", tu.now()))
        if await minutes.handle(chat_id, message_id, text, sender_open_id):  # 妙记链接：整理会上的待办
            await db.execute("UPDATE messages SET processed=1 WHERE id=?", (rid,))
            return
        from . import docs
        await docs.handle(chat_id, message_id, text, sender_open_id)  # 文档链接：读进来建索引（消息照常识别）
        if sender_type in alarms.BOT_SENDERS and await _from_our_agent(message_id):
            # 岗位助手用自己的机器人发的话：主机器人也会收到，不当告警、不进识别
            await db.execute("UPDATE messages SET processed=1 WHERE id=?", (rid,))
            return
        if sender_type in alarms.BOT_SENDERS and not mentions_bot and (not BOT_OPEN_ID or sender_open_id != BOT_OPEN_ID):
            if await alarms.from_bot_message(chat_id, message_id, text):  # 其他机器人发的设备告警：按群设置直接派单
                await db.execute("UPDATE messages SET processed=1 WHERE id=?", (rid,))
                return

    if mentions_bot or chat_type == "p2p":
        row = await db.fetchone("SELECT * FROM messages WHERE id=?", (rid,))
        await assistant.handle(row, others, named=named)
    else:
        extractor.schedule(chat_id)


async def _from_our_agent(message_id: str) -> bool:
    """这条机器人消息是不是岗位助手用自己的应用发的。发送接口返回后才记进 agent_messages，
    事件可能先到，所以没查到时稍等再查两次（只在有助手配了自己应用时才等）。"""
    if not feishu.OWN_APPS:
        return False
    for i in range(3):
        if await db.fetchone("SELECT 1 FROM agent_messages WHERE message_id=?", (message_id,)):
            return True
        if i < 2:
            await asyncio.sleep(0.6)
    return False


async def on_bot_added(ev: dict) -> None:
    chat_id = ev.get("chat_id") or ""
    if not chat_id:
        return
    seen.mark(channels.platform_of(chat_id), "bot_added")
    chat = await people.ensure_chat(chat_id, force=True)
    if not people.is_active(chat):  # 暂停过的群又把机器人拉回来：等管理员开通再说话
        return
    try:
        await channels.send_card(chat_id, cards.welcome_card(get_settings().bot_name))
    except channels.ChannelError as e:
        log.warning("发欢迎卡片失败：%s", e)


async def on_card_action(value: dict, operator: str, chat_id: str = "", button: bool = True) -> tuple[str, str, dict | None]:
    """返回（提示文字, 提示类型 success/info/error, 新卡片或 None）。日志带请求号 c-… 和按钮上的工单号。
    button=False：钉钉、企业微信里有人回复编号点的（不是卡片回调），不算「收到过卡片回调」。"""
    try:
        tid = int(value.get("t") or 0)
    except (TypeError, ValueError):
        tid = 0
    if button:
        seen.mark(channels.platform_of(chat_id or operator), "card")
    with logsetup.scope("c", ticket=tid):
        return await _on_card_action(value, operator, chat_id)


async def _on_card_action(value: dict, operator: str, chat_id: str = "") -> tuple[str, str, dict | None]:
    from . import decisions, learning, links

    action = value.get("a")
    try:
        if action in ("std_ok", "std_no"):
            ok, msg = await learning.decide_standard(int(value.get("s") or 0), operator, action == "std_ok")
            return msg, "success" if ok else "error", None
        if action == "dec_undo":
            ok, msg = await decisions.end(int(value.get("d") or 0), operator, "revoked")
            return msg, "success" if ok else "error", None
        if action == "rootfix":
            ok, msg = await learning.create_rootfix(int(value.get("t") or 0), operator)
            return msg, "success" if ok else "error", None
        if action == "ack":  # 收起复发提醒会连「建根治单」按钮一起收掉，所以只给管事的人点
            src = await tickets.get(int(value.get("t") or 0))
            if not await people.is_manager((src or {}).get("chat_id") or chat_id, operator):
                return "群主、群负责人或管理员才能收起这条提醒", "error", None
            who = await people.name_of(operator, chat_id)
            return "好的", "success", cards.plain_card(f"<font color='grey'>反复出问题的提醒，{who} 已知悉</font>")
        if action == "unlink":
            ok, msg = await links.unlink(int(value.get("t") or 0), chat_id, operator)
            return msg, "success" if ok else "error", None
        if action in ("dec_keep", "dec_stop"):
            from . import review
            did = int(value.get("d") or 0)
            if action == "dec_keep":
                ok, msg = await review.keep_rule(did, operator)
                card = cards.plain_card(f"<font color='grey'>D-{did} 确认继续执行（{await people.name_of(operator, chat_id)}）</font>") if ok else None
                return msg, "success" if ok else "error", card
            ok, msg = await decisions.end(did, operator, "stopped")
            card = cards.plain_card(f"<font color='grey'>D-{did} 已停用（{await people.name_of(operator, chat_id)}）</font>") if ok else None
            return msg, "success" if ok else "error", card
        if action in ("std_revise", "std_keep"):
            from . import review
            sid = int(value.get("s") or 0)
            if action == "std_keep":
                sd = await learning.get_standard(sid)
                if not sd or not await people.is_manager(sd["chat_id"], operator):
                    return "群主、群负责人或管理员才能决定先不改", "error", None
                return "好的，先不改", "success", cards.plain_card(f"<font color='grey'>S-{sid} 暂不修订</font>")
            ok, msg = await review.revise_standard(sid, operator)
            return msg, "success" if ok else "error", None
        if action == "watch_ticket":
            from . import datasources
            ok, msg = await datasources.ticket_from_alert(str(value.get("w") or ""), chat_id, operator)
            return msg, "success" if ok else "error", None
        if action in ("ap_ok", "ap_no", "ap_cancel"):  # 审批卡：同意 / 驳回 / 撤回（表单里的意见在 _form.comment）
            from . import approvals
            aid = int(value.get("p") or 0)
            comment = str((value.get("_form") or {}).get("comment") or "").strip()
            if action == "ap_cancel":
                ok, msg = await approvals.cancel(aid, operator, comment)
            else:
                step = value.get("s")
                ok, msg = await approvals.decide(aid, operator, action == "ap_ok", comment,
                                                 int(step) if step is not None else None)
            return msg, "success" if ok else "error", None
        if action == "cs_pick":  # 会商卡：定这个做法（o 从 0 起），或者表单里自己写的（o=-1，内容在 _form.conclusion）
            from . import consult
            text = str((value.get("_form") or {}).get("conclusion") or "").strip()
            ok, msg = await consult.decide(int(value.get("c") or 0), operator, int(value.get("o") if value.get("o") is not None else -1),
                                           text)
            return msg, "success" if ok else "error", None
        if action == "mt_ok":  # 会议待办汇总卡：全部确认建单（卡片由 minutes.refresh 用接口更新）
            ok, msg = await minutes.confirm_all(int(value.get("m") or 0), operator)
            return msg, "success" if ok else "error", None
        if action == "mt_skip":  # 会议待办汇总卡：这一项不用建 / 不关联
            ok, msg = await minutes.skip_item(int(value.get("m") or 0), int(value.get("i") or 0), operator)
            return msg, "success" if ok else "error", None
        if action == "setup_ping":  # 配置向导「试一下」发的欢迎卡片上的试按钮：只记下卡片回调通了
            from .setup import first
            return await first.pinged(operator, chat_id), "success", None
    except ValueError:
        return "按钮数据不对", "error", None
    try:
        tid = int(value.get("t") or 0)
    except ValueError:
        return "按钮数据不对", "error", None
    if action == "confirm":
        ok, msg = await tickets.confirm(tid, operator)
    elif action == "drop":
        ok, msg = await tickets.drop(tid, operator)
    elif action == "resolve":
        ok, msg = await tickets.resolve(tid, operator)
    elif action == "snooze1h":
        t = await tickets.get(tid)
        base = max(tu.now(), (t or {}).get("due_at") or 0)
        ok, msg = await tickets.snooze(tid, base + 3600, operator)
    elif action == "snooze_morning":
        ok, msg = await tickets.snooze(tid, tu.next_morning(9), operator)
    elif action == "war_room":
        from . import warroom
        ok, msg = await warroom.open_for(tid, operator, "卡片上点了「拉抢修群」")
    elif action == "accept":
        ok, msg = await tickets.accept(tid, operator)
    elif action == "sign":  # 会签：签这一个角色（同一人担任几个角色就点几次）
        from . import signoff
        ok, msg = await signoff.sign(tid, operator, str(value.get("r") or ""))
    elif action == "sign_no":  # 会签不同意：退回处理中
        from . import signoff
        ok, msg = await signoff.refuse(tid, operator)
    elif action == "reject":
        ok, msg = await tickets.reject(tid, operator)
    elif action == "undo":
        eid = int(value.get("e") or 0)
        ok, msg = await tickets.undo(eid, operator)
        if ok and not (await db.fetchone("SELECT undone FROM ticket_events WHERE id=?", (eid,)) or {}).get("undone"):
            return msg, "success", None  # 撤销截止转了延期审批，这次改动还在，卡片不变
        if ok:
            t = await tickets.get(tid) or {}
            card = await tickets.update_card_for(eid, await tickets.actor_name(operator, t.get("chat_id", "")))
            # 按钮回调直接回的卡片不经过发送函数：主机器人替岗位助手发的，标题照样带上助手名字
            return msg, "success", feishu.label_card(card, t.get("agent") or "") or cards.plain_card(
                f"<font color='grey'>#{tid} 这次改动已撤销</font>")
        return msg, "error", None
    else:
        return "不认识的按钮", "error", None
    # 工单卡片已经由 tickets.refresh 用接口更新过，这里只回提示，不再回卡片（免得互相覆盖）
    return msg, "success" if ok else "error", None


# ---------- SDK 回调（在长连接线程里跑） ----------

CARD_WAIT = 1.5  # 飞书要求 3 秒内回应；长连接线程等的时候收不了别的事件，所以等短一点
WS_THREAD: threading.Thread | None = None


def _log_failure(fut) -> None:
    if fut.cancelled():
        return
    e = fut.exception()
    if e is not None:
        log.error("处理飞书事件出错", exc_info=e)


def _submit(coro, name: str = "", kind: str = "e"):
    """长连接线程收到的事件交给主循环；登记成后台任务（退出时等它做完），日志请求号的来源是 kind。"""
    assert MAIN_LOOP is not None
    fut = asyncio.run_coroutine_threadsafe(bg.tracked(coro, name, kind), MAIN_LOOP)
    fut.add_done_callback(_log_failure)  # 不然协程里的异常不会留下任何日志
    return fut


def _h_message(data: P2ImMessageReceiveV1) -> None:
    ev = _to_dict(data).get("event") or {}
    _submit(on_message(ev), "feishu_message", "m")


def _h_bot_added(data: P2ImChatMemberBotAddedV1) -> None:
    ev = _to_dict(data).get("event") or {}
    _submit(on_bot_added(ev), "feishu_bot_added")


def _h_minute(data: P2MinutesMinuteGeneratedV1) -> None:
    ev = _to_dict(data).get("event") or {}
    _submit(_on_minute(ev), "feishu_minute")


async def _on_minute(ev: dict) -> None:
    seen.mark("feishu", "minutes")
    await minutes.on_generated(ev)


def _h_user_added(data: P2ImChatMemberUserAddedV1) -> None:
    ev = _to_dict(data).get("event") or {}
    users = [{"open_id": (u.get("user_id") or {}).get("open_id", ""), "name": u.get("name", "")}
             for u in ev.get("users") or []]
    _submit(_on_user_added(ev.get("chat_id") or "", users), "feishu_user_added")


async def _on_user_added(chat_id: str, users: list[dict]) -> None:
    seen.mark("feishu", "user_added")
    if not await people.chat_active(chat_id):  # 暂停的群不发入门卡片
        return
    from . import onboarding
    await onboarding.welcome(chat_id, users)


async def _card_action_late_aware(value: dict, operator: str, message_id: str, chat_id: str,
                                  timed_out: threading.Event, ids: dict | None = None) -> tuple[str, str, dict | None]:
    """按钮处理超过等待时间时，提示已经回过「处理中」；如果最后是失败，在卡片下面补一句原因。
    ids：岗位助手自己的应用收到的回调里操作人的 user_id、union_id——open_id 每个应用不一样，要换回主机器人的。"""
    if ids is not None:
        operator = await feishu.main_open_id(ids.get("user_id") or "", ids.get("union_id") or "")
        if not operator:
            return ("没认出你是谁：岗位助手的应用要开通 contact:user.employee_id:readonly，主机器人要能读通讯录",
                    "error", None)
    text, kind, card = await on_card_action(value, operator, chat_id)
    if timed_out.is_set() and kind == "error" and message_id:
        try:
            await channels.reply_text(message_id, f"{channels.at(operator)} {text}")
        except channels.ChannelError as e:
            log.warning("补发按钮结果失败：%s", e)
    return text, kind, card


def _h_card(data: P2CardActionTrigger, app: feishu.Voice | None = None) -> P2CardActionTriggerResponse:
    """app：回调是岗位助手自己的应用收到的（它发的卡片）。"""
    ev = _to_dict(data).get("event") or {}
    value = (ev.get("action") or {}).get("value") or {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = {}
    form = (ev.get("action") or {}).get("form_value")
    if isinstance(form, dict) and isinstance(value, dict):  # 表单提交（审批卡的意见输入框）：输入的内容放进 _form
        value = {**value, "_form": form}
    op = ev.get("operator") or {}
    operator = op.get("open_id") or ""
    message_id = (ev.get("context") or {}).get("open_message_id") or ""
    chat_id = (ev.get("context") or {}).get("open_chat_id") or ""
    timed_out = threading.Event()
    ids = {"user_id": op.get("user_id") or "", "union_id": op.get("union_id") or ""} if app else None
    fut = _submit(_card_action_late_aware(value, operator, message_id, chat_id, timed_out, ids), "feishu_card", "c")
    resp = P2CardActionTriggerResponse()
    try:
        text, kind, card = fut.result(timeout=CARD_WAIT)
    except FutureTimeout:
        timed_out.set()
        text, kind, card = "处理中，稍等", "info", None
    except Exception as e:
        text, kind, card = f"出错了：{e}", "error", None
    resp.toast = CallBackToast({"type": kind, "content": text})
    if card is not None:
        resp.card = CallBackCard({"type": "raw", "data": card})
    return resp


def ws_alive() -> bool:
    return WS_THREAD is not None and WS_THREAD.is_alive()


def _agent_clients(wsc, loop: asyncio.AbstractEventLoop, domain: str) -> None:
    """岗位助手自己的应用：各开一条长连接，只收按钮回调（消息由主机器人收，群里 @ 它时按名字认）。
    SDK 的长连接用模块级的事件循环，几条连接不能各开线程，所以和主连接放在同一个循环里：先连上，
    心跳交给循环，主连接 start() 以后一起跑（用的是 SDK 内部的 _connect、_ping_loop、_reconnect，升级 SDK 时要核对）。
    连不上或断了就先用主机器人替它说话（agents.app_down），重连上再换回来。"""
    for v in agents.own_apps():
        handler = (lark.EventDispatcherHandler.builder("", "")
                   .register_p2_card_action_trigger(lambda data, v=v: _h_card(data, v))
                   .build())
        cli = lark.ws.Client(v.app_id, v.app_secret, event_handler=handler, log_level=lark.LogLevel.INFO, domain=domain)
        cli.on_reconnecting = lambda k=v.key: loop.call_soon_threadsafe(agents.app_down, k, "长连接断了，在重连")
        cli.on_reconnected = lambda k=v.key: loop.call_soon_threadsafe(agents.app_up, k)
        try:
            wsc.loop.run_until_complete(cli._connect())
            wsc.loop.create_task(cli._ping_loop())
            log.info("岗位助手 %s 的长连接已连上", v.name)
        except Exception as e:
            loop.call_soon_threadsafe(agents.app_down, v.key, f"长连接没连上：{e}")
            wsc.loop.create_task(cli._reconnect())


def start_ws(loop: asyncio.AbstractEventLoop, bot_open_id: str, on_dead) -> threading.Thread:
    """on_dead：长连接线程退出时在主循环里调用（让进程退出，交给守护进程重启）。"""
    global MAIN_LOOP, BOT_OPEN_ID, WS_THREAD
    MAIN_LOOP = loop
    BOT_OPEN_ID = bot_open_id
    s = get_settings()

    def runner() -> None:
        try:
            import lark_oapi.ws.client as wsc
            wsc.loop = asyncio.new_event_loop()  # SDK 用模块级的 loop，换成这个线程自己的
            asyncio.set_event_loop(wsc.loop)
            handler = (lark.EventDispatcherHandler.builder("", "")
                       .register_p2_im_message_receive_v1(_h_message)
                       .register_p2_im_chat_member_bot_added_v1(_h_bot_added)
                       .register_p2_im_chat_member_user_added_v1(_h_user_added)
                       .register_p2_minutes_minute_generated_v1(_h_minute)  # 会开完、妙记生成：按群设置的会议关键字整理待办
                       .register_p2_card_action_trigger(_h_card)
                       .build())
            cli = lark.ws.Client(s.feishu_app_id, s.feishu_app_secret, event_handler=handler,
                                 log_level=lark.LogLevel.INFO, domain=s.feishu_domain)
            try:
                _agent_clients(wsc, loop, s.feishu_domain)
            except Exception:  # 岗位助手的连接出什么错都不能挡住主连接
                log.exception("岗位助手的长连接启动出错，先都用主机器人发")
                for v in agents.own_apps():
                    loop.call_soon_threadsafe(agents.app_down, v.key, "长连接启动出错")
            cli.start()
            log.critical("飞书长连接意外结束")
        except BaseException:
            log.critical("飞书长连接断了，收不到消息了（检查 App ID/Secret、后台是否选了长连接）", exc_info=True)
        finally:
            try:
                loop.call_soon_threadsafe(on_dead)
            except RuntimeError:  # 主循环已经关了（正常退出时）
                pass

    WS_THREAD = threading.Thread(target=runner, name="feishu-ws", daemon=True)
    WS_THREAD.start()
    return WS_THREAD
