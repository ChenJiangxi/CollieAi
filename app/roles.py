"""角色：谁在哪个群担任什么（负责人、验收人、班长、质量……）。roles(chat_id, role, open_id)，chat_id 为 * 表示全厂通用。

权限和找人都读这里：
- 管理权限（改群设置和角色、批标准做法、撤别人的单……）：全局管理员、群主，加上本群或全厂的负责人、主管、厂长；
- 验收：提出人、本群或全厂的验收人，以及有管理权限的人；
- 要找某个角色的人（超时上报找负责人、会签找质量……）：先找本群的，本群没设再找全厂的。
旧版群设置里的 supervisors、acceptors 在启动时迁成本群的负责人、验收人（migrate），之后以这张表为准。
角色记在某个平台的账号上，判断时按人算（identity.py）：他在别的平台的账号也有这个角色；找人时换成群所在平台的账号。"""

import json
import logging
import re

from . import db, identity
from . import timeutil as tu

log = logging.getLogger(__name__)

GLOBAL = "*"
BUILTIN = ["负责人", "验收人", "班长", "主管", "厂长", "质量", "设备", "计划", "物料", "安全"]
MANAGER_ROLES = ("负责人", "主管", "厂长")
REPORTER = "提出人"  # 会签规则、审批链里写「提出人」：这张单的提出人
MAX_LEN = 12
_ALIASES = {"群负责人": "负责人", "验收": "验收人", "车间主管": "主管", "质检": "质量", "设备维修": "设备",
            "生产计划": "计划", "物流": "物料"}


def clean(role: str) -> str:
    """规范角色名：去掉空格引号，常见叫法归到内置角色（群负责人 → 负责人）；自定义的照原样，最多 12 个字。"""
    r = re.sub(r"\s+", "", str(role or "")).strip("「」『』\"'“”")
    r = re.sub(r"^(本群|全厂|全公司)的?", "", r)
    return _ALIASES.get(r, r)[:MAX_LEN]


def _order(role: str) -> tuple[int, str]:
    return (BUILTIN.index(role), "") if role in BUILTIN else (len(BUILTIN), role)


async def holders(chat_id: str, role: str) -> list[str]:
    """本群担任这个角色的人；本群没设就用全厂的。"""
    rows = await db.fetchall("SELECT chat_id, open_id FROM roles WHERE role=? AND chat_id IN (?, ?) ORDER BY created_at, open_id",
                             (role, chat_id, GLOBAL))
    local = [r["open_id"] for r in rows if r["chat_id"] == chat_id]
    ids = local or [r["open_id"] for r in rows if r["chat_id"] == GLOBAL]
    # 全厂角色可能记在别的平台的账号上：换成这个群所在平台上他的账号（没有就原样）
    return list(dict.fromkeys(identity.local_id(x, chat_id) for x in ids)) if chat_id != GLOBAL else ids


async def holders_for(chat_id: str, role: str, t: dict | None = None) -> list[str]:
    """现在担任这个角色、能签（批）这一项的人：本群没设就是全厂的；「提出人」是这张单（关联工单）的提出人。"""
    if role == REPORTER:
        return [t["reporter_open_id"]] if t and t.get("reporter_open_id") else []
    return await holders(chat_id, role)


def _who(open_id: str) -> tuple[str, list[str]]:
    """SQL 里「这个人」的条件：他所有平台的账号。"""
    ids = identity.aliases(open_id)
    return f"open_id IN ({','.join('?' * len(ids))})", ids


async def has(chat_id: str, open_id: str, *names: str) -> bool:
    """这个人在本群或全厂担任其中任一角色。"""
    if not (open_id and names):
        return False
    who, ids = _who(open_id)
    row = await db.fetchone(f"SELECT 1 FROM roles WHERE {who} AND chat_id IN (?, ?) AND role IN ({','.join('?' * len(names))}) LIMIT 1",
                            (*ids, chat_id, GLOBAL, *names))
    return bool(row)


async def roles_of(open_id: str, chat_id: str) -> list[str]:
    """这个人在本群担任的角色（含全厂通用的）。"""
    who, ids = _who(open_id)
    rows = await db.fetchall(f"SELECT DISTINCT role FROM roles WHERE {who} AND chat_id IN (?, ?)", (*ids, chat_id, GLOBAL))
    return sorted((r["role"] for r in rows), key=_order)


async def by_person(chat_id: str) -> dict[str, list[str]]:
    """本群（含全厂通用）每个人担任的角色：open_id -> [角色]。"""
    out: dict[str, list[str]] = {}
    for r in await db.fetchall("SELECT DISTINCT open_id, role FROM roles WHERE chat_id IN (?, ?)", (chat_id, GLOBAL)):
        out.setdefault(r["open_id"], []).append(r["role"])
    return {k: sorted(v, key=_order) for k, v in out.items()}


async def in_chat(chat_id: str) -> dict[str, list[str]]:
    """只看这个群（或 *）自己设的：角色 -> [open_id]，内置角色排前面。"""
    out: dict[str, list[str]] = {}
    for r in await db.fetchall("SELECT role, open_id FROM roles WHERE chat_id=? ORDER BY created_at, open_id", (chat_id,)):
        out.setdefault(r["role"], []).append(r["open_id"])
    return {k: out[k] for k in sorted(out, key=_order)}


async def managed_chats(open_id: str) -> list[str] | None:
    """他以负责人、主管、厂长身份管哪些群；担任的是全厂通用的就返回 None（所有群）。"""
    who, ids = _who(open_id)
    rows = await db.fetchall(f"SELECT DISTINCT chat_id FROM roles WHERE {who} AND role IN ({','.join('?' * len(MANAGER_ROLES))})",
                             (*ids, *MANAGER_ROLES))
    chats = [r["chat_id"] for r in rows]
    return None if GLOBAL in chats else chats


async def anyone_with(*names: str) -> set[str]:
    """所有群里（含全厂）担任这些角色的人。"""
    rows = await db.fetchall(f"SELECT DISTINCT open_id FROM roles WHERE role IN ({','.join('?' * len(names))})", names)
    return {r["open_id"] for r in rows}


async def assign(chat_id: str, role: str, open_id: str, by: str = "") -> bool:
    """设角色；已经是了返回 False。"""
    role = clean(role)
    if not (chat_id and role and open_id):
        return False
    return bool(await db.insert_ignore("INSERT OR IGNORE INTO roles(chat_id, role, open_id, created_by, created_at) VALUES(?,?,?,?,?)",
                                       (chat_id, role, open_id, by, tu.now())))


async def unassign(chat_id: str, role: str, open_id: str) -> bool:
    return bool(await db.update("DELETE FROM roles WHERE chat_id=? AND role=? AND open_id=?", (chat_id, clean(role), open_id)))


async def replace(chat_id: str, role: str, open_ids: list[str], by: str = "") -> bool:
    """把这个角色在本群的人换成 open_ids（空列表就是去掉这个角色）。有改动返回 True。"""
    role = clean(role)
    old = set((await in_chat(chat_id)).get(role, []))
    new = list(dict.fromkeys(x for x in open_ids if x))
    for oid in old - set(new):
        await unassign(chat_id, role, oid)
    for oid in new:
        if oid not in old:
            await assign(chat_id, role, oid, by)
    return old != set(new)


async def would_keep_manager(chat_id: str, open_id: str, changes: dict[str, list[str]]) -> bool:
    """按 changes（本群 角色 -> 新名单）改完以后，他还有没有本群的管理角色（全厂的不受影响）。"""
    if await has(GLOBAL, open_id, *MANAGER_ROLES):
        return True
    current = await in_chat(chat_id)
    return any(open_id in changes.get(r, current.get(r, [])) for r in MANAGER_ROLES)


async def describe(chat_id: str) -> list[str]:
    """「质量：王强」这样一行一个角色，本群没设的用全厂的（标「全厂」）。给问答、入门卡片、识别看。"""
    from . import people

    rows = await db.fetchall("SELECT chat_id, role, open_id FROM roles WHERE chat_id IN (?, ?) ORDER BY created_at, open_id",
                             (chat_id, GLOBAL))
    local: dict[str, list[str]] = {}
    glob: dict[str, list[str]] = {}
    for r in rows:
        (local if r["chat_id"] == chat_id else glob).setdefault(r["role"], []).append(r["open_id"])
    lines = []
    for role in sorted({*local, *glob}, key=_order):
        ids, tag = (local[role], "") if role in local else (glob[role], "（全厂）")
        names = "、".join([await people.name_of(x, chat_id) for x in ids])
        lines.append(f"{role}{tag}：{names}")
    return lines


async def migrate() -> int:
    """旧版群设置里的 supervisors、acceptors 迁成本群的负责人、验收人，迁完从群设置里去掉。重复跑没有副作用。"""
    n = 0
    for c in await db.fetchall("SELECT chat_id, settings FROM chats"):
        try:
            s = json.loads(c["settings"] or "{}")
        except ValueError:
            continue
        if not isinstance(s, dict) or not ({"supervisors", "acceptors"} & s.keys()):
            continue
        for key, role in (("supervisors", "负责人"), ("acceptors", "验收人")):
            for oid in s.pop(key, None) or []:
                if isinstance(oid, str) and await assign(c["chat_id"], role, oid, "migrate"):
                    n += 1
        await db.execute("UPDATE chats SET settings=? WHERE chat_id=?", (json.dumps(s, ensure_ascii=False), c["chat_id"]))
    if n:
        log.info("旧群设置里的负责人、验收人已迁成角色：%s 条", n)
    return n
