"""经验库：结案时把处理过程整理成一条经验；新问题出现时找相似的历史处置。

检索用 SQLite FTS5 的 trigram 分词（按三个字一组匹配，中文不用分词器），再让模型挑真正相关的。
"""

import json
import logging
import re

from . import bg, bitable, db, llm, prompts
from . import timeutil as tu

log = logging.getLogger(__name__)


def _body(e: dict) -> str:
    return " ".join(str(e.get(k) or "") for k in
                    ("title", "symptom", "cause", "action", "equipment", "part", "process", "keywords"))


async def _related_messages(t: dict, limit: int = 40) -> list[dict]:
    ids = json.loads(t.get("source_message_ids") or "[]")
    params: list = [t["chat_id"]]
    cond = []
    if t.get("card_message_id"):
        cond.append("parent_id=? OR root_id=?")
        params += [t["card_message_id"], t["card_message_id"]]
    if ids:
        cond.append(f"message_id IN ({','.join('?' * len(ids))})")
        params += ids
    if not cond:
        return []
    return await db.fetchall(
        f"SELECT * FROM messages WHERE chat_id=? AND ({' OR '.join(cond)}) ORDER BY id LIMIT {limit}", params)


async def archive(t: dict) -> dict | None:
    """把一张已结案工单存成一条经验，返回经验记录。"""
    from . import people

    msgs = await _related_messages(t)
    lines = []
    for m in msgs:
        name = await people.name_of(m["sender_open_id"], t["chat_id"]) if m["sender_type"] == "user" else "其他机器人"
        lines.append(f"{tu.fmt_model(m['created_at'])} {name}：{m['text'][:400]}")
    notes = json.loads(t.get("notes") or "[]")
    material = "\n".join([
        f"工单 #{t['id']}：{t['title']}",
        f"描述：{t.get('detail') or '无'}",
        f"设备：{t.get('equipment') or '无'}；件号：{t.get('part') or '无'}；工序：{t.get('process') or '无'}",
        f"处理结果：{t.get('result') or '无'}",
        f"原因：{t.get('cause') or '无'}",
        "进展：" + ("；".join(n["text"] for n in notes) or "无"),
        "相关消息：",
        *(lines or ["无"]),
    ])
    data: dict = {}
    try:
        data = await llm.json_call(prompts.ARCHIVE_SYSTEM, material)
    except llm.LLMError as e:
        log.warning("整理经验 #%s 失败，按工单原文存：%s", t["id"], e)
    def text(key: str) -> str:  # 模型有时把字段给成数组或数字
        v = data.get(key)
        if isinstance(v, list):
            return " ".join(str(x) for x in v if x)
        return str(v).strip() if v not in (None, "") else ""

    data = {k: text(k) for k in ("title", "symptom", "cause", "action", "equipment", "part", "process", "keywords")}
    start = t.get("confirmed_at") or t["created_at"]
    end = t.get("resolved_at") or t.get("closed_at") or tu.now()
    e = {
        "ticket_id": t["id"],
        "chat_id": t["chat_id"],
        "title": (data.get("title") or t["title"])[:60],
        "symptom": data.get("symptom") or t.get("detail") or "",
        "cause": data.get("cause") or t.get("cause") or "未说明",
        "action": data.get("action") or t.get("result") or "",
        "equipment": data.get("equipment") or t.get("equipment") or "",
        "part": data.get("part") or t.get("part") or "",
        "process": data.get("process") or t.get("process") or "",
        "keywords": data.get("keywords") or "",
        "duration_seconds": max(0, end - start),
        "handler_open_id": t.get("assignee_open_id") or "",
        "reporter_open_id": t.get("reporter_open_id") or "",
        "created_at": tu.now(),
    }
    cols = list(e.keys())
    eid = await db.execute(f"INSERT INTO experiences({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                           [e[c] for c in cols])
    e["id"] = eid
    await db.execute("INSERT INTO experiences_fts(rowid, body) VALUES(?, ?)", (eid, _body(e)))
    bg.spawn(bitable.sync_experience(e), "sync_experience")
    return e


def _match_expr(text: str) -> tuple[str, list[str]]:
    """把查询拆成 trigram 能匹配的三字片段（OR 起来），两个字的词留给 LIKE。"""
    segs = [s for s in re.split(r"[\s，。,.;；:：、/（）()「」\"'!！?？\-]+", text) if s]
    grams: list[str] = []
    short: list[str] = []
    for s in segs:
        if len(s) < 3:
            if len(s) == 2:
                short.append(s)
            continue
        if re.fullmatch(r"[A-Za-z0-9_.+-]+", s):  # 英文和编号整体匹配
            grams.append(s)
            continue
        for i in range(len(s) - 2):
            grams.append(s[i:i + 3])
    seen: list[str] = []
    for g in grams:
        if g not in seen:
            seen.append(g)
    seen = seen[:48]
    expr = " OR ".join('"' + g.replace('"', '""') + '"' for g in seen)
    return expr, short[:8]


async def search(query: str, limit: int = 8, chat_ids: list[str] | None = None) -> list[dict]:
    """chat_ids：只在这些群沉淀的经验里找；None 表示不限（只给全局管理员用）。"""
    if chat_ids is not None and not chat_ids:
        return []
    expr, short = _match_expr(query)
    scope_sql, scope_params = "", []
    if chat_ids is not None:
        scope_sql = f" AND e.chat_id IN ({','.join('?' * len(chat_ids))})"
        scope_params = list(chat_ids)
    found: dict[int, dict] = {}
    if expr:
        try:
            rows = await db.fetchall(
                "SELECT e.* FROM experiences_fts f JOIN experiences e ON e.id=f.rowid "
                f"WHERE experiences_fts MATCH ?{scope_sql} ORDER BY bm25(experiences_fts) LIMIT ?",
                [expr, *scope_params, limit])
            for r in rows:
                found[r["id"]] = r
        except Exception as e:  # 查询串里有 FTS 不认的字符时退到 LIKE
            log.info("全文检索失败，改用 LIKE：%s", e)
    if len(found) < limit and short:
        like = " OR ".join("(e.title || e.symptom || e.action || e.equipment || e.part || e.process || e.keywords) LIKE ?"
                           for _ in short)
        rows = await db.fetchall(f"SELECT e.* FROM experiences e WHERE ({like}){scope_sql} ORDER BY e.id DESC LIMIT ?",
                                 [f"%{x}%" for x in short] + scope_params + [limit])
        for r in rows:
            found.setdefault(r["id"], r)
    return list(found.values())[:limit]


async def similar_for(t: dict) -> str:
    """新工单的「以前类似的」：返回给卡片用的几行文字，没有就空字符串。"""
    if not await db.fetchone("SELECT 1 FROM experiences LIMIT 1"):
        return ""
    from . import people

    q = " ".join(str(t.get(k) or "") for k in ("title", "equipment", "part", "process", "detail"))
    cands = await search(q, 8, await people.knowledge_chats(t["chat_id"]))
    if not cands:
        return ""
    listing = "\n".join(
        f"E-{c['id']}｜{c['title']}｜设备 {c['equipment'] or '—'}｜件号 {c['part'] or '—'}｜现象 {c['symptom'][:80]}"
        f"｜原因 {c['cause'][:60]}｜处理 {c['action'][:120]}" for c in cands)
    newp = f"{t['title']}｜设备 {t.get('equipment') or '—'}｜件号 {t.get('part') or '—'}｜{(t.get('detail') or '')[:200]}"
    try:
        data = await llm.json_call(prompts.SIMILAR_SYSTEM, f"新问题：{newp}\n\n历史经验：\n{listing}")
    except llm.LLMError as e:
        log.warning("挑相似经验失败：%s", e)
        return ""
    by_id = {c["id"]: c for c in cands}
    lines = []
    for p in (data.get("picks") or [])[:3]:
        try:
            c = by_id.get(int(str(p.get("id")).replace("E-", "")))
        except (TypeError, ValueError):
            continue
        if not c:
            continue
        src = f"#{c['ticket_id']}，" if c.get("ticket_id") else ""
        lines.append(f"· E-{c['id']} {c['title']}（{src}用时 {tu.duration(c.get('duration_seconds'))}）："
                     f"{p.get('hint') or c['action'][:80]}")
    return "\n".join(lines)
