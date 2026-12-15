"""群里定下的决定和规矩（「以后 B2312 批次的料先抽检再上线」）：记下来，能查、能撤、能被新规矩替换。

识别出来直接记，同时发一张卡片，记错了点「撤销」。规矩跟经验一样按群的共享范围检索。
"""

import json
import logging

from . import agents, cards, channels, db, entities, identity, knowledge, people
from . import timeutil as tu
from .expertise import same

log = logging.getLogger(__name__)


def _body(d: dict) -> str:
    return " ".join(str(d.get(k) or "") for k in ("content", "reason", "subject", "equipment", "part", "process"))


async def get(did: int) -> dict | None:
    return await db.fetchone("SELECT * FROM decisions WHERE id=?", (did,))


def parse_id(v) -> int | None:
    """规矩编号：模型可能给 3、"3"、"D-3"。认不出返回 None。"""
    try:
        n = int(str(v or "").strip().upper().replace("D-", "").lstrip("#"))
    except ValueError:
        return None
    return n if n > 0 else None


async def can_change(d: dict, actor: str) -> bool:
    """撤销、停用、替换一条规矩：定规矩的人、群负责人或管理员；机器人按群聊识别时也可以。"""
    return actor == "bot" or identity.same(actor, d["decided_by"] or "") or await people.is_manager(d["chat_id"], actor)


async def active_in_chat(chat_id: str, limit: int = 20) -> list[dict]:
    return await db.fetchall("SELECT * FROM decisions WHERE chat_id=? AND status='active' ORDER BY id DESC LIMIT ?",
                             (chat_id, limit))


async def record(chat_id: str, content: str, decided_by: str = "", equipment: str = "", part: str = "",
                 process: str = "", source_message_ids: list[str] | None = None, replaces: int | None = None,
                 reply_to: str = "", reason: str = "", evidence: list[int] | None = None,
                 subject_kind: str = "", subject: str = "") -> dict | None:
    content = content.strip()
    if not content:
        return None
    if await duplicate_of(chat_id, content):  # 同一条已经记过
        return None
    now = tu.now()
    equipment = await entities.canonical("设备", equipment)
    part = await entities.canonical("件号", part)
    did = await db.execute(
        "INSERT INTO decisions(chat_id, content, equipment, part, process, decided_by, source_message_ids, created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (chat_id, content[:300], equipment, part, process, decided_by, json.dumps(source_message_ids or []), now))
    if subject_kind in ("客户", "项目", "供应商") and subject.strip():  # 针对某个客户、项目、供应商的约定
        subject = await entities.canonical(subject_kind, subject)
        await db.execute("UPDATE decisions SET subject_kind=?, subject=? WHERE id=?", (subject_kind, subject, did))
    if reason or evidence:  # 为什么定这条：原话里的理由，或者起因工单
        await db.execute("UPDATE decisions SET reason=?, evidence=?, reviewed_at=? WHERE id=?",
                         (reason[:300], json.dumps(evidence or []), now, did))
    else:
        await db.execute("UPDATE decisions SET reviewed_at=? WHERE id=?", (now, did))
    d = await get(did)
    if d.get("subject"):  # 别名也放进检索，问「西南那边」也能找到
        e = await entities.resolve(d["subject_kind"], d["subject"])
        d = {**d, "subject": " ".join([d["subject"], *json.loads((e or {}).get("aliases") or "[]")])}
    await db.execute("INSERT INTO decisions_fts(rowid, body) VALUES(?, ?)", (did, _body(d)))
    old = None
    replaces = parse_id(replaces)
    if replaces:
        old = await get(replaces)
        if old and old["chat_id"] == chat_id and old["status"] == "active":
            await db.execute("UPDATE decisions SET status='superseded', superseded_by=?, ended_at=? WHERE id=?",
                             (did, now, old["id"]))
            if old.get("card_message_id"):
                await _patch(await get(old["id"]))
        else:
            old = None
    card = cards.decision_card(d, old)
    try:
        mid = await (channels.reply_card(reply_to, card) if reply_to else channels.send_card(chat_id, card))
        await db.execute("UPDATE decisions SET card_message_id=? WHERE id=?", (mid, did))
    except channels.ChannelError as e:
        log.warning("发规矩卡片失败：%s", e)
    return await get(did)


async def duplicate_of(chat_id: str, content: str) -> dict | None:
    """本群在用的规矩里有没有说的是同一件事：字面相同或互相包含；或者里面的数字完全一样（批次、数量、温度），
    用字又重合六成以上。数字不同的（B2312 和 B2313、抽 5 件和抽 10 件）不算同一条。"""
    import re
    from .expertise import norm
    a = norm(content)
    if not a:
        return None
    nums_a = set(re.findall(r"\d+", a))
    for d in await active_in_chat(chat_id, 50):
        b = norm(d["content"])
        if a == b or a in b or b in a:
            return d
        sa, sb = set(a), set(b)
        if nums_a == set(re.findall(r"\d+", b)) and sa and sb and len(sa & sb) / len(sa | sb) >= 0.6:
            return d
    return None


async def _patch(d: dict) -> None:
    if d and d.get("card_message_id"):
        try:
            await channels.patch_card(d["card_message_id"], cards.decision_card(d))
        except channels.ChannelError as e:
            log.warning("更新规矩卡片失败：%s", e)


async def end(did: int, actor: str, how: str = "revoked", reason: str = "") -> tuple[bool, str]:
    """撤销（记错了）或停用（不再执行）。定规矩的人、群负责人或管理员可以；机器人按群聊识别时也可以。
    reason 是看板上停用时填的原因，写在卡片上。"""
    d = await get(did)
    if not d or d["status"] != "active":
        return False, "这条规矩已经不在用了"
    if not await can_change(d, actor):
        return False, "只有定这条规矩的人、群负责人或管理员能撤"
    if not await db.update("UPDATE decisions SET status=?, ended_at=?, ended_by=?, end_reason=? WHERE id=? AND status='active'",
                           (how, tu.now(), actor, reason.strip()[:200], did)):
        return False, "这条规矩已经不在用了"
    await _patch(await get(did))
    return True, "已撤销" if how == "revoked" else "已停用"


async def search(query: str, chat_ids: list[str] | None, limit: int = 8, include_ended: bool = False) -> list[dict]:
    if chat_ids is not None and not chat_ids:
        return []
    expr, short = knowledge._match_expr(query)
    status = "" if include_ended else " AND d.status='active'"
    scope, sp = "", []
    if chat_ids is not None:
        scope = f" AND d.chat_id IN ({','.join('?' * len(chat_ids))})"
        sp = list(chat_ids)
    found: dict[int, dict] = {}
    if expr:
        try:
            for r in await db.fetchall(
                    "SELECT d.* FROM decisions_fts f JOIN decisions d ON d.id=f.rowid WHERE decisions_fts MATCH ?"
                    f"{status}{scope} ORDER BY bm25(decisions_fts) LIMIT ?", [expr, *sp, limit]):
                found[r["id"]] = r
        except Exception as e:
            log.info("规矩全文检索失败，改用 LIKE：%s", e)
    if len(found) < limit and short:
        like = " OR ".join("(d.content || d.equipment || d.part || d.process) LIKE ?" for _ in short)
        for r in await db.fetchall(f"SELECT d.* FROM decisions d WHERE ({like}){status}{scope} ORDER BY d.id DESC LIMIT ?",
                                   [f"%{x}%" for x in short] + sp + [limit]):
            found.setdefault(r["id"], r)
    return list(found.values())[:limit]


async def related(t: dict, chat_ids: list[str] | None) -> list[dict]:
    """和一张工单同设备、同件号，或者工单里提到了约定对象（客户、项目、供应商）的规矩。"""
    params: list = []
    scope = ""
    if chat_ids is not None:
        if not chat_ids:
            return []
        scope = f" AND chat_id IN ({','.join('?' * len(chat_ids))})"
        params = list(chat_ids)
    rows = await db.fetchall(f"SELECT * FROM decisions WHERE status='active'{scope} ORDER BY id DESC LIMIT 200", params)
    text = f"{t.get('title') or ''} {t.get('detail') or ''}"
    out = []
    for d in rows:
        if (t.get("equipment") and same(t["equipment"], d["equipment"])) or (t.get("part") and same(t["part"], d["part"])):
            out.append(d)
        elif d.get("subject"):
            e = await entities.resolve(d["subject_kind"], d["subject"])
            names = [d["subject"], *json.loads((e or {}).get("aliases") or "[]")]
            if any(n and n in text for n in names):
                out.append(d)
    return out[:3]


async def line(d: dict) -> str:
    who = await people.name_of(d["decided_by"], d["chat_id"]) if d.get("decided_by") else "群里"
    why = f"；为什么：{d['reason']}" if d.get("reason") else ""
    about = f"［{d['subject_kind']}：{d['subject']}］" if d.get("subject") else ""
    return f"D-{d['id']} {about}{d['content']}（{who}，{tu.local(d['created_at']).strftime('%m-%d')}{why}）"


async def breach(did: int, chat_id: str, note: str, message_ids: list[str], reply_to: str = "") -> None:
    """有人没按规矩做：在那条消息下面温和地提醒一句，记一笔（看板上能看到每条规矩被提醒过几次）。
    提醒由管「规矩」巡检的岗位助手说（内置是质量助手），没人管就是 Collie。"""
    d = await get(did)
    if not d or d["status"] != "active":
        return
    recent = await db.fetchone("SELECT 1 FROM decision_breaches WHERE decision_id=? AND chat_id=? AND created_at>?",
                               (did, chat_id, tu.now() - 3600))
    await db.execute("INSERT INTO decision_breaches(decision_id, chat_id, note, message_ids, created_at) VALUES(?,?,?,?,?)",
                     (did, chat_id, note[:200], json.dumps(message_ids), tu.now()))
    if recent:  # 一小时内提醒过同一条，就只记不说
        return
    why = f"（{d['reason']}）" if d.get("reason") else ""
    text = f"提醒一下，按规矩 D-{did}：{d['content']}{why}"
    owner = agents.duty_owner("rules")
    try:
        with channels.speaking_as(owner):
            await (channels.reply_text(reply_to, text) if reply_to else channels.send_text(chat_id, text))
    except channels.ChannelError as e:
        log.warning("发规矩提醒失败：%s", e)
        return
    from . import patrol
    content = d["content"] if len(d["content"]) <= 16 else d["content"][:15] + "…"
    await patrol.record(owner, chat_id, "breach", str(did), None, f"D-{did}「{content}」")


async def breach_counts(chat_ids: list[str] | None, since: int) -> dict[int, int]:
    scope, sp = "", []
    if chat_ids is not None:
        if not chat_ids:
            return {}
        scope = f" AND chat_id IN ({','.join('?' * len(chat_ids))})"
        sp = list(chat_ids)
    rows = await db.fetchall(f"SELECT decision_id, COUNT(*) AS n FROM decision_breaches WHERE created_at>=?{scope} "
                             "GROUP BY decision_id", [since, *sp])
    return {r["decision_id"]: r["n"] for r in rows}
