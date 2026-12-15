"""问答工具 · 工单：查、建、改、转交、协办、处理完、验收、退回、撤单、同步到别的群、抢修群、会商。"""

import json

from .. import agents, approvals, consult, db, identity, links, people, tickets, transfer, warroom
from .. import timeutil as tu
from ..cards import STATUS, status_label
from ..config import get_settings
from .context import Ctx, brief, past_due, people_list, pick_ticket, resolve_person, tool


@tool("list_tickets")
async def _list_tickets(ctx: Ctx, args: dict) -> dict:
    status = args.get("status") or "active"
    cond = {"active": "status IN ('draft','open','resolved')", "closed": "status='closed'",
            "all": "status!='dropped'", "overdue": "status='open' AND due_at>0 AND due_at<?"
            }.get(status, "status IN ('draft','open','resolved')")
    scope = args.get("scope") or "this_chat"  # mine / person 包括协办的单
    params: list = [tu.now()] if status == "overdue" else []
    if scope == "this_chat":  # 本群的，加上从别的群同步过来的
        cond += " AND (chat_id=? OR id IN (SELECT ticket_id FROM ticket_links WHERE chat_id=?))"
        params += [ctx.chat_id, ctx.chat_id]
    elif scope in ("mine", "person"):
        oid = ctx.asker if scope == "mine" else await resolve_person(ctx, args.get("person"))
        if not oid:
            return {"error": f"没找到「{args.get('person')}」这个人"}
        ids = identity.aliases(oid)  # 按人：他在各个平台上的账号负责、协办的单
        cond += (f" AND (assignee_open_id IN ({','.join('?' * len(ids))}) OR "
                 + " OR ".join(["collaborators LIKE ?"] * len(ids)) + ")")
        params += [*ids, *(f'%"{x}"%' for x in ids)]
    if scope != "this_chat" and (scope != "mine" or ctx.external):  # 自己的单不受群范围限制（可能在别的平台的群里，他不在那个群）；外部群里也受
        extra, extra_params = ctx.scope_sql(own=True)
        cond += extra
        params += extra_params
    limit = max(1, min(int(args.get("limit") or 20), 50))
    # 超时的按超时最久的在前，其余按新到旧
    order = "due_at" if status == "overdue" else "id DESC"
    rows = await db.fetchall(f"SELECT * FROM tickets WHERE {cond} ORDER BY {order} LIMIT {limit}", params)
    return {"tickets": [await brief(t) for t in rows]}


@tool("get_ticket")
async def _get_ticket(ctx: Ctx, args: dict) -> dict:
    t = await tickets.get(int(args.get("id") or 0))
    if not t or not await ctx.sees_ticket(t):
        return {"error": "没有这张单，或者它不在你所在的群里"}
    evs = await db.fetchall("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id", (t["id"],))
    history = []
    for e in evs:
        who = await tickets.actor_name(e["actor"], t["chat_id"])
        history.append(f"{tu.fmt_model(e['created_at'])} {who} {e['kind']} {e['detail'][:200]}")
    d = await brief(t)
    d.update({"描述": t["detail"], "设备": t["equipment"], "件号": t["part"], "工序": t["process"],
              "提出人": await people.name_of(t["reporter_open_id"], t["chat_id"]) if t["reporter_open_id"] else "",
              "处理结果": t["result"], "原因": t["cause"], "进展": json.loads(t["notes"] or "[]"),
              "以前类似的": t["similar"], "记录": history[-30:]})
    if (cs := await consult.brief(t["id"])):
        d["会商"] = cs
    return d


@tool("create_ticket")
async def _create_ticket(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p":
        return {"error": "私聊里不能建单：卡片、提醒都要发在群里。请到对应的群里 @我 建单"}
    assignee = await resolve_person(ctx, args.get("assignee")) or ""
    collabs, unknown = await people_list(ctx, args.get("collaborators"))
    due = tu.parse(args.get("due"))
    late = past_due(due)
    t = await tickets.create(
        ctx.chat_id, title=str(args.get("title") or "")[:40], detail=str(args.get("detail") or ""),
        priority=str(args.get("priority") or "中"), equipment=str(args.get("equipment") or ""),
        part=str(args.get("part") or ""), process=str(args.get("process") or ""), assignee=assignee,
        reporter=ctx.asker, due_at=None if late else due, status="open", source="ask", actor=ctx.asker,
        collaborators=collabs)
    missing = [x for x, v in (("负责人", assignee), ("截止时间", t.get("due_at"))) if not v]
    return {"ok": True, "id": t["id"], "缺": missing,
            "说明": "卡片已经发到群里" + (f"；{t['pulled']}" if t.get("pulled") else "")
            + ("" if not args.get("assignee") or assignee else f"；没找到「{args['assignee']}」")
            + (f"；没找到协办人「{'、'.join(unknown)}」" if unknown else "") + (f"；{late}" if late else "")}


@tool("transfer_ticket")
async def _transfer_ticket(ctx: Ctx, args: dict) -> dict:
    t, err = await pick_ticket(ctx, args)
    if err:
        return {"error": err}
    tid = t["id"]
    if t["status"] not in tickets.ACTIVE:
        return {"error": f"#{tid} 已经是「{STATUS[t['status']][0]}」，不能转了"}
    oid = await resolve_person(ctx, args.get("to"))
    if not oid:
        return {"error": f"没找到「{args.get('to')}」"}
    old = t.get("assignee_open_id") or ""
    if oid == old:
        return {"error": f"#{tid} 本来就是 {await people.name_of(oid, t['chat_id'])} 负责"}
    quote = f"{await people.name_of(ctx.asker, ctx.chat_id)}：{ctx.text[:120]}" if ctx.text else ""
    eid = await tickets.update(tid, {"assignee_open_id": oid}, ctx.asker, notify=True, quote=quote)
    if not eid:
        return {"error": "没改成，单子可能刚结束"}
    out = {"ok": True, "工单": tid, "新负责人": await people.name_of(oid, t["chat_id"])}
    if t["status"] == "draft":
        out["说明"] = "单子还在待确认，确认建单时会通知新负责人"
    elif transfer.wants(t, old, oid):
        out["说明"] = "工单更新卡片已发；交接摘要正在写，写好会在工单下 @ 新负责人，回复里不用再复述摘要"
    else:
        out["说明"] = "工单更新卡片已发，已 @ 新负责人"
    if args.get("keep_old") and old:
        ok, msg = await tickets.set_collaborators(tid, [old], [], ctx.asker, quote=quote, notify=False)
        out["原负责人"] = msg
    return out


@tool("collaborators")
async def _collaborators(ctx: Ctx, args: dict) -> dict:
    t, err = await pick_ticket(ctx, args)
    if err:
        return {"error": err}
    tid = t["id"]
    add, unknown = await people_list(ctx, args.get("add"))
    remove, unknown2 = await people_list(ctx, args.get("remove"))
    unknown += unknown2
    if not add and not remove:
        return {"error": f"没找到「{'、'.join(unknown)}」" if unknown else "没说要加或去掉谁"}
    quote = f"{await people.name_of(ctx.asker, ctx.chat_id)}：{ctx.text[:120]}" if ctx.text else ""
    ok, msg = await tickets.set_collaborators(tid, add, remove, ctx.asker, quote=quote)
    out = {"ok": ok, "工单": tid, "说明": msg}
    if unknown:
        out["没找到"] = unknown
    return out


@tool("update_ticket")
async def _update_ticket(ctx: Ctx, args: dict) -> dict:
    t = await tickets.get(int(args.get("id") or 0))
    if not t or not await ctx.sees_ticket(t):
        return {"error": "没有这张单，或者它不在你所在的群里"}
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
    late = ""
    if args.get("due"):
        due = tu.parse(args["due"])
        if not due:
            return {"error": "时间格式不对，要 YYYY-MM-DD HH:MM"}
        late = past_due(due)
        if not late:
            changes["due_at"] = due
    if args.get("priority"):
        changes["priority"] = args["priority"]
    if args.get("category"):
        if args["category"] not in tickets.CATEGORIES:
            return {"error": "类别只能是：" + "、".join(tickets.CATEGORIES)}
        changes["category"] = args["category"]
    want = str(args.get("agent") or "").strip()
    agent_key = None  # None 表示没点名
    if want:
        if want.lower() in ("collie", get_settings().bot_name.lower()):
            agent_key = ""
        else:
            hit = [a for a in agents.enabled() if a["name"] == want or want in a["name"] or a["name"] in want]
            if len(hit) != 1:
                return {"error": f"没有在用的「{want}」，现在的岗位助手：" + "、".join(a["name"] for a in agents.enabled())}
            agent_key = hit[0]["key"]
    quote = f"{await people.name_of(ctx.asker, ctx.chat_id)}：{ctx.text[:120]}" if ctx.text else ""
    held = ""
    if changes.get("due_at"):  # 截止往后推太多：转延期审批，批准后才改
        held = await approvals.gate_due(t, changes["due_at"], ctx.asker, quote=quote,
                                        message_id=ctx.message_id, post_chat=ctx.chat_id)
        if held:
            changes.pop("due_at")
    eid = await tickets.update(tid, changes, ctx.asker, notify=True, quote=quote, gate=False) if changes else None
    moved = ""
    if agent_key is not None:  # 点名在改类别之后：点名的为准
        ok, moved = await tickets.set_agent(tid, agent_key, ctx.asker)
        if not ok:
            return {"error": moved}
    if args.get("note"):
        await tickets.add_note(tid, str(args["note"]), ctx.asker)
    out = {"ok": True, "改动": bool(eid) or bool(args.get("note")) or bool(held) or bool(moved)}
    now_agent = agents.name_of((await tickets.get(tid) or {}).get("agent") or "")
    if (eid and "category" in changes) or moved:
        out["跟进的助手"] = now_agent or get_settings().bot_name
    if late or held or moved:
        out["说明"] = "；".join(x for x in (late, held, moved) if x)
    return out


@tool("resolve_ticket")
async def _resolve_ticket(ctx: Ctx, args: dict) -> dict:
    t = await tickets.get(int(args.get("id") or 0))
    if not t or not await ctx.sees_ticket(t):
        return {"error": "没有这张单，或者它不在你所在的群里"}
    ok, msg = await tickets.resolve(int(args["id"]), ctx.asker, str(args.get("result") or ""),
                                    str(args.get("cause") or ""))
    return {"ok": ok, "说明": msg}


@tool("accept_ticket")
async def _accept_ticket(ctx: Ctx, args: dict) -> dict:
    t = await tickets.get(int(args.get("id") or 0))
    if not t or not await ctx.sees_ticket(t):
        return {"error": "没有这张单，或者它不在你所在的群里"}
    ok, msg = await tickets.accept(int(args["id"]), ctx.asker, str(args.get("comment") or ""))
    return {"ok": ok, "说明": msg}


@tool("reject_ticket")
async def _reject_ticket(ctx: Ctx, args: dict) -> dict:
    t = await tickets.get(int(args.get("id") or 0))
    if not t or not await ctx.sees_ticket(t):
        return {"error": "没有这张单，或者它不在你所在的群里"}
    ok, msg = await tickets.reject(int(args["id"]), ctx.asker, str(args.get("reason") or ""))
    return {"ok": ok, "说明": msg}


@tool("drop_ticket")
async def _drop_ticket(ctx: Ctx, args: dict) -> dict:
    t = await tickets.get(int(args.get("id") or 0))
    if not t or not await ctx.sees_ticket(t):
        return {"error": "没有这张单，或者它不在你所在的群里"}
    ok, msg = await tickets.drop(int(args["id"]), ctx.asker, str(args.get("reason") or ""))
    return {"ok": ok, "说明": msg}


@tool("link_ticket")
async def _link_ticket(ctx: Ctx, args: dict) -> dict:
    target = await db.fetchone("SELECT chat_id FROM chats WHERE name=?", (str(args.get("chat") or ""),))
    if not target:
        rows = await db.fetchall("SELECT chat_id, name FROM chats WHERE name LIKE ?", (f"%{args.get('chat') or ''}%",))
        target = rows[0] if len(rows) == 1 else None
    if not target:
        return {"error": f"没找到群「{args.get('chat')}」，要写群名"}
    t = await tickets.get(int(args.get("id") or 0))
    if not t or not ctx.sees(t["chat_id"]):
        return {"error": "没有这张单，或者它不在你所在的群里"}
    ok, msg = await links.link(t["id"], target["chat_id"], str(args.get("reason") or ""), ctx.asker)
    return {"ok": ok, "说明": msg}


@tool("war_room")
async def _war_room(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p":
        return {"error": "要在工单所在的群里说"}
    tid = int(args.get("id") or 0)
    if not tid:
        rows = await db.fetchall("SELECT id FROM tickets WHERE chat_id=? AND status='open' ORDER BY id DESC",
                                 (ctx.chat_id,))
        if len(rows) != 1:
            return {"error": "要说是哪张单，比如「#12 拉个抢修群」" if rows else "本群没有处理中的单"}
        tid = rows[0]["id"]
    t = await tickets.get(tid)
    if not t or not await ctx.sees_ticket(t):
        return {"error": "没有这张单，或者它不在你所在的群里"}
    ok, msg = await warroom.open_for(tid, ctx.asker, f"{await people.name_of(ctx.asker, ctx.chat_id)} 要求拉群",
                                     tell_origin=False)
    return {"ok": ok, "说明": msg + ("。新群里已经发了说明和工单卡片，回复里简单说一句就好，拉了谁照这里写的说，别添人"
                                   if ok else "")}


@tool("consult_ticket")
async def _consult_ticket(ctx: Ctx, args: dict) -> dict:
    t, err = await pick_ticket(ctx, args)
    if not t:
        return {"error": err}
    if t["status"] not in tickets.ACTIVE:
        return {"error": f"#{t['id']} 已经是「{status_label(t)}」了，不用再会商"}
    if not agents.enabled():
        return {"error": "岗位助手都停用了，没法会商"}
    keys, unknown = consult.participants(t, [str(x) for x in args.get("agents") or []],
                                         await consult.watch_agents(t))
    if len(keys) < 2:
        names = "、".join(a["name"] for a in agents.enabled())
        only = agents.name_of(keys[0]) if keys else ""
        return {"error": (f"#{t['id']} 只沾{only}的领域" if only else f"#{t['id']} 和哪个助手都不沾边")
                + f"。要会商请点名拉哪几个助手（在用的有：{names}），比如「#{t['id']} 让质量助手和设备助手会商」"
                + (f"；不认识「{'、'.join(unknown)}」" if unknown else "")}
    ok, msg, _ = await consult.start(t, keys, ctx.asker, "ask", str(args.get("focus") or "").strip())
    if not ok:
        return {"error": msg}
    return {"ok": True, "说明": f"已发起会商：{msg}。各助手分析完，Collie 会在工单卡片下面发会商卡片（一般一分钟内），"
                               "负责人在卡片上定做法。回复里简单说一句就好，不要自己先分析"
                               + (f"；不认识「{'、'.join(unknown)}」，没拉进来" if unknown else "")}


@tool("decide_consult")
async def _decide_consult(ctx: Ctx, args: dict) -> dict:
    t, err = await pick_ticket(ctx, args)
    if not t:
        return {"error": err}
    c = await consult.latest_open(t["id"])
    if not c:
        last = await consult.brief(t["id"])
        return {"error": f"#{t['id']} 没有等拍板的会商" + (f"（最近一次：{last['状态']}）" if last else "")}
    opt = int(args.get("option") or 0)
    ok, msg = await consult.decide(c["id"], ctx.asker, opt - 1 if opt > 0 else -1, str(args.get("conclusion") or ""))
    if not ok:
        return {"error": msg}
    return {"ok": True, "说明": msg + "。卡片已改成「已定」，负责人和协办人已经 @ 过，回复里简单确认一句"}
