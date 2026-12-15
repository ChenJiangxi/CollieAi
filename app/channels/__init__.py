"""聊天渠道：业务代码发消息、读群都走这里，按编号前缀找到对应平台（飞书没有前缀，钉钉 ding:，企业微信 wecom:）。

    from . import channels
    await channels.send_card(t["chat_id"], cards.ticket_card(t))
    except channels.ChannelError

接口和约定见 base.py；卡片中间结构见 card.py；文字里的 @ 和颜色见 markup.py；岗位助手的发言身份见 voice.py。
飞书的实现（feishu.py）包着 app/feishu.py，行为和以前一样；只调飞书才有的接口（多维表、妙记、日历、云文档）
仍直接用 app.feishu。
"""

from __future__ import annotations

from importlib import import_module

from . import card
from .base import CAPABILITIES, Channel, ChannelError, Unsupported, inbound_message
from .markup import at, card_at
from .voice import current_voice, speaking_as

__all__ = ["Channel", "ChannelError", "Unsupported", "CAPABILITIES", "inbound_message", "card", "at", "card_at",
           "speaking_as", "current_voice", "PLATFORMS", "platform_of", "label_of", "get", "of", "supports",
           "register", "enabled"]

# 平台 -> （中文名, 编号前缀）。飞书的编号保持原样，不迁旧数据
PLATFORMS: dict[str, tuple[str, str]] = {"feishu": ("飞书", ""), "dingtalk": ("钉钉", "ding:"), "wecom": ("企业微信", "wecom:")}
# 渠道实现按需加载（避免 app.feishu 和这里互相导入）
_IMPLS = {"feishu": ".feishu:FeishuChannel", "dingtalk": ".dingtalk:DingTalkChannel", "wecom": ".wecom:WeComChannel"}
_registry: dict[str, Channel] = {}


def platform_of(id_: str) -> str:
    """看编号前缀是哪个平台的；没有前缀的是飞书。"""
    for p, (_, prefix) in PLATFORMS.items():
        if prefix and (id_ or "").startswith(prefix):
            return p
    return "feishu"


def label_of(platform_or_id: str) -> str:
    p = platform_or_id if platform_or_id in PLATFORMS else platform_of(platform_or_id)
    return PLATFORMS[p][0]


def register(ch: Channel) -> None:
    """换掉某个平台的实现（演示、体检用）。"""
    _registry[ch.platform] = ch


def get(platform: str) -> Channel:
    ch = _registry.get(platform)
    if ch is None and platform in _IMPLS:
        mod, _, cls = _IMPLS[platform].partition(":")
        ch = _registry[platform] = getattr(import_module(mod, __name__), cls)()
    if ch is None:
        raise ChannelError(-1, f"{label_of(platform)}渠道还没接上", "channel", platform)
    return ch


def of(id_: str) -> Channel:
    """这个编号（群、人、消息）所在平台的渠道。"""
    return get(platform_of(id_))


def supports(id_: str, what: str) -> bool:
    """这个编号所在的平台有没有这项能力（base.CAPABILITIES）。"""
    try:
        return of(id_).supports(what)
    except ChannelError:
        return False


def enabled() -> list[Channel]:
    """凭据配齐了的渠道。"""
    out = []
    for p in PLATFORMS:
        try:
            ch = get(p)
        except ChannelError:
            continue
        if ch.configured():
            out.append(ch)
    return out


def reachable(user_id: str) -> bool:
    """能不能私信这个账号：他所在的平台接上了（凭据配齐），而且这个平台能私信。"""
    try:
        ch = of(user_id)
    except ChannelError:
        return False
    return ch.configured() and ch.supports("dm")


# ---------- 业务代码用的发消息、读群（按编号分到各平台） ----------

async def send_text(chat_id: str, text: str) -> str:
    mid = await of(chat_id).send_text(chat_id, text)
    await _forward(chat_id, text)
    return mid


async def reply_text(message_id: str, text: str) -> str:
    mid = await of(message_id).reply_text(message_id, text)
    await _forward(message_id, text, reply=True)
    return mid


async def _forward(where: str, text: str, reply: bool = False) -> None:
    """文字里 @ 到的人在这个平台上没有账号（钉钉群里的单派给了只用飞书的人）：群里的 @ 他收不到，
    私信转告到他常用的平台（app/reach.py）。转告失败只记日志，不影响这条消息。"""
    if "<at " not in text:
        return
    from .. import reach  # 业务模块，放在这里导入免得循环
    try:
        await reach.forward(where, text, reply=reply)
    except Exception:  # noqa: BLE001  转告是顺带的，不能让群里那条算发送失败
        import logging
        logging.getLogger(__name__).exception("跨平台转告失败")


async def send_card(chat_id: str, card_) -> str:
    """card_ 是飞书卡片 JSON（cards.py 生成的）或 card.Card。"""
    return await of(chat_id).send_card(chat_id, card_)


async def reply_card(message_id: str, card_) -> str:
    return await of(message_id).reply_card(message_id, card_)


async def patch_card(message_id: str, card_) -> None:
    await of(message_id).patch_card(message_id, card_)


async def send_text_to_user(user_id: str, text: str) -> str:
    """私信文字（飞书：人要在应用的可用范围里）。"""
    return await of(user_id).send_to_user(user_id, text)


async def send_card_to_user(user_id: str, card_) -> str:
    return await of(user_id).send_to_user(user_id, card_)


async def download_resource(message_id: str, key: str, kind: str = "image",
                            max_bytes: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
    return await of(message_id).download_resource(message_id, key, kind, max_bytes)


async def chat_info(chat_id: str) -> dict:
    return await of(chat_id).chat_info(chat_id)


async def chat_members(chat_id: str) -> list[dict]:
    return await of(chat_id).chat_members(chat_id)


async def create_chat(like: str, name: str, user_ids: list[str], description: str = "", uuid: str = "",
                      bot_ids: list[str] | None = None) -> dict:
    """在 like（原群）所在的平台上建群。"""
    return await of(like).create_chat(name, user_ids, description, uuid=uuid, bot_ids=bot_ids)


async def add_chat_members(chat_id: str, user_ids: list[str]) -> dict:
    return await of(chat_id).add_chat_members(chat_id, user_ids)


async def rename_chat(chat_id: str, name: str) -> None:
    await of(chat_id).rename_chat(chat_id, name)
