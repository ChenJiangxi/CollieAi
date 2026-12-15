"""问答工具 · 知识和日常：查经验、档案、合并写法、问业务数据、体检、入门、带教、规矩、谁懂、交接班、岗位助手、日报、统计。"""

import json
import re

from .. import (agents, channels, datasources, decisions, digest, docs, entities, expertise, handover, knowledge,
                learning, mentoring, onboarding, patrol, people, report)
from .. import timeutil as tu
from ..config import get_settings
from .context import Ctx, resolve_person, tool


@tool("search_experience")
async def _search_experience(ctx: Ctx, args: dict) -> dict:
    q = str(args.get("query") or "")
    kc = await ctx.knowledge_chats()
    rows = await knowledge.search(q, 6, kc)
    stds = await learning.search_standards(q, kc, 3)
    if ctx.agent:  # 答题的助手自己整理的排在前面
        rows.sort(key=lambda e: e.get("agent") != ctx.agent)
        stds.sort(key=lambda x: x.get("agent") != ctx.agent)
    e_stats = await learning.use_stats("experience", [e["id"] for e in rows])
    s_stats = await learning.use_stats("standard", [x["id"] for x in stds])
    bot = get_settings().bot_name

    def by(x: dict) -> dict:  # 知识署名：谁整理的；是答题助手自己整理的标「本领域」
        return {"整理": agents.name_of(x.get("agent") or "") or bot,
                **({"本领域": True} if ctx.agent and x.get("agent") == ctx.agent else {})}

    return {
        "标准做法（已批准，优先参考）": [{"编号": f"S-{x['id']}", "版本": x["version"], "标题": x["title"], "适用": x["applies"],
                                   "步骤": json.loads(x["steps"] or "[]"), "确认": json.loads(x["checks"] or "[]"),
                                   "注意": json.loads(x["cautions"] or "[]"), "采用情况": s_stats.get(x["id"], {}),
                                   **by(x)} for x in stds],
        "经验": [{"编号": f"E-{e['id']}", "来源工单": e["ticket_id"], "问题": e["title"], "现象": e["symptom"],
                  "原因": e["cause"], "处理": e["action"], "设备": e["equipment"], "件号": e["part"],
                  "用时": tu.duration(e.get("duration_seconds")), "日期": tu.fmt_model(e["created_at"])[:10],
                  "采用情况": e_stats.get(e["id"], {}), **by(e)} for e in rows],
        "文档里的相关段落（引用时说明出自哪篇）": [{"文档": d["title"], "段落": d["text"][:500]}
                                         for d in await docs.search(q, kc, 4)]}


@tool("profile")
async def _profile(ctx: Ctx, args: dict) -> dict:
    prof = await entities.profile(str(args.get("kind") or "设备"), str(args.get("name") or ""), await ctx.knowledge_chats())
    return prof or {"error": "没有找到"}


@tool("same_thing")
async def _same_thing(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p" or not await people.is_manager(ctx.chat_id, ctx.asker):
        return {"error": "群主、群负责人或管理员才能合并写法"}
    if ctx.external and not people.is_admin(ctx.asker):  # 合并会改所有群的记录，外部群的群主可能是企业外的人
        return {"error": "外部群里只有全局管理员能合并写法"}
    ok, msg = await entities.merge(str(args["kind"]), str(args["name"]), str(args["alias"]))
    return {"ok": ok, "说明": msg}


@tool("ask_data")
async def _ask_data(ctx: Ctx, args: dict) -> dict:
    out = await datasources.ask(str(args.get("question") or ""), ctx.chat_id, ctx.asker)
    return out


@tool("checkup")
async def _checkup(ctx: Ctx, args: dict) -> dict:
    ok = await digest.send_manager_digest(ctx.asker)
    return {"ok": ok, "说明": "已经私信给你了，回复里简单说一句就好" if ok else "你不是任何群的负责人，或者私信发不出去"}


@tool("onboarding")
async def _onboarding(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p":
        return {"error": "要在群里问，我才知道是哪个群"}
    await channels.send_card(ctx.chat_id, await onboarding.card_for(ctx.chat_id, await people.name_of(ctx.asker, ctx.chat_id)))
    return {"ok": True, "说明": "入门卡片已经发到群里了，回复里不用重复内容，简单说一句就好"}


@tool("mentor")
async def _mentor(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p":
        return {"error": "带教要在对应的群里安排"}
    mentor = await resolve_person(ctx, args.get("mentor"))
    mentee = await resolve_person(ctx, args.get("mentee"))
    if not (mentor and mentee):
        return {"error": "没找到这两个人"}
    ok, msg = await mentoring.add(ctx.chat_id, mentor, mentee, str(args.get("topic") or ""), ctx.asker)
    return {"ok": ok, "说明": msg}


@tool("rules")
async def _rules(ctx: Ctx, args: dict) -> dict:
    q = str(args.get("query") or "").strip()
    rows = await decisions.search(q, await ctx.knowledge_chats()) if q else await decisions.active_in_chat(ctx.chat_id)
    return {"规矩": [await decisions.line(d) for d in rows] or ["没有找到"]}


@tool("add_rule")
async def _add_rule(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p":
        return {"error": "规矩要记在对应的群里"}
    dup = await decisions.duplicate_of(ctx.chat_id, str(args.get("content") or ""))
    if dup:
        return {"ok": False, "说明": f"已经记过了：D-{dup['id']} {dup['content']}"}
    replaces = decisions.parse_id(args.get("replaces"))
    if replaces:  # 替换别人定的规矩，和撤销一样要有权限
        old = await decisions.get(replaces)
        if not old or old["chat_id"] != ctx.chat_id or old["status"] != "active":
            return {"error": f"本群没有在用的规矩 D-{replaces}"}
        if not await decisions.can_change(old, ctx.asker):
            return {"error": f"D-{replaces} 不是你定的，要定这条规矩的人、群负责人或管理员来改"}
    d = await decisions.record(ctx.chat_id, str(args.get("content") or ""), ctx.asker, str(args.get("equipment") or ""),
                               str(args.get("part") or ""), "", [], replaces)
    return {"ok": bool(d), "编号": f"D-{d['id']}" if d else "", "说明": "卡片已发到群里" if d else "这条已经记过了"}


@tool("end_rule")
async def _end_rule(ctx: Ctx, args: dict) -> dict:
    ok, msg = await decisions.end(decisions.parse_id(args.get("id")) or 0, ctx.asker, "stopped")
    return {"ok": ok, "说明": msg}


@tool("experts")
async def _experts(ctx: Ctx, args: dict) -> dict:
    kc = await ctx.knowledge_chats()
    if args.get("person"):
        oid = await resolve_person(ctx, args["person"])
        if not oid:
            return {"error": f"没找到「{args['person']}」"}
        prof = await expertise.profile(oid, kc)
        prof["用时中位"] = tu.duration(prof.pop("median_seconds"))
        return {"人": await people.name_of(oid, ctx.chat_id), **prof}
    found = await expertise.find(str(args.get("topic") or ""), kc)
    return {"处理过的人": [{"人": await people.name_of(p["open_id"], ctx.chat_id), "次数": p["count"],
                           "例子": p["examples"]} for p in found[:5]] or ["没找到处理过的人"]}


@tool("handover")
async def _handover(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p":
        return {"error": "交接班摘要要在群里看"}
    chat = await people.ensure_chat(ctx.chat_id)
    shifts = people.settings_of(chat).get("shifts") or []
    b = handover.boundaries(shifts, tu.now()) if shifts else None
    since = b[0] if b else tu.day_start()
    text, has = await handover.build(ctx.chat_id, since, tu.now())
    return {"交接班摘要": re.sub(r"<[^>]+>", "", text) if has else "这一班还没有可交接的内容"}


@tool("agent_duties")
async def _agent_duties(ctx: Ctx, args: dict) -> dict:
    want = str(args.get("agent") or "").strip()
    rows = [a for a in agents.enabled() if not want or want in a["name"] or a["name"] in want]
    if not rows:
        return {"说明": f"没有在用的「{want}」" if want else "岗位助手都停用了，巡检和小结都没有在跑"}
    chat = await people.ensure_chat(ctx.chat_id) if ctx.chat_type != "p2p" else None
    out = []
    kc = await ctx.knowledge_chats()
    for a in rows:
        item = {"助手": a["name"], "巡检": "、".join(agents.duty_names(a)) or "没有分巡检"}
        d = await knowledge.domain(a["key"], kc, 3)
        item["整理的知识"] = (f"在用的标准做法 {d['standard_count']} 份"
                         + (f"（{'、'.join('S-' + str(x['id']) for x in d['standards'])}"
                            f"{'等' if d['standard_count'] > len(d['standards']) else ''}）" if d["standards"] else "")
                         + (f"，草稿 {d['drafts']} 份等批准" if d["drafts"] else "")
                         + f"，经验 {d['experiences']} 条")
        if chat:
            item["今天在本群"] = await patrol.brief_now(a["key"], ctx.chat_id) or "今天没什么要说的"
        out.append(item)
    when = patrol.brief_time(chat) if chat else ""
    return {"岗位助手": out, "小结时间": ("本群不发" if when == "off" else f"每天 {when}") if chat else "在群里问才有"}


@tool("daily_report")
async def _daily_report(ctx: Ctx, args: dict) -> dict:
    text, has = await report.build(ctx.chat_id)
    return {"日报": re.sub(r"<[^>]+>", "", text) if has else "本群还没有工单"}


@tool("stats")
async def _stats(ctx: Ctx, args: dict) -> dict:
    days = max(1, min(int(args.get("days") or 7), 90))
    text, has = await report.build_stats(ctx.chat_id, days)
    return {"统计": re.sub(r"<[^>]+>", "", text) if has else f"最近 {days} 天本群没有工单"}
