"""把工单和经验单向同步到一个飞书多维表，方便管理者筛选、做看板。

本地 SQLite 是准的；多维表里手改的内容不会同步回来。多维表由群里 @机器人「开通多维表」时创建。
"""

import logging

from . import db, feishu, people
from . import timeutil as tu
from .cards import STATUS

log = logging.getLogger(__name__)

KEY = "bitable"

TICKET_FIELDS = [
    {"field_name": "编号", "type": 1},
    {"field_name": "标题", "type": 1},
    {"field_name": "状态", "type": 3},
    {"field_name": "级别", "type": 3},
    {"field_name": "类别", "type": 3},
    {"field_name": "负责人", "type": 1},
    {"field_name": "提出人", "type": 1},
    {"field_name": "截止时间", "type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}},
    {"field_name": "设备", "type": 1},
    {"field_name": "件号", "type": 1},
    {"field_name": "工序", "type": 1},
    {"field_name": "问题描述", "type": 1},
    {"field_name": "处理结果", "type": 1},
    {"field_name": "原因", "type": 1},
    {"field_name": "群", "type": 1},
    {"field_name": "来源", "type": 3},
    {"field_name": "创建时间", "type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}},
    {"field_name": "结案时间", "type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}},
    {"field_name": "用时（分钟）", "type": 2, "property": {"formatter": "0"}},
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
    {"field_name": "用时（分钟）", "type": 2, "property": {"formatter": "0"}},
    {"field_name": "入库时间", "type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}},
]


async def info() -> dict | None:
    return await db.kv_get(KEY)


async def ensure(name: str) -> dict:
    """没有就建一个多维表（工单、经验两张表），返回 {app_token, url, tickets, experiences}。"""
    cur = await info()
    if cur:
        return cur
    app = await feishu.bitable_create_app(name)
    token = app["app_token"]
    default_tables = await feishu.bitable_list_tables(token)
    tickets = await feishu.bitable_create_table(token, "工单", TICKET_FIELDS)
    experiences = await feishu.bitable_create_table(token, "经验库", EXPERIENCE_FIELDS)
    for t in default_tables:  # 新建多维表自带一张空表，删掉
        try:
            await feishu.bitable_delete_table(token, t["table_id"])
        except feishu.FeishuError as e:
            log.info("删默认数据表失败（不影响使用）：%s", e)
    data = {"app_token": token, "url": app.get("url", ""), "tickets": tickets, "experiences": experiences}
    await db.kv_set(KEY, data)
    # 已有的工单和经验补同步一遍
    for t in await db.fetchall("SELECT * FROM tickets WHERE status!='dropped'"):
        await sync_ticket(t)
    for e in await db.fetchall("SELECT * FROM experiences"):
        await sync_experience(e)
    return data


def _ms(ts: int | None) -> int | None:
    return ts * 1000 if ts else None


async def sync_ticket(t: dict) -> None:
    b = await info()
    if not b:
        return
    chat = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (t["chat_id"],))
    spent = None
    if t.get("closed_at") or t.get("resolved_at"):
        spent = ((t.get("resolved_at") or t["closed_at"]) - (t.get("confirmed_at") or t["created_at"])) // 60
    fields = {
        "编号": f"#{t['id']}",
        "标题": t["title"],
        "状态": STATUS.get(t["status"], ("",))[0],
        "级别": t.get("priority") or "中",
        "类别": t.get("category") or "其他",
        "负责人": await people.name_of(t.get("assignee_open_id") or "", t["chat_id"]) if t.get("assignee_open_id") else "",
        "提出人": await people.name_of(t.get("reporter_open_id") or "", t["chat_id"]) if t.get("reporter_open_id") else "",
        "截止时间": _ms(t.get("due_at")),
        "设备": t.get("equipment") or "",
        "件号": t.get("part") or "",
        "工序": t.get("process") or "",
        "问题描述": t.get("detail") or "",
        "处理结果": t.get("result") or "",
        "原因": t.get("cause") or "",
        "群": (chat or {}).get("name") or "",
        "来源": {"chat": "群聊", "alarm": "设备告警", "ask": "@机器人", "meeting": "会议妙记"}.get(t.get("source") or "chat", "群聊"),
        "创建时间": _ms(t["created_at"]),
        "结案时间": _ms(t.get("closed_at")),
        "用时（分钟）": spent,
    }
    fields = {k: v for k, v in fields.items() if v is not None}
    try:
        if t.get("bitable_record_id"):
            await feishu.bitable_update_record(b["app_token"], b["tickets"], t["bitable_record_id"], fields)
        else:
            rid = await feishu.bitable_create_record(b["app_token"], b["tickets"], fields)
            await db.execute("UPDATE tickets SET bitable_record_id=? WHERE id=?", (rid, t["id"]))
    except feishu.FeishuError as e:
        log.warning("工单 #%s 同步多维表失败：%s", t["id"], e)


async def sync_experience(e: dict) -> None:
    b = await info()
    if not b:
        return
    fields = {
        "编号": f"E-{e['id']}",
        "问题": e["title"],
        "现象": e.get("symptom") or "",
        "原因": e.get("cause") or "",
        "处理办法": e.get("action") or "",
        "设备": e.get("equipment") or "",
        "件号": e.get("part") or "",
        "工序": e.get("process") or "",
        "检索词": e.get("keywords") or "",
        "处理人": await people.name_of(e.get("handler_open_id") or "", e.get("chat_id") or "") if e.get("handler_open_id") else "",
        "提出人": await people.name_of(e.get("reporter_open_id") or "", e.get("chat_id") or "") if e.get("reporter_open_id") else "",
        "来源工单": f"#{e['ticket_id']}" if e.get("ticket_id") else "",
        "用时（分钟）": (e["duration_seconds"] // 60) if e.get("duration_seconds") is not None else None,
        "入库时间": _ms(e["created_at"]),
    }
    fields = {k: v for k, v in fields.items() if v is not None}
    try:
        if e.get("bitable_record_id"):
            await feishu.bitable_update_record(b["app_token"], b["experiences"], e["bitable_record_id"], fields)
        else:
            rid = await feishu.bitable_create_record(b["app_token"], b["experiences"], fields)
            await db.execute("UPDATE experiences SET bitable_record_id=? WHERE id=?", (rid, e["id"]))
    except feishu.FeishuError as ex:
        log.warning("经验 E-%s 同步多维表失败：%s", e["id"], ex)
