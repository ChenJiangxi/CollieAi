"""经验被检验、被提炼。

- 采纳反馈：结案时判断建单时给出的以前做法（经验 E-、标准做法 S-）用没用上；用上了，又没被退回，就算管用。
- 复发提醒：同一设备或件号 30 天内出了第 3 次问题，提醒群负责人该根治了，卡片上可以一键建根治单。
- 标准做法：同类经验攒到 3 条，模型起草一份标准做法，群负责人批准后，新单优先推荐它；
  之后同类的新经验和标准做法对不上时，起草修订版再批。草稿记下整理它的岗位助手（来源经验里署名最多的，
  agents.standard_owner），卡片和请批准的话由它说。
"""

import json
import logging

from . import agents, bg, cards, channels, db, entities, knowledge, llm, people
from . import timeutil as tu
from .expertise import norm, same, variants

log = logging.getLogger(__name__)

RECUR_COUNT = 3
RECUR_DAYS = 30
RECUR_COOLDOWN = 14 * 86400
STANDARD_MIN = 3

USE_SYSTEM = """给你一张已结案工单的处理过程，以及建单时推荐给它的以前做法。逐条判断推荐有没有被用上：处理办法和推荐的做法基本一致，算用上；只是方向相近、具体做法不同，不算。只输出 JSON：
{"uses": [{"ref": "E-3", "used": true, "note": "一句话说明"}]}"""

STD_SYSTEM = """你在帮企业把反复出现的同类问题的处理经验提炼成「标准做法」。给你一条新经验、几条候选的历史经验，以及已有的标准做法（如果有）。
1. 判断候选里哪些和新经验是同一类问题：同设备或同件号，而且现象和处理思路一致。
2. 同类经验（含新的这条）达到 3 条，又没有已批准的标准做法覆盖它们：action 填 create，起草一份标准做法。
3. 已有标准做法覆盖这类问题，但新经验带来了新的有效做法，或者和标准做法矛盾：action 填 revise，起草修订后的完整版本，并写明修订原因。
4. 其他情况 action 填 none。
只输出 JSON：
{"same": ["E-3", "E-7"], "action": "none", "standard_id": 0, "reason": "起草或修订的原因",
 "draft": {"title": "15 字以内", "applies": "适用范围：设备、件号、现象", "steps": ["先……", "再……"], "checks": ["怎么确认处理好了"], "cautions": ["注意事项"]}}
步骤和参数只能来自这些经验，不补充材料里没有的内容。步骤写以后谁来都能照做的通用做法，不写某一次的人名、批次号、数量和到场时间。"""


# ---------- 标准做法的读取和检索 ----------

def std_body(s: dict) -> str:
    steps = " ".join(json.loads(s.get("steps") or "[]"))
    return " ".join([s.get("title") or "", s.get("applies") or "", s.get("equipment") or "", s.get("part") or "",
                     s.get("process") or "", steps])


async def get_standard(sid: int) -> dict | None:
    return await db.fetchone("SELECT * FROM standards WHERE id=?", (sid,))


async def search_standards(query: str, chat_ids: list[str] | None, limit: int = 4,
                           status: str = "approved") -> list[dict]:
    if chat_ids is not None and not chat_ids:
        return []
    expr, short = knowledge._match_expr(query)
    scope, sp = "", []
    if chat_ids is not None:
        scope = f" AND s.chat_id IN ({','.join('?' * len(chat_ids))})"
        sp = list(chat_ids)
    found: dict[int, dict] = {}
    if expr:
        try:
            for r in await db.fetchall(
                    "SELECT s.* FROM standards_fts f JOIN standards s ON s.id=f.rowid WHERE standards_fts MATCH ?"
                    f" AND s.status=?{scope} ORDER BY bm25(standards_fts) LIMIT ?", [expr, status, *sp, limit]):
                found[r["id"]] = r
        except Exception as e:
            log.info("标准做法全文检索失败：%s", e)
    if len(found) < limit and short:
        like = " OR ".join("(s.title || s.applies || s.equipment || s.part) LIKE ?" for _ in short)
        for r in await db.fetchall(f"SELECT s.* FROM standards s WHERE ({like}) AND s.status=?{scope} LIMIT ?",
                                   [f"%{x}%" for x in short] + [status] + sp + [limit]):
            found.setdefault(r["id"], r)
    return list(found.values())[:limit]


async def use_stats(kind: str, ids: list[int]) -> dict[int, dict]:
    """kind 为 experience 或 standard。返回 {id: {"suggested", "used", "worked"}}。"""
    if not ids:
        return {}
    col = "experience_id" if kind == "experience" else "standard_id"
    rows = await db.fetchall(
        f"SELECT {col} AS id, COUNT(*) AS suggested, SUM(used) AS used, SUM(CASE WHEN used=1 AND worked=1 THEN 1 ELSE 0 END)"
        f" AS worked FROM experience_uses WHERE {col} IN ({','.join('?' * len(ids))}) GROUP BY {col}", ids)
    return {r["id"]: {"suggested": r["suggested"], "used": r["used"] or 0, "worked": r["worked"] or 0} for r in rows}


# ---------- 采纳反馈 ----------

async def record_uses(t: dict) -> None:
    """结案后：建单时推荐的以前做法，这次用没用上、管不管用。"""
    ids = json.loads(t.get("similar_ids") or "{}") if (t.get("similar_ids") or "").startswith("{") else {}
    exp_ids, std_ids = ids.get("e") or [], ids.get("s") or []
    if not (exp_ids or std_ids):
        return
    if await db.fetchone("SELECT 1 FROM experience_uses WHERE ticket_id=?", (t["id"],)):
        return
    refs: dict[str, tuple[str, int]] = {}
    lines = []
    for eid in exp_ids:
        e = await db.fetchone("SELECT * FROM experiences WHERE id=?", (eid,))
        if e:
            refs[f"E-{eid}"] = ("experience", eid)
            lines.append(f"E-{eid}：{e['title']}；处理：{e['action']}")
    for sid in std_ids:
        s = await get_standard(sid)
        if s:
            refs[f"S-{sid}"] = ("standard", sid)
            lines.append(f"S-{sid}：{s['title']}；步骤：{'；'.join(json.loads(s['steps'] or '[]'))}")
    if not refs:
        return
    # 退回返工和会签不同意都算「没管用」
    rejected = [e for e in await db.fetchall("SELECT kind, detail FROM ticket_events WHERE ticket_id=? "
                                             "AND kind IN ('reject', 'sign')", (t["id"],))
                if e["kind"] == "reject" or db.json_dict(e["detail"]).get("ok") is False]
    worked = 0 if rejected else 1
    notes = "；".join(n["text"] for n in json.loads(t.get("notes") or "[]"))
    material = (f"工单 #{t['id']} {t['title']}\n描述：{t.get('detail') or '无'}\n处理结果：{t.get('result') or '无'}\n"
                f"原因：{t.get('cause') or '无'}\n进展：{notes or '无'}\n\n建单时推荐的做法：\n" + "\n".join(lines))
    try:
        data = await llm.json_call(USE_SYSTEM, material, purpose="use")
    except llm.LLMError as e:
        log.warning("#%s 判断采纳情况失败：%s", t["id"], e)
        return
    for u in data.get("uses") or []:
        ref = str(u.get("ref") or "").upper().replace(" ", "")
        if ref not in refs:
            continue
        kind, rid = refs[ref]
        used = 1 if u.get("used") else 0
        await db.execute(
            "INSERT INTO experience_uses(ticket_id, experience_id, standard_id, used, worked, note, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (t["id"], rid if kind == "experience" else None, rid if kind == "standard" else None, used,
             worked if used else None, str(u.get("note") or "")[:200], tu.now()))


# ---------- 复发提醒 ----------

async def check_recurrence(t: dict) -> None:
    """工单确认后：同一设备或件号 30 天内出了第 3 次问题，就提醒群负责人。"""
    scope = await people.knowledge_chats(t["chat_id"])
    since = tu.now() - RECUR_DAYS * 86400
    for kind, label in (("equipment", "设备"), ("part", "件号")):
        value = t.get(kind) or ""
        if not norm(value):
            continue
        if kind == "equipment" and entities.AREA.search(value.strip()):
            continue  # 写的是整条线、整个车间：线上不同件号的问题不算同一个问题反复出，交给下面的件号判断
        # 只取同设备（同件号）的单：以前把知识范围内 30 天的单全取出来再逐张比，每确认一张单都要读几千行
        names = await variants(kind, value)
        if not names:
            continue
        hits = await db.fetchall(
            f"SELECT * FROM tickets WHERE {kind} IN ({','.join('?' * len(names))}) "
            f"AND chat_id IN ({','.join('?' * len(scope))}) AND created_at>? "
            "AND status IN ('open','resolved','closed') ORDER BY created_at", [*names, *scope, since])
        if kind == "equipment" and t.get("category"):  # 设备常写成整条线，同设备还要同类问题才算复发
            hits = [r for r in hits if not r["category"] or r["category"] == t["category"]]
        if len(hits) < RECUR_COUNT:
            continue
        key = f"{kind}:{norm(value)}"
        last = await db.fetchone("SELECT last_at FROM recurrence_alerts WHERE key=? AND chat_id=?", (key, t["chat_id"]))
        if last and tu.now() - last["last_at"] < RECUR_COOLDOWN:
            continue
        await db.execute("INSERT INTO recurrence_alerts(key, chat_id, last_at) VALUES(?,?,?) "
                         "ON CONFLICT(key, chat_id) DO UPDATE SET last_at=excluded.last_at", (key, t["chat_id"], tu.now()))
        # 只认同设备或同件号的标准做法：全文检索按字面也会搜到「冲压 B 线」上别的问题的做法
        std = [x for x in await search_standards(value, scope, 5) if same(value, x[kind])]
        targets = await people.escalation_targets(t["chat_id"])
        card = cards.recurrence_card(label, value, hits, std[0] if std else None, t["id"])
        # 复发提醒由管复发巡检的岗位助手说（设备反复出问题找设备助手，件号找质量助手；这张单的助手管复发就它说）
        speaker = agents.recurrence_speaker(t, kind)
        try:
            with channels.speaking_as(speaker):
                mid = await (channels.reply_card(t["card_message_id"], card) if t.get("card_message_id")
                             else channels.send_card(t["chat_id"], card))
                if targets:
                    await channels.reply_text(mid, " ".join(channels.at(x) for x in targets)
                                            + f" {label}「{value}」{RECUR_DAYS} 天内第 {len(hits)} 次出问题，请看一下要不要安排根治。")
        except channels.ChannelError as e:
            log.warning("发复发提醒失败：%s", e)
            return
        from . import patrol
        await patrol.record(speaker, t["chat_id"], "recurrence", key, t["id"],
                            f"{label}「{value}」{RECUR_DAYS} 天内第 {len(hits)} 次出问题")
        return  # 一张单只提醒一次


async def create_rootfix(source_tid: int, actor: str) -> tuple[bool, str]:
    """复发提醒卡片上的「建根治单」。"""
    from . import tickets

    t = await tickets.get(source_tid)
    if not t:
        return False, "找不到原工单"
    if not await people.is_manager(t["chat_id"], actor):
        return False, "群主、群负责人或管理员才能建根治单"
    once = f"rootfix:{source_tid}"
    if not await db.claim(once):
        done = await db.kv_get(once)
        if not done:
            return False, "正在建，稍等"
        if (await tickets.get(int(done)) or {}).get("status") != "dropped":
            return False, f"已经建过根治单 #{done}"
    key = t.get("equipment") or t.get("part") or t["title"]
    try:
        new = await tickets.create(
            t["chat_id"], title=f"根治：{key} 反复出问题"[:40],
            detail=f"{RECUR_DAYS} 天内多次出问题，最近一次是 #{t['id']}「{t['title']}」。查清根本原因，定下长期措施。",
            priority="高", category="改进", equipment=t.get("equipment") or "", part=t.get("part") or "",
            process=t.get("process") or "", assignee=actor, reporter=actor, due_at=tu.now() + 7 * 86400,
            status="open", source="ask", actor=actor)
    except Exception:
        await db.release(once)
        raise
    await db.kv_set(once, new["id"])
    return True, f"已建根治单 #{new['id']}"


# ---------- 标准做法 ----------

async def consider(e: dict) -> None:
    """新经验入库后：同类经验够了就起草标准做法，已有标准做法对不上就起草修订版。"""
    scope = await people.knowledge_chats(e["chat_id"])
    q = " ".join(str(e.get(k) or "") for k in ("title", "equipment", "part", "symptom"))
    cands = [c for c in await knowledge.search(q, 10, scope) if c["id"] != e["id"]]
    cands = [c for c in cands if (e.get("equipment") and same(e["equipment"], c["equipment"]))
             or (e.get("part") and same(e["part"], c["part"]))]
    stds = [s for s in await search_standards(q, scope, 3)
            if (e.get("equipment") and same(e["equipment"], s["equipment"])) or (e.get("part") and same(e["part"], s["part"]))]
    if len(cands) < STANDARD_MIN - 1 and not stds:
        return  # 同类不够，也没有可修订的标准做法：不用调模型
    same_kind = [(k, e[k]) for k in ("equipment", "part") if e.get(k)]
    if same_kind and await db.fetchone(
            "SELECT 1 FROM standards WHERE status='draft' AND chat_id IN "
            f"({','.join('?' * len(scope))}) AND ({' OR '.join(f'{k}=?' for k, _ in same_kind)}) AND created_at>?",
            [*scope, *(v for _, v in same_kind), tu.now() - 7 * 86400]):
        return  # 同类已有一份等批准的草稿
    fmt = lambda x: (f"E-{x['id']}｜{x['title']}｜设备 {x['equipment'] or '—'}｜件号 {x['part'] or '—'}｜现象 {x['symptom'][:100]}"
                     f"｜原因 {x['cause'][:80]}｜处理 {x['action'][:200]}")
    material = "新经验：\n" + fmt(e) + "\n\n候选的历史经验：\n" + ("\n".join(fmt(c) for c in cands) or "（无）")
    if stds:
        material += "\n\n已有的标准做法：\n" + "\n".join(
            f"S-{s['id']}（v{s['version']}）｜{s['title']}｜适用 {s['applies']}｜步骤 {'；'.join(json.loads(s['steps'] or '[]'))}"
            for s in stds)
    try:
        data = await llm.json_call(STD_SYSTEM, material, purpose="standard")
    except llm.LLMError as ex:
        log.warning("起草标准做法失败：%s", ex)
        return
    action = data.get("action")
    draft = data.get("draft") or {}
    same_ids = []
    for ref in data.get("same") or []:
        try:
            same_ids.append(int(str(ref).upper().replace("E-", "")))
        except ValueError:
            continue
    same_ids = [i for i in same_ids if i in {c["id"] for c in cands}]
    if not draft.get("title") or not draft.get("steps"):
        return
    supersedes = None
    if action == "create":
        if len(same_ids) + 1 < STANDARD_MIN:
            return
    elif action == "revise":
        try:
            supersedes = int(str(data.get("standard_id") or 0).upper().replace("S-", ""))
        except ValueError:
            return
        if supersedes not in {s["id"] for s in stds}:
            return
    else:
        return
    await create_draft(e, draft, [*same_ids, e["id"]], str(data.get("reason") or ""), supersedes)


def _list(v) -> list[str]:
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()][:12]
    return [str(v).strip()] if v else []


async def create_draft(e: dict, draft: dict, exp_ids: list[int], reason: str, supersedes: int | None) -> dict:
    now = tu.now()
    version = 1
    old = await get_standard(supersedes) if supersedes else None
    if supersedes:
        version = (old or {}).get("version", 1) + 1
    row = {"title": str(draft["title"])[:60], "equipment": e.get("equipment") or "", "part": e.get("part") or "",
           "process": e.get("process") or "", "applies": str(draft.get("applies") or "")[:300],
           "steps": json.dumps(_list(draft.get("steps")), ensure_ascii=False),
           "experience_ids": json.dumps(sorted(set(exp_ids)))}
    # 知识署名：来源经验里哪个助手整理得最多就归它；修订版都没署名时沿用旧版的
    agent = await agents.standard_owner(row) or ((old or {}).get("agent") or "")
    sid = await db.execute(
        "INSERT INTO standards(chat_id, title, equipment, part, process, applies, steps, checks, cautions, experience_ids,"
        " status, version, supersedes, reason, agent, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?, 'draft',?,?,?,?,?,?)",
        (e["chat_id"], row["title"], row["equipment"], row["part"], row["process"], row["applies"], row["steps"],
         json.dumps(_list(draft.get("checks")), ensure_ascii=False),
         json.dumps(_list(draft.get("cautions")), ensure_ascii=False), row["experience_ids"],
         version, supersedes, reason[:300], agent, now, now))
    s = await get_standard(sid)
    targets = await people.escalation_targets(e["chat_id"])
    try:
        with agents.speaking(s):  # 由整理它的岗位助手发草稿、请人批准
            mid = await channels.send_card(e["chat_id"], cards.standard_card(s))
            await db.execute("UPDATE standards SET card_message_id=? WHERE id=?", (mid, sid))
            if targets:
                what = f"修订标准做法 S-{supersedes}" if supersedes else "起草了一份标准做法"
                await channels.reply_text(mid, " ".join(channels.at(x) for x in targets)
                                        + f" 同类问题的经验攒够了，{what}，请看一下要不要批准。")
    except channels.ChannelError as ex:
        log.warning("发标准做法卡片失败：%s", ex)
    if agent:  # 助手每天小结里说一句「起草了标准做法 S-3」；第 24 项统计也读它
        from . import patrol
        await patrol.record(agent, e["chat_id"], "standard", f"S-{sid}", None,
                            f"S-{sid}「{row['title']}」" + (f"（修订 S-{supersedes}）" if supersedes else ""))
    return s


async def decide_standard(sid: int, actor: str, approve: bool) -> tuple[bool, str]:
    s = await get_standard(sid)
    if not s or s["status"] != "draft":
        return False, "这份草稿已经处理过了"
    if not await people.is_manager(s["chat_id"], actor):
        return False, "群主、群负责人或管理员才能批准"
    now = tu.now()
    if approve:
        # 带条件更新：两个人同时点批准，只有一个能改成功（另一个再插一次全文索引会报主键冲突）
        if not await db.update("UPDATE standards SET status='approved', approved_by=?, approved_at=?, updated_at=? "
                               "WHERE id=? AND status='draft'", (actor, now, now, sid)):
            return False, "这份草稿已经处理过了"
        await db.execute("INSERT INTO standards_fts(rowid, body) VALUES(?, ?)", (sid, std_body(s)))
        if s.get("supersedes") and await db.update(
                "UPDATE standards SET status='superseded', updated_at=? WHERE id=? AND status='approved'",
                (now, s["supersedes"])):
            old = await get_standard(s["supersedes"])
            if old and old.get("card_message_id"):
                try:
                    with agents.speaking(old):
                        await channels.patch_card(old["card_message_id"], cards.standard_card(old))
                except channels.ChannelError:
                    pass
    elif not await db.update("UPDATE standards SET status='rejected', approved_by=?, updated_at=? "
                             "WHERE id=? AND status='draft'", (actor, now, sid)):
        return False, "这份草稿已经处理过了"
    await _patch_standard(sid)
    return True, "已批准，之后同类问题优先推荐这份做法" if approve else "已标记不采用"


async def _patch_standard(sid: int) -> None:
    s = await get_standard(sid)
    if s and s.get("card_message_id"):
        try:
            with agents.speaking(s):  # 和发草稿时同一个发言身份，卡片标题的助手名字不会被改掉
                await channels.patch_card(s["card_message_id"], cards.standard_card(s))
        except channels.ChannelError:
            pass


async def retire_standard(sid: int, actor: str, reason: str = "") -> tuple[bool, str]:
    """停用一份在用的标准做法：之后不再优先推荐，也不再提议修订。群主、群负责人或管理员可以停用。"""
    s = await get_standard(sid)
    if not s or s["status"] != "approved":
        return False, "这份标准做法不在用"
    if not await people.is_manager(s["chat_id"], actor):
        return False, "群主、群负责人或管理员才能停用"
    now = tu.now()
    if not await db.update("UPDATE standards SET status='retired', retired_at=?, retired_by=?, retired_reason=?, "
                           "updated_at=? WHERE id=? AND status='approved'", (now, actor, reason.strip()[:200], now, sid)):
        return False, "这份标准做法不在用"
    log.info("标准做法 S-%s 停用（%s）%s", sid, actor, reason)
    await _patch_standard(sid)
    return True, "已停用，之后不再优先推荐"


async def restore_standard(sid: int, actor: str) -> tuple[bool, str]:
    """恢复停用的标准做法。已经有新版在用（停用后又批准了修订版）就不能恢复，免得两版同时推荐。"""
    s = await get_standard(sid)
    if not s or s["status"] != "retired":
        return False, "这份标准做法没有停用"
    if not await people.is_manager(s["chat_id"], actor):
        return False, "群主、群负责人或管理员才能恢复"
    newer = await db.fetchone("SELECT id FROM standards WHERE supersedes=? AND status='approved'", (sid,))
    if newer:
        return False, f"已经有新版 S-{newer['id']} 在用，不能再恢复旧版"
    if not await db.update("UPDATE standards SET status='approved', retired_at=0, retired_by='', retired_reason='', "
                           "updated_at=? WHERE id=? AND status='retired'", (tu.now(), sid)):
        return False, "这份标准做法没有停用"
    await _patch_standard(sid)  # 全文索引在批准时建过，停用时没删，恢复不用重建
    return True, "已恢复，同类问题会重新优先推荐"


def after_archive(t: dict, e: dict | None) -> None:
    """结案存经验之后的两件事，都在后台跑。"""
    bg.spawn(record_uses(t), f"uses_{t['id']}")
    if e:
        bg.spawn(consider(e), f"standard_{e['id']}")
