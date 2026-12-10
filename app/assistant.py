"""有人 @机器人 或私聊机器人：带工具的问答（查单、建单、改单、查经验、日报、群设置、开通多维表）。"""

import json
import logging
import re

from . import bitable, db, feishu, knowledge, llm, people, prompts, report, tickets
from . import timeutil as tu
from .cards import STATUS
from .config import get_settings

log = logging.getLogger(__name__)

MAX_STEPS = 6


def _fn(name: str, desc: str, props: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": required or []}}}


PERSON = {"type": "string", "description": "人名；说「我」就填「我」"}
TOOLS = [
    _fn("list_tickets", "查工单列表", {
        "scope": {"type": "string", "enum": ["this_chat", "mine", "person", "all_chats"],
                  "description": "this_chat 本群；mine 提问人负责的；person 某人负责的；all_chats 所有群"},
        "person": PERSON,
        "status": {"type": "string", "enum": ["active", "closed", "all"], "description": "active 未结束（默认）"},
        "limit": {"type": "integer"}}),
    _fn("get_ticket", "看一张工单的详情和处理记录", {"id": {"type": "integer"}}, ["id"]),
    _fn("create_ticket", "建一张工单（直接进入处理中）", {
        "title": {"type": "string", "description": "15 字以内"}, "detail": {"type": "string"},
        "assignee": PERSON, "due": {"type": "string", "description": "YYYY-MM-DD HH:MM"},
        "priority": {"type": "string", "enum": ["高", "中", "低"]},
        "equipment": {"type": "string"}, "part": {"type": "string"}, "process": {"type": "string"}}, ["title"]),
    _fn("update_ticket", "改工单的负责人、截止时间、级别，或记一条进展", {
        "id": {"type": "integer"}, "assignee": PERSON, "due": {"type": "string", "description": "YYYY-MM-DD HH:MM"},
        "priority": {"type": "string", "enum": ["高", "中", "低"]}, "note": {"type": "string"}}, ["id"]),
    _fn("resolve_ticket", "标记工单处理完（会请提出人验收）", {
        "id": {"type": "integer"}, "result": {"type": "string"}, "cause": {"type": "string"}}, ["id"]),
    _fn("drop_ticket", "撤掉一张工单", {"id": {"type": "integer"}, "reason": {"type": "string"}}, ["id"]),
    _fn("accept_ticket", "验收通过一张待验收的工单（提出人、验收人或群负责人才行）", {"id": {"type": "integer"}}, ["id"]),
    _fn("reject_ticket", "把一张待验收的工单退回重做", {"id": {"type": "integer"}, "reason": {"type": "string"}}, ["id"]),
    _fn("search_experience", "查经验库：以前类似问题怎么处理的", {"query": {"type": "string"}}, ["query"]),
    _fn("daily_report", "生成本群现在的日报", {}),
    _fn("stats", "统计本群最近几天的工单：新建、结案、平均处理用时、超时率、反复出现的问题", {
        "days": {"type": "integer", "description": "统计最近几天，默认 7"}}),
    _fn("whoami", "查提问人的飞书 open_id、本群 chat_id 和权限（配置管理员、接告警时要用）", {}),
    _fn("update_chat_settings", "改本群设置（需要群主、群负责人或管理员）", {
        "role": {"type": "string", "description": "这个群是做什么的，比如「冲压车间夜班协同群」"},
        "supervisors": {"type": "array", "items": {"type": "string"}, "description": "群负责人名单（超时提醒找他们）"},
        "acceptors": {"type": "array", "items": {"type": "string"}, "description": "验收人名单"},
        "report_time": {"type": "string", "description": "日报时间 HH:MM，off 表示不发"},
        "auto_extract": {"type": "boolean", "description": "是否从群聊里自动识别工单"},
        "knowledge_scope": {"type": "string", "enum": ["shared", "private"],
                            "description": "经验库范围：shared 和其他共享群互通；private 只用本群自己的经验"}}),
    _fn("open_bitable", "开通或打开汇总所有工单和经验的多维表，并给提问人开权限（只有全局管理员能用）", {}),
]


class Ctx:
    def __init__(self, chat_id: str, chat_type: str, asker: str, mentions: dict[str, str]):
        self.chat_id = chat_id
        self.chat_type = chat_type
        self.asker = asker
        self.mentions = mentions  # 名字 -> open_id（这条消息里 @ 到的人，不含机器人）
        self.visible: list[str] | None = []  # 能看哪些群的工单；None 表示全部（全局管理员）

    async def load(self) -> "Ctx":
        v = await people.visible_chats(self.asker)
        self.visible = None if v is None else list({*v, self.chat_id})
        return self

    def sees(self, chat_id: str) -> bool:
        return self.visible is None or chat_id in self.visible

    def scope_sql(self, col: str = "chat_id") -> tuple[str, list]:
        if self.visible is None:
            return "", []
        return f" AND {col} IN ({','.join('?' * len(self.visible))})", list(self.visible)

    async def knowledge_chats(self) -> list[str] | None:
        if self.chat_type != "p2p":
            return await people.knowledge_chats(self.chat_id)
        if self.visible is None:
            return None
        allowed: set[str] = set()
        for c in self.visible:
            allowed.update(await people.knowledge_chats(c))
        return list(allowed)


async def resolve_person(ctx: Ctx, name: str | None) -> str | None:
    if not name:
        return None
    name = name.strip().lstrip("@")
    if name in ("我", "我自己", "本人"):
        return ctx.asker
    if name in ctx.mentions:
        return ctx.mentions[name]
    if name.startswith("ou_"):
        return name
    rows = await db.fetchall("SELECT open_id, name FROM members WHERE chat_id=?", (ctx.chat_id,))
    exact = [r for r in rows if r["name"] == name]
    if len(exact) >= 1:
        return exact[0]["open_id"]
    part = [r for r in rows if name in (r["name"] or "")]
    if len(part) == 1:
        return part[0]["open_id"]
    if ctx.chat_type == "p2p":  # 私聊里找不到就到所有群里找
        rows = await db.fetchall("SELECT DISTINCT open_id FROM members WHERE name=?", (name,))
        if len(rows) == 1:
            return rows[0]["open_id"]
    return None


async def _brief(t: dict) -> dict:
    return {"id": t["id"], "状态": STATUS[t["status"]][0], "标题": t["title"],
            "负责人": await people.name_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else "未定",
            "截止": tu.fmt_model(t.get("due_at")),
            "超时": bool(t.get("due_at") and t["status"] == "open" and t["due_at"] < tu.now()),
            "群": (await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (t["chat_id"],)) or {}).get("name", "")}


async def run_tool(ctx: Ctx, name: str, args: dict) -> dict:
    if name == "list_tickets":
        status = args.get("status") or "active"
        cond = {"active": "status IN ('draft','open','resolved')", "closed": "status='closed'",
                "all": "status!='dropped'"}[status]
        scope = args.get("scope") or "this_chat"
        params: list = []
        if scope == "this_chat":
            cond += " AND chat_id=?"
            params.append(ctx.chat_id)
        elif scope in ("mine", "person"):
            oid = ctx.asker if scope == "mine" else await resolve_person(ctx, args.get("person"))
            if not oid:
                return {"error": f"没找到「{args.get('person')}」这个人"}
            cond += " AND assignee_open_id=?"
            params.append(oid)
        extra, extra_params = ctx.scope_sql()
        cond += extra
        params += extra_params
        limit = max(1, min(int(args.get("limit") or 20), 50))
        rows = await db.fetchall(f"SELECT * FROM tickets WHERE {cond} ORDER BY id DESC LIMIT {limit}", params)
        return {"tickets": [await _brief(t) for t in rows]}

    if name in ("get_ticket", "update_ticket", "resolve_ticket", "drop_ticket", "accept_ticket", "reject_ticket"):
        t = await tickets.get(int(args.get("id") or 0))
        if not t or not ctx.sees(t["chat_id"]):
            return {"error": "没有这张单，或者它不在你所在的群里"}

    if name == "get_ticket":
        evs = await db.fetchall("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id", (t["id"],))
        history = []
        for e in evs:
            who = "机器人" if e["actor"] == "bot" else await people.name_of(e["actor"], t["chat_id"])
            history.append(f"{tu.fmt_model(e['created_at'])} {who} {e['kind']} {e['detail'][:200]}")
        d = await _brief(t)
        d.update({"描述": t["detail"], "设备": t["equipment"], "件号": t["part"], "工序": t["process"],
                  "提出人": await people.name_of(t["reporter_open_id"], t["chat_id"]) if t["reporter_open_id"] else "",
                  "处理结果": t["result"], "原因": t["cause"], "进展": json.loads(t["notes"] or "[]"),
                  "以前类似的": t["similar"], "记录": history[-30:]})
        return d

    if name == "create_ticket":
        if ctx.chat_type == "p2p":
            return {"error": "私聊里不能建单：卡片、提醒都要发在群里。请到对应的群里 @我 建单"}
        assignee = await resolve_person(ctx, args.get("assignee")) or ""
        t = await tickets.create(
            ctx.chat_id, title=str(args.get("title") or "")[:40], detail=str(args.get("detail") or ""),
            priority=str(args.get("priority") or "中"), equipment=str(args.get("equipment") or ""),
            part=str(args.get("part") or ""), process=str(args.get("process") or ""), assignee=assignee,
            reporter=ctx.asker, due_at=tu.parse(args.get("due")), status="open", source="ask", actor=ctx.asker)
        missing = [x for x, v in (("负责人", assignee), ("截止时间", t.get("due_at"))) if not v]
        return {"ok": True, "id": t["id"], "缺": missing,
                "说明": "卡片已经发到群里" + ("" if not args.get("assignee") or assignee else f"；没找到「{args['assignee']}」")}

    if name == "update_ticket":
        tid = int(args["id"])
        t = await tickets.get(tid)
        if not t:
            return {"error": "没有这张单"}
        changes: dict = {}
        if args.get("assignee"):
            oid = await resolve_person(ctx, args["assignee"])
            if not oid:
                return {"error": f"没找到「{args['assignee']}」"}
            changes["assignee_open_id"] = oid
        if args.get("due"):
            due = tu.parse(args["due"])
            if not due:
                return {"error": "时间格式不对，要 YYYY-MM-DD HH:MM"}
            changes["due_at"] = due
        if args.get("priority"):
            changes["priority"] = args["priority"]
        eid = await tickets.update(tid, changes, ctx.asker, notify=True) if changes else None
        if args.get("note"):
            await tickets.add_note(tid, str(args["note"]), ctx.asker)
        return {"ok": True, "改动": bool(eid) or bool(args.get("note"))}

    if name == "resolve_ticket":
        ok, msg = await tickets.resolve(int(args["id"]), ctx.asker, str(args.get("result") or ""),
                                        str(args.get("cause") or ""))
        return {"ok": ok, "说明": msg}

    if name == "accept_ticket":
        ok, msg = await tickets.accept(int(args["id"]), ctx.asker)
        return {"ok": ok, "说明": msg}

    if name == "reject_ticket":
        ok, msg = await tickets.reject(int(args["id"]), ctx.asker, str(args.get("reason") or ""))
        return {"ok": ok, "说明": msg}

    if name == "drop_ticket":
        ok, msg = await tickets.drop(int(args["id"]), ctx.asker, str(args.get("reason") or ""))
        return {"ok": ok, "说明": msg}

    if name == "search_experience":
        rows = await knowledge.search(str(args.get("query") or ""), 6, await ctx.knowledge_chats())
        return {"经验": [{"编号": f"E-{e['id']}", "来源工单": e["ticket_id"], "问题": e["title"], "现象": e["symptom"],
                          "原因": e["cause"], "处理": e["action"], "设备": e["equipment"], "件号": e["part"],
                          "用时": tu.duration(e.get("duration_seconds")), "日期": tu.fmt_model(e["created_at"])[:10]}
                         for e in rows]}

    if name == "daily_report":
        text, has = await report.build(ctx.chat_id)
        return {"日报": re.sub(r"<[^>]+>", "", text) if has else "本群还没有工单"}

    if name == "update_chat_settings":
        if ctx.chat_type == "p2p":
            return {"error": "群设置要在那个群里 @我 改"}
        if not await people.is_manager(ctx.chat_id, ctx.asker):
            return {"error": "只有群主、群负责人或管理员能改群设置"}
        changes: dict = {}
        if "role" in args:
            changes["role"] = str(args["role"])[:300]
        for key in ("supervisors", "acceptors"):
            if key in args:
                ids, missing = [], []
                for n in args[key] or []:
                    oid = await resolve_person(ctx, n)
                    (ids.append(oid) if oid else missing.append(n))
                if missing:
                    return {"error": f"没找到：{'、'.join(missing)}"}
                changes[key] = ids
        if "report_time" in args:
            rt = str(args["report_time"]).strip()
            if rt != "off" and not re.fullmatch(r"\d{1,2}:\d{2}", rt):
                return {"error": "日报时间要 HH:MM 或 off"}
            changes["report_time"] = rt
        if "auto_extract" in args:
            changes["auto_extract"] = bool(args["auto_extract"])
        if args.get("knowledge_scope") in ("shared", "private"):
            changes["knowledge_scope"] = args["knowledge_scope"]
        s = await people.update_settings(ctx.chat_id, changes)
        return {"ok": True, "现在的设置": {**s, "supervisors": [await people.name_of(x) for x in s["supervisors"]],
                                       "acceptors": [await people.name_of(x) for x in s["acceptors"]]}}

    if name == "open_bitable":
        if not get_settings().admin_open_ids:
            return {"error": "还没配置全局管理员。先用「我的ID」查到 open_id，写进 ADMIN_OPEN_IDS 后重启"}
        if not people.is_admin(ctx.asker):
            return {"error": "多维表汇总了所有群的工单和经验，只有全局管理员能开通和查看"}
        info = await bitable.ensure(f"{get_settings().bot_name} · 工单与经验库")
        try:
            await feishu.grant(info["app_token"], "bitable", ctx.asker, "full_access")
        except feishu.FeishuError as e:
            return {"ok": True, "链接": info.get("url"), "说明": f"表已建好，但给你开权限失败：{e}"}
        return {"ok": True, "链接": info.get("url"), "权限": "可管理"}

    if name == "stats":
        days = max(1, min(int(args.get("days") or 7), 90))
        text, has = await report.build_stats(ctx.chat_id, days)
        return {"统计": re.sub(r"<[^>]+>", "", text) if has else f"最近 {days} 天本群没有工单"}

    if name == "whoami":
        return {"open_id": ctx.asker, "本群 chat_id": ctx.chat_id, "全局管理员": people.is_admin(ctx.asker),
                "本群管理权限": await people.is_manager(ctx.chat_id, ctx.asker) if ctx.chat_type != "p2p" else False}

    return {"error": f"没有工具 {name}"}


def _clean(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    return text.strip()


async def handle(message: dict, mentions: dict[str, str]) -> None:
    """message 是 messages 表里的一行。"""
    chat_id, chat_type, asker = message["chat_id"], message["chat_type"], message["sender_open_id"]
    ctx = await Ctx(chat_id, chat_type, asker, mentions).load()
    chat = await people.ensure_chat(chat_id) if chat_type != "p2p" else None
    s = people.settings_of(chat)
    members = ""
    if chat_type != "p2p":
        rows = await people.members(chat_id)
        if rows and len(rows) <= 80:
            members = "群成员：" + "、".join(r["name"] for r in rows if r["name"])
    system = prompts.ASSISTANT_SYSTEM.format(
        bot=get_settings().bot_name, now=tu.now_for_model(),
        where=f"你在群「{(chat or {}).get('name') or ''}」里。" if chat_type != "p2p" else "这是私聊。",
        role=f"群说明：{s['role']}" if s.get("role") else "",
        asker=await people.name_of(asker, chat_id) if chat_type != "p2p" else "私聊对象", members=members)
    history = await db.fetchall(
        "SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND id<? AND created_at>? ORDER BY id DESC LIMIT 12) "
        "ORDER BY id", (chat_id, message["id"], tu.now() - 6 * 3600))
    ctx_lines = []
    for m in history:
        who = await people.name_of(m["sender_open_id"], chat_id) if m["sender_type"] == "user" else "机器人"
        ctx_lines.append(f"{tu.fmt(m['created_at'], with_date=False)} {who}：{(m['text'] or '')[:300]}")
    user = ("最近的消息（参考）：\n" + "\n".join(ctx_lines) + "\n\n" if ctx_lines else "") + \
        f"现在问你的：{message['text']}"
    if mentions:
        user += "\n（这条消息里 @ 到的人：" + "、".join(mentions) + "）"
    msgs: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": user}]

    answer = ""
    try:
        for _ in range(MAX_STEPS):
            res = await llm.chat(msgs, tools=TOOLS)
            calls = res["tool_calls"]
            if not calls:
                answer = res["content"]
                break
            msgs.append({"role": "assistant", "content": res["content"] or "", "tool_calls": calls})
            for c in calls:
                fn = c.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                try:
                    out = await run_tool(ctx, fn.get("name", ""), args)
                except Exception as e:
                    log.exception("工具 %s 出错", fn.get("name"))
                    out = {"error": f"出错了：{e}"}
                msgs.append({"role": "tool", "tool_call_id": c.get("id", ""),
                             "content": json.dumps(out, ensure_ascii=False)[:6000]})
        else:
            answer = "这件事步骤有点多，我没处理完。可以拆开一件一件跟我说。"
    except llm.LLMError as e:
        log.error("回答出错：%s", e)
        answer = "模型服务暂时连不上，稍后再试。"
    answer = _clean(answer) or "好的。"
    try:
        await feishu.reply_text(message["message_id"], answer[:3000])
    except feishu.FeishuError as e:
        log.error("回复消息失败：%s", e)
