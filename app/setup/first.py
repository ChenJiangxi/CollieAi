"""配置向导最后一步「试一下」：往选的群发一张欢迎卡片（平时的欢迎说明加一个试按钮），引导管理员在群里说一句要办的事，
看到 Collie 发出待确认卡片就算通；然后点「完成」记下 setup_done（之后设置码不再管用，只有全局管理员能进向导）。

逐项看（都只看发卡片以后的）：
- 卡片按钮：卡片上的「点一下试试」（a=setup_ping）经平台回调进 events，记下谁、什么时候点的；
- 收消息：这个群里有人说的话进了 messages 表；
- 待确认卡片：这个群里新建了工单（聊天识别出的草稿、@Collie 让它建的都算）。没配模型时识别不了，这一项标「没配模型」，
  不算没通，也不拿写死的回复冒充；配好模型后再发一张试。
进度记在 kv（FIRST_KEY）。时刻用 timeutil.now()（演示快进时和工单、消息的时刻对得上）。
"""

from __future__ import annotations

import logging
import time

from .. import cards, channels, db, llm, people
from .. import timeutil as tu
from ..config import get_settings
from . import DONE_KEY
from .onboard import _known_chat

log = logging.getLogger(__name__)

FIRST_KEY = "setup_first"   # {chat_id, at, by, clicked_at, clicked_by}


async def send(chat_id: str, by: str) -> dict:
    """往这个群发试用的欢迎卡片。群要已上线。"""
    row = await _known_chat(chat_id)
    if not people.is_active(row):
        raise ValueError("这个群还没上线：先在「上线的群」里打开")
    s = people.settings_of(row)
    card = cards.setup_welcome_card(get_settings().bot_name, llm.enabled(), channels.supports(chat_id, "read_all"),
                                    bool(s.get("auto_extract", True)))
    try:
        await channels.send_card(chat_id, card)
    except channels.ChannelError as e:
        raise ValueError(f"发不出去（{e.code} {str(e.msg)[:160]}）：看「权限和事件」里发消息那项，机器人要在群里") from e
    await db.kv_set(FIRST_KEY, {"chat_id": chat_id, "at": tu.now(), "by": by[:100]})
    log.info("配置向导往群 %s 发了试用的欢迎卡片（%s）", row.get("name") or chat_id, by)
    return await status()


async def pinged(operator: str, chat_id: str) -> str:
    """有人点了试用卡片上的按钮：记下来（只记第一次），返回给点的人看的提示。"""
    st = await db.kv_get(FIRST_KEY, {}) or {}
    if isinstance(st, dict) and st.get("chat_id") and not st.get("clicked_at") \
            and (not chat_id or chat_id == st["chat_id"]):
        await db.kv_set(FIRST_KEY, {**st, "clicked_at": tu.now(), "clicked_by": operator})
    return f"按钮通了：{get_settings().bot_name} 收到了卡片回调"


def _check(key: str, label: str, status: str, detail: str = "") -> dict:
    """status：ok 通了、todo 还没有、warn 这样试不出来、skip 这次不看。"""
    return {"key": key, "label": label, "status": status, "detail": detail}


async def status() -> dict:
    """{chat_id, chat, at, checks: [...], passed, model, done, admins}"""
    done_at = await db.kv_get(DONE_KEY)
    out = {"chat_id": "", "chat": "", "at": 0, "checks": [], "passed": False, "model": llm.enabled(),
           "done": int(done_at) if isinstance(done_at, (int, float)) else 0,
           "admins": bool(get_settings().admin_open_ids), "bot": get_settings().bot_name}
    st = await db.kv_get(FIRST_KEY, {}) or {}
    if not isinstance(st, dict) or not st.get("chat_id"):
        return out
    chat_id, at = st["chat_id"], int(st.get("at") or 0)
    row = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
    name = (row or {}).get("name") or chat_id
    read_all = channels.supports(chat_id, "read_all")
    auto = bool(people.settings_of(row).get("auto_extract", True))
    bot = get_settings().bot_name
    checks = [_check("sent", "欢迎卡片发出去了", "ok", f"{tu.fmt(at)} 发到「{name}」")]
    if st.get("clicked_at"):
        checks.append(_check("click", "卡片按钮点得通", "ok",
                             f"{await people.name_of(st.get('clicked_by') or '', chat_id)} 点了"))
    else:
        checks.append(_check("click", "卡片按钮点得通", "todo", "点一下卡片上的「点一下试试」"))
    msg = await db.fetchone("SELECT sender_open_id FROM messages WHERE chat_id=? AND created_at>=? AND sender_type='user' "
                            "ORDER BY id LIMIT 1", (chat_id, at))
    if msg:
        checks.append(_check("message", "收到群里的消息", "ok", f"收到 {await people.name_of(msg['sender_open_id'], chat_id)} 说的话"))
    else:
        checks.append(_check("message", "收到群里的消息", "todo",
                             "在群里说句话" if read_all else f"这个平台的机器人只收 @ 它的消息：@{bot} 说句话"))
    # 只算聊天识别出的（chat）和 @Collie 让它建的（ask）：同一时间告警派的单、会议待办不算
    t = await db.fetchone("SELECT id, title, status FROM tickets WHERE chat_id=? AND created_at>=? AND source IN ('chat', 'ask') "
                          "ORDER BY id LIMIT 1", (chat_id, at))
    if t:
        draft = _check("draft", "识别出待确认卡片", "ok", f"#{t['id']} {t['title']}")
    elif not out["model"]:
        draft = _check("draft", "识别出待确认卡片", "skip", "没配模型：识别不了，这一项试不出来；配好模型后再发一张卡片试")
    elif read_all and auto:
        draft = _check("draft", "识别出待确认卡片", "todo", "在群里说一件要办的事，群里安静十几秒后出现待确认卡片")
    elif read_all:
        draft = _check("draft", "识别出待确认卡片", "warn",
                       f"这个群关了自动识别：@{bot} 说一件要办的事让它建单，或者在「上线的群」里打开自动识别")
    else:
        draft = _check("draft", "识别出待确认卡片", "todo", f"@{bot} 说一件要办的事，它会发待确认卡片")
    checks.append(draft)
    out.update(chat_id=chat_id, chat=name, at=at, checks=checks,
               passed=all(c["status"] == "ok" or (c["key"] == "draft" and c["status"] == "skip") for c in checks))
    return out


async def finish(by: str) -> dict:
    """走完向导：记下 setup_done。之后设置码、设置码会话都不再管用，所以先要有全局管理员。"""
    if not get_settings().admin_open_ids:
        raise ValueError("先在「全局管理员」里选好人：走完向导以后只有全局管理员能进这个页面")
    await db.kv_set(DONE_KEY, int(time.time()))
    log.warning("配置向导走完了（%s）：设置码不再管用，以后全局管理员用看板登录进向导", by)
    return await status()
