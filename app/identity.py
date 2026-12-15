"""统一身份：同一个人在飞书、钉钉、企业微信上的几个账号归成一个人。

persons 是人，identities 是各平台的账号。identities.user_id 就是系统里到处用的编号（飞书 open_id 原样，
钉钉「ding:」、企业微信「wecom:」开头），工单、角色、代理里记的仍是账号，按人汇总时再换算。
- 自动归并：读群成员时顺带去平台通讯录读手机号、邮箱（IDENTITY_MATCH，默认接了两个以上平台才读），
  只存哈希（HMAC-SHA256，盐是这个库第一次用时随机生成的，存在 kv），同一个哈希的账号归为一个人；
- 绑定码：读不到手机号邮箱的（企业微信自建应用就读不到），在一个平台对 Collie 说「绑定账号」，码私信给他，
  10 分钟内在另一个平台对 Collie 说「绑定 123456」；
- 看板人员页：全局管理员能把两个人合并，或把一个账号拆出来（拆出来的不再按手机号邮箱自动并回去）。

按人汇总的地方：谁懂什么（expertise）、早间私信（digest：一个人只收一份，发到最近常用的那个账号）、
看板总览的人员统计和关键人风险、协作页的个人负载、能看哪些群（people.visible_chats、看板登录范围）、
全局管理员、角色和管理权限（roles.has 等）。没登记过的账号自己算一个人，只用飞书时一切照旧。

账号和人的对应在内存里留一份（load），只跑一个进程、写库的地方同时改内存，所以 aliases、key、same 是同步函数。
"""

import hashlib
import hmac
import json
import logging
import re
import secrets

from . import bg, channels, cluster, db
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

CODE_TTL = 600            # 绑定码 10 分钟内有效
CHECK_EVERY = 7 * 86400   # 同一个账号的手机号邮箱一周读一次
BATCH = 50                # 飞书「批量获取用户信息」一次最多 50 个
MAX_TRIES = 5             # 一个账号一小时内最多输错几次绑定码
BOTS = ("bot", "bitable")  # 不是人：机器人按群聊自动做的、多维表拉回来的；不能当提出人、负责人，也没有名字
SYSTEM = ("", *BOTS)
HOW = {"": "", "mobile": "手机号相同", "email": "邮箱相同", "code": "绑定码", "admin": "管理员合并", "split": "管理员拆开"}

_person: dict[str, int] = {}       # 账号 -> 人
_ids: dict[int, list[str]] = {}    # 人 -> 账号（先登记的在前）


# ---------- 查（同步，读内存） ----------

async def load() -> None:
    """启动时把账号和人的对应读进内存；拆成多进程时别的进程登记、合并、拆开以后也调（cluster.changed）。
    先读完再一次换掉，换的中间没有 await：读的过程中别的协程查到的还是旧的，不会查到一半是空的。"""
    rows = await db.fetchall("SELECT user_id, person_id FROM identities ORDER BY person_id, created_at, user_id")
    _person.clear()
    _ids.clear()
    for r in rows:
        _put(r["user_id"], r["person_id"])


cluster.on_change("identity", load)


def _put(uid: str, pid: int) -> None:
    old = _person.get(uid)
    if old and old != pid and uid in _ids.get(old, []):
        _ids[old].remove(uid)
        if not _ids[old]:
            del _ids[old]
    _person[uid] = pid
    lst = _ids.setdefault(pid, [])
    if uid not in lst:
        lst.append(uid)


def person_id(uid: str) -> int:
    return _person.get(uid or "", 0)


def aliases(uid: str) -> list[str]:
    """这个人的所有账号，uid 自己排第一；没登记过的就是它自己。"""
    if not uid:
        return []
    pid = _person.get(uid)
    return [uid] + [x for x in _ids.get(pid, []) if x != uid] if pid else [uid]


def key(uid: str) -> str:
    """按人汇总用的键：登记过的是「p人编号」，没登记的就是账号本身。"""
    pid = _person.get(uid or "")
    return f"p{pid}" if pid else (uid or "")


def canonical(uid: str) -> str:
    """这个人最先登记的账号：看板上代表这个人（下拉框、链接里用它，查的时候再展开成全部账号）。"""
    pid = _person.get(uid or "")
    return _ids[pid][0] if pid and _ids.get(pid) else (uid or "")


def same(a: str, b: str) -> bool:
    return bool(a and b) and (a == b or key(a) == key(b))


def among(uid: str, ids) -> bool:
    """uid 这个人是不是 ids 里的某一个（按人比：他在别的平台的账号也算）。权限判断用。"""
    return bool(uid) and any(same(uid, x) for x in ids if x)


def group(ids) -> dict[str, list[str]]:
    """一组账号按人分组：键 -> [账号]，保持原来的顺序。"""
    out: dict[str, list[str]] = {}
    for x in ids:
        if x:
            lst = out.setdefault(key(x), [])
            if x not in lst:
                lst.append(x)
    return out


def on_platform(uid: str, platform: str) -> str:
    """这个人在某个平台上的账号；没有返回空串。"""
    for x in aliases(uid):
        if channels.platform_of(x) == platform:
            return x
    return ""


def local_id(uid: str, like: str) -> str:
    """要在 like（群号、消息号或平台名）所在的平台上 @ 或私信这个人时用哪个账号；那个平台上没有他的账号就原样返回。"""
    if not uid or uid in SYSTEM:
        return uid
    platform = like if like in channels.PLATFORMS else channels.platform_of(like)
    if channels.platform_of(uid) == platform:
        return uid
    return on_platform(uid, platform) or uid


def pick_in(uid: str, pool) -> str:
    """这个人在 pool（比如某个群的成员）里的那个账号；都不在返回空串。"""
    for x in aliases(uid):
        if x in pool:
            return x
    return ""


async def preferred(ids) -> str:
    """几个账号里最常用的那个：能私信的（平台接上了、能私信）账号里最近说过话的；都没说过话，取第一个能私信的。
    私信、跨平台转告发到这里。都不能私信时退回最近说过话的那个（发不出去由调用方处理）。"""
    all_ids = list(dict.fromkeys(a for x in ([ids] if isinstance(ids, str) else ids) for a in aliases(x)))
    if len(all_ids) <= 1:
        return all_ids[0] if all_ids else ""
    usable = [x for x in all_ids if channels.reachable(x)] or all_ids
    if len(usable) == 1:
        return usable[0]
    row = await db.fetchone(f"SELECT sender_open_id FROM messages WHERE sender_open_id IN ({','.join('?' * len(usable))}) "
                            "ORDER BY created_at DESC, id DESC LIMIT 1", usable)
    return row["sender_open_id"] if row else usable[0]


# ---------- 登记 ----------

def norm_mobile(v: str) -> str:
    """只留数字；中国大陆号码去掉 86。不到 7 位的当没有。"""
    d = re.sub(r"\D", "", str(v or ""))
    if len(d) == 13 and d.startswith("86"):
        d = d[2:]
    return d if len(d) >= 7 else ""


def norm_email(v: str) -> str:
    e = str(v or "").strip().lower()
    return e if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e) else ""


async def _salt() -> bytes:
    s = await db.kv_get("identity_salt")
    if not s:  # 第一次用：随机生成一个，两个协程同时来也只留一个
        await db.insert_ignore("INSERT OR IGNORE INTO kv(key, value) VALUES(?, ?)",
                               ("identity_salt", json.dumps(secrets.token_hex(16))))
        s = await db.kv_get("identity_salt")
    return str(s).encode()


async def digest(kind: str, value: str) -> str:
    v = norm_mobile(value) if kind == "mobile" else norm_email(value)
    if not v:
        return ""
    return hmac.new(await _salt(), f"{kind}:{v}".encode(), hashlib.sha256).hexdigest()[:32]


async def observe(uid: str, name: str = "", mobile: str = "", email: str = "") -> int:
    """登记一个账号（没登记过就新建一个人），顺带更新名字；给了手机号、邮箱就记哈希，按它和别的账号归并。返回人的编号。"""
    if not uid or uid in SYSTEM:
        return 0
    now = tu.now()
    row = await db.fetchone("SELECT * FROM identities WHERE user_id=?", (uid,))
    if row is None:
        pid = await db.execute("INSERT INTO persons(name, created_at) VALUES(?, ?)", (name, now))
        if await db.insert_ignore("INSERT OR IGNORE INTO identities(user_id, person_id, platform, name, created_at) "
                                  "VALUES(?,?,?,?,?)", (uid, pid, channels.platform_of(uid), name, now)):
            _put(uid, pid)
            await cluster.changed("identity")
        else:  # 同时有别的协程先登记了
            await db.execute("DELETE FROM persons WHERE id=?", (pid,))
        row = await db.fetchone("SELECT * FROM identities WHERE user_id=?", (uid,))
        if row is None:
            return 0
        _put(uid, row["person_id"])
    pid = row["person_id"]
    if name and name != row["name"]:
        await db.execute("UPDATE identities SET name=? WHERE user_id=?", (name, uid))
        # 人的名字原来就是跟着这个账号来的（或者还没有）就一起改
        await db.execute("UPDATE persons SET name=? WHERE id=? AND (name='' OR name=?)", (name, pid, row["name"] or ""))
    changes = {}
    for kind, value in (("mobile", mobile), ("email", email)):
        h = await digest(kind, value) if value else ""
        if h and h != row[f"{kind}_hash"]:
            changes[f"{kind}_hash"] = h
    if changes:
        await db.execute(f"UPDATE identities SET {', '.join(f'{k}=?' for k in changes)} WHERE user_id=?",
                         (*changes.values(), uid))
        await _auto_merge(uid)
    return person_id(uid)


async def observe_members(chat_id: str, members: list[dict]) -> None:
    """读群成员时：没登记的账号登记上、名字变了的更新；需要的话后台去通讯录读手机号邮箱（不挡读群成员）。"""
    ids = [m.get("member_id") or "" for m in members if m.get("member_id")]
    if not ids:
        return
    known = {r["user_id"]: r["name"] for r in await db.fetchall(
        f"SELECT user_id, name FROM identities WHERE user_id IN ({','.join('?' * len(ids))})", ids)}
    for m in members:
        uid, name = m.get("member_id") or "", m.get("name") or ""
        if uid and (uid not in known or (name and name != known[uid])):
            await observe(uid, name)
    if lookup_enabled():
        bg.spawn(_lookup(chat_id, ids), f"identity_lookup_{chat_id}")


def lookup_enabled() -> bool:
    mode = get_settings().identity_match
    if mode == "off":
        return False
    return mode == "on" or len(channels.enabled()) > 1


async def _lookup(chat_id: str, ids: list[str]) -> None:
    """去这个群所在平台的通讯录读手机号、邮箱（一周读一次），按哈希归并。读不到（没权限、平台不给）就算了。"""
    since = tu.now() - CHECK_EVERY
    rows = await db.fetchall(f"SELECT user_id FROM identities WHERE checked_at<? AND linked_by!='split' "
                             f"AND user_id IN ({','.join('?' * len(ids))})", [since, *ids])
    todo = [r["user_id"] for r in rows if channels.platform_of(r["user_id"]) == channels.platform_of(chat_id)]
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        try:
            info = await channels.of(chat_id).user_contacts(chunk)
        except channels.ChannelError as e:
            log.warning("读 %s 通讯录里的手机号邮箱失败：%s", channels.label_of(chat_id), e)
            return
        now = tu.now()
        for uid in chunk:
            await db.execute("UPDATE identities SET checked_at=? WHERE user_id=?", (now, uid))
            c = info.get(uid) or {}
            if c.get("mobile") or c.get("email"):
                await observe(uid, "", c.get("mobile") or "", c.get("email") or "")


async def backfill() -> int:
    """启动时：群成员表里有、还没登记的账号都登记上（旧库升级后第一次会多一些）。"""
    rows = await db.fetchall("SELECT m.open_id, m.name FROM members m LEFT JOIN identities i ON i.user_id=m.open_id "
                             "WHERE i.user_id IS NULL ORDER BY m.updated_at")
    seen: dict[str, str] = {}
    for r in rows:
        if r["open_id"] and r["open_id"] not in SYSTEM:
            seen[r["open_id"]] = r["name"] or seen.get(r["open_id"], "")
    for uid, name in seen.items():
        await observe(uid, name)
    return len(seen)


async def init() -> None:
    await backfill()
    await load()


# ---------- 合并、拆开 ----------

async def _merge(keep: int, drop: int, how: str, actor: str = "") -> bool:
    """把 drop 这个人的账号都并到 keep 名下。"""
    if not keep or not drop or keep == drop:
        return False
    now = tu.now()
    moved = await db.fetchall("SELECT user_id FROM identities WHERE person_id=?", (drop,))
    if not moved:
        return False
    await db.execute("UPDATE identities SET person_id=?, linked_by=?, linked_actor=?, linked_at=? WHERE person_id=?",
                     (keep, how, actor, now, drop))
    await db.execute("UPDATE persons SET name=(SELECT name FROM persons WHERE id=?) WHERE id=? AND name=''", (drop, keep))
    await db.execute("DELETE FROM persons WHERE id=?", (drop,))
    for r in moved:
        _put(r["user_id"], keep)
    await cluster.changed("identity")
    log.info("统一身份：%s 并到人 %s（%s%s）", "、".join(r["user_id"] for r in moved), keep, HOW.get(how, how),
             f"，{actor} 操作" if actor else "")
    return True


async def _auto_merge(uid: str) -> None:
    """同一个手机号或邮箱哈希的账号归为一个人（管理员拆出来的不算）。并到编号小的那个人名下（先登记的）。"""
    row = await db.fetchone("SELECT * FROM identities WHERE user_id=?", (uid,))
    if not row or row["linked_by"] == "split":
        return
    for kind in ("mobile", "email"):
        h = row[f"{kind}_hash"]
        if not h:
            continue
        pid = person_id(uid)
        others = await db.fetchall(f"SELECT DISTINCT person_id FROM identities WHERE {kind}_hash=? AND person_id!=? "
                                   "AND linked_by!='split'", (h, pid))
        for o in others:
            keep, drop = sorted((pid, o["person_id"]))
            if await _merge(keep, drop, kind):
                pid = keep


async def merge(keep: int, drop: int, actor: str) -> bool:
    """看板上全局管理员合并两个人。"""
    return await _merge(keep, drop, "admin", actor)


async def split(uid: str, actor: str) -> bool:
    """把一个账号从这个人名下拆出来，单独算一个人；以后不再按手机号邮箱自动并回去（绑定码、管理员合并仍可以）。"""
    row = await db.fetchone("SELECT * FROM identities WHERE user_id=?", (uid,))
    if not row or len(_ids.get(row["person_id"], [])) <= 1:
        return False
    now = tu.now()
    pid = await db.execute("INSERT INTO persons(name, created_at) VALUES(?, ?)", (row["name"] or "", now))
    await db.execute("UPDATE identities SET person_id=?, linked_by='split', linked_actor=?, linked_at=? WHERE user_id=?",
                     (pid, actor, now, uid))
    _put(uid, pid)
    await cluster.changed("identity")
    log.info("统一身份：%s 拆出来单独算一个人（%s 操作）", uid, actor)
    return True


# ---------- 绑定码 ----------

async def issue_code(uid: str) -> str:
    """给这个账号一个 6 位绑定码（10 分钟有效，他以前没用的码作废）。"""
    await observe(uid)
    now = tu.now()
    for r in await db.fetchall("SELECT key, value FROM kv WHERE key LIKE 'bind_code:%'"):
        try:
            v = json.loads(r["value"]) or {}
        except ValueError:
            v = {}
        if not isinstance(v, dict) or v.get("exp", 0) < now or v.get("user_id") == uid:
            await db.release(r["key"])
    for _ in range(10):
        code = f"{secrets.randbelow(10 ** 6):06d}"
        if await db.claim(f"bind_code:{code}"):
            await db.kv_set(f"bind_code:{code}", {"user_id": uid, "exp": now + CODE_TTL})
            return code
    raise RuntimeError("绑定码生成失败")


async def redeem(code: str, uid: str) -> tuple[bool, str]:
    """在另一个账号上用绑定码：两个账号归为一个人。返回（成没成, 给他看的话）。"""
    now = tu.now()
    tries = await db.kv_get(f"bind_tries:{uid}") or {}
    if not isinstance(tries, dict) or tries.get("since", 0) < now - 3600:
        tries = {"since": now, "n": 0}
    if tries["n"] >= MAX_TRIES:
        return False, "绑定码输错太多次了，过一小时再试"
    code = re.sub(r"\D", "", str(code or ""))
    k = f"bind_code:{code}"
    v = await db.kv_get(k) if len(code) == 6 else None
    if not isinstance(v, dict) or v.get("exp", 0) < now or not v.get("user_id"):
        tries["n"] += 1
        await db.kv_set(f"bind_tries:{uid}", tries)
        return False, "绑定码不对或已经过期（10 分钟内有效）。在另一个平台对我说「绑定账号」拿新码"
    owner = v["user_id"]
    if owner == uid:
        return False, "这个码是发给你这个账号的。要到另一个平台的账号上对我说「绑定 码」"
    await db.release(k)  # 用过就作废
    await observe(uid)
    if same(owner, uid):
        return True, "这两个账号已经是同一个人了，不用再绑"
    await _merge(person_id(owner), person_id(uid), "code", uid)
    labels = "、".join(channels.label_of(x) for x in aliases(uid))
    return True, f"绑好了：你的{labels}账号算同一个人，负责的单、早间私信、谁懂什么都合在一起算"


# ---------- 看板、问答用 ----------

async def name_of_person(pid: int) -> str:
    row = await db.fetchone("SELECT name FROM persons WHERE id=?", (pid,))
    if row and row["name"]:
        return row["name"]
    row = await db.fetchone("SELECT name FROM identities WHERE person_id=? AND name!='' ORDER BY created_at LIMIT 1", (pid,))
    return (row or {}).get("name") or ""


async def accounts(uid: str) -> list[dict]:
    """这个人的各平台账号：[{user_id, platform, label, name, mobile, email, how}]（mobile、email 只说有没有）。"""
    ids = aliases(uid)
    rows = {r["user_id"]: r for r in await db.fetchall(
        f"SELECT * FROM identities WHERE user_id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
    out = []
    for x in ids:
        r = rows.get(x) or {}
        out.append({"user_id": x, "platform": channels.platform_of(x), "label": channels.label_of(x),
                    "name": r.get("name") or "", "mobile": bool(r.get("mobile_hash")), "email": bool(r.get("email_hash")),
                    "how": HOW.get(r.get("linked_by") or "", r.get("linked_by") or ""), "at": r.get("linked_at") or 0})
    return out
