"""每 30 秒一轮：到期前提醒、到期提醒、超时找群负责人；到点发群日报；每天备份数据库；代理到点开始、到期结束；
岗位助手的巡检和每天一句话小结（patrol.py）。
提醒要 @ 的人在请假时改 @ 代理人（「@李明（代 孙浩）」，见 delegations.py）。

分两条循环各跑各的：提醒、日报这些不调模型的一条；每天备份和交班摘要、组织体检、风险监控（要调模型，一轮可能要
几分钟）的一条，岗位助手巡检要用当天监控的结果，跟在监控后面。以前串在一轮里，模型慢、备份大的时候到期提醒跟着晚。
拆成多进程时只有当上 worker 主的进程跑（cluster.lead），每轮跑完把时刻记进库（kv worker_beat），别的进程据此看轮询卡没卡住。

remind_state：0 还没提醒；1 发过到期前提醒；2 发过到期提醒；3 已找群负责人；4 已提醒提出人验收。
改截止时间、退回重做会清零。
"""

import asyncio
import logging
import time

from . import (approvals, backup, cards, channels, cluster, datasources, db, delegations, digest, handover, jobs, logsetup,
               patrol, people, report, review, tickets, usage)
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

INTERVAL = 30
ACCEPT_REMIND_AFTER = 4 * 3600  # 处理完多久没人验收就提醒提出人
HEARTBEAT = 0.0  # 提醒这条循环最近一轮跑完的时刻（time.monotonic）；/healthz 用它判断轮询是不是卡住了，0 表示没在跑
SLOW_BEAT = 0.0  # 调模型那条循环最近一轮跑完的时刻（只在 /healthz 里显示）
BEAT_KEY = "worker_beat"  # 库里记的提醒循环最近一轮跑完的时刻（time.time()），拆成多进程时别的进程看


async def loop() -> None:
    """两条循环一起跑，直到被取消（退出时由 stop 等这一轮跑完再取消）。"""
    global HEARTBEAT
    HEARTBEAT = time.monotonic()
    async with asyncio.TaskGroup() as tg:
        tg.create_task(_every("quick"))
        tg.create_task(_every("slow"))


async def _every(group: str) -> None:
    global HEARTBEAT, SLOW_BEAT
    while True:
        try:
            await run_steps(group)
        except Exception:
            log.exception("定时轮询出错")
        if group == "quick":
            HEARTBEAT = time.monotonic()
            if cluster.shared():
                try:
                    await db.kv_set(BEAT_KEY, time.time())
                except Exception:  # noqa: BLE001  库暂时连不上：下一轮再记
                    log.warning("记轮询心跳失败", exc_info=True)
        else:
            SLOW_BEAT = time.monotonic()
        await asyncio.sleep(INTERVAL)


_locks = {"quick": asyncio.Lock(), "slow": asyncio.Lock()}


async def stop(task: asyncio.Task | None, grace: float) -> None:
    """退出时：正在跑的这一轮等它跑完（最多 grace 秒，免得提醒发到一半、状态记了一半），再停掉轮询。"""
    if task is None:
        return
    deadline = time.monotonic() + max(0.0, grace)
    got = []
    for name, lock in _locks.items():
        try:
            await asyncio.wait_for(lock.acquire(), max(0.0, deadline - time.monotonic()))
            got.append(lock)
        except asyncio.TimeoutError:
            log.warning("退出时定时轮询（%s）%s 秒还没跑完这一轮，直接停掉", "提醒" if name == "quick" else "调模型的", grace)
    task.cancel()  # 拿着锁取消：它要么在等下一轮，要么在等锁，不会再开始新的一轮
    for lock in got:
        lock.release()
    try:
        await task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001  退出时不管它怎么结束的
        pass


async def last_beat() -> float | None:
    """提醒循环最近一轮跑完离现在几秒：这个进程在跑就看内存；拆成多进程时看库里 worker 主记的（没记过返回 None）。"""
    if HEARTBEAT and cluster.holds("worker"):
        return time.monotonic() - HEARTBEAT
    if not cluster.shared():
        return time.monotonic() - HEARTBEAT if HEARTBEAT else None
    at = await db.kv_get(BEAT_KEY, 0)
    return max(0.0, time.time() - float(at)) if isinstance(at, (int, float)) and at else None


def _steps(group: str) -> tuple:
    if group == "slow":
        # 每天备份（库大时 pg_dump 要十几分钟，不能拖住提醒），要调模型的（交班摘要、组织体检、风险监控），
        # 和岗位助手的巡检、每天小结（放在风险监控后面：当天监控查出的事能写进小结）
        return backup.due, handover.due, digest.managers_due, datasources.run_watches, patrol.due
    # 提醒、日报这些不调模型、几秒就跑完的
    return (delegations.due,  # 代理到点开始、到期结束，放在提醒前面：提醒按最新的代理找人
            reminders, approvals.remind_due, expire_drafts, recover_archives, digest.personal_due,
            daily_reports, weekly_reports, review.due, cleanup)


async def run_steps(group: str) -> None:
    async with _locks[group]:  # 定时轮询和演示模式的「快进」可能同时触发，排队跑，免得重复提醒
        rid = logsetup.new_id("w")  # 每一轮一个请求号
        # 每一步单独接住异常：某个群的坏设置让一步一直出错，别的步骤（日报、私信、巡检、清理）照常跑
        for step in _steps(group):
            # 每一步重新进一次：前一步里记事件带上的工单号（log_event）不会串到后面几步的日志里
            with logsetup.scope(req=rid):
                try:
                    await step()
                except Exception:
                    log.exception("定时轮询的 %s.%s 出错", step.__module__.rsplit(".", 1)[-1], step.__name__)


async def tick() -> None:
    """两组都跑一轮（演示模式的「快进」用）。"""
    await run_steps("quick")
    await run_steps("slow")


def _escalate_after(priority: str | None) -> int:
    """超时多久找群负责人：高优先级四分之一（至少 15 分钟），低优先级四倍。"""
    s = get_settings()
    factor = {"高": 0.25, "低": 4.0}.get(priority or "中", 1.0)
    return max(15 * 60, int(s.escalate_after_minutes * 60 * factor)) if factor < 1 else int(s.escalate_after_minutes * 60 * factor)


async def reminders() -> None:
    # 只取这一轮可能要提醒的：快到期（到期前提醒的窗口内）还没提醒过的，或者已经到期、可能该找群负责人的。
    # 截止还早、到期提醒发过而还没到找人时间的不取（以前每轮把处理中的单逐张读一遍）
    now = tu.now()
    before = get_settings().remind_before_minutes * 60
    soonest = min(_escalate_after(p) for p in ("高", "中", "低"))
    rows = await db.fetchall("SELECT id FROM tickets WHERE status='open' AND due_at IS NOT NULL AND remind_state<3 "
                             "AND ((remind_state<2 AND due_at<=?) OR due_at<=?)", (now + before, now - soonest))
    for r in rows:
        try:
            with logsetup.scope(ticket=r["id"]):
                await _remind_one(r["id"])
        except Exception:
            log.exception("#%s 提醒出错", r["id"])
    rows = await db.fetchall("SELECT id FROM tickets WHERE status='resolved' AND remind_state<4 AND resolved_at<?",
                             (tu.now() - ACCEPT_REMIND_AFTER,))
    for r in rows:
        try:
            with logsetup.scope(ticket=r["id"]):
                await _remind_accept(r["id"])
        except Exception:
            log.exception("#%s 验收提醒出错", r["id"])
    # 会议待办还没确认时只在汇总卡上，不补发单张卡片；两分钟内刚建、刚确认的单可能正在发卡片，不补，免得发出两张
    rows = await db.fetchall("SELECT id FROM tickets WHERE status IN ('draft','open','resolved') AND card_message_id='' "
                             "AND card_attempts<5 AND created_at>? AND updated_at<? "
                             "AND NOT (status='draft' AND id IN (SELECT ticket_id FROM meeting_items))",
                             (tu.now() - 86400, tu.now() - 120))
    for r in rows:
        t = await tickets.get(r["id"])
        if t and not t["card_message_id"]:
            with logsetup.scope(ticket=t["id"]):
                await tickets.post_card(t)  # 当时没发出去的卡片，补发；连续 5 次失败就不再试


async def _remind_one(tid: int) -> None:
    s = get_settings()
    t = await tickets.get(tid)  # 每张单现读，免得用到这一轮开头的旧数据
    if not t or t["status"] != "open" or not t["due_at"] or t["remind_state"] >= 3:
        return
    now = tu.now()
    due, state = t["due_at"], t["remind_state"]
    before = s.remind_before_minutes * 60
    escalate = _escalate_after(t.get("priority"))
    if now >= due + escalate:
        new_state = 3
    elif state < 2 and now >= due:
        new_state = 2
    elif state < 1 and due - before <= now < due and due - (t.get("confirmed_at") or t["created_at"]) > before:
        new_state = 1
    else:
        return
    # 先占住这一步：期间有人延后或处理完了，这里就不会生效
    await db.execute("UPDATE tickets SET remind_state=? WHERE id=? AND status='open' AND due_at=? AND remind_state=?",
                     (new_state, tid, due, state))
    t = await tickets.get(tid)
    if not t or t["remind_state"] != new_state or t["due_at"] != due or t["status"] != "open":
        return
    # 到期前、到期提醒负责人和协办人一起 @（请假的改 @ 代理人）；责任仍在负责人，超时找人时写的还是负责人
    who = await delegations.mentions([t["assignee_open_id"], *tickets.collaborators_of(t)], t["chat_id"])
    if not t["assignee_open_id"]:
        who = "（还没定负责人）" + (f" {who}" if who else "")
    if new_state == 3:
        targets = await people.escalation_targets(t["chat_id"], route=False)
        mention = await delegations.mentions(targets, t["chat_id"]) or "大家"
        owner = await people.name_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else "未定"
        stand_in = await delegations.delegate_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else ""
        if stand_in:
            owner += f"（请假，{await people.name_of(stand_in, t['chat_id'])}代理）"
        collab = "、".join([await people.name_of(x, t["chat_id"]) for x in tickets.collaborators_of(t)])
        await tickets.say(t, f"{mention} #{tid}「{t['title']}」已超时 {tu.duration(now - due)}，"
                             f"负责人 {owner}{f'（协办 {collab}）' if collab else ''}，截止 {tu.fmt(due)}。"
                             f"请看一下要不要换人或调整时间。", origin=True)
    elif new_state == 2:
        await tickets.say(t, f"{who} #{tid}「{t['title']}」到期了（{tu.fmt(due)}）。处理完在单子上点「处理完了」，"
                             f"要延后点「延后」或在群里说一声。")
    else:
        hint = await _estimate_hint(t, due - now)
        await tickets.say(t, f"{who} #{tid}「{t['title']}」还有 {tu.duration(due - now)}到期（{tu.fmt(due)}）。{hint}")
    await tickets.log_event(tid, "bot", "remind", {"state": new_state})  # 看板统计「替你催了几次」
    if new_state >= 2:
        await tickets.refresh(t)  # 卡片上的截止时间标红（用现读的数据）


async def _estimate_hint(t: dict, left: int) -> str:
    """按以往同类问题（同设备，没有就同件号、同类别）的处理用时中位数，看现在的进度会不会来不及。"""
    median = await report.typical_span(t)
    if median is None:
        return ""
    elapsed = tu.now() - (t.get("confirmed_at") or t["created_at"])
    if median - elapsed > left:
        return (f"以往同类问题处理一般要 {tu.duration(median)}，按现在的进度可能来不及，"
                f"需要的话早点调整截止时间或者找人帮忙。")
    return f"以往同类问题处理一般要 {tu.duration(median)}。"


async def _remind_accept(tid: int) -> None:
    """处理完了但一直没人验收：提醒提出人一次（要会签的单提醒还没签字的人）。"""
    t = await tickets.get(tid)
    if not t or t["status"] != "resolved" or t["remind_state"] >= 4:
        return
    await db.execute("UPDATE tickets SET remind_state=4 WHERE id=? AND status='resolved'", (tid,))
    from . import signoff
    if signoff.pending(t):  # 要会签的单：提醒还没签的人
        await tickets.say(t, await signoff.remind_text(t))
        return
    ask = await tickets.acceptors(t)  # 提出人；没有提出人的单找验收人
    target = await delegations.mentions(ask, t["chat_id"]) if ask else "提出人"
    await tickets.say(t, f"{target} #{tid}「{t['title']}」处理完 {tu.duration(tu.now() - (t['resolved_at'] or tu.now()))}了，"
                         f"还在等你验收。没问题就在单子上点「验收通过」，或者在群里说一声。")


async def daily_reports() -> None:
    s = get_settings()
    now = tu.now()
    today = tu.day_start()
    chats = await db.fetchall("SELECT * FROM chats WHERE last_report_day<?", (today,))
    for chat in chats:
        cs = people.settings_of(chat)
        if cs.get("shifts") and not cs.get("report_time"):
            continue  # 设了班次的群发交接班摘要，不再发日报
        if not people.is_active(chat):
            continue  # 暂停的群不发
        rt = cs.get("report_time") or s.daily_report_time
        if tu.window(rt, now) is None:  # 错过一小时就不补发
            continue
        await db.execute("UPDATE chats SET last_report_day=? WHERE chat_id=?", (today, chat["chat_id"]))
        text, has = await report.build(chat["chat_id"])
        if not has:
            continue
        title = f"{tu.local().strftime('%m月%d日')} 日报 · {chat.get('name') or ''}".strip(" ·")
        try:
            await channels.send_card(chat["chat_id"], cards.plain_card(text, title, "indigo"))
        except channels.ChannelError as e:
            log.warning("群 %s 日报发送失败：%s", chat["chat_id"], e)


async def weekly_reports() -> None:
    """每周一发上周统计。"""
    s = get_settings()
    if tu.local().weekday() != 0 or tu.window(s.weekly_report_time) is None:
        return
    today = tu.day_start()
    for chat in await db.fetchall("SELECT * FROM chats WHERE last_weekly_day<?", (today,)):
        await db.execute("UPDATE chats SET last_weekly_day=? WHERE chat_id=?", (today, chat["chat_id"]))
        if people.settings_of(chat).get("report_time") == "off" or not people.is_active(chat):
            continue
        text, has = await report.build_stats(chat["chat_id"], 7)
        if not has:
            continue
        try:
            await channels.send_card(chat["chat_id"], cards.plain_card(text, f"上周回顾 · {chat.get('name') or ''}".strip(" ·"),
                                                                     "purple"))
        except channels.ChannelError as e:
            log.warning("群 %s 周报发送失败：%s", chat["chat_id"], e)


async def cleanup() -> None:
    """每天一次：删掉超过保留期的群消息原文和模型调用明细。工单、经验、操作记录不动。"""
    today = tu.day_start()
    if not await db.once("cleanup_day", today):
        return
    await usage.cleanup()
    days = get_settings().message_retention_days
    if days <= 0:
        return
    cutoff = tu.now() - days * 86400
    await db.execute("DELETE FROM messages WHERE created_at<? AND processed=1", (cutoff,))
    # 钉钉、企业微信的消息对应关系：卡片留着（工单卡片过很久还要更新），其余跟群消息一样到期删
    await db.execute("DELETE FROM channel_messages WHERE created_at<? AND kind!='card'", (cutoff,))
    await db.execute("DELETE FROM minutes_seen WHERE created_at<?", (cutoff,))


async def recover_archives() -> None:
    """结案后整理经验是后台任务（要调模型），进程中途重启就丢了：结案 5 分钟后还没有经验记录的（3 天内），补整理一次。
    每张只补一次，再失败就算了（处理结果还在工单里）。"""
    now = tu.now()
    rows = await db.fetchall("SELECT id FROM tickets t WHERE status='closed' AND closed_at>? AND closed_at<? "
                             "AND NOT EXISTS (SELECT 1 FROM experiences e WHERE e.ticket_id=t.id) "
                             # 补过一次的不再取：以前补过还失败的一直占着前 20 张，后面结案的轮不到
                             "AND NOT EXISTS (SELECT 1 FROM kv WHERE kv.key='archive_retry:' || CAST(t.id AS TEXT)) "
                             "ORDER BY id LIMIT 20",
                             (now - 3 * 86400, now - 300))
    for r in rows:
        if await db.claim(f"archive_retry:{r['id']}"):
            with logsetup.scope(ticket=r["id"]):
                log.info("#%s 结案后没整理进经验库（可能中途重启过），补整理", r["id"])
                jobs.later("archive", r["id"], r["id"], name=f"archive_{r['id']}")


EXPIRED_REASON = "没人确认，自动收起"


async def expire_drafts() -> None:
    """待确认的草稿放太久没人管：自动收起，免得群里挂着一堆没人认的卡片。识别准确率里单独算「过期」。"""
    ttl = get_settings().draft_ttl_hours * 3600
    rows = await db.fetchall("SELECT id FROM tickets WHERE status='draft' AND created_at<?", (tu.now() - ttl,))
    for r in rows:
        try:
            with logsetup.scope(ticket=r["id"]):
                await tickets.drop(r["id"], "bot", EXPIRED_REASON)
        except Exception:
            log.exception("#%s 收起过期草稿出错", r["id"])
