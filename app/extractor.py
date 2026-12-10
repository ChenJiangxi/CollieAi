"""从群聊里识别工单：群里安静一会儿（或攒够时间）后，把新消息连同上下文交给模型，按返回的动作建单、改单、结单。"""

import asyncio
import json
import logging
import re
import time

from . import bg, db, llm, people, prompts, tickets
from . import timeutil as tu
from .cards import STATUS
from .config import get_settings

log = logging.getLogger(__name__)

_pending: dict[str, dict] = {}
_locks: dict[str, asyncio.Lock] = {}

TRIVIAL = re.compile(r"^(好的?|好嘞|收到|ok|OK|Ok|嗯+|哦+|谢谢|多谢|辛苦了?|👍|1|是的?|对的?|行|可以|没问题|了解|明白|知道了)"
                     r"[。！!~～.，, ]*$")
CONTEXT_BEFORE = 30
MAX_MEMBERS = 80


def schedule(chat_id: str) -> None:
    """有新消息：重新计时。安静 EXTRACT_QUIET_SECONDS 秒后跑；第一条新消息起最多等 EXTRACT_MAX_WAIT_SECONDS 秒。"""
    s = get_settings()
    now = time.monotonic()
    st = _pending.get(chat_id)
    if st is None:
        st = {"first": now, "task": None}
        _pending[chat_id] = st
    if st["task"] is not None:
        st["task"].cancel()
    delay = max(0.0, min(s.extract_quiet_seconds, st["first"] + s.extract_max_wait_seconds - now))
    st["task"] = bg.spawn(_run_after(chat_id, delay, st), f"extract_{chat_id}")


async def _run_after(chat_id: str, delay: float, st: dict) -> None:
    await asyncio.sleep(delay)
    if _pending.get(chat_id) is st:
        _pending.pop(chat_id, None)  # 从这里开始不会再被取消，之后的新消息另起一轮
    lock = _locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        try:
            await run(chat_id)
        except llm.LLMError as e:
            log.error("群 %s 识别工单时模型出错：%s", chat_id, e)


async def _retry_later(chat_id: str, delay: int = 60) -> None:
    await asyncio.sleep(delay)
    schedule(chat_id)


def _ticket_line(t: dict, code_of: dict) -> str:
    def person(oid: str) -> str:
        return code_of.get(oid, "未定") if oid else "未定"
    return (f"#{t['id']} [{STATUS[t['status']][0]}] {t['title']}｜负责人 {person(t['assignee_open_id'])}"
            f"｜截止 {tu.fmt_model(t.get('due_at'))}｜提出 {person(t['reporter_open_id'])}"
            + (f"｜处理结果 {t['result'][:60]}" if t.get("result") else ""))


async def run(chat_id: str) -> None:
    chat = await people.ensure_chat(chat_id)
    settings = people.settings_of(chat)
    new = await db.fetchall("SELECT * FROM messages WHERE chat_id=? AND processed=0 AND mentions_bot=0 ORDER BY id",
                            (chat_id,))
    if not new:
        return
    await db.execute(f"UPDATE messages SET processed=1 WHERE id IN ({','.join('?' * len(new))})", [m["id"] for m in new])
    if not settings.get("auto_extract", True):
        return
    if all(TRIVIAL.match((m["text"] or "").strip()) or not (m["text"] or "").strip() for m in new):
        return

    before = await db.fetchall("SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND id<? AND created_at>? "
                               "ORDER BY id DESC LIMIT ?) ORDER BY id",
                               (chat_id, new[0]["id"], tu.now() - 86400, CONTEXT_BEFORE))
    msgs = before + new[-40:]
    new_ids = {m["id"] for m in new}
    active = await tickets.active_in_chat(chat_id)
    card_to_ticket = {t["card_message_id"]: t["id"] for t in active if t.get("card_message_id")}

    # 人用 P 编号：消息里出现的人、工单相关的人优先，群小就全给
    all_members = await people.members(chat_id)
    involved: list[str] = []
    for m in msgs:
        if m["sender_open_id"] and m["sender_open_id"] not in involved:
            involved.append(m["sender_open_id"])
    for t in active:
        for oid in (t["assignee_open_id"], t["reporter_open_id"]):
            if oid and oid not in involved:
                involved.append(oid)
    for mem in all_members:
        if len(involved) >= MAX_MEMBERS and len(all_members) > MAX_MEMBERS:
            break
        if mem["open_id"] not in involved:
            involved.append(mem["open_id"])
    code_of = {oid: f"P{i + 1}" for i, oid in enumerate(involved)}
    oid_of = {v: k for k, v in code_of.items()}
    member_lines = []
    for oid in involved:
        member_lines.append(f"{code_of[oid]} {await people.name_of(oid, chat_id)}")

    msg_code = {m["message_id"]: f"m{i + 1}" for i, m in enumerate(msgs)}
    by_code = {f"m{i + 1}": m for i, m in enumerate(msgs)}
    lines = []
    for m in msgs:
        who = f"{code_of.get(m['sender_open_id'], '?')} {await people.name_of(m['sender_open_id'], chat_id)}" \
            if m["sender_type"] == "user" else "其他机器人"
        ref = ""
        for pid in (m["parent_id"], m["root_id"]):
            if pid in card_to_ticket:
                ref = f"（回复工单 #{card_to_ticket[pid]} 的卡片）"
                break
            if pid in msg_code:
                ref = f"（回复 {msg_code[pid]}）"
                break
        star = "★" if m["id"] in new_ids else " "
        lines.append(f"{star}[{msg_code[m['message_id']]}] {tu.fmt_model(m['created_at'])} {who}{ref}：{(m['text'] or '')[:500]}")

    user = prompts.EXTRACT_USER.format(
        now=tu.now_for_model(), chat_name=(chat or {}).get("name") or "（未知）",
        role=f"群说明：{settings['role']}" if settings.get("role") else "",
        members="\n".join(member_lines) or "（无）",
        tickets="\n".join(_ticket_line(t, code_of) for t in active) or "（无）",
        messages="\n".join(lines))
    try:
        data = await llm.json_call(prompts.EXTRACT_SYSTEM, user)
    except llm.LLMError as e:
        if e.status not in llm.REQUEST_FAULTS:  # 模型服务临时出问题：这批消息放回去，一分钟后再试
            await db.execute(f"UPDATE messages SET processed=0 WHERE id IN ({','.join('?' * len(new))})",
                             [m["id"] for m in new])
            bg.spawn(_retry_later(chat_id), f"extract_retry_{chat_id}")
        raise
    actions = data.get("actions") or []
    if not isinstance(actions, list):
        return
    active_ids = {t["id"]: t for t in active}
    for a in actions[:10]:
        if not isinstance(a, dict):
            continue
        try:
            await _apply(chat_id, a, oid_of, by_code, active_ids)
        except Exception:
            log.exception("执行识别结果出错：%s", json.dumps(a, ensure_ascii=False)[:300])


def _msg_refs(a: dict, by_code: dict) -> list[dict]:
    out = []
    for c in a.get("msgs") or []:
        m = by_code.get(str(c))
        if m:
            out.append(m)
    return out


def _tid(a: dict) -> int | None:
    try:
        return int(str(a.get("ticket", "")).lstrip("#"))
    except ValueError:
        return None


async def _apply(chat_id: str, a: dict, oid_of: dict, by_code: dict, active: dict) -> None:
    kind = a.get("type")
    refs = _msg_refs(a, by_code)
    if kind == "create":
        title = str(a.get("title") or "").strip()
        if not title:
            return
        for t in active.values():  # 防重复：同群同标题的还没结束
            if t["title"] == title:
                return
        reporter = oid_of.get(str(a.get("reporter") or "")) or (refs[0]["sender_open_id"] if refs else "")
        t = await tickets.create(
            chat_id, title=title, detail=str(a.get("detail") or ""), priority=str(a.get("priority") or "中"),
            category=str(a.get("category") or ""), equipment=str(a.get("equipment") or ""),
            part=str(a.get("part") or ""), process=str(a.get("process") or ""),
            assignee=oid_of.get(str(a.get("assignee") or ""), ""), reporter=reporter,
            due_at=tu.parse(a.get("due")), status="draft", source="chat",
            source_message_ids=[m["message_id"] for m in refs],
            reply_to=refs[-1]["message_id"] if refs else "")
        active[t["id"]] = t
        return

    tid = _tid(a)
    if tid is None or tid not in active:
        return
    t = active[tid]
    if kind == "update":
        changes: dict = {}
        if a.get("assignee") and oid_of.get(str(a["assignee"])):
            changes["assignee_open_id"] = oid_of[str(a["assignee"])]
        due = tu.parse(a.get("due"))
        if due:
            changes["due_at"] = due
        if changes:
            await tickets.update(tid, changes, "bot", str(a.get("reason") or ""), notify=t["status"] != "draft")
        if a.get("note"):
            await tickets.add_note(tid, str(a["note"]))
    elif kind == "resolve":
        actor = oid_of.get(str(a.get("by") or "")) or (refs[-1]["sender_open_id"] if refs else "bot")
        await tickets.resolve(tid, actor, str(a.get("result") or ""), str(a.get("cause") or ""))
    elif kind == "drop" and t["status"] == "draft":
        await tickets.drop(tid, "bot", str(a.get("reason") or ""))
    elif kind in ("accept", "reject") and t["status"] == "resolved":
        actor = oid_of.get(str(a.get("by") or "")) or (refs[-1]["sender_open_id"] if refs else "")
        if not actor:
            return
        if kind == "accept":
            ok, msg = await tickets.accept(tid, actor)
        else:
            ok, msg = await tickets.reject(tid, actor, str(a.get("reason") or ""))
        if not ok:
            log.info("#%s %s 没执行：%s", tid, kind, msg)  # 说话的人没有验收权限，就等有权限的人
