"""每 30 秒一轮：到期前提醒、到期提醒、超时找群负责人；到点发群日报。

remind_state：0 还没提醒；1 发过到期前提醒；2 发过到期提醒；3 已找群负责人；4 已提醒提出人验收。
改截止时间、退回重做会清零。
"""

import asyncio
import logging

from . import cards, db, feishu, people, report, tickets
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

INTERVAL = 30
ACCEPT_REMIND_AFTER = 4 * 3600  # 处理完多久没人验收就提醒提出人


async def loop() -> None:
    while True:
        try:
            await tick()
        except Exception:
            log.exception("提醒轮询出错")
        await asyncio.sleep(INTERVAL)


async def tick() -> None:
    await reminders()
    await daily_reports()
    await weekly_reports()
    await cleanup()


async def _reply(t: dict, text: str) -> None:
    try:
        if t.get("card_message_id"):
            await feishu.reply_text(t["card_message_id"], text)
        else:
            await feishu.send_text(t["chat_id"], text)
    except feishu.FeishuError as e:
        log.warning("#%s 提醒发送失败：%s", t["id"], e)


async def reminders() -> None:
    rows = await db.fetchall("SELECT id FROM tickets WHERE status='open' AND due_at IS NOT NULL AND remind_state<3")
    for r in rows:
        try:
            await _remind_one(r["id"])
        except Exception:
            log.exception("#%s 提醒出错", r["id"])
    rows = await db.fetchall("SELECT id FROM tickets WHERE status='resolved' AND remind_state<4 AND resolved_at<?",
                             (tu.now() - ACCEPT_REMIND_AFTER,))
    for r in rows:
        try:
            await _remind_accept(r["id"])
        except Exception:
            log.exception("#%s 验收提醒出错", r["id"])
    rows = await db.fetchall("SELECT id FROM tickets WHERE status IN ('draft','open','resolved') AND card_message_id='' "
                             "AND card_attempts<5 AND created_at>?", (tu.now() - 86400,))
    for r in rows:
        t = await tickets.get(r["id"])
        if t and not t["card_message_id"]:
            await tickets.post_card(t)  # 当时没发出去的卡片，补发；连续 5 次失败就不再试


async def _remind_one(tid: int) -> None:
    s = get_settings()
    t = await tickets.get(tid)  # 每张单现读，免得用到这一轮开头的旧数据
    if not t or t["status"] != "open" or not t["due_at"] or t["remind_state"] >= 3:
        return
    now = tu.now()
    due, state = t["due_at"], t["remind_state"]
    before = s.remind_before_minutes * 60
    escalate = s.escalate_after_minutes * 60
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
    who = feishu.at(t["assignee_open_id"]) if t["assignee_open_id"] else "（还没定负责人）"
    if new_state == 3:
        targets = await people.escalation_targets(t["chat_id"])
        mention = " ".join(feishu.at(x) for x in targets) or "大家"
        owner = await people.name_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else "未定"
        await _reply(t, f"{mention} #{tid}「{t['title']}」已超时 {tu.duration(now - due)}，"
                        f"负责人 {owner}，截止 {tu.fmt(due)}。请看一下要不要换人或调整时间。")
    elif new_state == 2:
        await _reply(t, f"{who} #{tid}「{t['title']}」到期了（{tu.fmt(due)}）。处理完在单子上点「处理完了」，"
                        f"要延后点「延后」或在群里说一声。")
    else:
        await _reply(t, f"{who} #{tid}「{t['title']}」还有 {tu.duration(due - now)} 到期（{tu.fmt(due)}）。")
    if new_state >= 2:
        await tickets.refresh(t)  # 卡片上的截止时间标红（用现读的数据）


async def _remind_accept(tid: int) -> None:
    """处理完了但一直没人验收：提醒提出人一次。"""
    t = await tickets.get(tid)
    if not t or t["status"] != "resolved" or t["remind_state"] >= 4:
        return
    await db.execute("UPDATE tickets SET remind_state=4 WHERE id=? AND status='resolved'", (tid,))
    target = feishu.at(t["reporter_open_id"]) if t["reporter_open_id"] else "提出人"
    await _reply(t, f"{target} #{tid}「{t['title']}」处理完 {tu.duration(tu.now() - (t['resolved_at'] or tu.now()))}了，"
                    f"还在等你验收。没问题就在单子上点「验收通过」，或者在群里说一声。")


async def daily_reports() -> None:
    s = get_settings()
    now = tu.now()
    today = tu.day_start()
    chats = await db.fetchall("SELECT * FROM chats WHERE last_report_day<?", (today,))
    for chat in chats:
        rt = people.settings_of(chat).get("report_time") or s.daily_report_time
        if rt == "off":
            continue
        try:
            at = tu.today_at(rt)
        except ValueError:
            continue
        if not (at <= now < at + 3600):  # 错过一小时就不补发
            continue
        await db.execute("UPDATE chats SET last_report_day=? WHERE chat_id=?", (today, chat["chat_id"]))
        text, has = await report.build(chat["chat_id"])
        if not has:
            continue
        title = f"{tu.local().strftime('%m月%d日')} 日报 · {chat.get('name') or ''}".strip(" ·")
        try:
            await feishu.send_card(chat["chat_id"], cards.plain_card(text, title, "indigo"))
        except feishu.FeishuError as e:
            log.warning("群 %s 日报发送失败：%s", chat["chat_id"], e)


async def weekly_reports() -> None:
    """每周一发上周统计。"""
    s = get_settings()
    if s.weekly_report_time == "off" or tu.local().weekday() != 0:
        return
    try:
        at = tu.today_at(s.weekly_report_time)
    except ValueError:
        return
    now = tu.now()
    if not (at <= now < at + 3600):
        return
    today = tu.day_start()
    for chat in await db.fetchall("SELECT * FROM chats WHERE last_weekly_day<?", (today,)):
        await db.execute("UPDATE chats SET last_weekly_day=? WHERE chat_id=?", (today, chat["chat_id"]))
        if people.settings_of(chat).get("report_time") == "off":
            continue
        text, has = await report.build_stats(chat["chat_id"], 7)
        if not has:
            continue
        try:
            await feishu.send_card(chat["chat_id"], cards.plain_card(text, f"上周回顾 · {chat.get('name') or ''}".strip(" ·"),
                                                                     "purple"))
        except feishu.FeishuError as e:
            log.warning("群 %s 周报发送失败：%s", chat["chat_id"], e)


async def cleanup() -> None:
    """每天一次：删掉超过保留期的群消息原文。工单、经验、操作记录不动。"""
    days = get_settings().message_retention_days
    today = tu.day_start()
    if days <= 0 or (await db.kv_get("cleanup_day", 0)) >= today:
        return
    await db.kv_set("cleanup_day", today)
    cutoff = tu.now() - days * 86400
    await db.execute("DELETE FROM messages WHERE created_at<? AND processed=1", (cutoff,))
    await db.execute("DELETE FROM minutes_seen WHERE created_at<?", (cutoff,))
