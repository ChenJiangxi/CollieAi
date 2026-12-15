"""一次问答的上下文：谁在哪个群问的、能看哪些群的单；工具共用的找人、找单；工具登记和分派。"""

import re

from .. import agents, db, delegations, identity, links, people, signoff, tickets
from .. import timeutil as tu
from ..cards import STATUS
from ..config import get_settings


def leave_time(text: str | None, end: bool = False) -> int | None:
    """代理的起止时间：只写日期的，开始是那天 0 点，结束是那天 24 点（第二天 0 点）。"""
    text = str(text or "").strip()
    if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", text):
        day = tu.parse(text)  # 只给日期时 tu.parse 是当天 18:00
        if not day:
            return None
        start = tu.day_start(day)
        return start + 86400 if end else start
    return tu.parse(text)


class Ctx:
    def __init__(self, chat_id: str, chat_type: str, asker: str, mentions: dict[str, str]):
        self.chat_id = chat_id
        self.chat_type = chat_type
        self.asker = asker
        self.mentions = mentions  # 名字 -> open_id（这条消息里 @ 到的人，不含机器人）
        self.text = ""  # 提问原话：改单时写进「工单更新」卡片的更新依据
        self.message_id = ""  # 提问那条消息：审批卡回在它下面
        self.agent = ""  # 答这个问题的岗位助手（空是 Collie）：查经验时它整理的排在前面、标「本领域」
        self.visible: list[str] | None = []  # 能看哪些群的工单；None 表示全部（全局管理员）
        self.external = False  # 在外部群（有企业外的人）里问的

    async def load(self) -> "Ctx":
        if self.chat_type != "p2p":
            chat = await db.fetchone("SELECT external FROM chats WHERE chat_id=?", (self.chat_id,))
            self.external = bool((chat or {}).get("external"))
        if self.external:
            # 回答发在企业外的人面前：只看本群的单（含同步到本群的），全局管理员、自己负责的别的群的单也一样
            self.visible = [self.chat_id]
            return self
        v = await people.visible_chats(self.asker)
        self.visible = None if v is None else list({*v, self.chat_id})
        return self

    def sees(self, chat_id: str) -> bool:
        return self.visible is None or chat_id in self.visible

    async def sees_ticket(self, t: dict) -> bool:
        if self.sees(t["chat_id"]):
            return True
        # 派给他、他协办、他提的单：哪怕在别的平台的群里（他不在那个群），也能私聊查、私聊操作（外部群里不行）
        if not self.external and identity.among(self.asker, [t.get("assignee_open_id") or "", t.get("reporter_open_id") or "",
                                       *tickets.collaborators_of(t)]):
            return True
        return any(self.sees(r["chat_id"]) for r in await links.linked(t["id"]))

    def scope_sql(self, col: str = "chat_id", own: bool = False) -> tuple[str, list]:
        """限定在他能看的群；own=True（查工单表时）再加上派给他、他协办、他提的单（可能在别的平台的群里）。"""
        if self.visible is None:
            return "", []
        sql, params = f"{col} IN ({','.join('?' * len(self.visible))})", list(self.visible)
        if own and not self.external:
            ids = identity.aliases(self.asker)
            marks = ",".join("?" * len(ids))
            sql += (f" OR assignee_open_id IN ({marks}) OR reporter_open_id IN ({marks}) OR "
                    + " OR ".join(["collaborators LIKE ?"] * len(ids)))
            params += [*ids, *ids, *(f'%"{x}"%' for x in ids)]
        return f" AND ({sql})", params

    async def knowledge_chats(self) -> list[str] | None:
        if self.chat_type != "p2p":
            return await people.knowledge_chats(self.chat_id)
        if self.visible is None:
            return None
        allowed: set[str] = set()
        for c in self.visible:
            allowed.update(await people.knowledge_chats(c))
        return list(allowed)


def past_due(due: int | None) -> str:
    """截止时间已经过了（「今天下班前」说的时候已经下班了）：不填，让模型问清楚，返回给模型的说明。"""
    if due and due < tu.now() - 300:
        return (f"截止 {tu.fmt_model(due)} 已经过了（现在 {tu.fmt_model(tu.now())}），没填截止；"
                f"回复里问提问人要改到什么时候，别自己定")
    return ""


async def resolve_person(ctx: Ctx, name: str | None) -> str | None:
    if not name:
        return None
    name = name.strip().lstrip("@")
    if name in ("我", "我自己", "本人"):
        return ctx.asker
    if name in ctx.mentions:
        return ctx.mentions[name]
    raw = name.startswith(("ou_", "ding:", "wecom:"))  # 模型直接给了账号编号（工具结果里见过的）
    rows = await db.fetchall("SELECT open_id, name FROM members WHERE chat_id=?", (ctx.chat_id,))
    if raw and any(r["open_id"] == name for r in rows):
        return name
    exact = [] if raw else [r for r in rows if r["name"] == name]
    if len(exact) >= 1:
        return exact[0]["open_id"]
    part = [] if raw else [r for r in rows if name in (r["name"] or "")]
    if len(part) == 1:
        return part[0]["open_id"]
    # 本群（私聊）找不到就到所有群里找同名的人，只有一个才算：派给不在本群的人时，改派会把他拉进群。
    # 外部群里只有本企业的人（在哪个内部群里出现过）能这么找，企业外的人不能借这个打听或拉公司的人
    chat = await db.fetchone("SELECT external FROM chats WHERE chat_id=?", (ctx.chat_id,))
    if chat and chat.get("external") and not await db.fetchone(
            "SELECT 1 FROM members m JOIN chats c ON c.chat_id=m.chat_id WHERE m.open_id=? AND m.left_at=0 AND c.external=0",
            (ctx.asker,)):
        return None
    if raw:  # 不在本群的编号：只认系统里见过的账号
        return name if await db.fetchone("SELECT 1 FROM members WHERE open_id=? LIMIT 1", (name,)) else None
    rows = await db.fetchall("SELECT DISTINCT open_id FROM members WHERE name=?", (name,))
    found = list(identity.group(r["open_id"] for r in rows).values())
    if len(found) == 1:  # 同一个人在几个平台上的账号算一个，用他在本群所在平台的账号
        return identity.local_id(found[0][0], ctx.chat_id)
    return None


async def people_list(ctx: Ctx, names) -> tuple[list[str], list[str]]:
    """一组人名换成 open_id，返回（找到的, 没找到的名字）。"""
    if isinstance(names, str):
        names = [x for x in re.split(r"[、，,\s]+", names) if x]
    found, unknown = [], []
    for n in names or []:
        oid = await resolve_person(ctx, str(n))
        if oid:
            found.append(oid)
        else:
            unknown.append(str(n))
    return found, unknown


async def pick_ticket(ctx: Ctx, args: dict) -> tuple[dict | None, str]:
    """工具参数里的工单：没说单号而本群只有一张没结束的单就是它。返回（工单, 错误说明）。"""
    if ctx.chat_type == "p2p" and not args.get("id"):
        return None, "私聊里要说清是哪张单（工单号）"
    tid = int(args.get("id") or 0)
    if not tid:
        rows = await db.fetchall("SELECT id FROM tickets WHERE chat_id=? AND status IN ('draft','open','resolved')",
                                 (ctx.chat_id,))
        if len(rows) != 1:
            return None, "本群有不止一张没结束的单（或者没有），请说工单号"
        tid = rows[0]["id"]
    t = await tickets.get(tid)
    if not t or not await ctx.sees_ticket(t):
        return None, "没有这张单，或者它不在你所在的群里"
    return t, ""


async def brief(t: dict) -> dict:
    owner = await people.name_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else "未定"
    stand_in = await delegations.delegate_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else ""
    if stand_in and t["status"] in tickets.ACTIVE:
        owner += f"（请假，{await people.name_of(stand_in, t['chat_id'])}代理）"
    return {"id": t["id"], "状态": signoff.model_hint(t) or STATUS[t["status"]][0], "标题": t["title"],
            "负责人": owner, "跟进的助手": agents.name_of(t.get("agent") or "") or get_settings().bot_name,
            "协办": [await people.name_of(x, t["chat_id"]) for x in tickets.collaborators_of(t)],
            "截止": tu.fmt_model(t.get("due_at")),
            "超时": bool(t.get("due_at") and t["status"] == "open" and t["due_at"] < tu.now()),
            "群": await people.chat_name(t["chat_id"])}


HANDLERS: dict = {}  # 工具名 -> 处理函数（各 *_tools 模块用 @tool 登记）


def tool(name: str):
    """登记一个工具的处理函数，名字和 schema.TOOLS 里的一致。"""
    def wrap(fn):
        HANDLERS[name] = fn
        return fn
    return wrap
