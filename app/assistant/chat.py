"""有人 @Collie 或私聊 Collie：拼系统提示，带工具调模型，按模型要的调工具，最后回复。"""

import json
import logging
import re

from .. import agents, approvals, channels, db, delegations, identity, knowledge, llm, people, prompts, roles, tickets
from .. import timeutil as tu
from ..cards import status_label
from ..config import get_settings
from .schema import TOOLS
from .context import Ctx, HANDLERS
from .bind import quick_bind
from . import knowledge_tools, org_tools, ticket_tools  # noqa: F401  导入时用 @tool 登记各工具

log = logging.getLogger(__package__)

MAX_STEPS = 6


async def run_tool(ctx: Ctx, name: str, args: dict) -> dict:
    fn = HANDLERS.get(name)
    if not fn:
        return {"error": f"没有工具 {name}"}
    return await fn(ctx, args)


def _done_line(name: str, out) -> str:
    """问答里已经办成的一件事。模型随后出错时把这些告诉提问人，免得他以为没办、再说一遍办重了。查询类工具返回空。"""
    if not isinstance(out, dict) or out.get("error") or not out.get("ok"):
        return ""
    if name == "create_ticket" and out.get("id"):
        return f"建了 #{out['id']}"
    if name == "transfer_ticket" and out.get("工单"):
        return f"#{out['工单']} 换了负责人"
    if name == "update_ticket":
        return "改了工单" if out.get("改动") else ""
    if out.get("说明"):
        return str(out["说明"]).split("；")[0].split("。")[0][:60]
    return ""


def _clean(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^#{1,6}(?!\d)\s*", "", text, flags=re.M)  # 去掉标题符号，但行首的工单号「#18」要留着
    return text.strip()


async def _who_answers(ctx: Ctx, named: str) -> dict | None:
    """该哪个岗位助手答（agents.route_question）：点名的 > 问题里提到的工单归谁 > 关键字；都不是由 Collie 答。"""
    ids = [int(x) for x in re.findall(r"#(\d{1,6})", ctx.text)][:5]
    owners = []
    for tid in ids:
        t = await tickets.get(tid)
        if t and await ctx.sees_ticket(t):
            owners.append(t.get("agent") or "")
    return agents.get(agents.route_question(ctx.text, owners, named))


async def handle(message: dict, mentions: dict[str, str], named: str = "") -> None:
    """message 是 messages 表里的一行。named：群里 @ 了哪个岗位助手自己的机器人。"""
    chat_id, chat_type, asker = message["chat_id"], message["chat_type"], message["sender_open_id"]
    ctx = await Ctx(chat_id, chat_type, asker, mentions).load()
    ctx.text = (message.get("text") or "").strip()
    ctx.message_id = message.get("message_id") or ""
    quick = await quick_bind(ctx, ctx.text)
    if quick is not None:  # 绑定账号：码只走私信，不过模型
        try:
            await channels.reply_text(message["message_id"], quick)
        except channels.ChannelError as e:
            log.error("回复消息失败：%s", e)
        return
    if not llm.enabled():  # 没配模型：答不了、也不能按话办事，说清楚卡片按钮照常能用
        try:
            await channels.reply_text(message["message_id"], llm.NO_MODEL_REPLY)
        except channels.ChannelError as e:
            log.error("回复消息失败：%s", e)
        return
    agent = await _who_answers(ctx, named)
    ctx.agent = agent["key"] if agent else ""
    if ctx.agent and message.get("id"):  # 记下由哪个助手答，看板岗位助手页数「被问了几次」
        await db.execute("UPDATE messages SET agent=? WHERE id=?", (ctx.agent, message["id"]))
    persona = agents.persona_prompt(agent)
    if agent:  # 它这个领域整理过哪些知识（看得到的群范围内）
        own = knowledge.domain_prompt(await knowledge.domain(agent["key"], await ctx.knowledge_chats()))
        persona += ("\n" + own) if own else ""
    chat = await people.ensure_chat(chat_id) if chat_type != "p2p" else None
    s = people.settings_of(chat)
    members = ""
    if chat_type == "p2p":  # 私聊：他手上没结束的单（可能在他不在的群、别的平台的群里），说「那张单处理完了」时直接用
        ids = identity.aliases(asker)
        marks = ",".join("?" * len(ids))
        mine = await db.fetchall(
            f"SELECT * FROM tickets WHERE status IN ('draft','open','resolved') AND (assignee_open_id IN ({marks}) OR "
            + " OR ".join(["collaborators LIKE ?"] * len(ids)) + ") ORDER BY id DESC LIMIT 10",
            [*ids, *(f'%"{x}"%' for x in ids)])
        if mine:
            lines = []
            for t in mine:
                role = "负责" if identity.same(t.get("assignee_open_id") or "", asker) else "协办"
                lines.append(f"#{t['id']} [{status_label(t)}] {t['title']}｜你{role}｜在「{await people.chat_name(t['chat_id'])}」"
                             f"（{channels.label_of(t['chat_id'])}）｜截止 {tu.fmt(t.get('due_at'))}")
            members = "私聊对象手上没结束的单：\n" + "\n".join(lines)
    if chat_type != "p2p":
        rows = await people.members(chat_id)
        if rows and len(rows) <= 80:
            members = "群成员：" + "、".join(r["name"] for r in rows if r["name"])
        role_lines = await roles.describe(chat_id)
        if role_lines:
            members += ("\n" if members else "") + "本群角色：" + "；".join(role_lines)
        here = {r["open_id"] for r in rows}
        away = [d for d in await delegations.in_effect(chat_id) if d["open_id"] in here or d["chat_id"] == chat_id]
        if away:  # 谁在请假、谁代理：问「孙浩呢」「这单谁在跟」时用得上
            members += "\n请假和代理：" + "；".join([await delegations.describe(d, chat_id) for d in away[:10]])
        active = await tickets.active_in_chat(chat_id)
        # 从别的群同步过来的单（抢修群里就是拉它的那张单）也算本群在跟的
        active += await db.fetchall("SELECT t.* FROM ticket_links l JOIN tickets t ON t.id=l.ticket_id WHERE l.chat_id=? "
                                    "AND t.status IN ('draft','open','resolved') ORDER BY t.id", (chat_id,))
        if active:  # 让它知道本群已经有哪些单，免得重复建议建单
            lines = []
            for t in active[-15:]:
                who = await people.name_of(t["assignee_open_id"], chat_id) if t["assignee_open_id"] else "未定"
                lines.append(f"#{t['id']} [{status_label(t)}] {t['title']}｜负责人 {who}｜截止 {tu.fmt(t.get('due_at'))}")
            members += "\n本群未结束的工单：\n" + "\n".join(lines)
        pending_ap = await approvals.pending_in_chat(chat_id)
        if pending_ap:
            members += "\n本群审批中的：\n" + "\n".join(approvals.model_line(a) for a in pending_ap)
    system = prompts.ASSISTANT_SYSTEM.format(
        bot=agent["name"] if agent else get_settings().bot_name, agent=persona, now=tu.now_for_model(),
        where=f"你在群「{(chat or {}).get('name') or ''}」里。" if chat_type != "p2p" else "这是私聊。",
        role=f"群说明：{s['role']}" if s.get("role") else "",
        asker=await people.name_of(asker, chat_id) if chat_type != "p2p" else "私聊对象", members=members)
    # 之前 @ 我的消息不放进来：我自己的回复不在记录里，放进来模型会以为那些问题还没回答
    history = await db.fetchall(
        "SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND id<? AND created_at>? AND mentions_bot=0 "
        "ORDER BY id DESC LIMIT 12) m ORDER BY id", (chat_id, message["id"], tu.now() - 6 * 3600))
    ctx_lines = []
    for m in history:
        who = await people.name_of(m["sender_open_id"], chat_id) if m["sender_type"] == "user" else "机器人"
        ctx_lines.append(f"{tu.fmt(m['created_at'], with_date=False)} {who}：{(m['text'] or '')[:300]}")
    user = ("最近的消息（参考）：\n" + "\n".join(ctx_lines) + "\n\n" if ctx_lines else "") + \
        f"现在问你的：{message['text']}"
    if mentions:
        user += "\n（这条消息里 @ 到的人：" + "、".join(mentions) + "）"
    msgs: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    allowed = set((agent or {}).get("tools") or [])  # 助手设了能用的工具就只给这些，没设给全部
    tools = [x for x in TOOLS if x["function"]["name"] in allowed] if allowed else TOOLS

    answer = ""
    done: list[str] = []  # 已经办成的事（模型中途出错时告诉提问人）
    try:
        for _ in range(MAX_STEPS):
            res = await llm.chat(msgs, tools=tools, purpose="ask")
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
                # 模型调了什么、工具回了错没有：问答没办成时（「步骤有点多」）靠这行查
                log.info("问答 %s 调 %s %s%s", ctx.chat_id, fn.get("name"), json.dumps(args, ensure_ascii=False)[:160],
                         f" -> {out['error']}" if isinstance(out, dict) and out.get("error") else "")
                if line := _done_line(fn.get("name", ""), out):
                    done.append(line)
                msgs.append({"role": "tool", "tool_call_id": c.get("id", ""),
                             "content": json.dumps(out, ensure_ascii=False)[:6000]})
        else:
            answer = "这件事步骤有点多，我没处理完。" + (f"已经办了：{'；'.join(dict.fromkeys(done))}。" if done else "") + \
                "可以拆开一件一件跟我说。"
    except llm.LLMError as e:
        log.error("回答出错：%s", e)
        answer = (f"已经办了：{'；'.join(dict.fromkeys(done))}。后面模型服务连不上，回复没写完，"
                  "请看群里的卡片确认，不用再说一遍。") if done else "模型服务暂时连不上，稍后再试。"
    answer = _clean(answer) or "好的。"
    if chat and chat.get("external"):  # 外部群里的回复一律脱敏
        from .. import privacy
        answer = privacy.mask(answer)
    try:
        with channels.speaking_as(agent["key"] if agent else ""):  # 由答这个问题的岗位助手回复
            await channels.reply_text(message["message_id"], answer[:3000])
    except channels.ChannelError as e:
        log.error("回复消息失败：%s", e)
