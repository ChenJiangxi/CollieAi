"""跨平台找人：工单在一个平台的群里，要找的人在这个平台上没有账号（钉钉群里的单派给了只用飞书的王强），
群里 @ 他他收不到，就私信发到他常用的平台（identity.preferred：能私信的账号里最近说过话的那个）。

- 派单、加协办、代理人：tickets.bring_in 发现这个人在群所在的平台上没有账号，不去拉群，私信他一张工单卡片
  （卡片上的「处理完了」等按钮照样能点），群里的卡片和通知写「王强不在钉钉上，已私信发到他的飞书」；
- 之后群里所有 @ 他的文字（交给你了、到期提醒、超时上报、会签、审批……）都经 channels.send_text / reply_text
  自动转告（forward），一人一份，开头写明是哪个平台哪个群里的事；
- 他在别的平台上有账号的，派单时就换成那个平台上的账号（tickets 里 identity.local_id），照常 @、照常拉群，不走这里。
"""

import logging

from . import channels, db, identity
from .channels import markup
from .channels.common import names as _names

log = logging.getLogger(__name__)

SYSTEM = ("", "all", "bot", "bitable")


def remote(where: str, uid: str) -> bool:
    """这个人在 where（群号、消息号或平台名）所在的平台上没有账号。"""
    if not uid or uid in SYSTEM:
        return False
    platform = where if where in channels.PLATFORMS else channels.platform_of(where)
    return channels.platform_of(identity.local_id(uid, platform)) != platform


async def chat_of(where: str) -> str:
    """群号原样返回；消息号查它在哪个群（收到的消息、发出的卡片、钉钉企微的消息记录）。查不到返回空串。"""
    if not where:
        return ""
    if await db.fetchone("SELECT 1 FROM chats WHERE chat_id=?", (where,)):
        return where
    for sql in ("SELECT chat_id FROM channel_messages WHERE message_id=?",
                "SELECT chat_id FROM messages WHERE message_id=?",
                "SELECT chat_id FROM tickets WHERE card_message_id=?",
                "SELECT chat_id FROM ticket_links WHERE card_message_id=?",
                "SELECT chat_id FROM approvals WHERE card_message_id=?"):
        try:
            row = await db.fetchone(sql, (where,))
        except Exception:  # noqa: BLE001  旧库少表少列：查下一个
            continue
        if row and row.get("chat_id"):
            return row["chat_id"]
    return ""


async def where_text(chat_id: str, platform: str) -> str:
    """「钉钉群「焊装车间协同群」」。"""
    row = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (chat_id,)) if chat_id else None
    name = (row or {}).get("name") or ""
    return f"{channels.label_of(platform)}群「{name}」" if name else f"{channels.label_of(platform)}群"


async def _deliver(uid: str, msg) -> str:
    """私信到这个人常用的平台，返回发到的账号；发不出去返回空串。"""
    to = await identity.preferred(uid)
    if not to or not channels.reachable(to):
        log.info("跨平台转告：%s 没有能私信的账号", uid)
        return ""
    try:
        if isinstance(msg, str):
            await channels.send_text_to_user(to, msg)
        else:
            await channels.send_card_to_user(to, msg)
        return to
    except channels.ChannelError as e:
        log.warning("跨平台私信 %s 失败：%s", to, e)
        return ""


async def forward(where: str, text: str, reply: bool = False) -> list[str]:
    """一条发到群里的文字（where 是群号，reply=True 时是被回复的消息号）@ 到的人里，在这个平台上没账号的，
    私信转告。返回转告到的账号。"""
    platform = channels.platform_of(where)
    # 只转登记过的人（机器人、岗位助手的机器人不登记）
    ids = [x for x in markup.mentions(text) if remote(platform, x) and identity.person_id(x)]
    if not ids:
        return []
    chat = await chat_of(where)
    if chat.startswith("wecom:dm:"):  # 单聊里不转
        return []
    head = await where_text(chat, platform)
    body = markup.plain(text, await _names(markup.mentions(text)))
    out = []
    for group in identity.group(ids).values():
        label = channels.label_of(platform)
        to = await _deliver(group[0], f"{head}里有一条找你的消息（你不在{label}上，我转告给你）：\n{body}")
        if to:
            out.append(to)
    return out


async def send_ticket(t: dict, uid: str, what: str = "负责人") -> str:
    """派给在群所在平台上没账号的人：私信他一张工单卡片（末尾写明在哪跟进、怎么回）。
    返回发到的平台名（「飞书」），发不出去返回空串。紧接着群里「交给你了」那句会经 forward 转告给他。"""
    from . import cards, delegations
    from .channels import card as card_model
    role = {"负责人": "负责", "代理人": "代理（原来的人请假）"}.get(what, "一起协办")
    label = channels.label_of(t["chat_id"])
    head = await where_text(t["chat_id"], channels.platform_of(t["chat_id"]))
    c = card_model.of(cards.ticket_card(t, proxy=await delegations.for_ticket(t)))
    c.blocks.append(card_model.Note(f"这张单由你{role}，在{head}里跟进。你不在{label}上：群里找你的消息我会私信转告，"
                                    f"处理完点「处理完了」，或者私聊告诉我。"))
    to = await _deliver(uid, c)
    return channels.label_of(to) if to else ""
