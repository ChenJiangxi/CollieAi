"""群和群成员：名字缓存、群设置、谁有管理权限（角色见 roles.py）。"""

import asyncio
import json
import logging

from . import db, feishu, roles
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

MEMBER_TTL = 6 * 3600
_locks: dict[str, asyncio.Lock] = {}

DEFAULT_SETTINGS = {
    "role": "",            # 这个群是做什么的，给模型看（同一套记忆，不同群不同说明）
    "report_time": "",     # 日报时间 HH:MM；为空用全局 DAILY_REPORT_TIME；"off" 不发
    "auto_extract": True,  # 是否从群聊里自动识别工单
    # 经验库共享范围：shared 和其他共享群互通；private 只看本群自己的经验，本群经验也不给别的群看。
    # 为空时：外部群（有企业外的人）按 private，内部群按 shared
    "knowledge_scope": "",
    "shifts": [],          # 交班时间，比如 ["08:00", "20:00"]；设了就到点发交接班摘要
    "extract_level": "normal",  # 自动建单的松紧：strict 少打扰、normal、loose 多记
    # 自动拉抢修群：off 不自动拉；high 高优先级的设备单和停线单；all 设备单和停线单不论级别。手动拉不受这个限制
    "war_room": "high",
}


async def ensure_chat(chat_id: str, force: bool = False) -> dict:
    lock = _locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        chat = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        if chat is None:
            await db.execute("INSERT OR IGNORE INTO chats(chat_id, created_at) VALUES(?, ?)", (chat_id, tu.now()))
            chat = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        if force or tu.now() - (chat.get("members_synced_at") or 0) > MEMBER_TTL:
            try:
                info = await feishu.chat_info(chat_id)
                members = await feishu.chat_members(chat_id)
                now = tu.now()
                await db.execute("UPDATE chats SET name=?, owner_open_id=?, external=?, members_synced_at=? "
                                 "WHERE chat_id=?", (info.get("name", ""), info.get("owner_id", ""),
                                                     1 if info.get("external") else 0, now, chat_id))
                for m in members:
                    await db.execute(
                        "INSERT INTO members(chat_id, open_id, name, updated_at) VALUES(?,?,?,?) "
                        "ON CONFLICT(chat_id, open_id) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at",
                        (chat_id, m.get("member_id", ""), m.get("name", ""), now))
                chat = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
            except feishu.FeishuError as e:
                log.warning("读群 %s 信息失败：%s", chat_id, e)
        return chat


def settings_of(chat: dict | None) -> dict:
    s = dict(DEFAULT_SETTINGS)
    if chat:
        try:
            s.update(json.loads(chat.get("settings") or "{}"))
        except ValueError:
            pass
    return s


async def update_settings(chat_id: str, changes: dict) -> dict:
    chat = await ensure_chat(chat_id)
    s = settings_of(chat)
    s.update(changes)
    await db.execute("UPDATE chats SET settings=? WHERE chat_id=?", (json.dumps(s, ensure_ascii=False), chat_id))
    return s


async def members(chat_id: str) -> list[dict]:
    return await db.fetchall("SELECT open_id, name FROM members WHERE chat_id=? ORDER BY name", (chat_id,))


async def name_of(open_id: str, chat_id: str = "") -> str:
    if not open_id:
        return ""
    row = None
    if chat_id:
        row = await db.fetchone("SELECT name FROM members WHERE chat_id=? AND open_id=? AND name!=''", (chat_id, open_id))
    if not row:
        row = await db.fetchone("SELECT name FROM members WHERE open_id=? AND name!='' LIMIT 1", (open_id,))
    return (row or {}).get("name") or "某同事"


async def remember_name(chat_id: str, open_id: str, name: str) -> None:
    """消息事件里 @ 到的人自带名字，顺手记下。"""
    if not (chat_id and open_id and name):
        return
    await db.execute(
        "INSERT INTO members(chat_id, open_id, name, updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(chat_id, open_id) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at",
        (chat_id, open_id, name, tu.now()))


def is_admin(open_id: str) -> bool:
    return bool(open_id) and open_id in get_settings().admin_open_ids


def knowledge_scope(chat: dict | None) -> str:
    scope = settings_of(chat).get("knowledge_scope")
    if scope in ("shared", "private"):
        return scope
    return "private" if chat and chat.get("external") else "shared"


async def knowledge_chats(chat_id: str) -> list[str]:
    """在这个群里能看到哪些群沉淀的经验。"""
    chat = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
    if knowledge_scope(chat) == "private":
        return [chat_id]
    rows = await db.fetchall("SELECT * FROM chats")
    return [r["chat_id"] for r in rows if knowledge_scope(r) == "shared"] + [chat_id]


async def visible_chats(open_id: str) -> list[str] | None:
    """这个人能看哪些群的工单：他在的群；全局管理员返回 None（全部）。"""
    if is_admin(open_id):
        return None
    rows = await db.fetchall("SELECT chat_id FROM members WHERE open_id=?", (open_id,))
    return [r["chat_id"] for r in rows]


async def can_see_chat(open_id: str, chat_id: str) -> bool:
    chats = await visible_chats(open_id)
    return chats is None or chat_id in chats


async def is_manager(chat_id: str, open_id: str) -> bool:
    """全局管理员、群主，本群或全厂的负责人、主管、厂长。"""
    if not open_id:
        return False
    if open_id in get_settings().admin_open_ids:
        return True
    chat = await ensure_chat(chat_id)
    if chat and chat.get("owner_open_id") == open_id:
        return True
    return await roles.has(chat_id, open_id, *roles.MANAGER_ROLES)


async def escalation_targets(chat_id: str) -> list[str]:
    """超时找谁：本群负责人，本群没设找全厂负责人，再没有找群主。"""
    targets = await roles.holders(chat_id, "负责人")
    if targets:
        return targets
    chat = await ensure_chat(chat_id)
    return [chat["owner_open_id"]] if chat and chat.get("owner_open_id") else []
