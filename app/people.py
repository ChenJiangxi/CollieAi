"""群和群成员：名字缓存、群设置、谁有管理权限（角色见 roles.py）。

权限按人算（identity.py）：同一个人在飞书、钉钉、企业微信的账号，任一个是全局管理员、群主或在群里，就都算。"""

import asyncio
import json
import logging

from . import channels, cluster, db, identity, roles
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

MEMBER_TTL = 6 * 3600
_locks: dict[str, asyncio.Lock] = {}

# 拉人进群失败的说明（错误码见官方文档「将用户或机器人拉入群聊」，没在真实飞书里逐个试过）
PULL_ERRORS = {
    232017: "群里设了只有群主和管理员能拉人",
    232019: "飞书那边同一个群正在拉人，稍后再试",
    99991672: "应用还没开通拉人进群的权限（im:chat 或 im:chat.members:write_only）",
    230027: "应用还没开通拉人进群的权限（im:chat 或 im:chat.members:write_only）",
}

DEFAULT_SETTINGS = {
    # 上线：False 时 Collie 在这个群暂停——不记、不识别群消息，@ 它只回一句「还没开通」，不发日报、交接班、巡检和小结；
    # 已有工单的提醒、按钮照常。机器人新进的群默认上线（和以前一样）；配置向导「上线的群」、看板群设置（全局管理员）改
    "active": True,
    "role": "",            # 这个群是做什么的，给模型看（同一套记忆，不同群不同说明）
    "report_time": "",     # 日报时间 HH:MM；为空用全局 DAILY_REPORT_TIME；"off" 不发
    "agent_brief": "",     # 岗位助手每天一句话小结的时间 HH:MM；为空用全局 AGENT_BRIEF_TIME；"off" 不发
    "auto_extract": True,  # 是否从群聊里自动识别工单
    # 经验库共享范围：shared 和其他共享群互通；private 只看本群自己的经验，本群经验也不给别的群看。
    # 为空时：外部群（有企业外的人）按 private，内部群按 shared
    "knowledge_scope": "",
    "shifts": [],          # 交班时间，比如 ["08:00", "20:00"]；设了就到点发交接班摘要
    "extract_level": "normal",  # 自动建单的松紧：strict 少打扰、normal、loose 多记
    # 自动拉抢修群：off 不自动拉；high 高优先级的设备单和停线单；all 设备单和停线单不论级别。手动拉不受这个限制
    "war_room": "high",
    # 设备告警自动派单：off 不自动派（出待确认卡）；high 高优先级的直接派给本群设备；all 不论级别都直接派
    "auto_dispatch": "high",
    # 跨领域自动会商（见 consult.py）：off 不自动；high 高优先级的单牵涉两个以上岗位助手时自动会商；all 不论级别。
    # @Collie「#12 会商」不受这个限制
    "consult": "high",
    # 会议标题关键字，比如 ["班前会", "生产例会"]：妙记生成后标题命中的，自动把会上的待办整理进本群
    "meetings": [],
    # 会签规则，比如 [{"category": "质量", "priority": "高", "roles": ["质量", "班长"]}]：命中的单处理完后
    # 不走普通验收，由这些角色逐个签字，全部签完才结案（见 signoff.py）
    "signoff_rules": [],
    # 审批链：类型 -> 逐级审批的角色（见 approvals.py）。延期指截止往后推超过 APPROVAL_SNOOZE_HOURS 小时；
    # 没配的类型按「其他」，「其他」也没配由群角色负责人批
    "approval_chains": {"报废": ["质量", "主管"], "停线": ["班长", "主管"], "延期": ["负责人"], "放行": ["质量"],
                        "采购": ["主管", "厂长"]},
}


async def ensure_chat(chat_id: str, force: bool = False) -> dict:
    lock = _locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        chat = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        if chat is None:
            await db.execute("INSERT OR IGNORE INTO chats(chat_id, platform, created_at) VALUES(?, ?, ?)",
                             (chat_id, channels.platform_of(chat_id), tu.now()))
            chat = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        if force or tu.now() - (chat.get("members_synced_at") or 0) > MEMBER_TTL:
            try:
                info = await channels.chat_info(chat_id)
                members = await channels.chat_members(chat_id)
                now = tu.now()
                await db.execute("UPDATE chats SET name=?, owner_open_id=?, external=?, members_synced_at=? "
                                 "WHERE chat_id=?", (info.get("name", ""), info.get("owner_id", ""),
                                                     1 if info.get("external") else 0, now, chat_id))
                for m in members:
                    await db.execute(
                        "INSERT INTO members(chat_id, open_id, name, updated_at) VALUES(?,?,?,?) "
                        "ON CONFLICT(chat_id, open_id) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at, "
                        "left_at=0", (chat_id, m.get("member_id", ""), m.get("name", ""), now))
                if any(m.get("member_id") for m in members):
                    # 名单里没有的人标成不在群里（退群、被移出、只是被 @ 过）：不删，名字还要用来显示历史记录
                    await db.execute("UPDATE members SET left_at=? WHERE chat_id=? AND left_at=0 AND updated_at<?",
                                     (now, chat_id, now))
                try:  # 统一身份：登记账号，需要时后台读手机号邮箱归并
                    await identity.observe_members(chat_id, members)
                except Exception:
                    log.exception("登记群 %s 成员的身份失败", chat_id)
                chat = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
            except channels.ChannelError as e:
                log.warning("读群 %s 信息失败：%s", chat_id, e)
        return chat


MODES = ("off", "high", "all")  # 抢修群、会商、告警派单的群设置：不自动、只高优先级（停线）、全部


def mode_of(chat: dict | None, key: str) -> str:
    """群设置里 war_room、consult、auto_dispatch 这类模式，没设或写错都是 high。"""
    m = settings_of(chat).get(key) or "high"
    return m if m in MODES else "high"


def is_active(chat: dict | None) -> bool:
    """群上线了没有（没有这个群的记录、没设过都算上线）。"""
    return settings_of(chat).get("active") is not False


async def chat_active(chat_id: str) -> bool:
    """只读库（不像 ensure_chat 那样去平台刷新成员）：收消息时先看一眼。"""
    return is_active(await db.fetchone("SELECT settings FROM chats WHERE chat_id=?", (chat_id,)))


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
    return await db.fetchall("SELECT open_id, name FROM members WHERE chat_id=? AND left_at=0 ORDER BY name", (chat_id,))


async def name_of(open_id: str, chat_id: str = "") -> str:
    if not open_id:
        return ""
    row = None
    if chat_id:
        row = await db.fetchone("SELECT name FROM members WHERE chat_id=? AND open_id=? AND name!=''", (chat_id, open_id))
    if not row:
        row = await db.fetchone("SELECT name FROM members WHERE open_id=? AND name!='' ORDER BY updated_at DESC LIMIT 1",
                                (open_id,))
    return (row or {}).get("name") or "某同事"


async def chat_name(chat_id: str) -> str:
    """群名；没记过或没有名字是空串（各处自己写兜底：「本群」「其他群」……）。"""
    if not chat_id:
        return ""
    row = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (chat_id,))
    return (row or {}).get("name") or ""


async def remember_name(chat_id: str, open_id: str, name: str, member: bool = True) -> None:
    """记下这个人在这个群里的名字。member=False：消息里 @ 到的人（不一定在群里），只记名字，不算群成员。"""
    if not (chat_id and open_id and name):
        return
    if not member:
        await db.execute(
            "INSERT INTO members(chat_id, open_id, name, updated_at, left_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(chat_id, open_id) DO UPDATE SET name=excluded.name", (chat_id, open_id, name, 0, tu.now()))
        return
    await db.execute(
        "INSERT INTO members(chat_id, open_id, name, updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(chat_id, open_id) DO UPDATE SET name=excluded.name, updated_at=excluded.updated_at, left_at=0",
        (chat_id, open_id, name, tu.now()))


async def in_chat(chat_id: str, open_id: str) -> bool | None:
    """现查飞书：这个人在不在群里，查不了返回 None。
    不用 members 表判断：它几个小时才按名单刷新一次，刚退群的人还没标出来，拿它判断会漏拉。"""
    try:
        items = await channels.chat_members(chat_id)
    except channels.ChannelError as e:
        log.warning("查群 %s 成员失败：%s", chat_id, e)
        return None
    return any(m.get("member_id") == open_id for m in items)


async def pull_in(chat_id: str, open_id: str) -> tuple[str, str]:
    """确保这个人在群里，不在就拉进来。返回（结果, 原因）：
    in 本来就在；pulled 拉进来了；pending 群开了入群审批，等群主同意；failed 拉不进来（原因写在第二项）。"""
    # 同一个群拉人要串行：飞书对同一个群的并发拉人会报 232019（拆成多进程时是库里的锁）
    async with cluster.hold(f"pull:{chat_id}", ttl=60):
        here = await in_chat(chat_id, open_id)
        if here is None:  # 查不了成员就看缓存：缓存里有就当他在，没有再试着拉
            here = bool(await db.fetchone("SELECT 1 FROM members WHERE chat_id=? AND open_id=? AND left_at=0",
                                          (chat_id, open_id)))
        if here:
            return "in", ""
        try:
            d = await channels.add_chat_members(chat_id, [open_id])
        except channels.ChannelError as e:
            log.warning("拉 %s 进群 %s 失败：%s", open_id, chat_id, e)
            if isinstance(e, channels.Unsupported):
                return "failed", f"{channels.label_of(chat_id)}群不能由机器人拉人"
            return "failed", PULL_ERRORS.get(e.code) or f"{channels.label_of(chat_id)}返回：{e.msg or e.code}"
        if open_id in (d.get("pending_approval_id_list") or []):
            return "pending", "群里开了入群审批，等群主或管理员同意"
        if open_id in (d.get("invalid_id_list") or []):
            return "failed", "他不在应用的可用范围里，或者已经离职"
        if open_id in (d.get("not_existed_id_list") or []):
            return "failed", "飞书里找不到这个人"
        row = await db.fetchone("SELECT name FROM members WHERE open_id=? AND name!='' ORDER BY updated_at DESC LIMIT 1",
                                (open_id,))
        await remember_name(chat_id, open_id, (row or {}).get("name") or "")  # 不知道名字就等下次刷新成员
        return "pulled", ""


def is_admin(open_id: str) -> bool:
    """全局管理员（ADMIN_OPEN_IDS 里是飞书 open_id；同一个人在钉钉、企微的账号也算）。"""
    admins = get_settings().admin_open_ids
    return bool(open_id) and any(x in admins for x in identity.aliases(open_id))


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
    rows = await db.fetchall("SELECT chat_id, settings, external FROM chats")  # 提醒、巡检里逐张单调，只取要用的列
    return [r["chat_id"] for r in rows if knowledge_scope(r) == "shared"] + [chat_id]


async def visible_chats(open_id: str) -> list[str] | None:
    """这个人能看哪些群的工单：他（任一平台的账号）在的群（退了群的不算）；全局管理员返回 None（全部）。"""
    if is_admin(open_id):
        return None
    ids = identity.aliases(open_id)
    rows = await db.fetchall(f"SELECT DISTINCT chat_id FROM members WHERE left_at=0 AND open_id IN "
                             f"({','.join('?' * len(ids))})", ids)
    return [r["chat_id"] for r in rows]


async def is_manager(chat_id: str, open_id: str) -> bool:
    """全局管理员、群主，本群或全厂的负责人、主管、厂长。"""
    if not open_id:
        return False
    if is_admin(open_id):
        return True
    chat = await ensure_chat(chat_id)
    if chat and chat.get("owner_open_id") and identity.same(chat["owner_open_id"], open_id):
        return True
    return await roles.has(chat_id, open_id, *roles.MANAGER_ROLES)


async def escalation_targets(chat_id: str, route: bool = True) -> list[str]:
    """超时找谁：本群负责人，本群没设找全厂负责人，再没有找群主。
    请假的换成代理人（delegations.py）；route=False 返回本人（要写「代 某某」的地方自己处理）。"""
    targets = await roles.holders(chat_id, "负责人")
    if not targets:
        chat = await ensure_chat(chat_id)
        targets = [chat["owner_open_id"]] if chat and chat.get("owner_open_id") else []
    if route and targets:
        from . import delegations
        targets = await delegations.route(targets, chat_id)
    return targets
