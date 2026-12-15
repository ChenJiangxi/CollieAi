"""把工单、经验、标准做法、规矩同步到一个飞书多维表，方便管理者筛选、做看板。工单的状态、负责人、截止时间也可以在多维表里改，定时拉回。

- 推送：本地有变动就推。每行推成功后把推上去的值存一份（bitable_synced），下次只推和它不一样的列，
  这样不会盖掉多维表里刚改、还没拉回来的格子（多维表的更新接口只改传进去的列）。
- 拉回：每 BITABLE_PULL_MINUTES 分钟读一遍工单表。某行的状态、负责人、截止时间和上次推上去的不一样，就是有人在多维表里改了：
  按群里同样的规则改工单（操作人记 bitable，事件里留下是谁改的），负责人按姓名在本群成员里找。
  改不了的（群里找不到这个人、已结案的单改回处理中、群里同时也改了这一格）把那格改回群里的值，原因写进「同步备注」。
- 其余列、经验、标准做法、规矩是单向的：多维表里改了不会同步回来，本地下次变动时会被覆盖。
- 多维表由群里 @机器人「开通多维表」时创建，只给全局管理员开权限。能编辑这张表的人就能改工单，别随便分享。

接口按飞书开放平台文档写（records/search 读、PUT records/{id} 增量更新、null 清空格子），没有接真实飞书实测。
"""

import asyncio
import json
import logging

from . import channels, db, feishu, people
from . import timeutil as tu
from .cards import STATUS
from .config import get_settings

log = logging.getLogger(__name__)

KEY = "bitable"
ACTOR = "bitable"
VERSION = 3  # 2：加了标准做法、规矩两张表和工单的「同步备注」列；3：经验库加「状态」列（在用、已过时）。旧表在拉回前补齐
RECORD_GONE = {1254043}  # RecordIdNotFound：有人在多维表里删了这一行，下次重新建
_lock = asyncio.Lock()   # 推送和拉回排队做，免得同一行同时新建两条记录、或者拉回读到推了一半的值

DATE = {"date_formatter": "yyyy/MM/dd HH:mm"}
INT = {"formatter": "0"}

TICKET_FIELDS = [
    {"field_name": "编号", "type": 1},
    {"field_name": "标题", "type": 1},
    {"field_name": "状态", "type": 3},
    {"field_name": "级别", "type": 3},
    {"field_name": "类别", "type": 3},
    {"field_name": "负责人", "type": 1},
    {"field_name": "提出人", "type": 1},
    {"field_name": "截止时间", "type": 5, "property": DATE},
    {"field_name": "设备", "type": 1},
    {"field_name": "件号", "type": 1},
    {"field_name": "工序", "type": 1},
    {"field_name": "问题描述", "type": 1},
    {"field_name": "处理结果", "type": 1},
    {"field_name": "原因", "type": 1},
    {"field_name": "群", "type": 1},
    {"field_name": "来源", "type": 3},
    {"field_name": "创建时间", "type": 5, "property": DATE},
    {"field_name": "结案时间", "type": 5, "property": DATE},
    {"field_name": "用时（分钟）", "type": 2, "property": INT},
    {"field_name": "同步备注", "type": 1},
]

EXPERIENCE_FIELDS = [
    {"field_name": "编号", "type": 1},
    {"field_name": "问题", "type": 1},
    {"field_name": "现象", "type": 1},
    {"field_name": "原因", "type": 1},
    {"field_name": "处理办法", "type": 1},
    {"field_name": "设备", "type": 1},
    {"field_name": "件号", "type": 1},
    {"field_name": "工序", "type": 1},
    {"field_name": "检索词", "type": 1},
    {"field_name": "处理人", "type": 1},
    {"field_name": "提出人", "type": 1},
    {"field_name": "来源工单", "type": 1},
    {"field_name": "用时（分钟）", "type": 2, "property": INT},
    {"field_name": "入库时间", "type": 5, "property": DATE},
    {"field_name": "状态", "type": 1},
]

STANDARD_FIELDS = [
    {"field_name": "编号", "type": 1},
    {"field_name": "标题", "type": 1},
    {"field_name": "状态", "type": 3},
    {"field_name": "版本", "type": 2, "property": INT},
    {"field_name": "适用范围", "type": 1},
    {"field_name": "步骤", "type": 1},
    {"field_name": "怎么确认处理好了", "type": 1},
    {"field_name": "注意事项", "type": 1},
    {"field_name": "设备", "type": 1},
    {"field_name": "件号", "type": 1},
    {"field_name": "工序", "type": 1},
    {"field_name": "来源经验", "type": 1},
    {"field_name": "修订原因", "type": 1},
    {"field_name": "群", "type": 1},
    {"field_name": "批准人", "type": 1},
    {"field_name": "批准时间", "type": 5, "property": DATE},
    {"field_name": "起草时间", "type": 5, "property": DATE},
]

DECISION_FIELDS = [
    {"field_name": "编号", "type": 1},
    {"field_name": "内容", "type": 1},
    {"field_name": "状态", "type": 3},
    {"field_name": "理由", "type": 1},
    {"field_name": "对象", "type": 1},
    {"field_name": "设备", "type": 1},
    {"field_name": "件号", "type": 1},
    {"field_name": "工序", "type": 1},
    {"field_name": "定规矩的人", "type": 1},
    {"field_name": "群", "type": 1},
    {"field_name": "定下时间", "type": 5, "property": DATE},
    {"field_name": "结束时间", "type": 5, "property": DATE},
    {"field_name": "替换为", "type": 1},
]

# 本地表名 → （多维表里的数据表名，列）
TABLES = {
    "tickets": ("工单", TICKET_FIELDS),
    "experiences": ("经验库", EXPERIENCE_FIELDS),
    "standards": ("标准做法", STANDARD_FIELDS),
    "decisions": ("规矩", DECISION_FIELDS),
}

STANDARD_STATUS = {"draft": "待批准", "approved": "在用", "superseded": "已被新版替换", "rejected": "不采用",
                   "retired": "已停用"}
DECISION_STATUS = {"active": "在用", "revoked": "已撤销", "stopped": "已停用", "superseded": "已被替换"}
SOURCE = {"chat": "群聊", "alarm": "设备告警", "ask": "@机器人", "meeting": "会议妙记"}

# 工单表里能在多维表改、会拉回来的列；按这个顺序改（先改人和时间，再改状态，结案后就改不了人了）
PULL_FIELDS = ("负责人", "截止时间", "状态")
LABEL_TO_STATUS = {label: code for code, (label, _) in STATUS.items()}
# 状态怎么从 A 走到 B：每一步都走群里同样的函数和权限
PATHS = {
    ("draft", "open"): ["confirm"],
    ("draft", "resolved"): ["confirm", "resolve"],
    ("draft", "closed"): ["confirm", "close"],
    ("draft", "dropped"): ["drop"],
    ("open", "resolved"): ["resolve"],
    ("open", "closed"): ["close"],
    ("open", "dropped"): ["drop"],
    ("resolved", "closed"): ["accept"],
    ("resolved", "open"): ["reject"],
}


async def info() -> dict | None:
    return await db.kv_get(KEY)


async def ensure(name: str) -> dict:
    """没有就建一个多维表（工单、经验库、标准做法、规矩四张表），返回 {app_token, url, tickets, experiences, ...}。"""
    async with _lock:
        cur = await info()
        if cur:
            await _upgrade(cur)
            return await info()
        app = await feishu.bitable_create_app(name)
        token = app["app_token"]
        default_tables = await feishu.bitable_list_tables(token)
        data = {"app_token": token, "url": app.get("url", ""), "version": VERSION}
        for kind, (title, fields) in TABLES.items():
            data[kind] = await feishu.bitable_create_table(token, title, fields)
        for t in default_tables:  # 新建多维表自带一张空表，删掉
            try:
                await feishu.bitable_delete_table(token, t["table_id"])
            except channels.ChannelError as e:
                log.info("删默认数据表失败（不影响使用）：%s", e)
        await db.kv_set(KEY, data)
    bg_backfill()
    return data


async def _upgrade(b: dict) -> None:
    """旧版本建的多维表：补上缺的表和列（标准做法、规矩两张表，工单的「同步备注」，经验库的「状态」）。调用方持有 _lock。"""
    if b.get("version", 1) >= VERSION:
        return
    for kind, (title, fields) in TABLES.items():
        if not b.get(kind):
            b[kind] = await feishu.bitable_create_table(b["app_token"], title, fields)
            await db.kv_set(KEY, b)  # 建一张存一次，中途失败重来时不会重复建表
    for kind, (_, fields) in TABLES.items():
        have = {f.get("field_name") for f in await feishu.bitable_list_fields(b["app_token"], b[kind])}
        for f in fields:
            if f["field_name"] not in have:
                await feishu.bitable_create_field(b["app_token"], b[kind], f)
    b["version"] = VERSION
    await db.kv_set(KEY, b)
    bg_backfill()  # 旧记录都推一遍，存下「推上去的值」，之后才能分辨多维表里哪些格子被人改过


def bg_backfill() -> None:
    from . import bg
    bg.spawn(push_pending(everything=True), "bitable_backfill")


# ---------- 每张表一行长什么样 ----------

def _ms(ts: int | None) -> int | None:
    return ts * 1000 if ts else None


async def _chat_name(chat_id: str) -> str:
    chat = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (chat_id or "",))
    return (chat or {}).get("name") or ""


async def _name(open_id: str, chat_id: str) -> str:
    return await people.name_of(open_id, chat_id) if open_id else ""


async def _ticket_fields(t: dict) -> dict:
    spent = None
    if t.get("closed_at") or t.get("resolved_at"):
        spent = ((t.get("resolved_at") or t["closed_at"]) - (t.get("confirmed_at") or t["created_at"])) // 60
    return {
        "编号": f"#{t['id']}",
        "标题": t["title"],
        "状态": STATUS.get(t["status"], ("",))[0],
        "级别": t.get("priority") or "中",
        "类别": t.get("category") or "其他",
        "负责人": await _name(t.get("assignee_open_id") or "", t["chat_id"]),
        "提出人": await _name(t.get("reporter_open_id") or "", t["chat_id"]),
        "截止时间": _ms(t.get("due_at")),
        "设备": t.get("equipment") or "",
        "件号": t.get("part") or "",
        "工序": t.get("process") or "",
        "问题描述": t.get("detail") or "",
        "处理结果": t.get("result") or "",
        "原因": t.get("cause") or "",
        "群": await _chat_name(t["chat_id"]),
        "来源": SOURCE.get(t.get("source") or "chat", "群聊"),
        "创建时间": _ms(t["created_at"]),
        "结案时间": _ms(t.get("closed_at")),
        "用时（分钟）": spent,
    }


async def _experience_fields(e: dict) -> dict:
    chat_id = e.get("chat_id") or ""
    return {
        "编号": f"E-{e['id']}",
        "问题": e["title"],
        "现象": e.get("symptom") or "",
        "原因": e.get("cause") or "",
        "处理办法": e.get("action") or "",
        "设备": e.get("equipment") or "",
        "件号": e.get("part") or "",
        "工序": e.get("process") or "",
        "检索词": e.get("keywords") or "",
        "处理人": await _name(e.get("handler_open_id") or "", chat_id),
        "提出人": await _name(e.get("reporter_open_id") or "", chat_id),
        "来源工单": f"#{e['ticket_id']}" if e.get("ticket_id") else "",
        "用时（分钟）": (e["duration_seconds"] // 60) if e.get("duration_seconds") is not None else None,
        "入库时间": _ms(e["created_at"]),
        "状态": "已过时" if e.get("outdated_at") else "在用",
    }


def _lines(v: str | None, numbered: bool = False) -> str:
    try:
        items = [str(x) for x in json.loads(v or "[]")]
    except ValueError:
        items = []
    return "\n".join(f"{i}. {x}" if numbered else f"· {x}" for i, x in enumerate(items, 1))


async def _standard_fields(s: dict) -> dict:
    try:
        exp_ids = json.loads(s.get("experience_ids") or "[]")
    except ValueError:
        exp_ids = []
    return {
        "编号": f"S-{s['id']}",
        "标题": s["title"],
        "状态": STANDARD_STATUS.get(s["status"], s["status"]),
        "版本": s.get("version") or 1,
        "适用范围": s.get("applies") or "",
        "步骤": _lines(s.get("steps"), numbered=True),
        "怎么确认处理好了": _lines(s.get("checks")),
        "注意事项": _lines(s.get("cautions")),
        "设备": s.get("equipment") or "",
        "件号": s.get("part") or "",
        "工序": s.get("process") or "",
        "来源经验": "、".join(f"E-{x}" for x in exp_ids),
        "修订原因": (f"修订 S-{s['supersedes']}：" if s.get("supersedes") else "") + (s.get("reason") or ""),
        "群": await _chat_name(s["chat_id"]),
        "批准人": await _name(s.get("approved_by") or "", s["chat_id"]) if s["status"] != "draft" else "",
        "批准时间": _ms(s.get("approved_at")),
        "起草时间": _ms(s["created_at"]),
    }


async def _decision_fields(d: dict) -> dict:
    return {
        "编号": f"D-{d['id']}",
        "内容": d["content"],
        "状态": DECISION_STATUS.get(d["status"], d["status"]),
        "理由": d.get("reason") or "",
        "对象": f"{d['subject_kind']}：{d['subject']}" if d.get("subject") else "",
        "设备": d.get("equipment") or "",
        "件号": d.get("part") or "",
        "工序": d.get("process") or "",
        "定规矩的人": await _name(d.get("decided_by") or "", d["chat_id"]),
        "群": await _chat_name(d["chat_id"]),
        "定下时间": _ms(d["created_at"]),
        "结束时间": _ms(d.get("ended_at")),
        "替换为": f"D-{d['superseded_by']}" if d.get("superseded_by") else "",
    }


BUILDERS = {"tickets": _ticket_fields, "experiences": _experience_fields,
            "standards": _standard_fields, "decisions": _decision_fields}


def _loads(v: str | None) -> dict:
    try:
        d = json.loads(v or "{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


# ---------- 推送 ----------

async def _push(kind: str, row_id: int, extra: dict | None = None) -> None:
    """把本地一行推到多维表：还没有记录就新建，有就只推和上次推上去的不一样的列。调用方持有 _lock。"""
    b = await info()
    if not b or not b.get(kind):
        return
    row = await db.fetchone(f"SELECT * FROM {kind} WHERE id=?", (row_id,))  # 现读：排队期间可能又改过
    if not row:
        return
    fields = await BUILDERS[kind](row)
    synced = _loads(row.get("bitable_synced"))
    rid = row.get("bitable_record_id") or ""
    if rid:
        diff = {k: v for k, v in fields.items() if synced.get(k) != v}  # v 为 None 表示清空这一格
    else:
        if kind == "tickets" and row["status"] == "dropped":
            return  # 没推过的不建单草稿不用进表
        synced = {}
        diff = {k: v for k, v in fields.items() if v is not None}
    diff.update(extra or {})
    if not diff:
        return
    try:
        if rid:
            await feishu.bitable_update_record(b["app_token"], b[kind], rid, diff)
        else:
            rid = await feishu.bitable_create_record(b["app_token"], b[kind], diff)
    except channels.ChannelError as e:
        if rid and e.code in RECORD_GONE:  # 这一行在多维表里被删了：清掉记录号，下一轮重新建
            await db.execute(f"UPDATE {kind} SET bitable_record_id='', bitable_synced='{{}}' WHERE id=?", (row_id,))
        log.warning("%s %s 同步多维表失败：%s", kind, row_id, e)
        return
    synced.update(diff)
    synced = {k: v for k, v in synced.items() if v is not None}
    await db.execute(f"UPDATE {kind} SET bitable_record_id=?, bitable_synced=? WHERE id=?",
                     (rid, json.dumps(synced, ensure_ascii=False), row_id))


async def sync_ticket(t: dict) -> None:
    if not await info():
        return
    async with _lock:
        await _push("tickets", t["id"])


async def sync_experience(e: dict) -> None:
    if not await info():
        return
    async with _lock:
        await _push("experiences", e["id"])


async def push_pending(everything: bool = False) -> None:
    """补推：标准做法、规矩全部比一遍（改它们的地方多，不一个个挂钩子）；工单比没结束的和两天内动过的，
    经验比没推过的和两天内入库的。everything=True 时全部比一遍（刚建表、刚升级时用）。"""
    if not await info():
        return
    since = tu.now() - 2 * 86400
    plan = [
        ("standards", "SELECT id FROM standards ORDER BY id", ()),
        ("decisions", "SELECT id FROM decisions ORDER BY id", ()),
    ]
    if everything:
        plan += [("tickets", "SELECT id FROM tickets WHERE status!='dropped' OR bitable_record_id!='' ORDER BY id", ()),
                 ("experiences", "SELECT id FROM experiences ORDER BY id", ())]
    else:
        plan += [("tickets", "SELECT id FROM tickets WHERE status IN ('draft','open','resolved') OR updated_at>=? "
                             "OR (bitable_record_id='' AND status!='dropped') ORDER BY id", (since,)),
                 ("experiences", "SELECT id FROM experiences WHERE bitable_record_id='' OR created_at>=? ORDER BY id",
                  (since,))]
    for kind, sql, params in plan:
        for r in await db.fetchall(sql, params):
            async with _lock:  # 一行一锁，别让补推长时间挡住群里的实时推送
                try:
                    await _push(kind, r["id"])
                except Exception:
                    log.exception("补推 %s %s 出错", kind, r["id"])


# ---------- 拉回 ----------

def _text(v) -> str:
    """多维表读回来的文本是分段列表 [{"text": "张三", "type": "text"}]，@人 的段落带 name；也兼容纯字符串。"""
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, dict):
        return _text(v.get("text") or v.get("name") or v.get("value")).lstrip("@")
    if isinstance(v, list):
        return "".join(_text(x) for x in v).strip()
    return str(v).strip()


def _ms_val(v) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    if isinstance(v, list) and v:  # 公式、引用列会包一层
        return _ms_val(v[0])
    return None


def _record_value(field: str, v):
    return _ms_val(v) if field == "截止时间" else _text(v)


def _differs(field: str, a, b) -> bool:
    if field == "截止时间":  # 多维表里的日期精确到分钟
        if a is None or b is None:
            return (a is None) != (b is None)
        return abs(a - b) >= 60_000
    return (a or "") != (b or "")


async def pull() -> int:
    """读一遍多维表的工单表，把人工改的状态、负责人、截止时间同步回来。返回处理了几行改动。"""
    b = await info()
    if not b:
        return 0
    async with _lock:
        await _upgrade(b)
        b = await info()
    done = 0
    page = ""
    for _ in range(200):  # 每页 500 行，最多读 10 万行
        items, more, page = await feishu.bitable_search_records(b["app_token"], b["tickets"],
                                                                ["编号", *PULL_FIELDS], page)
        for rec in items:
            try:
                async with _lock:
                    done += await _pull_one(rec)
            except Exception:
                log.exception("拉回多维表记录 %s 出错", rec.get("record_id"))
        if not more or not page:
            break
    return done


async def _pull_one(rec: dict) -> int:
    rid = rec.get("record_id") or ""
    t = await db.fetchone("SELECT * FROM tickets WHERE bitable_record_id=?", (rid,)) if rid else None
    if not t:
        return 0  # 多维表里手动加的行不建单：工单只能在群里建
    synced = _loads(t.get("bitable_synced"))
    if not synced:
        return 0  # 还没按新办法推过，分不清谁改的；下次推送后再比
    f = rec.get("fields") or {}
    now_vals = {k: _record_value(k, f.get(k)) for k in PULL_FIELDS}
    changed = {k: v for k, v in now_vals.items() if _differs(k, v, synced.get(k))}
    if not changed:
        return 0
    editor = rec.get("last_modified_by") or {}
    editor_id = editor.get("id") or ""
    editor = {"open_id": editor_id, "name": editor.get("name") or ""} if editor_id.startswith("ou_") else {}
    local = await _ticket_fields(t)
    notes = []
    for k in PULL_FIELDS:
        if k not in changed:
            continue
        v = changed[k]
        if _differs(k, local.get(k), synced.get(k)):
            ok, why = False, f"{k}在群里也改过，以群里为准"
        else:
            ok, why = await _apply(t, k, v, editor)
        await _log(t["id"], k, v, ok, why, editor)
        notes.append(why if not ok else f"{k}已改为「{_show(k, v)}」")
        t = await db.fetchone("SELECT * FROM tickets WHERE id=?", (t["id"],))
    # 多维表里现在是什么，就记成「已同步」的值：改成了的，本地和它一致；没改成的，接下来推送时会被改回群里的值
    for k, v in changed.items():
        synced[k] = v
    synced = {k: v for k, v in synced.items() if v is not None}
    await db.execute("UPDATE tickets SET bitable_synced=? WHERE id=?", (json.dumps(synced, ensure_ascii=False), t["id"]))
    await _push("tickets", t["id"], {"同步备注": f"{_stamp(tu.now())} " + "；".join(notes)})
    return 1


def _stamp(ts: int) -> str:
    """写进多维表和事件里的时间用完整日期，不用「今天」这种过一天就不对的说法。"""
    return tu.local(ts).strftime("%m/%d %H:%M")


def _show(field: str, v) -> str:
    if field == "截止时间":
        return _stamp(v // 1000) if v else "空"
    return v or "空"


async def _log(tid: int, field: str, value, ok: bool, why: str, editor: dict) -> None:
    from . import tickets
    await tickets.log_event(tid, ACTOR, "bitable_pull",
                            {"field": field, "value": _show(field, value), "applied": ok, "why": why, "editor": editor})


async def _apply(t: dict, field: str, value, editor: dict) -> tuple[bool, str]:
    """按群里同样的函数改一格。返回（改成没有，说明）。"""
    from . import tickets
    reason = "多维表里改的" + (f"（{editor['name']}）" if editor.get("name") else "")
    if field == "负责人":
        if t["status"] not in tickets.ACTIVE:
            return False, "这张单已经结束，不能改负责人"
        name = value.replace(" ", "")
        if not name:
            return False, "负责人不能清空，要换人直接填名字"
        rows = await db.fetchall("SELECT DISTINCT open_id FROM members WHERE chat_id=? AND REPLACE(name, ' ', '')=?",
                                 (t["chat_id"], name))
        if not rows:
            return False, f"群里找不到「{value}」，没改"
        if len(rows) > 1:
            return False, f"群里有 {len(rows)} 个「{value}」，请在群里改"
        await tickets.update(t["id"], {"assignee_open_id": rows[0]["open_id"]}, ACTOR, reason=reason)
        return True, ""
    if field == "截止时间":
        if t["status"] not in tickets.ACTIVE:
            return False, "这张单已经结束，不能改截止时间"
        if not value:
            return False, "截止时间不能清空"
        await tickets.update(t["id"], {"due_at": value // 1000}, ACTOR, reason=reason)
        return True, ""
    # 状态
    target = LABEL_TO_STATUS.get(value)
    if not target:
        return False, f"认不出状态「{value}」，可选：{'、'.join(LABEL_TO_STATUS)}"
    if t["status"] == target:
        return True, ""
    steps = PATHS.get((t["status"], target))
    if not steps:
        return False, f"「{STATUS[t['status']][0]}」的单不能在多维表里改成「{value}」"
    for step in steps:
        cur = await tickets.get(t["id"])
        if cur["status"] == target:
            break
        if step == "confirm":
            ok, msg = await tickets.confirm(t["id"], ACTOR)
        elif step == "resolve":
            ok, msg = await tickets.resolve(t["id"], ACTOR)
        elif step == "close":  # 多维表按管理员算，处理完直接结案，不再请提出人验收
            ok, msg = await tickets.resolve(t["id"], ACTOR, close=True)
        elif step == "accept":
            ok, msg = await tickets.accept(t["id"], ACTOR)
        elif step == "reject":
            ok, msg = await tickets.reject(t["id"], ACTOR, reason)
        else:
            ok, msg = await tickets.drop(t["id"], ACTOR, reason)
        if not ok:
            return False, msg
    return True, ""


async def loop() -> None:
    """定时拉回和补推。没开通多维表时什么都不做。"""
    while True:
        minutes = get_settings().bitable_pull_minutes
        if minutes <= 0:
            return
        await asyncio.sleep(minutes * 60)
        if not await info():
            continue
        try:
            n = await pull()
            if n:
                log.info("从多维表拉回 %s 行改动", n)
        except channels.ChannelError as e:
            log.warning("拉回多维表失败：%s", e)
        except Exception:
            log.exception("拉回多维表出错")
        try:
            await push_pending()
        except Exception:
            log.exception("补推多维表出错")
