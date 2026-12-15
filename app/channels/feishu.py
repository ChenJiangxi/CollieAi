"""飞书渠道：包着 app/feishu.py，行为和以前一样。

每次调用都现取 app.feishu 上的函数（不在导入时绑定）：演示模式（app/sim/backend.py）替换的是 app.feishu 上的
底层接口，这样替换照样生效。岗位助手用自己的飞书应用发言、@ 换 user_id、卡片由发它的机器人更新，都在 app.feishu 里。
跨平台的单：文字和卡片里 @ 了钉钉、企业微信的账号时，换成这个人的飞书账号；他在飞书上没有账号就写「@名字」
（common.plain_foreign）。文字里没有别的平台的编号时原样发，只用飞书时一个字节都不变。
"""

from __future__ import annotations

import json

from .. import feishu as fs
from ..config import get_settings
from . import card as card_model
from .base import CAPABILITIES, Channel
from .common import plain_foreign


async def _text(text: str) -> str:
    return await plain_foreign(text, "feishu")


async def _card(card):
    """卡片里 @ 的别的平台的账号（cards.py 的卡片是飞书卡片 JSON；Card 先转成 JSON）。"""
    raw = json.dumps(card_model.to_feishu(card) if isinstance(card, card_model.Card) else card, ensure_ascii=False)
    if "ding:" not in raw and "wecom:" not in raw:
        return card
    return json.loads(await plain_foreign(raw, "feishu"))


class FeishuChannel(Channel):
    platform = "feishu"
    label = "飞书"
    prefix = ""
    capabilities = frozenset(CAPABILITIES)

    def configured(self) -> bool:
        s = get_settings()
        return bool(s.feishu_app_id and s.feishu_app_secret)

    async def send_text(self, chat_id: str, text: str) -> str:
        return await fs.send_text(chat_id, await _text(text))

    async def reply_text(self, message_id: str, text: str) -> str:
        return await fs.reply_text(message_id, await _text(text))

    async def send_card(self, chat_id: str, card) -> str:
        return await fs.send_card(chat_id, await _card(card))

    async def reply_card(self, message_id: str, card) -> str:
        return await fs.reply_card(message_id, await _card(card))

    async def patch_card(self, message_id: str, card) -> None:
        await fs.patch_card(message_id, await _card(card))

    async def send_to_user(self, user_id: str, msg) -> str:
        if isinstance(msg, str):
            return await fs.send_text_to_user(user_id, await _text(msg))
        return await fs.send_card_to_user(user_id, await _card(msg))

    async def download_resource(self, message_id: str, key: str, kind: str = "image",
                                max_bytes: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
        return await fs.download_resource(message_id, key, kind, max_bytes)

    async def user_contacts(self, user_ids: list[str]) -> dict[str, dict]:
        return await fs.users_contacts(user_ids)

    async def directory(self):
        async for u in fs.directory():
            yield u

    async def chat_info(self, chat_id: str) -> dict:
        return await fs.chat_info(chat_id)

    async def chat_members(self, chat_id: str) -> list[dict]:
        return await fs.chat_members(chat_id)

    async def create_chat(self, name: str, user_ids: list[str], description: str = "", uuid: str = "",
                          bot_ids: list[str] | None = None) -> dict:
        return await fs.create_chat(name, user_ids, description, uuid=uuid, bot_ids=bot_ids)

    async def add_chat_members(self, chat_id: str, user_ids: list[str]) -> dict:
        return await fs.add_chat_members(chat_id, user_ids)

    async def rename_chat(self, chat_id: str, name: str) -> None:
        await fs.rename_chat(chat_id, name)
