"""「绑定账号」「绑定 123456」：码只走私信，不过模型。"""

import logging
import re

from .. import channels, identity
from .context import Ctx

log = logging.getLogger(__package__)

BIND = re.compile(r"^(?:@\S+\s*)*(?:绑定|bind)\s*(?:账号|帐号)?\s*[:：]?\s*(\d{6})?\s*[。.!！]?$", re.I)


def _others(uid: str) -> str:
    here = channels.platform_of(uid)
    return "或".join(label for p, (label, _) in channels.PLATFORMS.items() if p != here)


def _bind_text(uid: str, code: str) -> str:
    return (f"你的绑定码：{code}（10 分钟内有效）。到{_others(uid)}里私聊 Collie，或在群里 @Collie 说「绑定 {code}」，"
            "两个账号就算同一个人。码不要发给别人。")


async def send_bind_code(ctx: Ctx) -> str:
    """私信给提问人一个绑定码。返回给他看的说明（码不在里面）；私信发不出去返回空串。"""
    code = await identity.issue_code(ctx.asker)
    try:
        await channels.send_text_to_user(ctx.asker, _bind_text(ctx.asker, code))
    except channels.ChannelError as e:
        log.info("私信绑定码失败：%s", e)
        return ""
    return f"绑定码已经私信发你了，10 分钟内到{_others(ctx.asker)}里对我说「绑定 码」。"


async def quick_bind(ctx: Ctx, text: str) -> str | None:
    """「绑定账号」「绑定 123456」不用过模型，直接办。不是这两句返回 None。"""
    m = BIND.match(text.strip())
    if not m:
        return None
    if m[1]:
        return (await identity.redeem(m[1], ctx.asker))[1]
    if ctx.chat_type == "p2p":  # 私聊里直接回码
        return _bind_text(ctx.asker, await identity.issue_code(ctx.asker))
    return await send_bind_code(ctx) or "私信发不出去。直接私聊我说「绑定账号」，我把绑定码回在私聊里。"
