"""群里分享的飞书文档：读进来、切成段、建索引，之后 @Collie 问到相关的事会引用原文，新单的参考里也会带上相关文档。

支持新版文档（/docx/）和知识库页面（/wiki/，指向新版文档的）。应用要有读文档的权限，文档本身也要对应用可见
（文档所有者把应用加为协作者，或者企业开了相应的范围）。同一个群里同一篇文档再分享会重新读一遍（更新内容）。
"""

import logging
import re

from . import bg, channels, db, feishu, knowledge, people
from . import timeutil as tu

log = logging.getLogger(__name__)

LINK = re.compile(r"https?://[\w.-]+\.(?:feishu\.cn|larksuite\.com)/(docx|wiki)/([A-Za-z0-9]+)")
CHUNK = 600


def find_links(text: str) -> list[tuple[str, str, str]]:
    out = []
    for m in LINK.finditer(text or ""):
        item = (m.group(1), m.group(2), m.group(0))
        if item not in out:
            out.append(item)
    return out[:3]


def chunks(text: str) -> list[str]:
    """按段落切，单段太长再按句子切，每块不超过 CHUNK 字。"""
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text or "") if p.strip()]
    out, buf = [], ""
    for p in paras:
        while len(p) > CHUNK:
            cut = max(p.rfind("。", 0, CHUNK), p.rfind("；", 0, CHUNK))
            cut = cut + 1 if cut > CHUNK // 3 else CHUNK
            if buf:
                out.append(buf)
                buf = ""
            out.append(p[:cut])
            p = p[cut:]
        if len(buf) + len(p) + 1 > CHUNK and buf:
            out.append(buf)
            buf = p
        else:
            buf = f"{buf}\n{p}" if buf else p
    if buf:
        out.append(buf)
    return out


async def save(chat_id: str, token: str, kind: str, url: str, title: str, content: str, shared_by: str = "") -> dict:
    now = tu.now()
    old = await db.fetchone("SELECT id FROM documents WHERE chat_id=? AND token=?", (chat_id, token))
    if old:
        for c in await db.fetchall("SELECT id FROM doc_chunks WHERE doc_id=?", (old["id"],)):
            await db.execute("DELETE FROM doc_chunks_fts WHERE rowid=?", (c["id"],))
        await db.execute("DELETE FROM doc_chunks WHERE doc_id=?", (old["id"],))
        doc_id = old["id"]
        await db.execute("UPDATE documents SET title=?, url=?, updated_at=? WHERE id=?", (title, url, now, doc_id))
    else:
        doc_id = await db.execute("INSERT INTO documents(chat_id, token, kind, url, title, shared_by, created_at, updated_at)"
                                  " VALUES(?,?,?,?,?,?,?,?)", (chat_id, token, kind, url, title, shared_by, now, now))
    parts = chunks(content)
    for i, text in enumerate(parts):
        cid = await db.execute("INSERT INTO doc_chunks(doc_id, idx, text) VALUES(?,?,?)", (doc_id, i, text))
        await db.execute("INSERT INTO doc_chunks_fts(rowid, body) VALUES(?, ?)", (cid, f"{title} {text}"))
    await db.execute("UPDATE documents SET chunks=? WHERE id=?", (len(parts), doc_id))
    return {"id": doc_id, "title": title, "chunks": len(parts)}


async def handle(chat_id: str, message_id: str, text: str, sender: str = "") -> bool:
    links = find_links(text)
    for kind, token, url in links:
        bg.spawn(_ingest(chat_id, message_id, kind, token, url, sender), f"doc_{token}")
    return bool(links)


async def _ingest(chat_id: str, message_id: str, kind: str, token: str, url: str, sender: str) -> None:
    try:
        doc_token = token
        title = ""
        if kind == "wiki":
            node = await feishu.wiki_node(token)
            if node.get("obj_type") != "docx":
                log.info("知识库页面 %s 不是新版文档（%s），先不读", token, node.get("obj_type"))
                return
            doc_token, title = node.get("obj_token", ""), node.get("title", "")
        if not title:
            title = (await feishu.docx_meta(doc_token)).get("title", "")
        content = await feishu.docx_raw(doc_token)
    except channels.ChannelError as e:
        log.warning("读文档 %s 失败：%s", token, e)
        try:
            await channels.reply_text(message_id, "这篇文档我打不开。需要文档所有者把应用加为协作者（可阅读），或者管理员给应用开通读文档的权限。")
        except channels.ChannelError:
            pass
        return
    if not content.strip():
        return
    d = await save(chat_id, token, kind, url, title or "未命名文档", content, sender)
    try:
        await channels.reply_text(message_id, f"已读了《{d['title']}》（{d['chunks']} 段），之后问到相关的事我会引用它。")
    except channels.ChannelError:
        pass


async def search(query: str, chat_ids: list[str] | None, limit: int = 4) -> list[dict]:
    """返回 [{title, url, text, chat_id}]，按相关度排。"""
    if chat_ids is not None and not chat_ids:
        return []
    expr, short = knowledge._match_expr(query)
    scope, sp = "", []
    if chat_ids is not None:
        scope = f" AND d.chat_id IN ({','.join('?' * len(chat_ids))})"
        sp = list(chat_ids)
    rows: list[dict] = []
    if expr:
        try:
            rows = await db.fetchall(
                "SELECT c.text, d.title, d.url, d.chat_id, d.id AS doc_id FROM doc_chunks_fts f "
                "JOIN doc_chunks c ON c.id=f.rowid JOIN documents d ON d.id=c.doc_id "
                f"WHERE doc_chunks_fts MATCH ?{scope} ORDER BY bm25(doc_chunks_fts) LIMIT ?", [expr, *sp, limit])
        except Exception as e:
            log.info("文档全文检索失败：%s", e)
    if not rows and short:
        like = " OR ".join("c.text LIKE ?" for _ in short)
        rows = await db.fetchall(
            "SELECT c.text, d.title, d.url, d.chat_id, d.id AS doc_id FROM doc_chunks c JOIN documents d ON d.id=c.doc_id "
            f"WHERE ({like}){scope} LIMIT ?", [f"%{x}%" for x in short] + sp + [limit])
    return rows


async def visible_scope(chat_id: str) -> list[str]:
    """文档和经验一样按群的共享范围：内部群互通，外部群只看自己的。"""
    return await people.knowledge_chats(chat_id)
