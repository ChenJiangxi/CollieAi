"""全文检索：自建的三字索引表，SQLite 和 PostgreSQL 都能用（不依赖 FTS5，也不依赖 pg_trgm 对中文的处理）。

做法：每条经验、标准做法、规矩、文档段落的文字切成「三个字一组」的片段（中文不用分词器），
每个片段一行记进 search_grams(kind, gram, doc_id)，主键 (kind, gram, doc_id) 就是 btree 索引。
查的时候把查询也切成三字片段，在索引里找含有这些片段的条目，按命中片段的稀有程度加权打分排序
（越少条目有的片段越说明问题，和 FTS5 的 bm25 一个意思，但不算词频和篇幅）。两个字的词切不出三字片段，
各处仍退到 LIKE 模糊匹配。

切片段前先统一写法：全角转半角（NFKC）、英文转小写，按空白和标点断开，片段不跨标点。

kind：e 经验（experiences）、s 标准做法（standards）、d 规矩（decisions）、c 文档段落（doc_chunks），
doc_id 是那张表的 id。标准做法批准时才进索引（草稿、被驳回的不进）。

升级：第一次启动（kv 里 fulltext 的版本对不上）从各表原文重建整个索引，删掉旧版的 FTS5 表（*_fts）；
SQLite 上旧版的 FTS5 表又出现了（退回过旧版）也重建。以后改了切片段的规则就把 VERSION 加一，下次启动自动重建。
合并设备、件号写法后只补记新写法的片段，旧写法的不删（成了别名，按它查仍要找得到）。
"""

import logging
import math
import re
import sqlite3
import time
import unicodedata

from . import db

log = logging.getLogger(__name__)

VERSION = 1
KINDS = {"e": "experiences", "s": "standards", "d": "decisions", "c": "doc_chunks"}
_SEP = re.compile(r"[\s,.;:/()!?\-，。；：、（）！？「」『』《》【】“”‘’\"'|]+")
MAX_GRAMS = 48       # 一次查询最多用这么多个片段（以前 FTS5 也是 48）
POSTINGS = 20000     # 第一遍最多碰这么多条索引行：从最稀有的片段往上取，至少 3 个；超过这么多条都有的片段第二遍也不用
BATCH = 256          # 一条 INSERT 最多写这么多行（3 个参数一行，老版本 SQLite 一条语句最多 999 个参数）


def _segments(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text or "").lower()
    return [s for s in _SEP.split(text) if s]


def grams(text: str) -> set[str]:
    """一段文字的全部三字片段（不跨空白和标点）。"""
    out: set[str] = set()
    for s in _segments(text):
        for i in range(len(s) - 2):
            out.add(s[i:i + 3])
    return out


def terms(query: str) -> tuple[list[str], list[str]]:
    """查询拆成 (三字片段, 两个字的词)：片段查索引，两个字的词留给 LIKE。
    两个字的词保留原来的写法（不转半角、不转小写）：LIKE 比的是库里的原文，SQLite 只对英文字母不分大小写。"""
    out: list[str] = []
    short: list[str] = []
    for s in _SEP.split(query or ""):
        if len(s) == 2 and s not in short:
            short.append(s)
    for s in _segments(query):
        if len(s) < 3:
            continue
        for i in range(len(s) - 2):
            g = s[i:i + 3]
            if g not in out:
                out.append(g)
    return out[:MAX_GRAMS], short[:8]


async def _insert(rows: list[tuple[str, str, int]]) -> None:
    """多行一起插。每条的行数取 2 的幂（256、128…1），PostgreSQL 翻译缓存里同一种写法只有几条。"""
    i = 0
    while i < len(rows):
        n = min(BATCH, 1 << ((len(rows) - i).bit_length() - 1))
        part = rows[i:i + n]
        await db.execute("INSERT OR IGNORE INTO search_grams(kind, gram, doc_id) VALUES " + ",".join(["(?,?,?)"] * n),
                         [x for r in part for x in r])
        i += n


async def put(kind: str, doc_id: int, text: str) -> None:
    """把一条的文字记进索引（已经有的片段跳过）。"""
    await _insert([(kind, g, doc_id) for g in sorted(grams(text))])


async def drop_chunks(doc_id: int) -> None:
    """一篇文档重新读之前：删掉它旧段落的片段（段落本身由调用方删）。"""
    await db.execute("DELETE FROM search_grams WHERE kind='c' AND doc_id IN (SELECT id FROM doc_chunks WHERE doc_id=?)",
                     (doc_id,))


_totals: dict[str, tuple[float, int]] = {}


async def _total(kind: str) -> int:
    """这类一共多少条（算片段稀有程度用，10 分钟取一次）。"""
    at, n = _totals.get(kind, (0.0, 0))
    if kind not in _totals or time.monotonic() - at > 600:
        n = ((await db.fetchone(f"SELECT COUNT(*) AS n FROM {KINDS[kind]}")) or {}).get("n", 0)
        _totals[kind] = (time.monotonic(), n)
    return n


async def match(kind: str, query_grams: list[str], join: str, cond: str = "", params: list | None = None,
                limit: int = 8) -> list[int]:
    """按相关度排好的 doc_id。join 把索引行（别名 g）接到原表上，cond 是接在 WHERE 后面的筛选（以 AND 开头），
    params 是 cond 的参数。例：join="JOIN experiences e ON e.id=g.doc_id"，cond=" AND e.outdated_at=0"。"""
    if not query_grams:
        return []
    # 各片段有几条（数到 POSTINGS+1 为止：几十万段文档都有的片段不用数清楚，反正用不上）
    counts = await db.fetchone("SELECT " + ", ".join(
        f"(SELECT COUNT(*) FROM (SELECT 1 FROM search_grams WHERE kind=? AND gram=? LIMIT {POSTINGS + 1}) a{i}) AS n{i}"
        for i in range(len(query_grams))), [x for g in query_grams for x in (kind, g)]) or {}
    df = {g: counts.get(f"n{i}") or 0 for i, g in enumerate(query_grams)}
    hits = sorted((g for g in query_grams if df[g]), key=lambda g: df[g])
    if not hits:
        return []
    use, budget = [], 0
    for g in hits:  # 从最稀有的片段往上取，几乎每条都有的片段不值得把几万行索引都翻一遍
        if len(use) >= 3 and budget + df[g] > POSTINGS:
            break
        use.append(g)
        budget += df[g]
    total = max(await _total(kind), max(df.values()))
    weight = {g: max(1, round(100 * math.log(1 + total / df[g]))) for g in hits}

    async def ranked(gs: list[str]) -> list[int]:
        case = " ".join("WHEN ? THEN ?" for _ in gs)
        rows = await db.fetchall(
            f"SELECT g.doc_id AS id, SUM(CASE g.gram {case} ELSE 0 END) AS score FROM search_grams g {join} "
            f"WHERE g.kind=? AND g.gram IN ({','.join('?' * len(gs))}){cond} "
            "GROUP BY g.doc_id ORDER BY score DESC, g.doc_id DESC LIMIT ?",
            [*[x for g in gs for x in (g, weight[g])], kind, *gs, *(params or []), limit])
        return [r["id"] for r in rows]

    ids = await ranked(use)
    more = list(dict.fromkeys(use + [g for g in hits if df[g] <= POSTINGS]))
    if len(ids) < limit and len(more) > len(use):
        # 稀有片段是按全库挑的，可能都在别的群：范围内不够数时用其余片段（几乎每条都有的除外）再查一次
        ids = await ranked(more)
    return ids


async def fetch(table: str, ids: list[int]) -> list[dict]:
    """按 ids 的顺序取整行（table 由调用方写死，不来自外部输入）。"""
    if not ids:
        return []
    got = {r["id"]: r for r in await db.fetchall(f"SELECT * FROM {table} WHERE id IN ({','.join('?' * len(ids))})", ids)}
    return [got[i] for i in ids if i in got]


async def _text(kind: str, row: dict) -> str:
    if kind == "e":
        from .knowledge import search_text
        return search_text(row)
    if kind == "s":
        from .learning import std_body
        return std_body(row)
    if kind == "d":
        from .decisions import search_text
        return await search_text(row)
    return f"{row.get('title') or ''} {row.get('text') or ''}"


_SOURCES = {  # 各类从哪儿读原文：(语句, id 列)。标准做法只要批准过的，和平时一致
    "e": ("SELECT * FROM experiences x WHERE 1=1", "x.id"),
    "s": ("SELECT * FROM standards x WHERE x.status NOT IN ('draft','rejected')", "x.id"),
    "d": ("SELECT * FROM decisions x WHERE 1=1", "x.id"),
    "c": ("SELECT c.id, c.text, d.title FROM doc_chunks c JOIN documents d ON d.id=c.doc_id WHERE 1=1", "c.id"),
}


async def reindex(kind: str, ids: list[int]) -> None:
    """这几条的原文改了（合并设备、件号写法时统一了名字）：把新文字的片段补进索引。
    旧写法的片段不删：被并掉的名字成了别名，按它查仍然要能找到。"""
    sql, key = _SOURCES[kind]
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in await db.fetchall(f"{sql} AND {key} IN ({','.join('?' * len(part))})", part):
            await put(kind, r["id"], await _text(kind, r))


def _fts5() -> bool:
    """这台机器的 SQLite 有没有编进 FTS5（没有就删不掉旧版的虚表，旧版在这台机器上也跑不起来）。"""
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE t USING fts5(body)")
        return True
    except sqlite3.Error:
        return False
    finally:
        con.close()


async def upgrade() -> None:
    """启动时调一次：索引版本对不上（第一次升级到这一版、或者改了切片段的规则）就从原文整个重建。
    SQLite 上旧版的 FTS5 表还在时也重建：升级后又退回过旧版的，旧版会建回空的 FTS5 表、新写的只进它，
    不重建的话退回期间写的经验、规矩永远搜不到。"""
    old_fts = [] if db.is_pg() else [r["name"] for r in await db.fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('experiences_fts','standards_fts','decisions_fts','doc_chunks_fts') ORDER BY name")]
    if old_fts and not _fts5():
        log.warning("旧的全文检索表 %s 删不掉（这台机器的 SQLite 没编进 FTS5），不影响使用", "、".join(old_fts))
        old_fts = []
    if old_fts:
        await db.kv_set("fulltext_version", 0)  # 先记成要重建再删旧表：删完还没建完就被打断时，下次启动接着建
        for name in old_fts:
            try:
                await db.execute(f"DROP TABLE IF EXISTS {name}")
            except Exception as e:
                log.warning("删旧的全文检索表 %s 失败（不影响使用）：%s", name, e)
    if await db.kv_get("fulltext_version") == VERSION:
        return
    started = time.monotonic()
    counts = {}
    async with db.bulk():
        await db.execute("DELETE FROM search_grams")
        for kind, (sql, key) in _SOURCES.items():
            last, n = 0, 0
            while batch := await db.fetchall(f"{sql} AND {key}>? ORDER BY {key} LIMIT 500", (last,)):
                out: list[tuple[str, str, int]] = []
                for r in batch:
                    out += [(kind, g, r["id"]) for g in sorted(grams(await _text(kind, r)))]
                await _insert(out)
                last, n = batch[-1]["id"], n + len(batch)
            counts[kind] = n
    await db.kv_set("fulltext_version", VERSION)
    if any(counts.values()):
        log.info("全文索引已重建：经验 %s 条、标准做法 %s 份、规矩 %s 条、文档段落 %s 段，用时 %.1f 秒",
                 counts["e"], counts["s"], counts["d"], counts["c"], time.monotonic() - started)
