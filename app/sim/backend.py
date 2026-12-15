"""本地演示模式里的「假飞书」：把 app.feishu 的接口换成读写本地表，网页轮询读取。

其余代码一行不改：它们照常调用 channels.send_card、channels.chat_members……，飞书渠道（app/channels/feishu.py）
每次现取 app.feishu 上的函数，所以这里替换的接口照样生效。
"""

import json
import re
import uuid as uuid_mod  # create_chat 的参数也叫 uuid，和飞书接口保持一致

from .. import bg, db, events, feishu
from .. import timeutil as tu
from ..config import get_settings

BOT_OPEN_ID = "ou_sim_bot"
AGENT_PREFIX = "ou_sim_agent_"  # 岗位助手在演示里各有一个「自己的机器人」：ou_sim_agent_quality……


def agent_bot(key: str) -> str:
    return AGENT_PREFIX + key


SCHEMA = """
CREATE TABLE IF NOT EXISTS sim_chats (
  chat_id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_open_id TEXT DEFAULT '', external INTEGER DEFAULT 0,
  sort INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sim_members (
  chat_id TEXT NOT NULL, open_id TEXT NOT NULL, name TEXT NOT NULL, title TEXT DEFAULT '',
  PRIMARY KEY (chat_id, open_id)
);
CREATE TABLE IF NOT EXISTS sim_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT UNIQUE NOT NULL, chat_id TEXT NOT NULL,
  sender_open_id TEXT NOT NULL, kind TEXT NOT NULL, content TEXT NOT NULL, parent_id TEXT DEFAULT '',
  created_at INTEGER NOT NULL, version INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sim_messages_chat ON sim_messages(chat_id, version);
"""
TABLES = ("sim_chats", "sim_members", "sim_messages")  # 上面建的表（演示清库、迁移工具拷演示库用）

_version = 0
_roster = 0  # 群和成员变了（Collie 建了抢修群、改了群名、拉了人）就加一，网页据此重新读左栏


async def init() -> None:
    global _version
    await db.executescript(SCHEMA)
    row = await db.fetchone("SELECT MAX(version) AS v FROM sim_messages")
    _version = (row or {}).get("v") or 0


def _bump() -> int:
    global _version
    _version += 1
    return _version


def version() -> int:
    return _version


def roster() -> int:
    return _roster


def _bump_roster() -> None:
    global _roster
    _roster += 1


async def _insert(chat_id: str, sender: str, kind: str, content: dict, parent_id: str = "") -> str:
    mid = f"om_sim_{uuid_mod.uuid4().hex[:16]}"
    await db.execute("INSERT INTO sim_messages(message_id, chat_id, sender_open_id, kind, content, parent_id, "
                     "created_at, version) VALUES(?,?,?,?,?,?,?,?)",
                     (mid, chat_id, sender, kind, json.dumps(content, ensure_ascii=False), parent_id, tu.now(), _bump()))
    return mid


async def _chat_of(message_id: str) -> str:
    row = await db.fetchone("SELECT chat_id FROM sim_messages WHERE message_id=?", (message_id,))
    if not row:
        raise feishu.FeishuError(230011, "消息不存在", "sim")
    return row["chat_id"]


# ---------- 替换 app.feishu 的接口 ----------

async def bot_info(app=None) -> dict:
    if app is not None:  # 岗位助手自己的机器人：名字就是助手的名字（群里 @质量助手 时按它认）
        return {"open_id": agent_bot(app.key), "app_name": app.name, "activate_status": 2}
    return {"open_id": BOT_OPEN_ID, "app_name": get_settings().bot_name, "activate_status": 2}


# 发消息只替换底层的三个接口（post_message、reply_message、update_message）：上面一层的 send_text、send_card……
# 照常跑。演示启动时给五个内置助手配了假的「自己的飞书应用」（__main__ 里的 AGENT_*_APP_ID），
# 所以它们说的话走 feishu._deliver 里用自己机器人发的那一支，网页上是各自的头像；
# 用 SIM_AGENT_BOTS=0 启动就回到「主机器人替它说、加『质量助手 · 』前缀」的样子

def _kind(msg_type: str) -> str:
    return "text" if msg_type == "text" else "card"


def _sender(app) -> str:
    return agent_bot(app.key) if app is not None else BOT_OPEN_ID


async def post_message(receive_id_type: str, receive_id: str, msg_type: str, content: dict, app=None) -> str:
    if receive_id_type == "open_id":  # 私信：都放进「私信（演示）」窗口，标明发给谁
        return await _dm(receive_id, msg_type, content)
    return await _insert(receive_id, _sender(app), _kind(msg_type), content)


async def reply_message(message_id: str, msg_type: str, content: dict, app=None) -> str:
    return await _insert(await _chat_of(message_id), _sender(app), _kind(msg_type), content, message_id)


async def user_id_of(open_id: str) -> str:
    """演示里只有一套 open_id：助手的机器人 @ 人时不用换成 user_id。"""
    return open_id


async def main_open_id(user_id: str = "", union_id: str = "") -> str:
    return user_id or union_id


async def update_message(message_id: str, content: dict, app=None) -> None:
    await patch_card(message_id, content)


async def patch_card(message_id: str, card: dict) -> None:
    await db.execute("UPDATE sim_messages SET content=?, version=? WHERE message_id=?",
                     (json.dumps(card, ensure_ascii=False), _bump(), message_id))


DM_CHAT = "oc_sim_dm"  # 演示里所有私信都放进这个「私信」窗口，标明发给谁


async def _dm_name(open_id: str) -> str:
    row = await db.fetchone("SELECT name FROM sim_members WHERE open_id=? LIMIT 1", (open_id,))
    return (row or {}).get("name") or open_id


async def _dm(open_id: str, msg_type: str, content: dict) -> str:
    """飞书私信（钉钉、企业微信的私信见 platforms.py，都放进同一个「私信（演示）」窗口，标明发给谁、哪个平台）。"""
    if msg_type == "text":
        return await _insert(DM_CHAT, BOT_OPEN_ID, "text",
                             {"text": f"→ {await _dm_name(open_id)}（飞书）：{content.get('text', '')}"})
    card = json.loads(json.dumps(content))
    head = (card.get("header") or {}).get("title") or {}
    if head:
        head["content"] = f"→ {await _dm_name(open_id)}（飞书）｜{head.get('content', '')}"
    else:
        card["header"] = {"title": {"tag": "plain_text", "content": f"→ {await _dm_name(open_id)}（飞书）"},
                          "template": "blue"}
    return await _insert(DM_CHAT, BOT_OPEN_ID, "card", card)


async def chat_info(chat_id: str) -> dict:
    row = await db.fetchone("SELECT * FROM sim_chats WHERE chat_id=?", (chat_id,))
    if not row:
        raise feishu.FeishuError(232011, "群不存在", "sim")
    return {"name": row["name"], "owner_id": row["owner_open_id"], "external": bool(row["external"])}


async def chat_members(chat_id: str) -> list[dict]:
    rows = await db.fetchall("SELECT open_id, name FROM sim_members WHERE chat_id=?", (chat_id,))
    return [{"member_id": r["open_id"], "name": r["name"]} for r in rows]


async def create_chat(name: str, user_ids: list[str], description: str = "", uuid: str = "",
                      bot_ids: list[str] | None = None) -> dict:
    """建群：Collie 当群主，左栏多一个群。演示里岗位助手的机器人在哪个群都能说话，bot_ids 不用管。"""
    from .seed import PEOPLE

    chat_id = f"oc_sim_{uuid_mod.uuid4().hex[:12]}"
    row = await db.fetchone("SELECT MAX(sort) AS s FROM sim_chats")
    await db.execute("INSERT INTO sim_chats(chat_id, name, owner_open_id, external, sort) VALUES(?,?,?,?,?)",
                     (chat_id, name, BOT_OPEN_ID, 0, ((row or {}).get("s") or 0) + 1))
    for oid in user_ids[:50]:
        name_, title = PEOPLE.get(oid, (await _dm_name(oid), ""))
        await db.execute("INSERT OR IGNORE INTO sim_members(chat_id, open_id, name, title) VALUES(?,?,?,?)",
                         (chat_id, oid, name_, title))
    _bump_roster()
    return {"chat_id": chat_id, "name": name, "description": description, "owner_id": BOT_OPEN_ID}


async def rename_chat(chat_id: str, name: str) -> None:
    if not await db.update("UPDATE sim_chats SET name=? WHERE chat_id=?", (name, chat_id)):
        raise feishu.FeishuError(232006, "群不存在", "sim")
    _bump_roster()


async def add_chat_members(chat_id: str, user_ids: list[str]) -> dict:
    """拉人进群，网页左栏的成员跟着变。seed.OWNER_ONLY_ADD 里的群模拟「仅群主和管理员可添加群成员」：
    Collie 不是群主就拉不进，报 232017，和真飞书一样走私信通知。"""
    from .seed import OWNER_ONLY_ADD, PEOPLE

    row = await db.fetchone("SELECT owner_open_id FROM sim_chats WHERE chat_id=?", (chat_id,))
    if not row:
        raise feishu.FeishuError(232006, "群不存在", "sim")
    if chat_id in OWNER_ONLY_ADD and row["owner_open_id"] != BOT_OPEN_ID:
        raise feishu.FeishuError(232017, "群设置为仅群主和管理员可添加群成员", "sim")
    missing = []
    for oid in user_ids[:50]:
        if oid not in PEOPLE:
            missing.append(oid)
            continue
        name_, title = PEOPLE[oid]
        await db.execute("INSERT OR IGNORE INTO sim_members(chat_id, open_id, name, title) VALUES(?,?,?,?)",
                         (chat_id, oid, name_, title))
    _bump_roster()
    return {"invalid_id_list": [], "not_existed_id_list": missing, "pending_approval_id_list": []}


async def download_resource(*_a, **_k) -> tuple[bytes, str]:
    return b"", ""


async def users_contacts(open_ids: list[str]) -> dict[str, dict]:
    """飞书通讯录里的手机号（演示种子 CONTACTS）：统一身份按它和钉钉账号自动归并。"""
    from .seed import CONTACTS
    return {x: {"name": await _dm_name(x), "mobile": CONTACTS[x], "email": ""} for x in open_ids if x in CONTACTS}


# ---------- 妙记和日历（「模拟班前会结束」用） ----------

MINUTES: dict[str, dict] = {}  # 演示里开完的会：妙记 token -> 标题、所有者、开始时间、总结、待办、逐字稿
_events: dict[str, dict] = {}


def new_minute(meeting: dict) -> str:
    """登记一场刚开完的会，返回妙记 token（每点一次都是一条新妙记）。"""
    token = f"obcnsim{uuid_mod.uuid4().hex[:12]}"
    MINUTES[token] = {**meeting, "created": tu.now() - meeting.get("minutes_ago", 8) * 60}
    return token


def _minute(token: str) -> dict:
    m = MINUTES.get(token)
    if not m:
        raise feishu.FeishuError(2091005, "妙记不存在或没有权限", "sim")
    return m


async def minute_info(token: str) -> dict:
    m = _minute(token)
    return {"token": token, "title": m["title"], "owner_id": m["owner"], "create_time": str(m["created"] * 1000),
            "duration": str(m.get("duration_minutes", 6) * 60000), "url": f"https://sim.feishu.cn/minutes/{token}"}


async def minute_artifacts(token: str) -> dict:
    m = _minute(token)
    return {"summary": m["summary"], "minute_todos": [{"content": c, "assignees": a, "is_done": False}
                                                      for c, a in m.get("todos", [])]}


async def minute_transcript(token: str) -> str:
    return _minute(token)["transcript"]


async def calendar_primary() -> str:
    return "sim_calendar_collie"


async def calendar_create_event(calendar_id: str, summary: str, description: str, start: int, end: int,
                                idempotency_key: str = "") -> str:
    for eid, ev in _events.items():  # 和飞书一样：同一个 idempotency_key 只建一次
        if idempotency_key and ev["key"] == idempotency_key:
            return eid
    eid = f"sim_event_{uuid_mod.uuid4().hex[:10]}"
    _events[eid] = {"summary": summary, "start": start, "end": end, "key": idempotency_key}
    return eid


async def calendar_add_attendees(calendar_id: str, event_id: str, open_ids: list[str], notify: bool = True) -> None:
    """演示里没有日历：在「私信（演示）」里显示一条飞书日历的邀请通知。"""
    ev = _events.get(event_id) or {}
    when = f"{tu.fmt(ev.get('start'))}–{tu.local(ev['end']).strftime('%H:%M')}" if ev.get("end") else ""
    for oid in open_ids:
        await _insert(DM_CHAT, BOT_OPEN_ID, "text",
                      {"text": f"→ {await _dm_name(oid)}：[飞书日历] {get_settings().bot_name} 邀请你参加日程「{ev.get('summary', '')}」{when}"})


async def _unsupported(*_a, **_k):
    raise feishu.FeishuError(-1, "演示模式没有接这个飞书接口", "sim")


async def call(method: str, path: str, params: dict | None = None, body: dict | None = None, app=None,
               retry: bool | None = None) -> dict:
    """直接调飞书开放接口的那一层（app.feishu.call）：演示里只接配置向导用到的几个——已开通的权限、机器人所在的群、
    通讯录（权限范围、部门、部门成员）、体检那套用假编号试的接口——按演示数据回；别的一律当没接（不去连真飞书，
    .env 里配了飞书凭据也不会）。"""
    from .. import channels
    from ..setup.onboard import FEISHU_SCOPES
    from .seed import CONTACTS, DIRECTORY, DIRECTORY_EXTRA, PEOPLE

    params = params or {}
    if path == "/open-apis/application/v6/scopes":
        # 演示里「获取用户邮箱信息」没开：向导的「权限和事件」会把它列成缺的、放进可复制的清单
        names = dict.fromkeys(n.scopes[0] for n in FEISHU_SCOPES if n.key != "email")
        return {"scopes": [{"scope_name": x, "grant_status": 1} for x in names]}
    if path == "/open-apis/im/v1/chats":  # 机器人所在的群：演示里的飞书群（Collie 建的抢修群也在，向导自己会去掉）
        rows = await db.fetchall("SELECT chat_id, name, owner_open_id, external FROM sim_chats ORDER BY sort")
        return {"items": [{"chat_id": r["chat_id"], "name": r["name"], "owner_id": r["owner_open_id"],
                           "external": bool(r["external"])} for r in rows
                          if channels.platform_of(r["chat_id"]) == "feishu" and r["chat_id"] != DM_CHAT],
                "has_more": False}
    if path == "/open-apis/contact/v3/scopes":  # 通讯录权限范围：全部成员（根部门 0）
        return {"department_ids": ["0"], "user_ids": [], "has_more": False}
    m = re.fullmatch(r"/open-apis/contact/v3/departments/([^/]+)/children", path)
    if m:
        kids = [{"open_department_id": d, "name": n} for d, n in DIRECTORY] if m.group(1) == "0" else []
        return {"items": kids, "has_more": False}
    if path == "/open-apis/contact/v3/users/find_by_department":
        ids = next((v for (d, _n), v in DIRECTORY.items() if d == params.get("department_id")), [])
        names = {**PEOPLE, **DIRECTORY_EXTRA}
        return {"items": [{"open_id": x, "name": names[x][0], "mobile": CONTACTS.get(x, ""), "status": {"is_resigned": False}}
                          for x in ids], "has_more": False}
    probe = " ".join([path, *(str(v) for v in params.values())])  # 假编号可能在路径里，也可能在参数里（知识库）
    if "colliedoctor" in probe or "collie_doctor" in probe:  # 体检和向导用假编号试权限：像真飞书一样回「查不到」，不是缺权限
        raise feishu.FeishuError(404, "演示：假编号查不到", path)
    if path == "/open-apis/calendar/v4/calendars/primary":
        return {"calendars": [{"calendar": {"calendar_id": await calendar_primary()}}]}
    raise feishu.FeishuError(-1, "演示模式没有接这个飞书接口", path)


REPLACED = {
    "call": call,  # 没单独换的接口（bot_chats、directory……）最后都走它
    "bot_info": bot_info, "post_message": post_message, "reply_message": reply_message,
    "update_message": update_message, "user_id_of": user_id_of, "main_open_id": main_open_id,
    "chat_info": chat_info, "chat_members": chat_members,
    "download_resource": download_resource, "create_chat": create_chat, "rename_chat": rename_chat,
    "users_contacts": users_contacts,
    "add_chat_members": add_chat_members,
    "minute_info": minute_info, "minute_artifacts": minute_artifacts, "minute_transcript": minute_transcript,
    "calendar_primary": calendar_primary, "calendar_create_event": calendar_create_event,
    "calendar_add_attendees": calendar_add_attendees,
    "wiki_node": _unsupported, "docx_meta": _unsupported, "docx_raw": _unsupported,  # 不然演示里贴文档链接会去连真飞书
    "bitable_create_app": _unsupported, "bitable_list_tables": _unsupported, "bitable_create_table": _unsupported,
    "bitable_delete_table": _unsupported, "bitable_create_record": _unsupported,
    "bitable_update_record": _unsupported, "bitable_search_records": _unsupported,
    "bitable_list_fields": _unsupported, "bitable_create_field": _unsupported, "grant": _unsupported,
}


def install() -> None:
    for name, fn in REPLACED.items():
        setattr(feishu, name, fn)


# ---------- 网页上「有人在群里说话」 ----------

async def post_app_message(chat_id: str, sender: str, text: str) -> str:
    """其他机器人（演示里的设备监控平台）在群里发一条文字：飞书事件里 sender_type 是 bot。"""
    mid = await _insert(chat_id, sender, "text", {"text": text})
    ev = {
        "message": {"message_id": mid, "chat_id": chat_id, "chat_type": "group", "message_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False), "mentions": [],
                    "create_time": str(tu.now() * 1000), "parent_id": "", "root_id": ""},
        "sender": {"sender_id": {"open_id": sender}, "sender_type": "bot"},
    }
    bg.spawn(events.on_message(ev), f"sim_message_{mid}")
    return mid


async def post_p2p_message(sender: str, text: str) -> str:
    """网页上「私信（演示）」窗口里，飞书上的人私聊 Collie 说的一句：飞书单聊事件。"""
    mid = await _insert(DM_CHAT, sender, "text", {"text": f"{await _dm_name(sender)} → {get_settings().bot_name}（飞书）：{text}"})
    ev = {
        "message": {"message_id": mid, "chat_id": DM_CHAT, "chat_type": "p2p", "message_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False), "mentions": [],
                    "create_time": str(tu.now() * 1000), "parent_id": "", "root_id": ""},
        "sender": {"sender_id": {"open_id": sender}, "sender_type": "user"},
    }
    bg.spawn(events.on_message(ev), f"sim_message_{mid}")
    return mid


async def post_user_message(chat_id: str, sender: str, text: str, parent_id: str = "") -> str:
    """把网页上发的话存下来，并按飞书事件的格式交给 events.on_message。"""
    from .. import agents

    names = {r["name"]: r["open_id"] for r in
             await db.fetchall("SELECT open_id, name FROM sim_members WHERE chat_id=?", (chat_id,))}
    for v in feishu.OWN_APPS.values():  # @质量助手：@ 的是它自己的机器人（飞书事件里 mentions 带机器人名字）
        if (a := agents.get(v.key)) and a["enabled"]:
            names[a["name"]] = agent_bot(v.key)
    names[get_settings().bot_name] = BOT_OPEN_ID
    mentions: list[dict] = []
    wire = text
    for name in sorted(names, key=len, reverse=True):  # 长名字先换，免得「王强」吃掉「王强强」
        pattern = re.compile("@" + re.escape(name))
        while pattern.search(wire):
            key = f"@_user_{len(mentions) + 1}"
            wire = pattern.sub(key, wire, count=1)
            mentions.append({"key": key, "id": {"open_id": names[name]}, "name": name})
    root = ""
    if parent_id:
        parent = await db.fetchone("SELECT parent_id FROM sim_messages WHERE message_id=?", (parent_id,))
        root = (parent or {}).get("parent_id") or parent_id
    mid = await _insert(chat_id, sender, "text", {"text": text}, parent_id)
    ev = {
        "message": {"message_id": mid, "chat_id": chat_id, "chat_type": "group", "message_type": "text",
                    "content": json.dumps({"text": wire}, ensure_ascii=False), "mentions": mentions,
                    "create_time": str(tu.now() * 1000), "parent_id": parent_id, "root_id": root},
        "sender": {"sender_id": {"open_id": sender}, "sender_type": "user"},
    }
    bg.spawn(events.on_message(ev), f"sim_message_{mid}")
    return mid
