"""业务数据：用大白话问业务系统（ERP、MES、CRM 的数据库），以及定时跑的风险监控。

配置在 DATASOURCES_FILE（默认 data/datasources.json）：
{
  "sources": [{"name": "mes", "label": "生产系统", "type": "sqlite|postgres|mysql",
               "dsn": "连接串，或者用 dsn_env 指定放连接串的环境变量（带密码的用 secret exec 注入）",
               "tables": {"orders": "订单：order_no 订单号, qty 数量, due_date 交期 ……"},
               "chats": "*"（所有内部群）或 ["oc_xxx"]（只给列出的群；外部群必须这样单独列出才能查）,
               "max_rows": 200}],
  "watches": [{"name": "本周交付风险", "source": "mes", "chat": "oc_xxx", "every_minutes": 60,
               "sql": "SELECT ……", "hint": "这条监控在看什么",
               "alarm": false,    # true：查出来的是设备告警（比如测点超阈值），不发风险预警卡，按群设置自动派单（alarms.py）
               "agent": "plan"}]  # 由哪个岗位助手发（agents 的 key）；不写就在管交付风险、库存监控的助手里按名字归
}

安全：
- 只接受一条 SELECT 或 WITH 语句，挡掉写操作和危险函数；没写 LIMIT 的自动加上。
- 用只读方式连接（SQLite 用 mode=ro，PostgreSQL 和 MySQL 用只读事务），并设超时。
- 每次查询记进 data_queries。
- 外部群（有企业外的人）不吃 "*"，全局管理员在外部群里也只能查配置里明确列了这个群的数据源。
- 最稳妥的做法仍是在数据库那边给一个只读账号，只开放需要的视图。
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

from . import agents, cards, channels, db, llm, people, usage
from . import timeutil as tu
from .config import ROOT

log = logging.getLogger(__name__)

_cache: dict = {"mtime": 0.0, "data": {"sources": [], "watches": []}}
FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace|truncate|attach|detach|pragma|grant|revoke|merge|call|exec|"
    r"execute|copy|vacuum|reindex|load_file|outfile|dumpfile|sleep|benchmark|pg_sleep|set|lock|unlock|handler)\b", re.I)
QUERY_TIMEOUT = 15

SQL_SYSTEM = """你把业务问题翻译成一条只读 SQL。只能用下面列出的数据源、表和字段，方言按数据源的类型写。
今天是 {today}。只输出 JSON：
{{"source": "数据源名", "sql": "SELECT ……", "explain": "一句话说明怎么查的、口径是什么"}}
问题需要的数据这里没有，或者问题本身说不清，就输出 {{"source": "", "sql": "", "explain": "缺什么"}}。
只查需要的列，结果多就排序后截取。不要编造表名和字段。"""

SUMMARY_SYSTEM = """下面是一条风险监控查出来的数据。用 2–3 条大白话写清：有哪些风险、最急的是哪几个、建议谁先看什么。只写数据里有的。只输出 JSON：{"points": ["……"]}"""


def config() -> dict:
    path = Path(os.environ.get("DATASOURCES_FILE") or ROOT / "data" / "datasources.json")
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {"sources": [], "watches": []}
    if mtime != _cache["mtime"]:
        try:
            _cache["data"] = json.loads(path.read_text(encoding="utf-8"))
            _cache["mtime"] = mtime
        except ValueError as e:
            log.error("数据源配置 %s 不是合法 JSON：%s", path, e)
    return _cache["data"]


def sources_for(chat_id: str, asker: str = "", external: bool = False) -> list[dict]:
    """这个群能查哪些数据源。全局管理员在内部群和私聊里能查全部；在外部群里也只按配置来，
    否则管理员在供应商群里一问，内部数据就发到了企业外的人面前。"""
    out = []
    admin = bool(asker) and people.is_admin(asker) and not external
    for s in config().get("sources") or []:
        allowed = s.get("chats", [])
        if (allowed == "*" and not external) or chat_id in (allowed or []) or admin:
            out.append(s)
    return out


def _source(name: str) -> dict | None:
    return next((s for s in config().get("sources") or [] if s.get("name") == name), None)


def validate(sql: str, max_rows: int = 200) -> str:
    s = re.sub(r"/\*.*?\*/", " ", sql or "", flags=re.S)
    s = re.sub(r"--[^\n]*", " ", s).strip().rstrip(";").strip()
    if not s:
        raise ValueError("没有生成查询")
    if ";" in s:
        raise ValueError("只能有一条语句")
    if not re.match(r"^(select|with)\b", s, re.I):
        raise ValueError("只允许查询（SELECT）")
    bad = FORBIDDEN.search(s)
    if bad:
        raise ValueError(f"查询里有不允许的词：{bad.group(0)}")
    if not re.search(r"\blimit\s+\d+", s, re.I):
        s += f" LIMIT {max_rows}"
    return s


def _dsn(src: dict) -> str:
    if src.get("dsn_env"):
        return os.environ.get(src["dsn_env"], "")
    dsn = src.get("dsn", "")
    if src.get("type") == "sqlite" and dsn and not os.path.isabs(dsn):
        dsn = str(ROOT / dsn)
    return dsn


def _sqlite_query(path: str, sql: str, max_rows: int) -> list[dict]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    deadline = time.monotonic() + QUERY_TIMEOUT
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)  # 超时就中断
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(sql)
        return [dict(r) for r in cur.fetchmany(max_rows)]
    finally:
        conn.close()


async def execute(src: dict, sql: str) -> list[dict]:
    max_rows = int(src.get("max_rows") or 200)
    kind = src.get("type", "sqlite")
    dsn = _dsn(src)
    if not dsn:
        raise ValueError(f"数据源 {src.get('name')} 没配连接")
    if kind == "sqlite":
        return await asyncio.to_thread(_sqlite_query, dsn, sql, max_rows)
    if kind == "postgres":
        import asyncpg  # 可选依赖：pip install asyncpg
        conn = await asyncpg.connect(dsn, timeout=10)
        try:
            async with conn.transaction(readonly=True):
                rows = await conn.fetch(sql, timeout=QUERY_TIMEOUT)
            return [dict(r) for r in rows[:max_rows]]
        finally:
            await conn.close()
    if kind == "mysql":
        import aiomysql  # 可选依赖：pip install aiomysql
        from urllib.parse import urlparse
        u = urlparse(dsn)
        conn = await aiomysql.connect(host=u.hostname, port=u.port or 3306, user=u.username, password=u.password or "",
                                      db=u.path.lstrip("/"), connect_timeout=10, cursorclass=aiomysql.DictCursor)
        try:
            async with conn.cursor() as cur:
                await cur.execute("START TRANSACTION READ ONLY")
                await asyncio.wait_for(cur.execute(sql), QUERY_TIMEOUT)
                rows = await cur.fetchmany(max_rows)
                await cur.execute("ROLLBACK")
            return list(rows)
        finally:
            conn.close()
    raise ValueError(f"不支持的数据源类型：{kind}")


def _plain(rows: list[dict]) -> list[dict]:
    """日期、小数等转成能放进 JSON 的样子。"""
    out = []
    for r in rows:
        out.append({k: (v if isinstance(v, (int, float, str)) or v is None else str(v)) for k, v in r.items()})
    return out


def _schema(srcs: list[dict]) -> str:
    parts = []
    for s in srcs:
        tables = "\n".join(f"  - {t}：{d}" for t, d in (s.get("tables") or {}).items())
        parts.append(f"数据源 {s['name']}（{s.get('label') or ''}，{s.get('type', 'sqlite')}）：\n{tables}")
    return "\n".join(parts)


async def ask(question: str, chat_id: str, asker: str) -> dict:
    chat = await db.fetchone("SELECT external FROM chats WHERE chat_id=?", (chat_id,))
    srcs = sources_for(chat_id, asker, bool((chat or {}).get("external")))
    if not srcs:
        return {"error": "这个群还没有接业务数据，或者没有查询权限"}
    system = SQL_SYSTEM.format(today=tu.local().strftime("%Y-%m-%d"))
    user = f"{_schema(srcs)}\n\n问题：{question}"
    last_err = ""
    for attempt in range(2):
        try:
            data = await llm.json_call(system, user + (f"\n\n上一次生成的查询出错：{last_err}，请改正。" if last_err else ""),
                                       purpose="sql")
        except llm.LLMError as e:
            return {"error": f"模型出错：{e}"}
        if not data.get("sql"):
            return {"error": data.get("explain") or "这个问题现有的数据查不了"}
        src = next((s for s in srcs if s["name"] == data.get("source")), srcs[0])
        try:
            sql = validate(str(data["sql"]), int(src.get("max_rows") or 200))
            rows = _plain(await execute(src, sql))
            await db.execute("INSERT INTO data_queries(chat_id, asker, source, question, sql, rows, created_at)"
                             " VALUES(?,?,?,?,?,?,?)", (chat_id, asker, src["name"], question, sql, len(rows), tu.now()))
            return {"数据源": src.get("label") or src["name"], "口径": data.get("explain") or "", "行数": len(rows),
                    "结果": rows[:50], "说明": "超过 50 行只给了前 50 行" if len(rows) > 50 else ""}
        except Exception as e:  # SQL 写错了给模型一次改正的机会
            last_err = f"{e.__class__.__name__}: {str(e)[:200]}"
            await db.execute("INSERT INTO data_queries(chat_id, asker, source, question, sql, error, created_at)"
                             " VALUES(?,?,?,?,?,?,?)", (chat_id, asker, src["name"], question, str(data.get("sql"))[:2000],
                                                       last_err, tu.now()))
    return {"error": f"查询没成功：{last_err}"}


# ---------- 风险监控 ----------

async def run_watches() -> None:
    for w in config().get("watches") or []:
        name = w.get("name")
        if not name or not w.get("sql") or not w.get("chat"):
            continue
        st = await db.fetchone("SELECT * FROM watch_state WHERE name=?", (name,)) or {}
        if tu.now() - (st.get("last_run") or 0) < int(w.get("every_minutes") or 60) * 60:
            continue
        await db.execute("INSERT INTO watch_state(name, last_run) VALUES(?, ?) ON CONFLICT(name) DO UPDATE SET "
                         "last_run=excluded.last_run", (name, tu.now()))
        src = _source(w.get("source", ""))
        if not src:
            log.warning("监控 %s 的数据源 %s 不存在", name, w.get("source"))
            continue
        try:
            rows = _plain(await execute(src, validate(w["sql"], int(src.get("max_rows") or 200))))
        except Exception as e:
            log.warning("监控 %s 查询失败：%s", name, e)
            continue
        digest = hashlib.sha1(json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()).hexdigest() if rows else ""
        if not rows or digest == st.get("last_hash"):
            await db.execute("UPDATE watch_state SET last_hash=? WHERE name=?", (digest, name))
            continue  # 没有风险，或者和上次一样：不重复报
        await db.execute("UPDATE watch_state SET last_hash=?, last_alert=? WHERE name=?", (digest, tu.now(), name))
        if w.get("alarm"):  # 设备告警类的监控：每行交给 alarms 派单；解析不出来（或超了预算）照旧发预警卡
            from . import alarms
            try:
                if await alarms.from_watch(w, rows):
                    continue
            except Exception:
                log.exception("监控 %s 按设备告警派单出错", name)
        await db.kv_set(f"watch_rows:{name}", {"rows": rows[:30], "hint": w.get("hint", ""), "chat": w["chat"],
                                               "at": tu.now()})
        points: list[str] = []
        if await usage.paused():  # 超了每天的模型预算：卡片照发，只是没有摘要
            log.info("今天模型用量已到预算，监控 %s 不写摘要", name)
        else:
            try:
                data = await llm.json_call(SUMMARY_SYSTEM, f"监控：{name}（{w.get('hint', '')}）\n数据：\n"
                                           + json.dumps(rows[:30], ensure_ascii=False), purpose="watch")
                points = [str(x) for x in (data.get("points") or [])][:3]
            except llm.LLMError as e:
                log.warning("监控 %s 写摘要失败：%s", name, e)
        owner = agents.watch_owner(w)  # 交付类归计划助手，库存类归物料助手（见 agents.watch_owner）
        try:
            with channels.speaking_as(owner):
                await channels.send_card(w["chat"], cards.watch_card(name, points, rows, name))
        except channels.ChannelError as e:
            log.warning("监控 %s 发送失败：%s", name, e)
            continue
        from . import patrol
        await patrol.record(owner, w["chat"], "watch", name, None, f"「{name}」查出 {len(rows)} 条")


async def ticket_from_alert(name: str, chat_id: str, actor: str) -> tuple[bool, str]:
    from . import tickets

    saved = await db.kv_get(f"watch_rows:{name}")
    if not saved:
        return False, "找不到这条预警的数据了"
    if saved.get("ticket"):  # 同一次预警只建一张（按钮可能被连点）
        return False, f"这次预警已经建过单 #{saved['ticket']}"
    once = f"watch_ticket:{name}:{saved.get('at') or 0}"
    if not await db.claim(once):
        return False, "正在建，稍等"
    rows = saved.get("rows") or []
    detail = (saved.get("hint") or name) + "。" + "；".join(
        "，".join(f"{k} {v}" for k, v in list(r.items())[:4]) for r in rows[:5])
    try:
        t = await tickets.create(chat_id or saved.get("chat"), title=f"跟进：{name}"[:40], detail=detail[:800],
                                 priority="高", category="风险", assignee=actor, reporter=actor,
                                 due_at=tu.now() + 4 * 3600, status="open", source="ask", actor=actor)
    except Exception:
        await db.release(once)
        raise
    await db.kv_set(f"watch_rows:{name}", {**saved, "ticket": t["id"]})
    return True, f"已建单 #{t['id']}"
