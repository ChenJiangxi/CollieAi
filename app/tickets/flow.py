"""状态流转：确认、不建、处理完、验收（或会签）、结案、退回。都带状态条件，没改到返回 RACE。"""

import logging

from .. import (agents, bg, cards, channels, db, delegations, identity, jobs, knowledge, learning, links, people,
                roles, signoff, warroom)
from .. import timeutil as tu
from .core import (RACE, SYSTEM_ACTORS, say, actor_name, at_collaborators, collaborators_of, get, log_event, person,
                   post_card, refresh)
from .assign import _bring_team, _collab_clause, _proxy_clause
from .edit import add_note

log = logging.getLogger(__package__)


async def confirm(tid: int, actor: str, announce: bool = True) -> tuple[bool, str]:
    """announce=False（会议待办「全部确认建单」）：不逐张说「交给你了」，由调用方汇总成一句；
    这时返回的第二项是拉人进群的说明（没有就是空字符串）。"""
    t = await get(tid)
    if not t:
        return False, "找不到这张单"
    if t["status"] != "draft":
        return False, f"这张单已经是「{cards.status_label(t)}」了"
    now = tu.now()
    # 带上状态条件：两个人同时点、群聊识别和按钮同时到，只有一个算数（下面的「交给你了」只说一遍）
    if not await db.update("UPDATE tickets SET status='open', confirmed_at=?, updated_at=?, "
                           "reporter_open_id=CASE WHEN reporter_open_id='' THEN ? ELSE reporter_open_id END "
                           "WHERE id=? AND status='draft'", (now, now, person(actor), tid)):
        return False, RACE
    await log_event(tid, actor, "confirm")
    t = await get(tid)
    if not t.get("card_message_id"):  # 会议待办没发过单张卡片，确认时发，回在会议汇总卡下面
        from .. import minutes
        await post_card(t, await minutes.card_message_of(tid))
        t = await get(tid)
    await refresh(t)
    if t.get("category") != "改进":
        bg.spawn(learning.check_recurrence(t), f"recur_{tid}")
    hint = ""
    if t.get("due_at") and announce:
        from ..worker import _estimate_hint  # 按以往同类问题的用时，看会不会来不及
        hint = await _estimate_hint(t, t["due_at"] - tu.now())
    pulled = await _bring_team(t, actor)  # 待确认时定的负责人、协办人可能不在群里
    proxy = await _proxy_clause(t, [t.get("assignee_open_id") or ""], actor)  # 负责人请假：同时 @ 代理人
    cproxy = await _proxy_clause(t, collaborators_of(t), actor, "协办人")  # 请假的协办人也一样
    if not announce and (proxy or cproxy):
        pulled = "；".join(x for x in (pulled, proxy.strip("（）"), cproxy.strip("（）")) if x)
    if t.get("assignee_open_id"):
        if announce:
            await say(t, f"{channels.at(t['assignee_open_id'])} #{tid}「{t['title']}」交给你了{proxy}{_collab_clause(t)}"
                          f"{cproxy}，截止 {tu.fmt(t.get('due_at'))}。{hint}" + (f"{pulled}。" if pulled else ""))
    elif announce:
        collab = f"{at_collaborators(t)} 已在协办{cproxy}；" if collaborators_of(t) else ""
        await say(t, f"#{tid} 已建单，{collab}还没定负责人。谁接手在群里说一声，我来改。" + (f"{pulled}。" if pulled else ""))
    bg.spawn(warroom.maybe_auto(tid), f"war_room_{tid}")  # 停线、高优先级设备单：按群设置拉抢修群
    from .. import consult
    bg.spawn(consult.maybe_auto(tid), f"consult_auto_{tid}")  # 跨领域的高优先级单：按群设置自动会商
    return True, "已建单" if announce else pulled


async def drop(tid: int, actor: str, reason: str = "") -> tuple[bool, str]:
    t = await get(tid)
    if not t or t["status"] not in ("draft", "open"):
        return False, "这张单不能撤了"
    if actor == "bot" and t["status"] != "draft":  # 系统只收起没人确认的草稿；已经确认的单（可能刚被人点了确认）不动
        return False, "已经确认的单不自动撤"
    # 多维表只给管理员开权限，能在表里改的人按管理员算
    if t["status"] == "open" and actor not in SYSTEM_ACTORS \
            and not identity.among(actor, (t["reporter_open_id"], t["assignee_open_id"])) \
            and not await people.is_manager(t["chat_id"], actor):
        return False, "已建的单只有提出人、负责人或群负责人能撤"
    if not await db.update("UPDATE tickets SET status='dropped', updated_at=? WHERE id=? AND status=?",
                           (tu.now(), tid, t["status"])):
        return False, RACE
    await log_event(tid, actor, "drop", {"reason": reason})
    await _after_end(await get(tid), "工单已撤单")
    if actor == "bot" and reason:
        footer = reason  # 比如「没人确认，自动收起」
    else:
        footer = f"{await actor_name(actor, t['chat_id'])} 标记为不建单" + (f"：{reason}" if reason else "")
    t = await get(tid)
    await refresh(t, footer)
    if t.get("war_room"):
        bg.spawn(warroom.wrap_up(t), f"war_room_done_{tid}")
    return True, "已标记不建单"


async def resolve(tid: int, actor: str, result: str = "", cause: str = "", close: bool = False) -> tuple[bool, str]:
    """处理完了。命中本群会签规则的进入会签（signoff.py），谁说的都一样；
    否则提出人自己说的或没有提出人，直接结案；再否则等提出人验收。
    close=True：调用方有验收权限（多维表里直接改成已结案），处理完直接结案，不再请提出人验收（要会签的单除外）。"""
    t = await get(tid)
    if not t:
        return False, "找不到这张单"
    if t["status"] == "resolved":  # 补处理结果
        if (result and result != t.get("result")) or (cause and cause != t.get("cause")):
            await db.execute("UPDATE tickets SET result=CASE WHEN ?!='' THEN ? ELSE result END, "
                             "cause=CASE WHEN ?!='' THEN ? ELSE cause END, updated_at=? WHERE id=?",
                             (result, result, cause, cause, tu.now(), tid))
            await log_event(tid, actor, "result", {"result": result, "cause": cause})
            await refresh(await get(tid))
            return True, "已补上处理结果"
        return False, "已经在等验收了"
    if t["status"] not in ("draft", "open"):
        return False, f"这张单已经是「{cards.status_label(t)}」了"
    now = tu.now()
    n = await db.update("UPDATE tickets SET status='resolved', resolved_at=?, remind_state=0, "
                     "confirmed_at=COALESCE(confirmed_at, ?), "
                     "result=CASE WHEN ?!='' THEN ? ELSE result END, cause=CASE WHEN ?!='' THEN ? ELSE cause END, "
                     "assignee_open_id=CASE WHEN assignee_open_id='' AND ?!='' THEN ? ELSE assignee_open_id END, "
                     "updated_at=? WHERE id=? AND status=?",
                     (now, now, result, result, cause, cause, person(actor), person(actor), now, tid, t["status"]))
    if not n:  # 同时有人点了处理完（或撤了单）：会签、请验收只发一次
        return False, RACE
    await log_event(tid, actor, "resolve", {"result": result, "cause": cause})
    t = await get(tid)
    if await signoff.start(t, actor):  # 要会签：通知签字的人，不请提出人验收
        if close:  # 多维表里直接改成已结案：会签绕不过去，同步备注里写明
            return False, f"这张单要会签（{'、'.join(signoff.pending(await get(tid)))}），已改成待会签，签完才结案"
        return True, "已标记处理完，等会签"
    reporter = person(t.get("reporter_open_id") or "")
    ask = await acceptors(t)
    if close or not ask or identity.same(reporter, actor) or (not reporter and await _can_accept(t, actor)):
        return await _close(t, actor)
    await refresh(t)
    ask_result = "" if t.get("result") else "\n处理人顺手在这条下面说一句怎么处理的、原因是什么，我记进经验库。"
    await say(t, f"{await delegations.mentions(ask, t['chat_id'])} #{tid}「{t['title']}」说已处理完" +
              (f"：{t['result'].rstrip('。.；; ')}" if t.get("result") else "") + "。请在单子上点「验收通过」或「退回重做」。" + ask_result)
    return True, "已标记处理完，等验收"


async def acceptors(t: dict) -> list[str]:
    """等谁验收：提出人；没有提出人的单（设备告警派的）找本群的验收人（本群没设用全厂的），都没有返回空（处理完直接结案）。
    请验收、验收提醒、早间私信、看板协作页都按它找人。"""
    reporter = t.get("reporter_open_id") or ""
    if reporter and reporter not in SYSTEM_ACTORS:
        return [reporter]
    return await roles.holders(t["chat_id"], "验收人")


async def _can_accept(t: dict, actor: str) -> bool:
    """提出人、本群验收人、群负责人；他们请假时，代理人在代理期内也能验收。"""
    if actor == "bitable" or identity.same(actor, t.get("reporter_open_id") or ""):  # 多维表只给管理员开权限
        return True
    for who in [actor, *await delegations.principals(actor, t["chat_id"])]:
        if identity.same(who, t.get("reporter_open_id") or "") or await roles.has(t["chat_id"], who, "验收人") \
                or await people.is_manager(t["chat_id"], who):
            return True
    return False


async def accept(tid: int, actor: str, comment: str = "") -> tuple[bool, str]:
    """验收通过。待会签的单这里就是签字（签掉说话人能签的角色），comment 是签字意见。"""
    t = await get(tid)
    if not t or t["status"] != "resolved":
        return False, "这张单不在待验收"
    if signoff.pending(t):
        if actor in SYSTEM_ACTORS:
            return False, f"这张单要会签（还差 {'、'.join(signoff.pending(t))}），请他们在群里签字"
        return await signoff.sign(tid, actor, comment=comment)
    if not await _can_accept(t, actor):
        return False, "只有提出人、本群验收人或群负责人能验收"
    return await _close(t, actor)


async def _close(t: dict, actor: str) -> tuple[bool, str]:
    now = tu.now()
    # 结案都从待验收走过来（处理完直接结案的也先标了待验收）：带状态条件，连点、两个人同时验收只结一次、只整理一条经验
    if not await db.update("UPDATE tickets SET status='closed', closed_at=?, resolved_at=COALESCE(resolved_at, ?), "
                           "updated_at=? WHERE id=? AND status='resolved'", (now, now, now, t["id"])):
        return False, RACE
    await log_event(t["id"], actor, "close")
    t = await get(t["id"])
    await _after_end(t, "工单已结案")
    await refresh(t, "正在把处理过程整理进经验库……")
    bg.spawn(links.announce_closed(t), f"links_closed_{t['id']}")
    jobs.later("archive", t["id"], t["id"], name=f"archive_{t['id']}")  # 整理经验要调模型，不挡着按钮回应
    return True, "已结案"


async def _after_end(t: dict, why: str) -> None:
    """结案、撤单以后：等着的延期审批撤掉，会议待办写进的日程删掉。"""
    from .. import approvals, minutes
    try:
        await approvals.drop_for_ticket(t, why)
    except Exception:
        log.exception("#%s 撤延期审批出错", t["id"])
    bg.spawn(minutes.calendar_follow(t["id"]), f"calendar_{t['id']}")


def _archived(e: dict) -> str:
    who = agents.name_of(e.get("agent") or "")  # 知识署名：跟这张单的助手整理的
    return (f"{who + '已把' if who else ''}处理过程{'整理' if who else '已存'}进经验库 E-{e['id']}，"
            f"用时 {tu.duration(e.get('duration_seconds'))}")


async def _archive(tid: int) -> None:
    t = await get(tid)
    if not t:
        return
    done = await db.fetchone("SELECT * FROM experiences WHERE ticket_id=? ORDER BY id LIMIT 1", (tid,))
    if done:  # 已经整理过（任务队列里做到一半被中断、又重做的那一次）：只把卡片补上，不再存一条
        await refresh(t, _archived(done))
        return
    footer = "经验整理失败，处理结果仍保留在工单里"
    e = None
    try:
        e = await knowledge.archive(t)
        if e:
            footer = _archived(e)
    except Exception:
        log.exception("#%s 存经验失败", tid)
    learning.after_archive(t, e)  # 采纳反馈、是否该起草标准做法
    t = await get(tid)
    await refresh(t, footer)
    if t.get("war_room"):  # 抢修群：发处理小结（带上经验编号），群名标「已结案」
        try:
            await warroom.wrap_up(t, e["id"] if e else None)
        except Exception:
            log.exception("#%s 抢修群收尾出错", tid)


async def reject(tid: int, actor: str, reason: str = "") -> tuple[bool, str]:
    """退回重做。待会签的单这里就是「不同意」（会签里的角色才能点）；多维表按管理员算，直接退回，会签作废。"""
    t = await get(tid)
    if not t or t["status"] != "resolved":
        return False, "这张单不在待验收"
    if signoff.pending(t) and actor != "bitable":
        return await signoff.refuse(tid, actor, reason)
    if not await _can_accept(t, actor):
        return False, "只有提出人、本群验收人或群负责人能退回"
    if not await db.update("UPDATE tickets SET status='open', resolved_at=NULL, remind_state=0, signoff='', updated_at=? "
                           "WHERE id=? AND status='resolved' AND signoff=?", (tu.now(), tid, t.get("signoff") or "")):
        return False, RACE
    await log_event(tid, actor, "reject", {"reason": reason})
    name = await actor_name(actor, t["chat_id"])
    await add_note(tid, f"{name} 退回" + (f"：{reason}" if reason else ""), actor)
    t = await get(tid)
    if t.get("assignee_open_id") or collaborators_of(t):  # 请假的改 @ 代理人
        await say(t, await delegations.mentions([t.get("assignee_open_id") or "", *collaborators_of(t)], t["chat_id"]) +
                  f" #{tid} 验收没通过，请继续处理。")
    return True, "已退回"
