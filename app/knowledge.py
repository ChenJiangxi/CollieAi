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
        data = await llm.json_call(prompts.ARCHIVE_SYSTEM, material, purpose="archive")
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
        "agent": t.get("agent") or "",  # 知识署名：结案时跟这张单的岗位助手整理的，空是 Collie
        "created_at": tu.now(),
    }
    from . import entities
    await entities.canonical_fields(e)
    cols = list(e.keys())
    eid = await db.execute(f"INSERT INTO experiences({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                           [e[c] for c in cols])
    e["id"] = eid
    await db.execute("INSERT INTO experiences_fts(rowid, body) VALUES(?, ?)", (eid, _body(e)))
    bg.spawn(bitable.sync_experience(e), "sync_experience")
    return e


async def mark_outdated(eid: int, actor: str, outdated: bool = True, reason: str = "") -> tuple[bool, str]:
    """把一条经验标成「过时」（做法不对了、设备换了），之后不再推荐；也可以取消。
    群主、群负责人、管理员可以改；没有群的经验只有全局管理员能改。"""
    from . import people

    e = await db.fetchone("SELECT * FROM experiences WHERE id=?", (eid,))
    if not e:
        return False, "没有这条经验"
    allowed = await people.is_manager(e["chat_id"], actor) if e.get("chat_id") else people.is_admin(actor)
    if not allowed:
        return False, "群主、群负责人或管理员才能改"
    if outdated:
        if not await db.update("UPDATE experiences SET outdated_at=?, outdated_by=?, outdated_reason=? "
                               "WHERE id=? AND outdated_at=0", (tu.now(), actor, reason.strip()[:200], eid)):
            return False, "这条经验已经标过过时了"
    elif not await db.update("UPDATE experiences SET outdated_at=0, outdated_by='', outdated_reason='' "
                             "WHERE id=? AND outdated_at!=0", (eid,)):
        return False, "这条经验没有标过时"
    log.info("经验 E-%s %s（%s）%s", eid, "标为过时" if outdated else "恢复推荐", actor, reason)
    bg.spawn(bitable.sync_experience(e), "sync_experience")
    return True, "已标为过时，之后不再推荐" if outdated else "已恢复，之后会照常推荐"


async def domain(agent_key: str, chat_ids: list[str] | None, limit: int = 5) -> dict:
    """一个岗位助手整理的知识（只算 chat_ids 这些群里的，None 不限）：在用的标准做法、等批准的草稿、
    在用的经验条数和最近几条。问答时告诉助手它手里有什么，看板岗位助手页也用。"""
    out = {"standards": [], "standard_count": 0, "drafts": 0, "experiences": 0, "recent": []}
    if chat_ids is not None and not chat_ids:
        return out
    scope, args = "", []
    if chat_ids is not None:
        scope = f" AND chat_id IN ({','.join('?' * len(chat_ids))})"
        args = list(chat_ids)
    out["standards"] = await db.fetchall(
        f"SELECT id, title, version, equipment, part, approved_at FROM standards WHERE agent=? AND status='approved'{scope} "
        "ORDER BY approved_at DESC, id DESC LIMIT ?", [agent_key, *args, limit])
    for status, key in (("approved", "standard_count"), ("draft", "drafts")):
        out[key] = ((await db.fetchone(f"SELECT COUNT(*) AS n FROM standards WHERE agent=? AND status=?{scope}",
                                       [agent_key, status, *args])) or {}).get("n", 0)
    out["experiences"] = ((await db.fetchone(
        f"SELECT COUNT(*) AS n FROM experiences WHERE agent=? AND outdated_at=0{scope}", [agent_key, *args])) or {}).get("n", 0)
    out["recent"] = await db.fetchall(
        f"SELECT id, title, equipment, part, ticket_id, created_at FROM experiences WHERE agent=? AND outdated_at=0{scope} "
        "ORDER BY id DESC LIMIT ?", [agent_key, *args, limit])
    return out


def domain_prompt(d: dict) -> str:
    """问答系统提示里的一段：你整理过哪些知识。什么都没有返回空串。"""
    if not (d["standards"] or d["experiences"] or d["drafts"]):
        return ""
    bits = []
    if d["standards"]:
        more = "等" if d["standard_count"] > len(d["standards"]) else ""
        bits.append(f"在用的标准做法 {d['standard_count']} 份（" + "、".join(f"S-{x['id']}「{x['title']}」"
                                                                 for x in d["standards"]) + more + "）")
    if d["drafts"]:
        bits.append(f"{d['drafts']} 份标准做法草稿等批准")
    if d["experiences"]:
        bits.append(f"处理经验 {d['experiences']} 条（最近的：" + "、".join(f"E-{x['id']}「{x['title']}」"
                                                                for x in d["recent"][:3]) + "）")
    return "你这个领域整理过的知识：" + "；".join(bits) + "。本领域的问题先用 search_experience 查这些，查到的标「本领域」。"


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


async def search(query: str, limit: int = 8, chat_ids: list[str] | None = None,
                 include_outdated: bool = False) -> list[dict]:
    """chat_ids：只在这些群沉淀的经验里找；None 表示不限（只给全局管理员用）。
    标了「过时」的经验默认不出现（新单参考、问答、起草标准做法都不再用它）。"""
    if chat_ids is not None and not chat_ids:
        return []
    expr, short = _match_expr(query)
    scope_sql, scope_params = "" if include_outdated else " AND e.outdated_at=0", []
    if chat_ids is not None:
        scope_sql += f" AND e.chat_id IN ({','.join('?' * len(chat_ids))})"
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


async def suggest_for(t: dict) -> dict:
    """新工单的参考：已批准的标准做法、以前类似的经验、相关规矩，以及没人认领时可能合适的人。

    返回 {"text": 卡片上的几段文字, "ids": {"e": [...], "s": [...]}, "assignee": "open_id|次数"}。
    """
    from . import decisions, docs, expertise, learning, people

    scope = await people.knowledge_chats(t["chat_id"])
    q = " ".join(str(t.get(k) or "") for k in ("title", "equipment", "part", "process", "detail"))
    exps = await search(q, 8, scope)
    stds = await learning.search_standards(q, scope, 3)
    paras = await docs.search(q, scope, 3)
    out = {"text": "", "ids": {"e": [], "s": []}, "assignee": ""}
    sections: list[str] = []

    if exps or stds or paras:
        listing = [f"DOC-{i + 1}｜文档《{d['title']}》｜{d['text'][:200]}" for i, d in enumerate(paras)]
        listing += [f"S-{x['id']}｜标准做法｜{x['title']}｜适用 {x['applies'][:80]}｜步骤 {'；'.join(json.loads(x['steps'] or '[]'))[:200]}"
                   for x in stds]
        listing += [f"E-{c['id']}｜{c['title']}｜设备 {c['equipment'] or '—'}｜件号 {c['part'] or '—'}｜现象 {c['symptom'][:80]}"
                    f"｜原因 {c['cause'][:60]}｜处理 {c['action'][:120]}" for c in exps]
        newp = f"{t['title']}｜设备 {t.get('equipment') or '—'}｜件号 {t.get('part') or '—'}｜{(t.get('detail') or '')[:200]}"
        try:
            data = await llm.json_call(prompts.SIMILAR_SYSTEM, f"新问题：{newp}\n\n候选：\n" + "\n".join(listing),
                                       purpose="similar")
        except llm.LLMError as e:
            log.warning("挑相似经验失败：%s", e)
            data = {}
        by_e = {c["id"]: c for c in exps}
        by_s = {x["id"]: x for x in stds}
        picks_s, picks_e, picks_d = [], [], []
        for p in (data.get("picks") or [])[:5]:
            ref = str(p.get("id") or "").upper().replace(" ", "")
            if ref.startswith("DOC-"):
                try:
                    picks_d.append((paras[int(ref[4:]) - 1], p.get("hint") or ""))
                except (ValueError, IndexError):
                    pass
                continue
            try:
                num = int(ref[2:]) if ref[:2] in ("E-", "S-") else int(ref)
            except ValueError:
                continue
            if ref.startswith("S-") and num in by_s:
                picks_s.append((by_s[num], p.get("hint") or ""))
            elif num in by_e and not ref.startswith("S-"):
                picks_e.append((by_e[num], p.get("hint") or ""))
        s_stats = await learning.use_stats("standard", [x["id"] for x, _ in picks_s])
        e_stats = await learning.use_stats("experience", [c["id"] for c, _ in picks_e])
        if picks_s:
            lines = []
            for x, hint in picks_s[:1]:
                st = s_stats.get(x["id"], {})
                used = f"，已用 {st['used']} 次" if st.get("used") else ""
                lines.append(f"· S-{x['id']} {x['title']}（v{x['version']}{used}）：{hint or '；'.join(json.loads(x['steps'] or '[]'))[:120]}")
            sections.append("**标准做法**\n" + "\n".join(lines))
            out["ids"]["s"] = [x["id"] for x, _ in picks_s[:1]]
        if picks_s:  # 已经并进推荐的标准做法里的经验，不再单独列
            merged = set()
            for x, _ in picks_s[:1]:
                merged |= set(json.loads(x.get("experience_ids") or "[]"))
            picks_e = [(c, h) for c, h in picks_e if c["id"] not in merged]
        if picks_e:
            lines = []
            for c, hint in picks_e[:3 - len(out["ids"]["s"])]:
                st = e_stats.get(c["id"], {})
                used = f"，被采用 {st['used']} 次" if st.get("used") else ""
                if st.get("used", 0) - st.get("worked", 0) >= 2:
                    used += "，<font color='red'>用过 2 次以上没管用</font>"
                src = f"#{c['ticket_id']}，" if c.get("ticket_id") else ""
                lines.append(f"· E-{c['id']} {c['title']}（{src}用时 {tu.duration(c.get('duration_seconds'))}{used}）："
                             f"{hint or c['action'][:80]}")
                out["ids"]["e"].append(c["id"])
            sections.append("**以前类似的**\n" + "\n".join(lines))

        if picks_d:
            sections.append("**相关文档**\n" + "\n".join(
                f"· 《{d['title']}》：{hint or d['text'][:80]}" for d, hint in picks_d[:2]))

    rules = await decisions.related(t, scope)
    if rules:
        sections.append("**相关规矩**\n" + "\n".join(["· " + await decisions.line(d) for d in rules]))
    if not t.get("assignee_open_id"):
        oid, n = await expertise.suggest_assignee(t, scope)
        if oid:
            out["assignee"] = f"{oid}|{n}"
    out["text"] = "\n\n".join(sections)
    return out
