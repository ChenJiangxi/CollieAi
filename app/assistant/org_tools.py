"""问答工具 · 群设置和组织：群设置、审批、角色、请假代理、多维表、打通账号、我的 ID。"""

import json
import re

from .. import (alarms, approvals, bitable, channels, consult, db, delegations, feishu, identity, minutes, people,
                roles, signoff, tickets, warroom)
from .. import timeutil as tu
from ..cards import status_label
from ..config import get_settings
from .context import Ctx, leave_time, resolve_person, tool
from .bind import send_bind_code


@tool("update_chat_settings")
async def _update_chat_settings(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p":
        return {"error": "群设置要在那个群里 @我 改"}
    if "chat_name" in args:  # 企业微信群读不到群名，在群里起一个（看板、私信、跨群查询里显示）
        new = str(args.pop("chat_name") or "").strip()[:40]
        if channels.platform_of(ctx.chat_id) != "wecom":
            return {"error": "飞书、钉钉的群名在群设置里改，我会自动读到"}
        if not new:
            return {"error": "群名不能是空的"}
        name = await people.chat_name(ctx.chat_id)
        unnamed = not name or name.startswith("企业微信群 ")
        if not unnamed and not await people.is_manager(ctx.chat_id, ctx.asker):
            return {"error": "这个群已经有名字了，改名要群负责人或管理员"}
        await db.execute("UPDATE chats SET name=? WHERE chat_id=?", (new, ctx.chat_id))
        if not args:
            return {"ok": True, "群名": new}
    if not await people.is_manager(ctx.chat_id, ctx.asker):
        return {"error": "只有群主、群负责人或管理员能改群设置"}
    changes: dict = {}
    if "role" in args:
        changes["role"] = str(args["role"])[:300]
    if "report_time" in args:
        rt = str(args["report_time"]).strip()
        if rt != "off" and not re.fullmatch(r"\d{1,2}:\d{2}", rt):
            return {"error": "日报时间要 HH:MM 或 off"}
        changes["report_time"] = rt
    if "agent_brief" in args:
        ab = str(args["agent_brief"] or "").strip()
        if ab and ab != "off" and not re.fullmatch(r"\d{1,2}:\d{2}", ab):
            return {"error": "岗位助手小结时间要 HH:MM 或 off"}
        changes["agent_brief"] = ab
    if "auto_extract" in args:
        changes["auto_extract"] = bool(args["auto_extract"])
    if args.get("knowledge_scope") in ("shared", "private"):
        chat = await people.ensure_chat(ctx.chat_id)
        if args["knowledge_scope"] == "shared" and chat.get("external") and not people.is_admin(ctx.asker):
            return {"error": "外部群里有企业外的人，改成和内部群互通要全局管理员来改"}
        changes["knowledge_scope"] = args["knowledge_scope"]
    if args.get("extract_level") in ("strict", "normal", "loose"):
        changes["extract_level"] = args["extract_level"]
    if args.get("war_room") in warroom.MODES:
        changes["war_room"] = args["war_room"]
    if args.get("auto_dispatch") in alarms.MODES:
        changes["auto_dispatch"] = args["auto_dispatch"]
    if args.get("consult") in consult.MODES:
        changes["consult"] = args["consult"]
    if "shifts" in args:
        shifts = [str(x).strip() for x in (args["shifts"] or [])]
        ok = [re.fullmatch(r"(\d{1,2}):(\d{2})", x) for x in shifts]
        if any(not m or int(m[1]) > 23 or int(m[2]) > 59 for m in ok):  # 「24:00」要写成 00:00，和看板一样
            return {"error": "交班时间要 HH:MM（00:00–23:59，半夜十二点写 00:00）"}
        changes["shifts"] = [f"{int(m[1]):02d}:{m[2]}" for m in ok]
    if "meetings" in args:
        kws = minutes.clean_keywords(args["meetings"] or [])
        if kws is None:
            return {"error": f"会议关键字最多 {minutes.MAX_KEYWORDS} 个，每个 2–{minutes.KEYWORD_LEN} 个字"}
        changes["meetings"] = kws
    if "signoff_rules" in args:
        rules, err = signoff.clean_rules(args["signoff_rules"] or [])
        if rules is None:
            return {"error": err}
        changes["signoff_rules"] = rules
    if "approval_chains" in args:
        chains, err = approvals.clean_chains(args["approval_chains"] or {})
        if chains is None:
            return {"error": err}
        changes["approval_chains"] = chains
    s = await people.update_settings(ctx.chat_id, changes)
    out = {"ok": True, "现在的设置": s, "本群角色": await roles.describe(ctx.chat_id) or ["还没设"]}
    if "approval_chains" in args:
        out["审批链"] = approvals.describe_chains(approvals.chains_of({"settings": json.dumps(s)})) or ["没设，都由群负责人批"]
    if s.get("signoff_rules"):
        out["会签规则"] = [signoff.describe_rule(r) for r in s["signoff_rules"]]
        have = {r for line in out["本群角色"] for r in [line.split("：")[0].replace("（全厂）", "")]}
        unset = [r for rule in s["signoff_rules"] for r in rule["roles"] if r not in have and r != signoff.REPORTER]
        if unset:
            out["提醒"] = f"本群和全厂都没设 {'、'.join(dict.fromkeys(unset))}，这些角色的字由群负责人代签；要指定人用 set_role"
    return out


@tool("request_approval")
async def _request_approval(ctx: Ctx, args: dict) -> dict:
    if ctx.chat_type == "p2p":
        return {"error": "审批要在群里发起：审批卡和 @ 都发在群里。请到对应的群里 @我"}
    kind = approvals.normalize_kind(str(args.get("kind") or "")) or approvals.OTHER
    if kind == approvals.EXTEND:
        return {"error": "延期用 update_ticket 改截止：往后推太多会自动转延期审批"}
    tid = int(args.get("id") or 0) or None
    if tid:
        t = await tickets.get(tid)
        if not t or not await ctx.sees_ticket(t):
            return {"error": "没有这张单，或者它不在你所在的群里"}
        if t["status"] not in tickets.ACTIVE:
            return {"error": f"#{tid} 已经是「{status_label(t)}」，不能再挂审批；要批的事不关联工单单独申请"}
    a, msg = await approvals.request(ctx.chat_id, kind, str(args.get("title") or ""), ctx.asker,
                                     detail=str(args.get("detail") or ""), ticket_id=tid, source="ask",
                                     message_id=ctx.message_id, post_chat=ctx.chat_id)
    if not a:
        return {"error": msg}
    return {"ok": True, "审批": await approvals.brief(a), "说明": msg + "；审批卡已经发到群里，回复里不用再列审批人"}


@tool("decide_approval")
async def _decide_approval(ctx: Ctx, args: dict) -> dict:
    aid = approvals.parse_id(args.get("id"))
    if not aid:  # 没说编号：本群只有一条在等提问人批的就是它
        mine = [a for a, _ in (await approvals.waiting_on()).get(ctx.asker, [])
                if ctx.chat_id in (a["chat_id"], a.get("post_chat"))]
        if args.get("action") == "withdraw":
            mine = await db.fetchall("SELECT * FROM approvals WHERE requester=? AND status='pending' AND "
                                     "(chat_id=? OR post_chat=?)", (ctx.asker, ctx.chat_id, ctx.chat_id))
        if len(mine) != 1:
            return {"error": "要说清是哪条审批（编号，如 A-3）"}
        aid = mine[0]["id"]
    a = await approvals.get(aid)
    if not a or not (ctx.sees(a["chat_id"]) or ctx.sees(a.get("post_chat") or "")):
        return {"error": "没有这条审批，或者它不在你所在的群里"}
    comment = str(args.get("comment") or "")
    if args.get("action") == "withdraw":
        ok, msg = await approvals.cancel(aid, ctx.asker, comment)
    else:
        ok, msg = await approvals.decide(aid, ctx.asker, args.get("action") == "approve", comment)
    return {"ok": ok, "说明": msg, "审批": await approvals.brief(await approvals.get(aid))}


@tool("list_approvals")
async def _list_approvals(ctx: Ctx, args: dict) -> dict:
    scope = args.get("scope") or "this_chat"
    pending_only = (args.get("status") or "pending") == "pending"
    if scope == "waiting_me":
        rows = [a for a, _ in (await approvals.waiting_on()).get(ctx.asker, [])]
    elif scope == "mine":
        rows = await db.fetchall("SELECT * FROM approvals WHERE requester=?" +
                                 (" AND status='pending'" if pending_only else "") + " ORDER BY id DESC LIMIT 20",
                                 (ctx.asker,))
    else:
        rows = await db.fetchall("SELECT * FROM approvals WHERE (chat_id=? OR post_chat=?)" +
                                 (" AND status='pending'" if pending_only else "") + " ORDER BY id DESC LIMIT 20",
                                 (ctx.chat_id, ctx.chat_id))
    rows = [a for a in rows if ctx.sees(a["chat_id"]) or ctx.sees(a.get("post_chat") or "")]
    out = {"approvals": [await approvals.brief(a) for a in rows[:20]]}
    if scope == "this_chat" and ctx.chat_type != "p2p":
        chat = await db.fetchone("SELECT settings FROM chats WHERE chat_id=?", (ctx.chat_id,))
        out["本群审批链"] = approvals.describe_chains(approvals.chains_of(chat)) or ["没设，都由群负责人批"]
    return out


@tool("roles")
async def _roles(ctx: Ctx, args: dict) -> dict:
    if args.get("person"):
        oid = await resolve_person(ctx, args["person"])
        if not oid:
            return {"error": f"没找到「{args['person']}」"}
        mine = await roles.roles_of(oid, ctx.chat_id) if ctx.chat_type != "p2p" else \
            [f"{r}（全厂）" for r in await roles.roles_of(oid, roles.GLOBAL)]
        return {"人": await people.name_of(oid, ctx.chat_id), "角色": mine or ["没有设角色"]}
    if ctx.chat_type == "p2p":
        return {"全厂通用的角色": [f"{r}：{'、'.join([await people.name_of(x) for x in ids])}"
                              for r, ids in (await roles.in_chat(roles.GLOBAL)).items()] or ["没有设"]}
    return {"本群角色": await roles.describe(ctx.chat_id) or ["还没设任何角色。没设负责人时，超时找群主"]}


@tool("set_role")
async def _set_role(ctx: Ctx, args: dict) -> dict:
    glob = args.get("scope") == "global"
    role = roles.clean(str(args.get("role") or ""))
    if not role:
        return {"error": "角色名不能为空"}
    if glob:
        if not people.is_admin(ctx.asker):
            return {"error": "全厂通用的角色只有全局管理员能设"}
    elif ctx.chat_type == "p2p":
        return {"error": "本群的角色要在那个群里 @我 设；全厂通用的说「全厂」"}
    elif not await people.is_manager(ctx.chat_id, ctx.asker):
        return {"error": "只有群主、群负责人或管理员能设角色"}
    oid = await resolve_person(ctx, args.get("person"))
    if not oid:
        return {"error": f"没找到「{args.get('person')}」，可以 @ 他"}
    where = roles.GLOBAL if glob else ctx.chat_id
    who = await people.name_of(oid, ctx.chat_id)
    if args.get("remove"):
        if not glob and oid == ctx.asker and role in roles.MANAGER_ROLES and not people.is_admin(ctx.asker):
            chat = await people.ensure_chat(ctx.chat_id)
            left = [x for x in (await roles.in_chat(ctx.chat_id)).get(role, []) if x != oid]
            if (chat or {}).get("owner_open_id") != oid and not await roles.would_keep_manager(ctx.chat_id, oid, {role: left}):
                return {"error": "去掉以后你就管不了这个群了，请让群主或管理员来改"}
        ok = await roles.unassign(where, role, oid)
        return {"ok": ok, "说明": f"已去掉{who}的{role}" if ok else f"{who}本来就不是{'全厂' if glob else '本群'}的{role}"}
    ok = await roles.assign(where, role, oid, ctx.asker)
    note = "" if role in roles.BUILTIN else f"（「{role}」是自定义角色）"
    return {"ok": True, "说明": (f"{who}现在是{'全厂' if glob else '本群'}的{role}" if ok else f"{who}已经是{role}了") + note}


@tool("set_delegation")
async def _set_delegation(ctx: Ctx, args: dict) -> dict:
    who = await resolve_person(ctx, args.get("person") or "我")
    if not who:
        return {"error": f"没找到「{args.get('person')}」"}
    to = await resolve_person(ctx, args.get("to"))
    if not to:
        return {"error": f"没找到代理人「{args.get('to')}」，可以 @ 他"}
    start = leave_time(args.get("start")) if args.get("start") else tu.now()
    end = leave_time(args.get("end"), end=True)
    if not start or not end:
        return {"error": "起止时间没说清：要 YYYY-MM-DD 或 YYYY-MM-DD HH:MM；没说到哪天就问提问人"}
    scope = args.get("scope") or ("all" if who == ctx.asker else "chat")
    if ctx.chat_type == "p2p":
        scope = "all"  # 私聊里只能设所有群的
    where = delegations.GLOBAL if scope == "all" else ctx.chat_id
    err = await delegations.check_permission(ctx.asker, who, where)
    if err and scope == "all" and who != ctx.asker and ctx.chat_type != "p2p" \
            and not await delegations.check_permission(ctx.asker, who, ctx.chat_id):
        where, err = ctx.chat_id, ""  # 群负责人给别人设：只管本群
    if err:
        return {"error": err}
    d, msg = await delegations.create(who, to, start, end, where, ctx.asker,
                                      created_in="" if ctx.chat_type == "p2p" else ctx.chat_id,
                                      reason=str(args.get("reason") or ""))
    if not d:
        return {"error": msg}
    told = "已私信代理人说明交接了哪些事" if ctx.chat_type == "p2p" else "已在群里 @ 代理人说明交接了哪些事"
    return {"ok": True, "说明": f"{msg}。{told}，回复里简单确认就好，不用再列单子"}


@tool("cancel_delegation")
async def _cancel_delegation(ctx: Ctx, args: dict) -> dict:
    who = await resolve_person(ctx, args.get("person") or "我")
    if not who:
        return {"error": f"没找到「{args.get('person')}」"}
    rows = await delegations.in_effect(None if ctx.chat_type == "p2p" else ctx.chat_id)
    rows = [d for d in rows if d["open_id"] == who]
    if not rows:
        return {"error": f"{await people.name_of(who, ctx.chat_id)}现在没有代理"}
    done, refused = [], []
    for d in rows:
        if await delegations.can_cancel(ctx.asker, d):
            if await delegations.cancel(d, ctx.asker):
                done.append(await delegations.describe(d, ctx.chat_id))
        else:
            refused.append(await delegations.describe(d, ctx.chat_id))
    out = {"ok": bool(done), "已取消": done}
    if refused:
        out["没权限取消"] = refused
        out["说明"] = "本人、设的人或群负责人才能取消"
    return out


@tool("list_delegations")
async def _list_delegations(ctx: Ctx, args: dict) -> dict:
    if (args.get("scope") or "this_chat") == "mine" or ctx.chat_type == "p2p":
        rows = await delegations.in_effect(open_id=ctx.asker)
    else:
        rows = await delegations.in_effect(ctx.chat_id)
        here = {r["open_id"] for r in await people.members(ctx.chat_id)}
        rows = [d for d in rows if d["chat_id"] == ctx.chat_id or d["open_id"] in here or d["delegate"] in here]
    return {"代理": [await delegations.describe(d, ctx.chat_id) for d in rows[:20]] or ["没有人请假"]}


@tool("open_bitable")
async def _open_bitable(ctx: Ctx, args: dict) -> dict:
    if not get_settings().admin_open_ids:
        return {"error": "还没配置全局管理员。先用「我的ID」查到 open_id，写进 ADMIN_OPEN_IDS 后重启"}
    if not people.is_admin(ctx.asker):
        return {"error": "多维表汇总了所有群的工单和经验，只有全局管理员能开通和查看"}
    info = await bitable.ensure(f"{get_settings().bot_name} · 工单与经验库")
    try:
        await feishu.grant(info["app_token"], "bitable", ctx.asker, "full_access")
    except channels.ChannelError as e:
        return {"ok": True, "链接": info.get("url"), "说明": f"表已建好，但给你开权限失败：{e}"}
    return {"ok": True, "链接": info.get("url"), "权限": "可管理",
            "说明": "工单表里的状态、负责人、截止时间可以直接改，几分钟内同步回群里；其他列和其他表改了不会同步回来"}


@tool("link_account")
async def _link_account(ctx: Ctx, args: dict) -> dict:
    code = re.sub(r"\D", "", str(args.get("code") or ""))
    if code:
        ok, msg = await identity.redeem(code, ctx.asker)
        return {"ok": ok, "说明": msg}
    sent = await send_bind_code(ctx)
    return {"ok": bool(sent), "说明": sent or "私信发不出去：请他直接私聊我说「绑定账号」",
            "注意": "回复里不要写绑定码"}


@tool("whoami")
async def _whoami(ctx: Ctx, args: dict) -> dict:
    others = [f"{a['label']}（{a['how'] or '同一个人'}）" for a in await identity.accounts(ctx.asker)
              if a["user_id"] != ctx.asker]
    return {"open_id": ctx.asker, "本群 chat_id": ctx.chat_id, "全局管理员": people.is_admin(ctx.asker),
            "打通的其他平台账号": others or "没有（在另一个平台对我说「绑定账号」可以打通）",
            "本群管理权限": await people.is_manager(ctx.chat_id, ctx.asker) if ctx.chat_type != "p2p" else False,
            "本群角色": await roles.roles_of(ctx.asker, ctx.chat_id) if ctx.chat_type != "p2p" else []}
