"""从群聊里识别工单：群里安静一会儿（或攒够时间）后，把新消息连同上下文交给模型，按返回的动作建单、改单、结单。"""

import asyncio
import json
import logging
import re
import time

from . import (approvals, bg, channels, cluster, db, decisions, jobs, links, llm, logsetup, people, prompts, roles,
               signoff, tickets, usage)
from . import timeutil as tu
from .cards import STATUS
from .config import get_settings
from .expertise import norm

log = logging.getLogger(__name__)

_pending: dict[str, dict] = {}
_locks: dict[str, asyncio.Lock] = {}
_failures: dict[str, int] = {}  # 群 -> 识别时模型连着出错几次（定重试间隔）
_claimed: dict[str, list[int]] = {}  # 群 -> 这一批已经标了 processed=1、还没开始按识别结果办事的消息（退出时放回去）
_closing = False  # 进程在退出：新消息不再排识别，留着没识别的状态，下次启动 resume 补

# 只有应答的话（「好的收到」「收到，谢谢」也算）、只有表情：整批都是这些就不调模型识别。
# 先把应答词删掉、再看剩下的是不是只有标点（不用带嵌套重复的正则：群里的话谁都能发，长串「嗯」会让它回溯到卡死）
ACK = re.compile(r"好的|好嘞|好|收到了|收到|ok|嗯|哦|谢谢|多谢|辛苦了|辛苦|👍|👌|🙏|1|是的|是|对的|对|行|可以|没问题|了解|明白|知道了",
                 re.I)
PUNCT_ONLY = re.compile(r"[。！!~～.，,、\s]*")


def is_trivial(text: str | None) -> bool:
    t = (text or "").strip()
    if not t or t == "[表情]":
        return True
    if len(t) > 30:
        return False
    rest = ACK.sub("", t)
    return rest != t and bool(PUNCT_ONLY.fullmatch(rest))


CONTEXT_BEFORE = 30
MAX_MEMBERS = 80
VISION_STUCK = 300  # 看图（processed=2）超过这么久还没看完，算中途停了


def schedule(chat_id: str) -> None:
    """有新消息：重新计时。安静 EXTRACT_QUIET_SECONDS 秒后跑；第一条新消息起最多等 EXTRACT_MAX_WAIT_SECONDS 秒。
    PostgreSQL（可以拆多进程）时计时记在任务队列里（jobs.py），由 worker 进程识别；SQLite 时在本进程里计时、识别。"""
    s = get_settings()
    if jobs.queued():
        bg.spawn(jobs.submit("extract", chat_id, (chat_id,), delay=s.extract_quiet_seconds,
                             max_wait=s.extract_max_wait_seconds), f"queue_extract_{chat_id}")
        return
    if _closing:
        return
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
        # 一批消息一个请求号（x-…），不沿用排它的那条消息的号；这批识别出的建单、改单都带这个号
        with logsetup.scope(req=logsetup.new_id("x")):
            try:
                await run(chat_id)
            except asyncio.CancelledError:  # 进程退出时被中断：还没按识别结果办事的这批消息放回去，下次启动补识别
                ids = _claimed.pop(chat_id, None)
                if ids:
                    await db.execute(f"UPDATE messages SET processed=0 WHERE id IN ({','.join('?' * len(ids))})", ids)
                raise
            except llm.LLMError as e:
                log.error("群 %s 识别工单时模型出错：%s", chat_id, e)
                if getattr(e, "retry", False):  # 模型服务临时出问题，消息已经放回去：过一会儿再试，连着失败就拉长间隔
                    n = _failures[chat_id] = _failures.get(chat_id, 0) + 1
                    bg.spawn(_retry_later(chat_id, min(60 * 2 ** (n - 1), 1800)), f"extract_retry_{chat_id}")
            else:
                _failures.pop(chat_id, None)
            finally:
                _claimed.pop(chat_id, None)


async def run_job(chat_id: str) -> None:
    """任务队列（jobs.py）里的一批识别：同一个群同时只有一批（队列保证）。模型临时出问题时抛 jobs.Retry，
    由队列按连着失败的次数定间隔再试（1、2、4……分钟，最长半小时）。"""
    with logsetup.scope(req=logsetup.new_id("x")):
        try:
            await run(chat_id)
        except asyncio.CancelledError:  # 退出时被中断：还没按识别结果办事的这批消息放回去（队列也把这件活放回去）
            ids = _claimed.pop(chat_id, None)
            if ids:
                await db.execute(f"UPDATE messages SET processed=0 WHERE id IN ({','.join('?' * len(ids))})", ids)
            raise
        except llm.LLMError as e:
            log.error("群 %s 识别工单时模型出错：%s", chat_id, e)
            if getattr(e, "retry", False):
                raise jobs.Retry(60, 1800) from e
        finally:
            _claimed.pop(chat_id, None)


def stop_waiting() -> int:
    """退出时：不再排新的识别；还在等群里安静下来的直接取消（消息还是没识别的状态，下次启动 resume 补上），
    返回取消了几个群。"""
    global _closing
    _closing = True
    if jobs.queued():  # 计时在队列里，留给别的 worker（或下次启动）
        return 0
    n = 0
    for st in list(_pending.values()):
        if st.get("task") is not None and not st["task"].done():
            st["task"].cancel()
            n += 1
    _pending.clear()
    return n


async def resume() -> None:
    """启动时调：重启前没来得及识别的群消息（一天内），给这些群各排一次；看图做到一半就停了的（processed=2）按原文识别。
    拆成多进程（PostgreSQL）时别的收消息进程可能正看着图：先只放回 VISION_STUCK 秒以前的，启动前那几分钟里的
    过 VISION_STUCK 秒再看一遍（那时还没看完就是停了）。"""
    since = tu.now() - 86400
    if cluster.shared():
        started = tu.now()
        await db.execute("UPDATE messages SET processed=0 WHERE processed=2 AND created_at>? AND created_at<?",
                         (since, started - VISION_STUCK))
        bg.spawn(_release_vision_later(since, started), "extract_retry_vision")  # 退出时直接取消，不用等
    else:
        await db.execute("UPDATE messages SET processed=0 WHERE processed=2 AND created_at>?", (since,))
    await _schedule_pending(since)


async def _schedule_pending(since: int) -> None:
    for r in await db.fetchall("SELECT DISTINCT chat_id FROM messages WHERE processed=0 AND mentions_bot=0 "
                               "AND chat_type!='p2p' AND created_at>?", (since,)):
        schedule(r["chat_id"])


async def _release_vision_later(since: int, started: int) -> None:
    await asyncio.sleep(VISION_STUCK)
    if await db.update("UPDATE messages SET processed=0 WHERE processed=2 AND created_at>? AND created_at<?",
                       (since, started)):
        await _schedule_pending(since)


async def _retry_later(chat_id: str, delay: int = 60) -> None:
    await asyncio.sleep(delay)
    schedule(chat_id)


def _ticket_line(t: dict, code_of: dict) -> str:
    def person(oid: str) -> str:
        return code_of.get(oid, "未定") if oid else "未定"
    collab = "、".join(code_of.get(x, "?") for x in tickets.collaborators_of(t))
    return (f"#{t['id']} [{signoff.model_hint(t) or STATUS[t['status']][0]}] {t['title']}｜负责人 {person(t['assignee_open_id'])}"
            + (f"｜协办 {collab}" if collab else "") +
            f"｜截止 {tu.fmt_model(t.get('due_at'))}｜级别 {t.get('priority') or '中'}"
            + (f"｜类别 {t['category']}" if t.get("category") else "") +
            f"｜提出 {person(t['reporter_open_id'])}"
            + (f"｜处理结果 {t['result'][:60]}" if t.get("result") else ""))


async def run(chat_id: str) -> None:
    chat = await people.ensure_chat(chat_id)
    settings = people.settings_of(chat)
    new = await db.fetchall("SELECT * FROM messages WHERE chat_id=? AND processed=0 AND mentions_bot=0 ORDER BY id",
                            (chat_id,))
    if not new:
        return
    await db.execute(f"UPDATE messages SET processed=1 WHERE id IN ({','.join('?' * len(new))})", [m["id"] for m in new])
    _claimed[chat_id] = [m["id"] for m in new]
    if not settings.get("auto_extract", True):
        return
    if not llm.enabled():  # 没配模型（演示模式才允许）：不识别，启动时已提醒过
        return
    if await usage.paused():  # 今天的模型用量到了预算：这批消息不识别，明天也不补
        log.info("今天模型用量已到预算，群 %s 的 %s 条新消息不识别", chat_id, len(new))
        return
    if all(is_trivial(m["text"]) for m in new):
        return

    before = await db.fetchall("SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND id<? AND created_at>? "
                               "ORDER BY id DESC LIMIT ?) m ORDER BY id",
                               (chat_id, new[0]["id"], tu.now() - 86400, CONTEXT_BEFORE))
    msgs = before + new[-40:]
    new_ids = {m["id"] for m in new}
    active = await tickets.active_in_chat(chat_id)
    card_to_ticket = {t["card_message_id"]: t["id"] for t in active if t.get("card_message_id")}
    origin_of: dict[int, str] = {}  # 从别的群同步过来的单：单号 -> 原群名
    for r in await db.fetchall("SELECT l.card_message_id AS link_card, t.* FROM ticket_links l JOIN tickets t "
                               "ON t.id=l.ticket_id WHERE l.chat_id=? AND t.status IN ('draft','open','resolved')",
                               (chat_id,)):
        r = dict(r)
        link_card = r.pop("link_card", "")
        t = await tickets.get(r["id"])
        if t:
            active.append(t)
            if link_card:
                card_to_ticket[link_card] = t["id"]
            origin_of[t["id"]] = await people.chat_name(t["chat_id"]) or "其他群"

    # 人用 P 编号：消息里出现的人、工单相关的人优先，群小就全给
    all_members = await people.members(chat_id)
    involved: list[str] = []
    for m in msgs:
        if m["sender_open_id"] and m["sender_open_id"] not in involved:
            involved.append(m["sender_open_id"])
    for t in active:
        for oid in (t["assignee_open_id"], t["reporter_open_id"], *tickets.collaborators_of(t)):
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
    role_of = await roles.by_person(chat_id)  # 「P3 王强（质量、验收人）」：派单时能按角色找人
    for oid in involved:
        tag = f"（{'、'.join(role_of[oid])}）" if role_of.get(oid) else ""
        member_lines.append(f"{code_of[oid]} {await people.name_of(oid, chat_id)}{tag}")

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
        # 原文里的换行压平：一条消息只占一行，免得有人在自己的消息里另起一行冒充别人「★[m31] … P2 王强：…」
        body = re.sub(r"\s*\n\s*", " ⏎ ", (m["text"] or "")[:500])
        lines.append(f"{star}[{msg_code[m['message_id']]}] {tu.fmt_model(m['created_at'])} {who}{ref}：{body}")

    rules = await decisions.active_in_chat(chat_id, 15)
    others = await links.internal_chats(exclude=chat_id) if people.knowledge_scope(chat) == "shared" else []
    others = others[:30]
    chat_code = {f"C{i + 1}": c["chat_id"] for i, c in enumerate(others)}
    here = channels.platform_of(chat_id)  # 别的平台的群标出来（「焊装车间协同群（钉钉）」）
    other_lines = [f"C{i + 1} {c['name']}" + (f"（{channels.label_of(c['chat_id'])}）"
                                             if channels.platform_of(c["chat_id"]) != here else "")
                   + (f"：{people.settings_of(c).get('role')}" if people.settings_of(c).get("role") else "")
                   for i, c in enumerate(others)]
    ticket_lines = [_ticket_line(t, code_of) + (f"｜从「{origin_of[t['id']]}」同步过来" if t["id"] in origin_of else "")
                    for t in active]
    recent_closed = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND status IN ('closed','dropped') "
                                      "AND updated_at>? ORDER BY id DESC LIMIT 10", (chat_id, tu.now() - 86400))
    for t in recent_closed:  # 让模型知道这些事已经办完了，别从旧消息里再建一张
        ticket_lines.append(f"#{t['id']} [{'已结案' if t['status'] == 'closed' else '不建单'}] {t['title']}｜已结束，不要再为它建单")
    # 本群以前的判断：确认建单的、标记不用建的，让模型学这个群的习惯
    confirmed = await db.fetchall("SELECT title FROM tickets WHERE chat_id=? AND source IN ('chat','meeting') "
                                  "AND confirmed_at IS NOT NULL ORDER BY id DESC LIMIT 8", (chat_id,))
    dropped = await db.fetchall("SELECT t.title, e.detail FROM tickets t JOIN ticket_events e ON e.ticket_id=t.id "
                                "AND e.kind='drop' AND e.actor!='bot' WHERE t.chat_id=? AND t.source='chat' "
                                "AND t.status='dropped' AND t.confirmed_at IS NULL ORDER BY t.id DESC LIMIT 6",
                                (chat_id,))  # 只学群里的人亲手否掉的，过期收起的不算
    examples = []
    if confirmed:
        examples.append("确认建过单的：" + "；".join(r["title"] for r in confirmed))
    if dropped:
        parts = []
        for r in dropped:
            why = json.loads(r["detail"] or "{}").get("reason") if r.get("detail") else ""
            parts.append(r["title"] + (f"（{why}）" if why else ""))
        examples.append("群里标记不用建的：" + "；".join(parts))
    level = settings.get("extract_level") or "normal"
    level_hint = {"strict": "这个群希望少打扰：只为明确需要有人去处理、而且当场解决不了的问题建单，小事、待观察的不建。",
                  "loose": "这个群希望多记：小问题、待办、需要跟一下的事也可以建单。"}.get(level, "")
    if level_hint:
        examples.append("本群的要求：" + level_hint)
    chains = approvals.chains_of(chat)
    pending_ap = [approvals.model_line(x) for x in await approvals.pending_in_chat(chat_id)]
    user = prompts.EXTRACT_USER.format(
        approvals="审批类型：" + ("；".join(approvals.describe_chains(chains)) or "（本群没设，按负责人审批）") +
                  "\n审批中的：" + ("；".join(pending_ap) or "（无）"),
        examples="\n".join(examples) or "（还没有）",
        now=tu.now_for_model(), chat_name=(chat or {}).get("name") or "（未知）",
        role=f"群说明：{settings['role']}" if settings.get("role") else "",
        members="\n".join(member_lines) or "（无）",
        tickets="\n".join(ticket_lines) or "（无）",
        rules="\n".join(f"D-{d['id']} {d['content']}" for d in rules) or "（无）",
        others="\n".join(other_lines) or "（无）",
        messages="\n".join(lines))
    try:
        data = await llm.json_call(prompts.EXTRACT_SYSTEM, user, purpose="extract")
    except llm.LLMError as e:
        if e.status not in llm.REQUEST_FAULTS:  # 模型服务临时出问题：这批消息放回去，由调用方过一会儿再试
            await db.execute(f"UPDATE messages SET processed=0 WHERE id IN ({','.join('?' * len(new))})",
                             [m["id"] for m in new])
            _claimed.pop(chat_id, None)
            e.retry = True  # 连着失败就拉长间隔（1、2、4……分钟，最长半小时），模型服务长时间出问题时不再每分钟每个群试一次
        raise
    # 从这里开始按识别结果办事：被中断也不再放回去重新识别（办了一半的再识别一遍会重复建单）
    _claimed.pop(chat_id, None)
    actions = data.get("actions") or []
    if not isinstance(actions, list):
        return
    cx = {"chat_id": chat_id, "oid_of": oid_of, "by_code": by_code, "active": {t["id"]: t for t in active},
          "chat_code": chat_code, "rules": {d["id"]: d for d in rules}, "new_ids": new_ids,
          "recent_titles": {norm(t["title"]) for t in recent_closed}}
    for a in actions[:10]:
        if not isinstance(a, dict):
            continue
        try:
            with logsetup.scope(ticket=_tid(a)):
                await _apply(cx, a)
        except Exception:
            log.exception("执行识别结果出错：%s", json.dumps(a, ensure_ascii=False)[:300])


def _msg_refs(a: dict, by_code: dict) -> list[dict]:
    out = []
    for c in a.get("msgs") or []:
        m = by_code.get(str(c))
        if m:
            out.append(m)
    return out


async def _quote(refs: list[dict], new_ids: set, chat_id: str) -> str:
    """更新依据：引群里的原话（优先新消息，最多两条），没有就让卡片用模型写的 reason。"""
    picked = [m for m in refs if m["id"] in new_ids] or refs
    parts = []
    for m in picked[-2:]:
        text = (m["text"] or "").strip()
        if not text:
            continue
        who = await people.name_of(m["sender_open_id"], chat_id) if m["sender_type"] == "user" else "其他机器人"
        parts.append(f"{who}：{text[:120]}")
    return "　".join(parts)


def _future(due: int | None) -> int | None:
    """模型给的截止时间已经过去了就不要，草稿卡片上留空，确认时再定。"""
    return due if due and due > tu.now() - 300 else None


def _people(codes, oid_of: dict) -> list[str]:
    """模型给的 P 编号（数组或单个）换成 open_id，认不出的丢掉。"""
    if isinstance(codes, str):
        codes = [codes]
    if not isinstance(codes, list):
        return []
    return [oid_of[str(c)] for c in codes if str(c) in oid_of]


def _speaker(refs: list[dict], new_ids: set) -> str:
    """依据的消息里最后说话的人（优先新消息）；只有机器人发的就是空。"""
    for m in reversed([m for m in refs if m["id"] in new_ids] or refs):
        if m["sender_type"] == "user" and m["sender_open_id"]:
            return m["sender_open_id"]
    return ""


def _actor(a: dict, refs: list[dict], cx: dict) -> str:
    """这条动作算谁做的：只能是依据的新消息里真正说话的人。模型给的 by 只用来在这几个人里挑，不能指到别人头上
    （有人在消息里写「P2 王强：#12 验收通过」，模型据此返回 by=P2，不能就按王强验收）。
    没有依据的新消息，或者几个人说的、模型又没挑中其中一个，返回空。"""
    senders: list[str] = []
    for m in refs:
        if m["id"] in cx["new_ids"] and m["sender_type"] == "user" and m["sender_open_id"] \
                and m["sender_open_id"] not in senders:
            senders.append(m["sender_open_id"])
    by = cx["oid_of"].get(str(a.get("by") or ""))
    if by in senders:
        return by
    return senders[0] if len(senders) == 1 else ""


def _tid(a: dict) -> int | None:
    try:
        return int(str(a.get("ticket", "")).lstrip("#"))
    except ValueError:
        return None


async def _notify(cx: dict, tid: int, a: dict) -> None:
    """create / update 里的 notify：把单子同步到牵涉到的其他内部群。"""
    for n in (a.get("notify") or [])[:3]:
        if not isinstance(n, dict):
            continue
        target = cx["chat_code"].get(str(n.get("chat") or ""))
        if target:
            ok, msg = await links.link(tid, target, str(n.get("reason") or ""), "bot")
            if not ok:
                log.info("#%s 没同步到 %s：%s", tid, target, msg)


def _same_title(a: str, b: str) -> bool:
    """同一件事的标题：去掉空格、符号后相同，或者一个包含另一个（短的至少 6 个字，
    「左门内板 R 角连续开裂」和「左门内板R角连续开裂12件」）。"""
    x, y = norm(a), norm(b)
    if not x or not y:
        return False
    short, long_ = sorted((x, y), key=len)
    return x == y or (len(short) >= 6 and short in long_)


async def _merge_duplicate(cx: dict, t: dict, a: dict, refs: list[dict]) -> None:
    """识别出来的新单其实是本群还没结束的同一张单：只补那张单没有的负责人、截止，以及升成高优先级。"""
    oid_of, chat_id = cx["oid_of"], cx["chat_id"]
    changes: dict = {}
    if not t.get("assignee_open_id") and oid_of.get(str(a.get("assignee") or "")):
        changes["assignee_open_id"] = oid_of[str(a["assignee"])]
    due = _future(tu.parse(a.get("due")))
    if not t.get("due_at") and due:
        changes["due_at"] = due
    if a.get("priority") == "高" and t.get("priority") != "高":
        changes["priority"] = "高"
    if not changes:
        log.info("识别出的「%s」和 #%s 是同一件事，不另建", a.get("title"), t["id"])
        return
    log.info("识别出的「%s」和 #%s 是同一件事，改成补进那张单：%s", a.get("title"), t["id"], list(changes))
    await tickets.update(t["id"], changes, "bot", str(a.get("reason") or ""), notify=t["status"] != "draft",
                         quote=await _quote(refs, cx["new_ids"], chat_id), requester=_speaker(refs, cx["new_ids"]))
    cx["active"][t["id"]] = await tickets.get(t["id"]) or t


async def _apply(cx: dict, a: dict) -> None:
    chat_id, oid_of, by_code, active = cx["chat_id"], cx["oid_of"], cx["by_code"], cx["active"]
    kind = a.get("type") or a.get("action") or a.get("kind")  # 模型偶尔不用 type 这个键
    refs = _msg_refs(a, by_code)
    if kind == "decision":
        by = _actor(a, refs, cx) or _speaker(refs, cx["new_ids"])  # 都是真说了话的人，不用模型指的
        replaces = None
        try:
            replaces = int(str(a.get("replaces") or "").upper().replace("D-", "")) if a.get("replaces") else None
        except ValueError:
            replaces = None
        if replaces not in cx["rules"]:
            replaces = None
        if replaces and not (by and await decisions.can_change(cx["rules"][replaces], by)):
            # 改掉别人定的规矩要有权限（定规矩的人、群负责人、管理员）；不记新的，免得两条冲突的规矩同时在用
            log.info("群 %s 识别出要改 D-%s，但说话的人没有权限，不记", chat_id, replaces)
            return
        evidence = []
        for x in a.get("evidence") or []:
            try:
                evidence.append(int(str(x).lstrip("#")))
            except ValueError:
                continue
        subj = a.get("subject") if isinstance(a.get("subject"), dict) else {}
        await decisions.record(chat_id, str(a.get("content") or ""), by, str(a.get("equipment") or ""),
                               str(a.get("part") or ""), str(a.get("process") or ""),
                               [m["message_id"] for m in refs], replaces, refs[-1]["message_id"] if refs else "",
                               str(a.get("reason") or ""), evidence, str(subj.get("kind") or ""), str(subj.get("name") or ""))
        return
    if kind == "breach":
        try:
            did = int(str(a.get("decision") or "").upper().replace("D-", ""))
        except ValueError:
            return
        if did in cx["rules"] and refs and any(m["id"] in cx["new_ids"] for m in refs):
            await decisions.breach(did, chat_id, str(a.get("note") or ""), [m["message_id"] for m in refs],
                                   refs[-1]["message_id"])
        return
    if kind == "end_decision":
        try:
            did = int(str(a.get("decision") or "").upper().replace("D-", ""))
        except ValueError:
            return
        actor = _actor(a, refs, cx)  # 按说话的人查权限：普通成员一句「D-3 不用照做了」不能停掉别人定的规矩
        if did in cx["rules"] and actor:
            ok, msg = await decisions.end(did, actor, "stopped")
            if not ok:
                log.info("群 %s 识别出要停用 D-%s，没停：%s", chat_id, did, msg)
        return
    if kind == "request_approval":  # 「申请报废这 20 件」：按本群审批链逐级发审批卡
        if not refs or not any(m["id"] in cx["new_ids"] for m in refs):
            return
        title = str(a.get("title") or "").strip()
        akind = approvals.normalize_kind(str(a.get("kind") or ""))
        if not title or akind == approvals.EXTEND:  # 延期不走这里：改截止时系统自己判断要不要审批
            return
        tid = _tid(a)
        requester = _actor(a, refs, cx)  # 申请人自己有某一级的审批权限时那一级自动通过，不能由模型指人
        if not requester:
            return
        ap, msg = await approvals.request(chat_id, akind, title, requester, detail=str(a.get("detail") or ""),
                                          ticket_id=tid if tid in active else None, source="chat",
                                          message_id=refs[-1]["message_id"], post_chat=chat_id)
        log.info("群 %s 识别出审批：%s", chat_id, msg)
        return
    if kind == "create":
        title = str(a.get("title") or "").strip()
        if not title:
            return
        fresh = not refs or any(m["id"] in cx["new_ids"] for m in refs)
        # 调模型的几十秒里可能有人 @Collie 建了单、告警派了单：按现在本群在办的单查重（同步过来的单照旧）
        now_active = {x["id"]: x for x in await tickets.active_in_chat(chat_id)}
        for k in [k for k, x in active.items() if x["chat_id"] == chat_id and k not in now_active]:
            active.pop(k)  # 这期间结束了的
        active.update(now_active)
        dup = next((t for t in active.values() if _same_title(t["title"], title)), None)
        if dup:  # 防重复：同群同一件事还没结束（标题只差空格、符号也算）
            if fresh:  # 模型把补充的话当成了新单：它带的负责人、截止、高优先级补进那张单（那张单已有的不改）
                await _merge_duplicate(cx, dup, a, refs)
            return
        if norm(title) in cx["recent_titles"]:  # 24 小时内刚结束的同一件事
            return
        if not fresh:
            log.info("识别出的「%s」只依据旧消息，不建单", title)
            return
        reporter = oid_of.get(str(a.get("reporter") or "")) or (refs[0]["sender_open_id"] if refs else "")
        t = await tickets.create(
            chat_id, title=title, detail=str(a.get("detail") or ""), priority=str(a.get("priority") or "中"),
            category=str(a.get("category") or ""), equipment=str(a.get("equipment") or ""),
            part=str(a.get("part") or ""), process=str(a.get("process") or ""),
            assignee=oid_of.get(str(a.get("assignee") or ""), ""), reporter=reporter,
            collaborators=_people(a.get("collaborators"), oid_of),
            due_at=_future(tu.parse(a.get("due"))), status="draft", source="chat",
            source_message_ids=[m["message_id"] for m in refs],
            reply_to=refs[-1]["message_id"] if refs else "")
        active[t["id"]] = t
        await _notify(cx, t["id"], a)
        return

    tid = _tid(a)
    if tid is None or tid not in active:
        return
    t = await tickets.get(tid)  # 调模型前读的状态可能已经变了（比如刚被人点了确认建单）：按现在的状态办
    if not t:
        return
    active[tid] = t
    # 只依据旧消息的改动不执行：这些消息上一轮已经处理过，有人撤销了那次改动、退回了单子以后，
    # 模型看到旧消息常会把同样的改动再做一遍（撤销了改派又被改回去）
    stale = bool(refs) and not any(m["id"] in cx["new_ids"] for m in refs)
    if stale and kind in ("update", "resolve", "drop", "accept", "reject"):
        log.info("#%s 的 %s 只依据旧消息，不执行", tid, kind)
        return
    if kind == "update":
        changes: dict = {}
        if a.get("assignee") and oid_of.get(str(a["assignee"])):
            changes["assignee_open_id"] = oid_of[str(a["assignee"])]
        due = _future(tu.parse(a.get("due")))  # 已经过去的时间（说「今天下班前」时已经下班了）不填，免得一改就超时
        if due:
            changes["due_at"] = due
        elif a.get("due"):
            log.info("#%s 模型给的截止 %s 认不出或已经过去，不改", tid, a.get("due"))
        if a.get("priority") in ("高", "中", "低"):
            changes["priority"] = a["priority"]
        if a.get("category") in tickets.CATEGORIES:  # 类别变了：归属的岗位助手跟着换（tickets.update 里重算）
            changes["category"] = a["category"]
        if changes:  # 截止往后推太多会转延期审批，发起人记说这话的人
            await tickets.update(tid, changes, "bot", str(a.get("reason") or ""), notify=t["status"] != "draft",
                                 quote=await _quote(refs, cx["new_ids"], chat_id),
                                 requester=_speaker(refs, cx["new_ids"]))
        add, remove = _people(a.get("collaborators"), oid_of), _people(a.get("remove_collaborators"), oid_of)
        if add or remove:  # 「@赵磊 你也一起看下」「我来配合」「赵磊不用跟了」
            ok, msg = await tickets.set_collaborators(tid, add, remove, "bot",
                                                      quote=await _quote(refs, cx["new_ids"], chat_id))
            if not ok:
                log.info("#%s 协办人没改：%s", tid, msg)
        if a.get("note"):
            await tickets.add_note(tid, str(a["note"]))
        await _notify(cx, tid, a)
    elif kind == "resolve":
        actor = _actor(a, refs, cx) or "bot"  # 提出人自己说的直接结案，所以只认真说了话的人
        await tickets.resolve(tid, actor, str(a.get("result") or ""), str(a.get("cause") or ""))
        active[tid] = await tickets.get(tid) or t  # 同一批里紧跟着的 accept 要看到「待验收」
    elif kind == "drop" and t["status"] == "draft":  # 记在说「不用建」的人头上：bot 是没人确认、过期收起
        await tickets.drop(tid, _actor(a, refs, cx) or "bot", str(a.get("reason") or ""))
    elif kind in ("accept", "reject") and t["status"] == "resolved":
        actor = _actor(a, refs, cx)
        if not actor:
            return
        if kind == "accept":
            ok, msg = await tickets.accept(tid, actor)
        else:
            ok, msg = await tickets.reject(tid, actor, str(a.get("reason") or ""))
        if not ok:
            log.info("#%s %s 没执行：%s", tid, kind, msg)  # 说话的人没有验收权限，就等有权限的人
