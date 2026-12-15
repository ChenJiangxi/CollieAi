"""旧知识的复查：知识也要新陈代谢，不然经验库越用越乱。

每天一轮（worker 调用）：
- 规矩定了 90 天还没复查过：问定规矩的人「还在执行吗」，卡片上点「还在用」或「停用」。每个群每天最多问 2 条。
- 标准做法最近用了 3 次以上，但一半以上没管用：提醒群负责人该修订了，卡片上可以一键建修订单。
推荐时的处理（在 knowledge.suggest_for 里）：已经并进标准做法的经验不再单独列；用过两次都没管用的经验会标出来。
"""

import json
import logging

from . import cards, channels, db, identity, learning, people
from . import timeutil as tu

log = logging.getLogger(__name__)

RULE_REVIEW_DAYS = 90
STD_REVIEW_DAYS = 30
PER_CHAT_PER_DAY = 2


async def due() -> None:
    today = tu.day_start()
    if (await db.kv_get("review_day", 0)) >= today:
        return
    await db.kv_set("review_day", today)
    await _rules()
    await _standards()


async def _rules() -> None:
    cutoff = tu.now() - RULE_REVIEW_DAYS * 86400
    # reviewed_at 是后补的列，旧数据是 0 而不是 NULL，要先把 0 当成没复查过
    rows = await db.fetchall("SELECT * FROM decisions WHERE status='active' AND "
                             "COALESCE(NULLIF(reviewed_at, 0), created_at)<? ORDER BY created_at", (cutoff,))
    asked: dict[str, int] = {}
    for d in rows:
        if asked.get(d["chat_id"], 0) >= PER_CHAT_PER_DAY:
            continue
        asked[d["chat_id"]] = asked.get(d["chat_id"], 0) + 1
        n = await db.fetchone("SELECT COUNT(*) AS n FROM decision_breaches WHERE decision_id=?", (d["id"],))
        await db.execute("UPDATE decisions SET reviewed_at=? WHERE id=?", (tu.now(), d["id"]))  # 问过就算，免得天天问
        card = cards.rule_review_card(d, tu.duration(tu.now() - d["created_at"]), (n or {}).get("n", 0))
        try:
            mid = await channels.send_card(d["chat_id"], card)
            if d.get("decided_by"):
                await channels.reply_text(mid, f"{channels.at(d['decided_by'])} 这条是你定的，看一下还在不在执行。")
        except channels.ChannelError as e:
            log.warning("发规矩复查失败：%s", e)


async def _standards() -> None:
    cutoff = tu.now() - STD_REVIEW_DAYS * 86400
    stds = await db.fetchall("SELECT * FROM standards WHERE status='approved' AND "
                             "COALESCE(NULLIF(reviewed_at, 0), approved_at, 0)<?", (cutoff,))
    stats = await learning.use_stats("standard", [s["id"] for s in stds])
    for s in stds:
        st = stats.get(s["id"]) or {}
        used, worked = st.get("used", 0), st.get("worked", 0)
        if used < 3 or worked / used >= 0.5:
            continue
        await db.execute("UPDATE standards SET reviewed_at=? WHERE id=?", (tu.now(), s["id"]))
        targets = await people.escalation_targets(s["chat_id"])
        try:
            mid = await channels.send_card(s["chat_id"], cards.standard_review_card(s, used, worked))
            if targets:
                await channels.reply_text(mid, " ".join(channels.at(x) for x in targets) + f" 标准做法 S-{s['id']} 最近不太管用，看一下要不要修订。")
        except channels.ChannelError as e:
            log.warning("发标准做法复查失败：%s", e)


async def keep_rule(did: int, actor: str) -> tuple[bool, str]:
    d = await db.fetchone("SELECT * FROM decisions WHERE id=?", (did,))
    if not d or d["status"] != "active":
        return False, "这条规矩已经不在用了"
    if not identity.same(actor, d["decided_by"] or "") and not await people.is_manager(d["chat_id"], actor):  # 和停用同样的权限
        return False, "只有定这条规矩的人、群负责人或管理员能确认"
    await db.execute("UPDATE decisions SET reviewed_at=? WHERE id=?", (tu.now(), did))
    return True, "好的，继续执行"


async def revise_standard(sid: int, actor: str) -> tuple[bool, str]:
    from . import tickets

    s = await learning.get_standard(sid)
    if not s:
        return False, "找不到这份标准做法"
    if not await people.is_manager(s["chat_id"], actor):
        return False, "群主、群负责人或管理员才能安排修订"
    once = f"std_revise:{sid}:{s.get('reviewed_at') or 0}"  # 每次复查提醒只建一张修订单
    if not await db.claim(once):
        done = await db.kv_get(once)
        return False, f"已经建过修订单 #{done}" if done else "正在建，稍等"
    steps = "；".join(json.loads(s["steps"] or "[]"))
    try:
        t = await tickets.create(
            s["chat_id"], title=f"修订标准做法 S-{sid}"[:40], detail=f"「{s['title']}」最近多次没管用。现行步骤：{steps}",
            priority="中", category="改进", equipment=s["equipment"], part=s["part"], process=s["process"],
            assignee=actor, reporter=actor, due_at=tu.now() + 7 * 86400, status="open", source="ask", actor=actor)
    except Exception:
        await db.release(once)
        raise
    await db.kv_set(once, t["id"])
    return True, f"已建修订单 #{t['id']}"
