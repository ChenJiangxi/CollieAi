"""SQLite（aiosqlite，单连接、自动提交）。只跑一个进程。

工单状态：
  draft     待确认：机器人从群聊里识别出来，等群里点「确认建单」
  open      处理中
  resolved  待验收：有人说处理完了，等提出人或验收人确认
  closed    已结案：验收通过，经验已入库
  dropped   不建单 / 已撤销
"""

import json
from pathlib import Path
from typing import Any

import aiosqlite

from .config import get_settings

_conn: aiosqlite.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
  chat_id TEXT PRIMARY KEY,
  name TEXT DEFAULT '',
  owner_open_id TEXT DEFAULT '',
  settings TEXT DEFAULT '{}',
  external INTEGER DEFAULT 0,
  last_report_day INTEGER DEFAULT 0,
  last_weekly_day INTEGER DEFAULT 0,
  members_synced_at INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
  chat_id TEXT NOT NULL,
  open_id TEXT NOT NULL,
  name TEXT DEFAULT '',
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (chat_id, open_id)
);
CREATE INDEX IF NOT EXISTS members_open_id ON members(open_id);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT UNIQUE NOT NULL,
  chat_id TEXT NOT NULL,
  chat_type TEXT DEFAULT 'group',
  sender_open_id TEXT DEFAULT '',
  sender_type TEXT DEFAULT 'user',
  msg_type TEXT DEFAULT 'text',
  text TEXT DEFAULT '',
  parent_id TEXT DEFAULT '',
  root_id TEXT DEFAULT '',
  mentions_bot INTEGER DEFAULT 0,
  processed INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_chat ON messages(chat_id, id);

CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',
  source TEXT DEFAULT 'chat',
  title TEXT NOT NULL,
  detail TEXT DEFAULT '',
  priority TEXT DEFAULT '中',
  category TEXT DEFAULT '',
  equipment TEXT DEFAULT '',
  part TEXT DEFAULT '',
  process TEXT DEFAULT '',
  assignee_open_id TEXT DEFAULT '',
  reporter_open_id TEXT DEFAULT '',
  due_at INTEGER,
  result TEXT DEFAULT '',
  cause TEXT DEFAULT '',
  notes TEXT DEFAULT '[]',
  source_message_ids TEXT DEFAULT '[]',
  similar TEXT DEFAULT '',
  card_message_id TEXT DEFAULT '',
  remind_state INTEGER DEFAULT 0,
  card_attempts INTEGER DEFAULT 0,
  bitable_record_id TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  confirmed_at INTEGER,
  resolved_at INTEGER,
  closed_at INTEGER,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_chat ON tickets(chat_id, status);
CREATE INDEX IF NOT EXISTS tickets_assignee ON tickets(assignee_open_id, status);

CREATE TABLE IF NOT EXISTS ticket_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER NOT NULL,
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  detail TEXT DEFAULT '{}',
  undone INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_events_ticket ON ticket_events(ticket_id, id);

CREATE TABLE IF NOT EXISTS experiences (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER,
  chat_id TEXT DEFAULT '',
  title TEXT NOT NULL,
  symptom TEXT DEFAULT '',
  cause TEXT DEFAULT '',
  action TEXT DEFAULT '',
  equipment TEXT DEFAULT '',
  part TEXT DEFAULT '',
  process TEXT DEFAULT '',
  keywords TEXT DEFAULT '',
  duration_seconds INTEGER,
  handler_open_id TEXT DEFAULT '',
  reporter_open_id TEXT DEFAULT '',
  bitable_record_id TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS experiences_fts USING fts5(
  body, tokenize='trigram'
);

CREATE TABLE IF NOT EXISTS minutes_seen (
  minute_token TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (minute_token, chat_id)
);

CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


MIGRATIONS = [
    ("chats", "external", "INTEGER DEFAULT 0"),
    ("chats", "last_weekly_day", "INTEGER DEFAULT 0"),
    ("tickets", "card_attempts", "INTEGER DEFAULT 0"),
]


async def connect() -> aiosqlite.Connection:
    global _conn
    if _conn is None:
        path = get_settings().db_path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        _conn = await aiosqlite.connect(path, isolation_level=None)
        _conn.row_factory = aiosqlite.Row
        await _conn.execute("PRAGMA journal_mode=WAL")
        await _conn.execute("PRAGMA foreign_keys=ON")
        await _conn.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:  # 旧库补列
            async with _conn.execute(f"PRAGMA table_info({table})") as cur:
                cols = {r[1] for r in await cur.fetchall()}
            if col not in cols:
                await _conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    return _conn


async def close() -> None:
    global _conn
    if _conn is not None:
        await _conn.close()
        _conn = None


async def execute(sql: str, params: tuple | list = ()) -> int:
    """返回 lastrowid。"""
    c = await connect()
    cur = await c.execute(sql, params)
    rid = cur.lastrowid
    await cur.close()
    return rid or 0


async def insert_ignore(sql: str, params: tuple | list = ()) -> int:
    """INSERT OR IGNORE：真插进去了返回新行 id，被忽略返回 0。"""
    c = await connect()
    cur = await c.execute(sql, params)
    rid = cur.lastrowid if cur.rowcount else 0
    await cur.close()
    return rid or 0


async def fetchone(sql: str, params: tuple | list = ()) -> dict | None:
    c = await connect()
    async with c.execute(sql, params) as cur:
        row = await cur.fetchone()
    return dict(row) if row else None


async def fetchall(sql: str, params: tuple | list = ()) -> list[dict]:
    c = await connect()
    async with c.execute(sql, params) as cur:
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def kv_get(key: str, default: Any = None) -> Any:
    row = await fetchone("SELECT value FROM kv WHERE key=?", (key,))
    if not row:
        return default
    try:
        return json.loads(row["value"])
    except ValueError:
        return default


async def kv_set(key: str, value: Any) -> None:
    await execute("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value, ensure_ascii=False)))
