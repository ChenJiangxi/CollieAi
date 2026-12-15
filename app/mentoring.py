"""带教：群负责人说「让刘洋跟着赵磊学 540T」，之后赵磊接手和 540T 有关的单时，刘洋会被拉进来一起看（卡片上标「跟学」，并 @ 他）。
看板上能看到每对带教关系的进展：学的人自己独立处理了几张同类的单。"""

import json
import logging

from . import agents, channels, db, people
from . import timeutil as tu
from .expertise import norm

log = logging.getLogger(__name__)


async def add(chat_id: str, mentor: str, mentee: str, topic: str, actor: str) -> tuple[bool, str]:
    if not await people.is_manager(chat_id, actor):
        return False, "群主、群负责人或管理员才能安排带教"
    if mentor == mentee:
        return False, "带的人和学的人是同一个"
    topic = topic.strip()
    if not topic:
        return False, "要说清学哪一类问题，比如「540T」"
    await db.execute("UPDATE mentorships SET active=0 WHERE chat_id=? AND mentor=? AND mentee=? AND topic=?",
                     (chat_id, mentor, mentee, topic))
    await db.execute("INSERT INTO mentorships(chat_id, mentor, mentee, topic, created_by, created_at) VALUES(?,?,?,?,?,?)",
                     (chat_id, mentor, mentee, topic, actor, tu.now()))
    # 带的人手上正在处理的同类单，现在就拉上学的人，不用等下一张
    joined = []
    for t in await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND assignee_open_id=? "
                               "AND status IN ('draft','open') ORDER BY id", (chat_id, mentor)):
        if await attach(t):
            joined.append(f"#{t['id']}")
    msg = f"好的，以后{await people.name_of(mentor, chat_id)}处理「{topic}」相关的单，会拉上{await people.name_of(mentee, chat_id)}一起"
    return True, msg + (f"；手上正在处理的 {'、'.join(joined)} 已经拉上" if joined else "")


def _matches(topic: str, t: dict) -> bool:
    key = norm(topic)
    hay = norm(" ".join(str(t.get(k) or "") for k in ("title", "equipment", "part", "process", "category")))
    return bool(key) and key in hay


async def attach(t: dict) -> bool:
    """工单有了负责人：如果负责人在带人学这类问题，把学的人加进跟学名单并通知。返回有没有拉上新的人。"""
    from . import tickets
    t = await tickets.get(t["id"]) or t  # 调用方手里的可能是调模型以前读的：按现在的负责人和跟学名单办
    if not t.get("assignee_open_id") or t["status"] not in ("draft", "open"):
        return False
    rows = await db.fetchall("SELECT * FROM mentorships WHERE active=1 AND mentor=? AND chat_id=?",
                             (t["assignee_open_id"], t["chat_id"]))
    followers = json.loads(t.get("followers") or "[]")
    added = [r["mentee"] for r in rows if _matches(r["topic"], t) and r["mentee"] not in followers]
    if not added:
        return False
    followers += added
    await db.execute("UPDATE tickets SET followers=? WHERE id=?", (json.dumps(followers), t["id"]))
    t = await tickets.get(t["id"])
    await tickets.refresh(t)
    mentor = await people.name_of(t["assignee_open_id"], t["chat_id"])
    text = " ".join(channels.at(x) for x in added) + f" #{t['id']}「{t['title']}」由{mentor}处理，你跟着一起看，学一下怎么判断。"
    try:
        with agents.speaking(t):
            if t.get("card_message_id"):
                await channels.reply_text(t["card_message_id"], text)
            else:
                await channels.send_text(t["chat_id"], text)
    except channels.ChannelError as e:
        log.warning("发跟学通知失败：%s", e)
    return True


async def progress(chat_ids: list[str] | None) -> list[dict]:
    """每对带教：学的人跟学了几张、自己独立处理了几张同类的单。"""
    scope, sp = "", []
    if chat_ids is not None:
        if not chat_ids:
            return []
        scope = f" AND chat_id IN ({','.join('?' * len(chat_ids))})"
        sp = list(chat_ids)
    out = []
    for m in await db.fetchall(f"SELECT * FROM mentorships WHERE active=1{scope} ORDER BY id DESC LIMIT 20", sp):
        rows = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND created_at>=? AND status!='dropped'",
                                 (m["chat_id"], m["created_at"]))
        related = [t for t in rows if _matches(m["topic"], t)]
        followed = sum(1 for t in related if m["mentee"] in json.loads(t.get("followers") or "[]"))
        alone = sum(1 for t in related if t["assignee_open_id"] == m["mentee"] and t["status"] == "closed")
        out.append({"mentor": await people.name_of(m["mentor"]), "mentee": await people.name_of(m["mentee"]),
                    "topic": m["topic"], "since": tu.local(m["created_at"]).strftime("%m-%d"),
                    "followed": followed, "alone": alone})
    return out
