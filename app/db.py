"""数据库：默认 SQLite（aiosqlite 单连接、自动提交，只跑一个进程）；DATABASE_URL=postgresql://… 时用 PostgreSQL
（psycopg 连接池、自动提交）。

业务代码一律按 SQLite 的写法写 SQL，到 PostgreSQL 时由 _pg() 统一翻译：? 占位符、INSERT OR IGNORE / OR REPLACE、
新行 id（自动加 RETURNING id）、LIKE（SQLite 对英文不分大小写，翻成 ILIKE）、关键字列名 similar 加引号、rowid；
建表时 INTEGER 换 BIGINT、AUTOINCREMENT 换自增列、REAL 换 DOUBLE PRECISION、去掉 WITHOUT ROWID。
全文检索不用 FTS5，是两种库都能用的三字索引表 search_grams（见 fulltext.py）。
读回来的值也按 SQLite 的样子给：真假是 1/0，SUM、AVG 是 int 或 float（不出 Decimal）；Python 的 True/False 按 1/0 发。

新写 SQL 时两种库都要能跑：
- GROUP BY 时 SELECT 里不要有裸列；不要对比较结果求和（SUM(x IS NULL) 写成 SUM(CASE WHEN x IS NULL THEN 1 ELSE 0 END)）；
- 整数列不要直接当真假用（WHERE processed 写成 processed=1）；不用 SQLite 专有函数（IFNULL、group_concat、strftime、
  两个参数的 MAX/MIN）；
- TEXT 列别拿 Python int 比；可能为 NULL 的列排序时写明 NULL 放哪（ORDER BY x IS NULL, x）；
- 结果顺序有用的（取前几条、显示）写 ORDER BY，PostgreSQL 不按插入顺序返回；FROM 里的子查询起别名；
- 两张表有同名列时别 SELECT 两个同名列（PostgreSQL 取后一个，SQLite 取前一个），起别名；
- 空列表 IN () 翻成 IN (NULL)，所以别写 NOT IN (空列表)（PostgreSQL 上会一行都不剩）。

工单状态：
  draft     待确认：机器人从群聊里识别出来，等群里点「确认建单」
  open      处理中
  resolved  待验收：有人说处理完了，等提出人或验收人确认
  closed    已结案：验收通过，经验已入库
  dropped   不建单 / 已撤销
"""

import asyncio
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

import aiosqlite

from .config import get_settings

_conn: aiosqlite.Connection | None = None
_pool = None  # PostgreSQL 时是 psycopg_pool.AsyncConnectionPool
_lock = asyncio.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
  chat_id TEXT PRIMARY KEY,
  name TEXT DEFAULT '',
  owner_open_id TEXT DEFAULT '',
  settings TEXT DEFAULT '{}',
  external INTEGER DEFAULT 0,
  last_report_day INTEGER DEFAULT 0,
  last_weekly_day INTEGER DEFAULT 0,
  last_handover_at INTEGER DEFAULT 0,
  members_synced_at INTEGER DEFAULT 0,
  platform TEXT DEFAULT 'feishu',
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS members (
  chat_id TEXT NOT NULL,
  open_id TEXT NOT NULL,
  name TEXT DEFAULT '',
  updated_at INTEGER NOT NULL,
  left_at INTEGER DEFAULT 0,  -- 不在群里了（读成员名单时没有他）或只是消息里 @ 到过：行留着显示名字，不算群成员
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
  agent TEXT DEFAULT '',
  platform TEXT DEFAULT 'feishu',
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
  similar_ids TEXT DEFAULT '{}',
  suggested_assignee TEXT DEFAULT '',
  bitable_record_id TEXT DEFAULT '',
  war_room TEXT DEFAULT '',
  instructions TEXT DEFAULT '',
  collaborators TEXT DEFAULT '[]',
  signoff TEXT DEFAULT '',
  agent TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  confirmed_at INTEGER,
  resolved_at INTEGER,
  closed_at INTEGER,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_chat ON tickets(chat_id, status);
CREATE INDEX IF NOT EXISTS tickets_assignee ON tickets(assignee_open_id, status);
CREATE INDEX IF NOT EXISTS tickets_bitable ON tickets(bitable_record_id);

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
  agent TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS experiences_ticket ON experiences(ticket_id);

-- 给出的以前做法有没有被用上、用了管不管用（经验被检验）
CREATE TABLE IF NOT EXISTS experience_uses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER NOT NULL,
  experience_id INTEGER,
  standard_id INTEGER,
  used INTEGER NOT NULL,
  worked INTEGER,
  note TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS experience_uses_exp ON experience_uses(experience_id);
CREATE INDEX IF NOT EXISTS experience_uses_std ON experience_uses(standard_id);

-- 标准做法：同类经验攒够了由模型起草，群负责人批准后优先推荐
CREATE TABLE IF NOT EXISTS standards (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  title TEXT NOT NULL,
  equipment TEXT DEFAULT '',
  part TEXT DEFAULT '',
  process TEXT DEFAULT '',
  applies TEXT DEFAULT '',
  steps TEXT DEFAULT '[]',
  checks TEXT DEFAULT '[]',
  cautions TEXT DEFAULT '[]',
  experience_ids TEXT DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'draft',
  version INTEGER DEFAULT 1,
  supersedes INTEGER,
  reason TEXT DEFAULT '',
  approved_by TEXT DEFAULT '',
  approved_at INTEGER,
  card_message_id TEXT DEFAULT '',
  agent TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

-- 同一设备或件号反复出问题时提醒过谁、什么时候
CREATE TABLE IF NOT EXISTS recurrence_alerts (
  key TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  last_at INTEGER NOT NULL,
  PRIMARY KEY (key, chat_id)
);

-- 群里定下的决定和规矩
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  content TEXT NOT NULL,
  equipment TEXT DEFAULT '',
  part TEXT DEFAULT '',
  process TEXT DEFAULT '',
  decided_by TEXT DEFAULT '',
  source_message_ids TEXT DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'active',
  superseded_by INTEGER,
  card_message_id TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  ended_at INTEGER,
  ended_by TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS decisions_chat ON decisions(chat_id, status);

-- 一张单牵涉到别的群：在那个群也挂一张同步卡片。kind：link 普通同步，war_room 为这张单临时建的抢修群
CREATE TABLE IF NOT EXISTS ticket_links (
  ticket_id INTEGER NOT NULL,
  chat_id TEXT NOT NULL,
  kind TEXT DEFAULT 'link',
  card_message_id TEXT DEFAULT '',
  reason TEXT DEFAULT '',
  created_by TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  synced TEXT DEFAULT '',          -- 同步到改不了卡片的平台（企业微信）时，上次说过的「状态|负责人」，变了再说一句
  PRIMARY KEY (ticket_id, chat_id)
);
CREATE INDEX IF NOT EXISTS ticket_links_chat ON ticket_links(chat_id);

-- 手机工作台报问题时拍的照片：手机上先压成 JPEG，base64 存在库里（两种库、多进程都能读，备份一起带上）
CREATE TABLE IF NOT EXISTS ticket_photos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER NOT NULL,
  mime TEXT NOT NULL,
  data TEXT NOT NULL,
  size INTEGER DEFAULT 0,
  created_by TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ticket_photos_ticket ON ticket_photos(ticket_id, id);
CREATE INDEX IF NOT EXISTS ticket_photos_by ON ticket_photos(created_by, created_at);  -- 每人每小时传了几张（只读索引）

-- 手机工作台上按标准做法逐条勾的步骤：一张单、一份标准做法、第几步（从 0 数），勾上一行，取消就删
CREATE TABLE IF NOT EXISTS ticket_steps (
  ticket_id INTEGER NOT NULL,
  standard_id INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  done_by TEXT DEFAULT '',
  done_at INTEGER NOT NULL,
  PRIMARY KEY (ticket_id, standard_id, idx)
);

-- 设备、件号、客户、项目等对象的档案和别名（「540T」和「冲压 B 线 540T」是同一台）
CREATE TABLE IF NOT EXISTS entities (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  aliases TEXT DEFAULT '[]',
  note TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  UNIQUE (kind, name)
);

-- 没按规矩做的提醒记录
CREATE TABLE IF NOT EXISTS decision_breaches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  decision_id INTEGER NOT NULL,
  chat_id TEXT NOT NULL,
  note TEXT DEFAULT '',
  message_ids TEXT DEFAULT '[]',
  created_at INTEGER NOT NULL
);

-- 群里分享过的飞书文档，切成段做检索
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  token TEXT NOT NULL,
  kind TEXT DEFAULT 'docx',
  url TEXT DEFAULT '',
  title TEXT DEFAULT '',
  shared_by TEXT DEFAULT '',
  chunks INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE (chat_id, token)
);
CREATE TABLE IF NOT EXISTS doc_chunks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  text TEXT NOT NULL
);

-- 全文检索的三字索引（见 fulltext.py）：经验、标准做法、规矩、文档段落的文字切成三个字一组，一组一行。
-- kind：e 经验、s 标准做法、d 规矩、c 文档段落；doc_id 是那张表的 id
CREATE TABLE IF NOT EXISTS search_grams (
  kind TEXT NOT NULL,
  gram TEXT NOT NULL,
  doc_id INTEGER NOT NULL,
  PRIMARY KEY (kind, gram, doc_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS search_grams_doc ON search_grams(kind, doc_id);

-- 用大白话查业务数据：每次查了什么、生成的 SQL，留底备查
CREATE TABLE IF NOT EXISTS data_queries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT DEFAULT '',
  asker TEXT DEFAULT '',
  source TEXT DEFAULT '',
  question TEXT DEFAULT '',
  sql TEXT DEFAULT '',
  rows INTEGER DEFAULT 0,
  error TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);

-- 风险监控：上次跑的时间和结果指纹（结果没变就不重复报）
CREATE TABLE IF NOT EXISTS watch_state (
  name TEXT PRIMARY KEY,
  last_run INTEGER DEFAULT 0,
  last_hash TEXT DEFAULT '',
  last_alert INTEGER DEFAULT 0
);

-- 带教：谁跟着谁学哪一类问题
CREATE TABLE IF NOT EXISTS mentorships (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  mentor TEXT NOT NULL,
  mentee TEXT NOT NULL,
  topic TEXT NOT NULL,
  active INTEGER DEFAULT 1,
  created_by TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS minutes_seen (
  minute_token TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (minute_token, chat_id)
);

-- 会议待办：一场会整理出来的一张汇总卡（妙记生成事件自动触发，或者群里发了妙记链接）
CREATE TABLE IF NOT EXISTS meetings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  minute_token TEXT DEFAULT '',
  title TEXT DEFAULT '',
  started_at INTEGER,
  source TEXT DEFAULT 'link',      -- link 群里发的妙记链接；event 妙记生成事件
  message_id TEXT DEFAULT '',      -- 发链接的那条消息（事件触发的没有）
  requester TEXT DEFAULT '',       -- 发链接的人或妙记所有者，记为工单提出人
  card_message_id TEXT DEFAULT '',
  decided_by TEXT DEFAULT '',      -- 谁点的「全部确认建单」
  decided_at INTEGER,
  calendar TEXT DEFAULT '',        -- 写日程的结果（几张写进去了、失败原因）
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS meetings_chat ON meetings(chat_id);

-- 汇总卡上的每一项：kind=new 新建（先建成不单独发卡片的待确认单），kind=link 会上说的是本群在处理的单
CREATE TABLE IF NOT EXISTS meeting_items (
  meeting_id INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  kind TEXT NOT NULL,
  ticket_id INTEGER NOT NULL,
  at TEXT DEFAULT '',              -- 会议里的时间点「03:41」
  note TEXT DEFAULT '',            -- link：会上的说法，确认后记进那张单
  state TEXT DEFAULT 'pending',    -- pending 待确认；done 建了或记了；skipped 不用建、不关联
  decided_by TEXT DEFAULT '',
  calendar_event_id TEXT DEFAULT '',
  PRIMARY KEY (meeting_id, idx)
);
CREATE INDEX IF NOT EXISTS meeting_items_ticket ON meeting_items(ticket_id);

-- 模型调用：每次一行，看板上看用量和估算费用，也用来管每天的 token 预算（明细留 120 天）
CREATE TABLE IF NOT EXISTS llm_usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL,
  purpose TEXT NOT NULL,
  provider TEXT DEFAULT '',
  model TEXT DEFAULT '',
  prompt_tokens INTEGER DEFAULT 0,
  cached_tokens INTEGER DEFAULT 0,
  completion_tokens INTEGER DEFAULT 0,
  total_tokens INTEGER DEFAULT 0,
  cost REAL,
  ok INTEGER DEFAULT 1,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS llm_usage_day ON llm_usage(day);

-- 角色：谁在哪个群担任什么（负责人、验收人、班长、质量……）；chat_id 为 * 表示全厂通用
CREATE TABLE IF NOT EXISTS roles (
  chat_id TEXT NOT NULL,
  role TEXT NOT NULL,
  open_id TEXT NOT NULL,
  created_by TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  PRIMARY KEY (chat_id, role, open_id)
);
CREATE INDEX IF NOT EXISTS roles_open_id ON roles(open_id);

-- 审批（见 approvals.py）：报废、停线、放行、采购、延期等按群设置 approval_chains 逐级审批。
-- chat_id 决定用哪个群的审批链和角色（关联工单的就是工单所在群），post_chat 是在哪个群申请的、卡片发在哪；
-- steps 有序列表 [{role, who, status pending|approved|rejected, by, at, comment, since, reminded}]；
-- status pending|approved|rejected|cancelled；payload 存延期的新旧截止；card_message_id 是当前这一级的审批卡
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  chat_id TEXT NOT NULL,
  ticket_id INTEGER,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  detail TEXT DEFAULT '',
  requester TEXT DEFAULT '',
  steps TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'pending',
  payload TEXT DEFAULT '{}',
  source TEXT DEFAULT '',
  message_id TEXT DEFAULT '',
  post_chat TEXT DEFAULT '',
  card_message_id TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  decided_at INTEGER
);
CREATE INDEX IF NOT EXISTS approvals_chat ON approvals(chat_id, status);
CREATE INDEX IF NOT EXISTS approvals_ticket ON approvals(ticket_id);

-- 代理（见 delegations.py）：open_id 请假、出差期间，chat_id 这个群（* 表示所有群）的事交给 delegate 跟。
-- end_at 不含（到点自动失效）；created_in 是在哪个群设的（私聊设的为空）；
-- started / ended 是 worker 到点做过没有（开始时把代理人拉进群、刷新卡片、@ 代理人交接，结束时私信本人）
CREATE TABLE IF NOT EXISTS delegations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  open_id TEXT NOT NULL,
  delegate TEXT NOT NULL,
  chat_id TEXT NOT NULL DEFAULT '*',
  start_at INTEGER NOT NULL,
  end_at INTEGER NOT NULL,
  reason TEXT DEFAULT '',
  created_by TEXT DEFAULT '',
  created_in TEXT DEFAULT '',
  created_at INTEGER NOT NULL,
  cancelled_at INTEGER DEFAULT 0,
  cancelled_by TEXT DEFAULT '',
  started INTEGER DEFAULT 0,
  ended INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS delegations_open_id ON delegations(open_id, end_at);
CREATE INDEX IF NOT EXISTS delegations_delegate ON delegations(delegate, end_at);

-- 岗位助手（见 agents.py）：内置计划、质量、设备、物料、安全五个，可以改、停用，也能加自定义的。
-- domains 是归属规则 {categories, keywords, equipment, parts}；tools 是问答时能用的工具（空表示全部）；
-- app_id_env / app_secret_env 是它自己飞书应用的凭据放在哪两个环境变量里（都有值才用它自己的机器人发言）
CREATE TABLE IF NOT EXISTS agents (
  key TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  role TEXT DEFAULT '',
  domains TEXT DEFAULT '{}',
  persona TEXT DEFAULT '',
  tools TEXT DEFAULT '[]',
  duties TEXT DEFAULT '',
  app_id_env TEXT DEFAULT '',
  app_secret_env TEXT DEFAULT '',
  enabled INTEGER DEFAULT 1,
  builtin INTEGER DEFAULT 0,
  sort INTEGER DEFAULT 0,
  updated_by TEXT DEFAULT '',
  updated_at INTEGER DEFAULT 0
);

-- 岗位助手用自己的飞书应用发出的消息：卡片只能由发它的机器人更新，patch 时照这里找回应用
CREATE TABLE IF NOT EXISTS agent_messages (
  message_id TEXT PRIMARY KEY,
  agent TEXT NOT NULL,
  created_at INTEGER NOT NULL
);

-- 岗位助手巡检发现的事（见 patrol.py）：去重、每天的一句话小结、看板统计都读它。
-- kind：breach 规矩提醒、recurrence 复发、key_person 关键人、delivery 可能赶不上截止、watch 风险监控、
-- safety_draft 安全单没人确认、safety_stale 安全单没进展、consult 主责助手发起的会商、
-- standard 整理的助手起草了标准做法（key S-3）、handoff 改类别或点名后接手了一张单（key #12）
CREATE TABLE IF NOT EXISTS agent_findings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent TEXT NOT NULL DEFAULT '',
  chat_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  key TEXT NOT NULL DEFAULT '',
  ticket_id INTEGER,
  summary TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_findings_chat ON agent_findings(chat_id, created_at);
CREATE INDEX IF NOT EXISTS agent_findings_key ON agent_findings(kind, key, chat_id);

-- 岗位助手每天给群里的一句话小结：同一个助手、同一个群、同一天只说一次；没事不发的也记一行（text 为空）
CREATE TABLE IF NOT EXISTS agent_briefs (
  agent TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  day INTEGER NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  message_id TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  PRIMARY KEY (agent, chat_id, day)
);

-- 会商（见 consult.py）：跨领域的单由主责助手（lead）发起，参加的助手（agents，主责在前）各给一段本领域分析
-- （opinions：key -> {view, actions, risk, need} 或 {error}），Collie 汇总（summary：{consensus, conflicts, options, next}）
-- 成会商卡片，结论由人定。trigger：auto 按群设置自动、ask 有人 @Collie 要求。
-- status：running 各助手在写、open 等人定、decided 已定、failed 没做成。option 是选的第几个做法（从 0 起），-1 是自己写的
CREATE TABLE IF NOT EXISTS consults (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id INTEGER NOT NULL,
  chat_id TEXT NOT NULL,
  lead TEXT NOT NULL DEFAULT '',
  agents TEXT NOT NULL DEFAULT '[]',
  trigger TEXT NOT NULL DEFAULT 'auto',
  requested_by TEXT DEFAULT '',
  focus TEXT DEFAULT '',
  opinions TEXT DEFAULT '{}',
  summary TEXT DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'running',
  conclusion TEXT DEFAULT '',
  option INTEGER DEFAULT -1,
  decided_by TEXT DEFAULT '',
  decided_at INTEGER,
  card_message_id TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS consults_ticket ON consults(ticket_id);

-- 主机器人命名空间的 open_id 对应的 user_id、union_id（岗位助手自己的应用 @ 人、收按钮回调时换算用）
CREATE TABLE IF NOT EXISTS user_ids (
  open_id TEXT PRIMARY KEY,
  user_id TEXT DEFAULT '',
  union_id TEXT DEFAULT '',
  updated_at INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS user_ids_user ON user_ids(user_id);
CREATE INDEX IF NOT EXISTS user_ids_union ON user_ids(union_id);

-- 统一身份（见 identity.py）：一个人（persons）在飞书、钉钉、企业微信上的账号（identities）。
-- user_id 就是系统里到处用的编号（飞书 open_id 原样，钉钉 ding:…，企业微信 wecom:…）；没登记的账号自己算一个人
CREATE TABLE IF NOT EXISTS persons (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS identities (
  user_id TEXT PRIMARY KEY,
  person_id INTEGER NOT NULL,
  platform TEXT DEFAULT 'feishu',
  name TEXT DEFAULT '',
  mobile_hash TEXT DEFAULT '',      -- 手机号、邮箱只存哈希（盐在 kv identity_salt）
  email_hash TEXT DEFAULT '',
  linked_by TEXT DEFAULT '',        -- 怎么和这个人归到一起的：空（一开始就是）、mobile、email、code、admin；split 是管理员拆出来的，不再自动归并
  linked_actor TEXT DEFAULT '',     -- 绑定、合并、拆开是谁做的
  linked_at INTEGER DEFAULT 0,
  checked_at INTEGER DEFAULT 0,     -- 上次去平台通讯录读手机号邮箱的时间
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS identities_person ON identities(person_id);
CREATE INDEX IF NOT EXISTS identities_mobile ON identities(mobile_hash);
CREATE INDEX IF NOT EXISTS identities_email ON identities(email_hash);

-- 钉钉、企业微信的消息（飞书不用）：这两个平台的接口不认「回复某条消息」「改某条消息」，所以发出和收到的消息
-- 都记一笔：消息号 -> 群或私聊对象，回复就发到同一个地方，改卡片按卡片号更新，「回复 1」按这里记的按钮回调。
-- kind：in 收到的、text 发出的文字（含卡片退化成的文字）、card 发出的卡片、event 企业微信点按钮的回调（去重用）；buttons 是按编号排的按钮回调数据
-- [{"v": 按钮的 value, "t": 按钮文字, "f": [输入框名]}]；digest 是上次发出的内容摘要，内容没变就不再更新。
CREATE TABLE IF NOT EXISTS channel_messages (
  message_id TEXT PRIMARY KEY,
  platform TEXT NOT NULL,
  chat_id TEXT DEFAULT '',          -- 群（带平台前缀）；单聊里收到的消息是那个单聊会话
  chat_type TEXT DEFAULT 'group',   -- group / p2p
  user_id TEXT DEFAULT '',          -- 私信对象，或收到的消息的发送人
  kind TEXT DEFAULT 'text',
  buttons TEXT DEFAULT '',
  digest TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS channel_messages_chat ON channel_messages(chat_id, created_at);
CREATE INDEX IF NOT EXISTS channel_messages_user ON channel_messages(user_id, created_at);

CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- 配置向导（app/setup）填的平台凭据、模型密钥等：value 是用主密钥加密的密文（app/vault.py），启动时解密叠到配置上；
-- 环境变量里设了同名的以环境变量为准。updated_by 是谁存的（看板账号，或「设置码」）
CREATE TABLE IF NOT EXISTS config_values (
  name TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  updated_by TEXT NOT NULL DEFAULT ''
);

-- 多进程（cluster.py，只在 PostgreSQL 上写）：在跑的进程，每 15 秒报一次到；holds 是它拿着的租约（JSON 列表）
CREATE TABLE IF NOT EXISTS procs (
  name TEXT PRIMARY KEY,
  role TEXT NOT NULL,
  host TEXT DEFAULT '',
  pid INTEGER DEFAULT 0,
  holds TEXT DEFAULT '[]',
  started_at REAL NOT NULL,
  seen_at REAL NOT NULL
);

-- 租约（cluster.py，只在 PostgreSQL 上写）：同一时刻只该有一个进程做的事（worker 主、各平台收消息的连接），
-- 以及跨进程的锁（告警按群、会商按单、多维表、拉人按群）。到 expires_at 没续上就算放掉了
CREATE TABLE IF NOT EXISTS leases (
  name TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  expires_at REAL NOT NULL,
  since REAL NOT NULL
);

-- 任务队列（jobs.py，只在 PostgreSQL 上用；SQLite 单进程时在本进程直接跑）：识别、整理经验这类要调模型的活。
-- 同一 (kind, key) 只有一行：state wait 等着、run 正在跑（owner 是哪个进程）。群聊识别按群防抖：first_at 是第一次排上的
-- 时刻；跑的时候又排进来的记 again 和 next_*，跑完按它重新等。fails 是连着失败几次（定重试间隔）
CREATE TABLE IF NOT EXISTS jobs (
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  payload TEXT DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'wait',
  run_at REAL NOT NULL,
  first_at REAL NOT NULL,
  again INTEGER DEFAULT 0,
  next_run_at REAL DEFAULT 0,
  next_first_at REAL DEFAULT 0,
  owner TEXT DEFAULT '',
  started_at REAL DEFAULT 0,
  fails INTEGER DEFAULT 0,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (kind, key)
);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(state, run_at);

-- 企业微信长连接同时只能有一条，发消息也走这条：拆成多进程后，没拿着连接的进程（worker 的提醒、web 的看板操作）
-- 要发的先放这里，由拿着连接的进程发出去（channels/wecom.py）
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  platform TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  body TEXT NOT NULL,
  reply_to TEXT DEFAULT '',
  created_at REAL NOT NULL
);
"""


MIGRATIONS = [
    ("chats", "external", "INTEGER DEFAULT 0"),
    ("chats", "last_weekly_day", "INTEGER DEFAULT 0"),
    ("tickets", "card_attempts", "INTEGER DEFAULT 0"),
    ("tickets", "similar_ids", "TEXT DEFAULT '{}'"),
    ("tickets", "suggested_assignee", "TEXT DEFAULT ''"),
    ("chats", "last_handover_at", "INTEGER DEFAULT 0"),
    ("decisions", "reason", "TEXT DEFAULT ''"),
    ("decisions", "evidence", "TEXT DEFAULT '[]'"),
    ("decisions", "reviewed_at", "INTEGER DEFAULT 0"),
    ("standards", "reviewed_at", "INTEGER DEFAULT 0"),
    ("tickets", "followers", "TEXT DEFAULT '[]'"),
    ("decisions", "subject_kind", "TEXT DEFAULT ''"),
    ("decisions", "subject", "TEXT DEFAULT ''"),
    # 多维表：每行上次推上去的值（分辨多维表里哪些格子被人改过），标准做法和规矩也进多维表
    ("tickets", "bitable_synced", "TEXT DEFAULT '{}'"),
    ("experiences", "bitable_synced", "TEXT DEFAULT '{}'"),
    ("standards", "bitable_record_id", "TEXT DEFAULT ''"),
    ("standards", "bitable_synced", "TEXT DEFAULT '{}'"),
    ("decisions", "bitable_record_id", "TEXT DEFAULT ''"),
    ("decisions", "bitable_synced", "TEXT DEFAULT '{}'"),
    # 知识管理：经验可以标「过时」不再推荐，标准做法可以停用，停用规矩时记下原因
    ("experiences", "outdated_at", "INTEGER DEFAULT 0"),
    ("experiences", "outdated_by", "TEXT DEFAULT ''"),
    ("experiences", "outdated_reason", "TEXT DEFAULT ''"),
    ("standards", "retired_at", "INTEGER DEFAULT 0"),
    ("standards", "retired_by", "TEXT DEFAULT ''"),
    ("standards", "retired_reason", "TEXT DEFAULT ''"),
    ("decisions", "end_reason", "TEXT DEFAULT ''"),
    # 抢修群：同步关系记在 ticket_links（kind='war_room'），tickets.war_room 记群号，卡片据此显示
    ("ticket_links", "kind", "TEXT DEFAULT 'link'"),
    # 跨平台同步：企业微信的卡片发出去就改不了，状态或负责人变了在那边补一句，记下上次说的
    ("ticket_links", "synced", "TEXT DEFAULT ''"),
    # 群成员：退了群的、只是被 @ 到过的标 left_at，看工单的范围（people.visible_chats）不算他们
    ("members", "left_at", "INTEGER DEFAULT 0"),
    ("tickets", "war_room", "TEXT DEFAULT ''"),
    # 设备告警自动派单：处置要求（有它的单卡片按维修工单样式画）
    ("tickets", "instructions", "TEXT DEFAULT ''"),
    # 协办人：open_id 列表，和跟学（followers）分开。能记进展、点「处理完了」，到期提醒一起 @，责任仍在负责人
    ("tickets", "collaborators", "TEXT DEFAULT '[]'"),
    # 会签：处理完后本轮要哪些角色签字、谁签了（JSON 列表，见 signoff.py）；空串表示不用会签
    ("tickets", "signoff", "TEXT DEFAULT ''"),
    # 岗位助手：这张单归哪个助手跟（agents.key），空表示 Collie 自己
    ("tickets", "agent", "TEXT DEFAULT ''"),
    # 岗位助手的巡检职责（JSON 列表，见 agents.DUTIES）；空串表示还没设过，启动时给内置助手补默认
    ("agents", "duties", "TEXT DEFAULT ''"),
    # 知识署名：这条经验、这份标准做法是哪个岗位助手整理的（agents.key），空表示 Collie。
    # 经验取结案时工单归的助手，标准做法取来源经验里最多的那个；升级后第一次启动给旧数据补一次（agents.backfill_knowledge）
    ("experiences", "agent", "TEXT DEFAULT ''"),
    ("standards", "agent", "TEXT DEFAULT ''"),
    # @Collie 的问题由哪个岗位助手答的（agents.key，空是 Collie 或不是问题）：看板岗位助手页数「被问了几次」
    ("messages", "agent", "TEXT DEFAULT ''"),
    # 多平台（见 app/channels）：群和消息来自哪个平台（feishu / dingtalk / wecom）。非飞书的编号带前缀，
    # 这一列方便看板筛选和统计；旧数据都是飞书，默认值就对，不用迁
    ("chats", "platform", "TEXT DEFAULT 'feishu'"),
    ("messages", "platform", "TEXT DEFAULT 'feishu'"),
    # 手机工作台报问题时附的照片张数（照片在 ticket_photos）：卡片上写「照片 N 张」和打开工作台的链接
    ("tickets", "photos", "INTEGER DEFAULT 0"),
]

# 补完列再建的索引（旧库的表可能还没有这些列，不能写在 SCHEMA 里）。按大数据量演示库计时（5 万张单、50 万条消息）加的：
INDEXES = [
    # 提醒、交付风险、安全巡检、过期草稿：按状态找，处理中的再按截止时间
    "CREATE INDEX IF NOT EXISTS tickets_status_due ON tickets(status, due_at)",
    # 同类问题的处理用时（report.typical_span）：同设备、同件号、同类别的结案单按结案时间倒序取 30 张
    "CREATE INDEX IF NOT EXISTS tickets_equipment ON tickets(equipment, status, closed_at)",
    "CREATE INDEX IF NOT EXISTS tickets_part ON tickets(part, status, closed_at)",
    "CREATE INDEX IF NOT EXISTS tickets_category ON tickets(category, status, closed_at)",
    # 看板「替你催了几次」、识别准确率里的「否掉」：按事件种类和时间数
    "CREATE INDEX IF NOT EXISTS ticket_events_kind ON ticket_events(kind, created_at)",
    # 岗位助手「被问了几次」：只有 @ 了机器人的消息（几十分之一）进这个索引
    "CREATE INDEX IF NOT EXISTS messages_asked ON messages(chat_id, created_at) WHERE mentions_bot=1",
    # 群聊识别、重启后补识别：还没识别的消息
    "CREATE INDEX IF NOT EXISTS messages_pending ON messages(chat_id, id) WHERE processed=0",
    # 私信发到这个人最近说过话的那个平台的账号（identity.preferred）
    "CREATE INDEX IF NOT EXISTS messages_sender ON messages(sender_open_id, created_at)",
    # 看板工单页的负责人筛选：只读索引就能列出有哪些负责人
    "CREATE INDEX IF NOT EXISTS tickets_chat_assignee ON tickets(chat_id, assignee_open_id)",
    # 手机工作台「我提的」：按提出人找
    "CREATE INDEX IF NOT EXISTS tickets_reporter ON tickets(reporter_open_id, status)",
    "CREATE INDEX IF NOT EXISTS experience_uses_ticket ON experience_uses(ticket_id)",
    "CREATE INDEX IF NOT EXISTS experiences_chat ON experiences(chat_id, created_at)",
    # 每天小结一个助手一个群一行、没按规矩做的提醒：一年下来几十万行，看板和小结按群查
    "CREATE INDEX IF NOT EXISTS agent_briefs_chat ON agent_briefs(chat_id, created_at)",
    "CREATE INDEX IF NOT EXISTS decision_breaches_chat ON decision_breaches(chat_id, created_at)",
    "CREATE INDEX IF NOT EXISTS decision_breaches_decision ON decision_breaches(decision_id)",
]


def is_pg() -> bool:
    return get_settings().database_url.startswith(("postgresql://", "postgres://"))


def where() -> str:
    """日志和体检里说库在哪：SQLite 是文件路径，PostgreSQL 是去掉密码的地址。"""
    if not is_pg():
        return get_settings().db_path
    return mask_url(get_settings().database_url)


def mask_url(url: str) -> str:
    """连接串里的密码换成 ***（用户名:密码@、?password=…）。"""
    url = re.sub(r"(://[^:/@]*):[^?#]*@", r"\1:***@", url)  # 到 ? 之前最后一个 @：密码里没编码的 @ 也盖住
    return re.sub(r"(password=)[^&]*", r"\1***", url)


def url_problem(url: str) -> str:
    """PostgreSQL 连接串的用户名、密码里带了没编码的 @ / ? #：libpq 从中间断开，把密码的后半截当成主机名或端口，
    连不上时报错原文里就带着这一截（启动报错、迁移工具、日志都会打出来）。连之前先拦下，返回原因。"""
    rest = url.split("://", 1)[-1]
    if "@" not in rest:
        return ""
    userinfo = rest[:rest.rfind("@")]
    if any(c in userinfo for c in "@/?#"):
        return ("用户名或密码里有没编码的 @ / ? # 这类字符：按 URL 编码写（@ 写成 %40、/ 写成 %2F、? 写成 %3F、# 写成 %23、"
                "% 写成 %25），或者地址里不写密码、改用 PGPASSWORD 环境变量给")
    return ""


def tables() -> list[str]:
    """SCHEMA 里的表名（按建表顺序），迁移工具按它拷。"""
    return [m.group(1).lower() for stmt in _statements(SCHEMA)
            if (m := re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", stmt, re.I))]


def serial(table: str) -> bool:
    """这张表的 id 是自增的（SQLite AUTOINCREMENT，PostgreSQL 自增列）。"""
    return table in _SERIAL


async def connect() -> None:
    """打开库（第一次调用时建表、补列、建索引）。各个读写函数自己会调，启动时先调一次好尽早发现连不上。"""
    global _conn, _pool
    if _conn is not None or _pool is not None:
        return
    async with _lock:
        if _conn is not None or _pool is not None:
            return
        if is_pg():
            _pool = await _open_pg()
            return
        path = get_settings().db_path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        c = await aiosqlite.connect(path, isolation_level=None)
        c.row_factory = aiosqlite.Row
        await c.execute("PRAGMA journal_mode=WAL")
        await c.execute("PRAGMA cache_size=-65536")  # 页缓存 64MB（默认约 2MB）：库大了以后看板统计、巡检反复读同几张表
        await c.execute("PRAGMA foreign_keys=ON")
        await c.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:  # 旧库补列
            async with c.execute(f"PRAGMA table_info({table})") as cur:
                cols = {r[1] for r in await cur.fetchall()}
            if col not in cols:
                await c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        for ddl in INDEXES:
            await c.execute(ddl)
        _conn = c


@asynccontextmanager
async def bulk():
    """大批写入（升级时重建全文索引）：SQLite 上包成一个事务，省掉每条语句各提交一次。只在启动时、
    别的任务还没开始写库时用；出错也提交已写的部分（不回滚，免得连带撤掉别处同时写进来的）。
    PostgreSQL 上不包：连接池里每条语句各取一个连接，各自提交。"""
    await connect()
    if _conn is None:
        yield
        return
    await _conn.execute("BEGIN")
    try:
        yield
    finally:
        if _conn.in_transaction:  # SQLite 自己回滚了（磁盘满等）就没有事务可提交，别用提交的报错盖掉原来的错
            await _conn.execute("COMMIT")


async def close() -> None:
    global _conn, _pool
    if _conn is not None:
        await _conn.close()
        _conn = None
    if _pool is not None:
        await _pool.close()
        _pool = None


async def executescript(script: str) -> None:
    """建表脚本（演示的 sim_* 表也用它）：按 SQLite 写，PostgreSQL 时逐条翻译。"""
    await connect()
    if _pool is None:
        await _conn.executescript(script)
        return
    async with _pool.connection() as c:
        for q in pg_script_sql(script):
            await c.execute(q, ())


async def execute(sql: str, params: tuple | list = ()) -> int:
    """返回 lastrowid（PostgreSQL 上只有往带自增 id 的表插入时有，其他是 0）。"""
    await connect()
    if _pool is not None:
        return await _pg_run(sql, params, "id")
    cur = await _conn.execute(sql, params)
    rid = cur.lastrowid
    await cur.close()
    return rid or 0


async def update(sql: str, params: tuple | list = ()) -> int:
    """UPDATE / DELETE：返回改动的行数（带条件的更新靠它判断有没有抢到）。"""
    await connect()
    if _pool is not None:
        return await _pg_run(sql, params, "count")
    cur = await _conn.execute(sql, params)
    n = cur.rowcount
    await cur.close()
    return max(n, 0)


async def insert_ignore(sql: str, params: tuple | list = ()) -> int:
    """INSERT OR IGNORE：真插进去了返回新行 id（表没有自增 id 时返回非 0），被忽略返回 0。"""
    await connect()
    if _pool is not None:
        return await _pg_run(sql, params, "ignore")
    cur = await _conn.execute(sql, params)
    rid = cur.lastrowid if cur.rowcount else 0
    await cur.close()
    return rid or 0


async def fetchone(sql: str, params: tuple | list = ()) -> dict | None:
    await connect()
    if _pool is not None:
        return await _pg_run(sql, params, "one")
    async with _conn.execute(sql, params) as cur:
        row = await cur.fetchone()
    return dict(row) if row else None


async def fetchall(sql: str, params: tuple | list = ()) -> list[dict]:
    await connect()
    if _pool is not None:
        return await _pg_run(sql, params, "all")
    async with _conn.execute(sql, params) as cur:
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


def readonly(dicts: bool = False):
    """同步、只读地打开库，给体检这类命令行工具用（不建表、不升级，服务开着也能读）。
    SQLite 库文件还没有时返回 None；PostgreSQL 连不上抛异常（ERRORS 里的一种）。
    返回的连接用 execute(sql).fetchone() / fetchall() 取元组（dicts=True 取 dict），用完 close()。"""
    if is_pg():
        import psycopg
        from psycopg.rows import dict_row, tuple_row

        con = psycopg.connect(get_settings().database_url, connect_timeout=5, autocommit=True,
                              row_factory=dict_row if dicts else tuple_row)
        con.execute("SET default_transaction_read_only = on")
        return con
    path = Path(get_settings().db_path)
    if not path.exists():
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    if dicts:
        con.row_factory = sqlite3.Row
    return con


def errors() -> tuple[type[Exception], ...]:
    """readonly() 的连接会抛的异常。"""
    try:
        import psycopg
    except ImportError:
        return (sqlite3.Error,)
    return sqlite3.Error, psycopg.Error


# ---------- PostgreSQL ----------

SETUP_LOCK = 0x436F6C6C6965   # 建表时的会话锁（"Collie"）：几个进程同时启动（或迁移工具在建表）时一个一个来
_SERIAL: set[str] = set()       # 有自增 id 的表：插入时 RETURNING id 取回新行号
_PK: dict[str, list[str]] = {}  # 各表主键：INSERT OR REPLACE 翻成 ON CONFLICT (主键) DO UPDATE


async def _open_pg():
    from psycopg_pool import AsyncConnectionPool
    from psycopg.rows import dict_row

    s = get_settings()
    pool = AsyncConnectionPool(s.database_url, min_size=1, max_size=max(2, s.db_pool_size), open=False, name="collie",
                               kwargs={"autocommit": True, "row_factory": dict_row}, configure=_configure)
    await pool.open(wait=True, timeout=30)
    try:
        async with pool.connection() as c:
            await c.execute("SELECT pg_advisory_lock(%s)", (SETUP_LOCK,))
            try:
                for q in pg_setup_sql():
                    await c.execute(q, ())
            finally:
                await c.execute("SELECT pg_advisory_unlock(%s)", (SETUP_LOCK,))
    except BaseException:
        await pool.close()
        raise
    return pool


def pg_setup_sql() -> list[str]:
    """PostgreSQL 上建表、旧库补列、建索引的语句，按顺序执行，重复执行无妨（服务启动和迁移工具共用）。
    执行时先拿 SETUP_LOCK 会话锁。"""
    out = [q for stmt in _statements(SCHEMA) if (q := _pg(stmt, True)[0])]
    out += [_pg(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {ddl}", True)[0] for table, col, ddl in MIGRATIONS]
    out += [_pg(ddl, True)[0] for ddl in INDEXES]
    return out


def pg_script_sql(script: str) -> list[str]:
    """SCHEMA 以外的建表脚本（演示的 sim_* 表）翻成 PostgreSQL 的语句，同时记下其中的自增表和主键。"""
    _learn(script)
    return [q for stmt in _statements(script) if (q := _pg(stmt, True)[0])]


async def _configure(conn) -> None:
    """每个新连接：读写的值和 SQLite 保持一样的 Python 类型。"""
    from psycopg.adapt import Dumper, Loader

    class Num(Loader):  # numeric（SUM、AVG 的结果）→ int 或 float，不要 Decimal
        def load(self, data):
            v = bytes(data).decode()
            try:
                return int(v)
            except ValueError:
                return float(v)

    class Bool(Loader):  # 比较的结果（SELECT a=b）→ 1/0
        def load(self, data):
            return 1 if bytes(data) == b"t" else 0

    class BoolAsInt(Dumper):  # True/False → 1/0：真假都存在整数列里
        oid = 21  # int2

        def dump(self, obj):
            return b"1" if obj else b"0"

    conn.adapters.register_loader("numeric", Num)
    conn.adapters.register_loader("bool", Bool)
    conn.adapters.register_dumper(bool, BoolAsInt)


async def _pg_run(sql: str, params, mode: str):
    q, returning = _pg(sql)
    # PostgreSQL 的文本里不能有 \x00（SQLite 可以）：群消息里偶尔带上，去掉，免得整条消息存不进去
    params = tuple(p.replace("\x00", "") if isinstance(p, str) and "\x00" in p else p for p in params)
    async with _pool.connection() as c:
        cur = await c.execute(q, params)
        if mode == "all":
            return await cur.fetchall()
        if mode == "one":
            return await cur.fetchone()
        if mode == "count":
            return max(cur.rowcount, 0)
        if returning:
            row = await cur.fetchone()
            return row["id"] if row else 0
        return 1 if mode == "ignore" and cur.rowcount > 0 else 0


def _split(sql: str) -> list[tuple[str, str]]:
    """把 SQL 切成 code、str（'…'）、name（"…"）、comment（-- …）几段，翻译只动 code。"""
    out: list[tuple[str, str]] = []
    i = start = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch in "'\"":
            if start < i:
                out.append(("code", sql[start:i]))
            j = i + 1
            while j < n and not (sql[j] == ch and not sql.startswith(ch * 2, j)):
                j += 2 if sql.startswith(ch * 2, j) else 1
            out.append(("str" if ch == "'" else "name", sql[i:j + 1]))
            i = start = j + 1
        elif sql.startswith("--", i):
            if start < i:
                out.append(("code", sql[start:i]))
            j = sql.find("\n", i)
            j = n if j < 0 else j
            out.append(("comment", sql[i:j]))
            i = start = j
        else:
            i += 1
    if start < n:
        out.append(("code", sql[start:]))
    return out


def _statements(script: str) -> list[str]:
    """建表脚本按分号拆成一条条语句（字符串里的分号、注释不算）。"""
    out, cur = [], []
    for kind, s in _split(script):
        if kind == "comment":
            continue
        if kind != "code":
            cur.append(s)
            continue
        *done, rest = s.split(";")
        for piece in done:
            cur.append(piece)
            out.append("".join(cur).strip())
            cur = []
        cur.append(rest)
    out.append("".join(cur).strip())
    return [x for x in out if x]


_WITHOUT_ROWID = re.compile(r"\)\s*WITHOUT\s+ROWID\s*$", re.I)  # SQLite 的无 rowid 表，PostgreSQL 的表本来就没有
_LIKE = re.compile(r"\bLIKE\b", re.I)
_ROWID = re.compile(r"\browid\b", re.I)
_RESERVED = re.compile(r"\b(similar)\b")  # 列名撞了 PostgreSQL 的保留字（tickets.similar）
_EMPTY_IN = re.compile(r"\bIN\s*\(\s*\)", re.I)  # 列表是空的：SQLite 认 IN ()（什么都不匹配），PostgreSQL 报语法错
_INSERT = re.compile(r"\s*INSERT\s+(?:OR\s+(IGNORE|REPLACE)\s+)?INTO\s+(\w+)\s*(?:\(([^)]*)\))?", re.I)
_TYPES = [(re.compile(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.I), "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY"),
          (re.compile(r"\bINTEGER\b", re.I), "BIGINT"), (re.compile(r"\bREAL\b", re.I), "DOUBLE PRECISION")]


@lru_cache(maxsize=4096)
def _pg(sql: str, ddl: bool = False) -> tuple[str, bool]:
    """SQLite 写法 → (PostgreSQL 写法, 有没有 RETURNING id)。
    ddl=True 时还换列类型（INTEGER 时间戳会超过 int4，一律 BIGINT）。"""
    if ddl:
        sql = _WITHOUT_ROWID.sub(")", sql.strip().rstrip(";"))
    parts = []
    for kind, s in _split(sql):
        if kind == "code":
            s = s.replace("%", "%%").replace("?", "%s")  # 参数总是按元组传（可以是空的），psycopg 会把 %% 还原
            s = _ROWID.sub("ctid", _RESERVED.sub(r'"\1"', _LIKE.sub("ILIKE", s)))
            s = _EMPTY_IN.sub("IN (NULL)", s)
            if ddl:
                for pat, rep in _TYPES:
                    s = pat.sub(rep, s)
        elif kind == "str":
            s = s.replace("%", "%%")
        elif kind == "comment":
            continue
        parts.append(s)
    q = "".join(parts).strip().rstrip(";").rstrip()
    m = _INSERT.match(q)
    if not m:
        return q, False
    mode, table = (m.group(1) or "").upper(), m.group(2).lower()
    if mode:
        q = re.sub(r"^\s*INSERT\s+OR\s+\w+\s+INTO", "INSERT INTO", q, count=1, flags=re.I)
    if mode == "IGNORE":
        q += " ON CONFLICT DO NOTHING"
    elif mode == "REPLACE":  # SQLite 是删了旧行再插；这里只改写明的列（没写的列保留旧值，现有用法里没区别）
        pk = _PK.get(table) or []
        cols = [c.strip() for c in (m.group(3) or "").split(",") if c.strip()]
        if not pk or not cols:
            raise ValueError(f"INSERT OR REPLACE 要写明列名，表要有主键：{table}")
        sets = [f"{c}=EXCLUDED.{c}" for c in cols if c.strip('"').lower() not in pk]
        q += f" ON CONFLICT ({', '.join(pk)}) DO " + (f"UPDATE SET {', '.join(sets)}" if sets else "NOTHING")
    returning = table in _SERIAL and not re.search(r"\bRETURNING\b", q, re.I)
    if returning:
        q += " RETURNING id"
    return q, returning


def _learn(script: str) -> None:
    """从建表脚本里记下哪些表有自增 id、各表主键是什么。"""
    for stmt in _statements(script):
        m = re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s*\((.*)\)\s*(?:WITHOUT\s+ROWID\s*)?$",
                     stmt, re.I | re.S)
        if not m:
            continue
        table, body = m.group(1).lower(), m.group(2)
        items, depth, cur = [], 0, ""
        for ch in body:  # 按最外层的逗号拆列定义
            depth += (ch == "(") - (ch == ")")
            if ch == "," and depth == 0:
                items.append(cur.strip())
                cur = ""
            else:
                cur += ch
        items.append(cur.strip())
        for item in items:
            if k := re.match(r"PRIMARY\s+KEY\s*\(([^)]*)\)", item, re.I):
                _PK[table] = [c.strip().lower() for c in k.group(1).split(",")]
            elif re.search(r"\bPRIMARY\s+KEY\b", item, re.I):
                col = item.split()[0].lower()
                _PK[table] = [col]
                if re.search(r"\bAUTOINCREMENT\b", item, re.I):
                    _SERIAL.add(table)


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


async def once(key: str, mark: int) -> bool:
    """每天（每周）只做一次的事：kv 里记的还没到 mark（今天 0 点、本周一 0 点）就记上 mark 并返回 True。
    先插、插不进再按读到的旧值改（旧值变了就改不到）：几个进程同时做（换 worker 主的那一会儿）也只有一个返回 True。"""
    new = json.dumps(mark)
    if await insert_ignore("INSERT OR IGNORE INTO kv(key, value) VALUES(?, ?)", (key, new)):
        return True
    row = await fetchone("SELECT value FROM kv WHERE key=?", (key,))
    if not row:
        return False
    try:
        old = json.loads(row["value"])
    except ValueError:
        old = 0
    if isinstance(old, (int, float)) and old >= mark:
        return False
    return bool(await update("UPDATE kv SET value=? WHERE key=? AND value=?", (new, key, row["value"])))


def json_dict(v) -> dict:
    """库里存的 JSON 文本读成 dict：空的、坏的、不是对象的都给 {}。"""
    try:
        d = json.loads(v or "{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def json_list(v) -> list:
    """库里存的 JSON 文本读成 list：空的、坏的、不是数组的都给 []。"""
    try:
        d = json.loads(v or "[]")
    except ValueError:
        return []
    return d if isinstance(d, list) else []


async def claim(key: str) -> bool:
    """只该做一次的动作（卡片按钮可能被连点，飞书超时也会重推）：第一次占到返回 True，之后返回 False。
    占到之后用 kv_set 写结果；做失败了用 release 放掉。"""
    return bool(await insert_ignore("INSERT OR IGNORE INTO kv(key, value) VALUES(?, ?)", (key, '""')))


async def release(key: str) -> None:
    await execute("DELETE FROM kv WHERE key=?", (key,))


_learn(SCHEMA)
