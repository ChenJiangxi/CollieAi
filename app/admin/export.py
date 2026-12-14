"""看板导出 CSV：工单、经验、标准做法、规矩。

筛选条件和权限范围跟页面上的列表完全一样（共用 pages.ticket_filter、knowledge.knowledge_filter），
只是不分页，一次导出全部符合条件的。文件带 BOM，Excel 直接双击打开中文不乱码。
"""

import csv
import io
import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends
from fastapi.responses import Response

from .. import db, decisions, learning
from .. import timeutil as tu
from ..cards import status_label
from .auth import current
from .knowledge import (DEC_LABELS, STD_LABELS, _DEC_VERBS, _check_kind, _end_note, _list, _scope, curator,
                        knowledge_filter)
from .pages import SOURCES, _names, _who, ticket_filter

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")

KIND_NAMES = {"tickets": "工单", "experiences": "经验", "standards": "标准做法", "decisions": "规矩"}
CHUNK = 500  # IN (...) 一次最多带这么多编号


def _cell(v) -> str | int:
    """数字原样；文字开头是 = + - @ 或制表、回车的，前面加一个单引号，免得 Excel 当成公式执行（群聊内容谁都能写）。"""
    if v is None:
        return ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    s = str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def _csv(kind: str, header: list[str], rows: list[list]) -> Response:
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows([_cell(x) for x in r] for r in rows)
    stamp = tu.local().strftime("%Y%m%d-%H%M")
    ascii_name = f"collie-{kind}-{stamp}.csv"
    utf8_name = quote(f"Collie-{KIND_NAMES[kind]}-{stamp}.csv")
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
        "Cache-Control": "no-store",
    })


def _when(ts: int | None) -> str:
    return tu.local(ts).strftime("%Y-%m-%d %H:%M") if ts else ""


def _minutes(seconds: int | None) -> int | str:
    return seconds // 60 if seconds is not None and seconds >= 0 else ""


def _lines(v: str | None) -> str:
    return "\n".join(f"{i}. {x}" for i, x in enumerate(_list(v), 1))


async def _use_stats(kind: str, ids: list[int]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for i in range(0, len(ids), CHUNK):
        out.update(await learning.use_stats(kind, ids[i:i + CHUNK]))
    return out


def _log(user: dict, kind: str, n: int, **filters) -> None:
    used = {k: v for k, v in filters.items() if v}
    log.info("看板导出%s %d 条（%s 导出，条件 %s）", KIND_NAMES[kind], n, user.get("name") or user["open_id"], used or "无")


@router.get("/api/export/tickets")
async def export_tickets(chat: str = "", status: str = "", assignee: str = "", q: str = "",
                         user: dict = Depends(current)) -> Response:
    sql_where, args, chats = await ticket_filter(user, chat, status, assignee, q)
    chat_names = {c["chat_id"]: c["name"] for c in chats}
    rows = await db.fetchall(
        "SELECT t.*, (SELECT MAX(e.id) FROM experiences e WHERE e.ticket_id=t.id) AS exp_id "
        f"FROM tickets t WHERE {sql_where} ORDER BY t.id DESC", args)
    names = await _names()
    now = tu.now()
    header = ["单号", "群", "标题", "状态", "优先级", "类别", "设备", "件号", "工序", "描述", "负责人", "提出人", "来源",
              "截止时间", "是否按时", "处理结果", "原因", "沉淀的经验", "建单时间", "确认时间", "处理完时间", "结案时间",
              "处理用时（分钟）"]
    out = []
    for t in rows:
        done = t["resolved_at"] or t["closed_at"]
        if t["status"] == "open" and t["due_at"] and t["due_at"] < now:
            on_time = "已超时"
        elif t["status"] in ("resolved", "closed") and t["due_at"] and done:
            on_time = "按时" if done <= t["due_at"] else "超时"
        else:
            on_time = ""
        start = t["confirmed_at"] or t["created_at"]
        out.append([
            t["id"], chat_names.get(t["chat_id"], ""), t["title"], status_label(t) or t["status"],
            t["priority"], t["category"], t["equipment"], t["part"], t["process"], t["detail"],
            _who(names, t["assignee_open_id"]), _who(names, t["reporter_open_id"]),
            SOURCES.get(t["source"], t["source"] or "手动"), _when(t["due_at"]), on_time, t["result"], t["cause"],
            f"E-{t['exp_id']}" if t["exp_id"] else "", _when(t["created_at"]), _when(t["confirmed_at"]),
            _when(t["resolved_at"]), _when(t["closed_at"]), _minutes(done - start if done and start else None),
        ])
    _log(user, "tickets", len(out), chat=chat, status=status, assignee=assignee, q=q)
    return _csv("tickets", header, out)


@router.get("/api/export/knowledge")
async def export_knowledge(kind: str = "experiences", chat: str = "", state: str = "", q: str = "", agent: str = "",
                           user: dict = Depends(current)) -> Response:
    state = _check_kind(kind, state)
    scope, args, chat_names = await _scope(user, chat)
    sql_where, wargs = knowledge_filter(kind, state, scope, args, q, agent)
    order = "CASE status WHEN 'draft' THEN 0 ELSE 1 END, id DESC" if kind == "standards" else "id DESC"
    rows = await db.fetchall(f"SELECT * FROM {kind} WHERE {sql_where} ORDER BY {order}", wargs)
    names = await _names()

    def chat_of(r: dict) -> str:
        return chat_names.get(r["chat_id"], "") if r.get("chat_id") else ""

    if kind == "experiences":
        stats = await _use_stats("experience", [r["id"] for r in rows])
        header = ["编号", "群", "标题", "现象", "原因", "处理做法", "设备", "件号", "工序", "关键词", "处理人",
                  "处理用时（分钟）", "来源工单", "记录日期", "被推荐次数", "用上次数", "用上且管用次数", "状态", "过时说明",
                  "整理的助手"]
        out = [[
            f"E-{r['id']}", chat_of(r), r["title"], r["symptom"], r["cause"], r["action"], r["equipment"], r["part"],
            r["process"], r["keywords"], _who(names, r["handler_open_id"]), _minutes(r["duration_seconds"]),
            f"#{r['ticket_id']}" if r["ticket_id"] else "", _when(r["created_at"])[:10],
            *(stats.get(r["id"], {}).get(k, 0) for k in ("suggested", "used", "worked")),
            "已过时" if r["outdated_at"] else "在用",
            _end_note(r["outdated_at"], r["outdated_by"], r["outdated_reason"], names, "标为过时"), curator(r),
        ] for r in rows]
    elif kind == "standards":
        stats = await _use_stats("standard", [r["id"] for r in rows])
        header = ["编号", "群", "标题", "状态", "版本", "适用范围", "步骤", "检查", "注意", "来源经验", "设备", "件号",
                  "替换了", "修订原因", "批准人", "批准日期", "被推荐次数", "用上次数", "用上且管用次数", "停用说明",
                  "整理的助手"]
        out = [[
            f"S-{r['id']}", chat_of(r), r["title"], STD_LABELS.get(r["status"], r["status"]), r["version"] or 1,
            r["applies"], _lines(r["steps"]), _lines(r["checks"]), _lines(r["cautions"]),
            "、".join(f"E-{x}" for x in _list(r["experience_ids"])), r["equipment"], r["part"],
            f"S-{r['supersedes']}" if r["supersedes"] else "", r["reason"],
            _who(names, r["approved_by"]) if r["status"] != "draft" else "", _when(r["approved_at"])[:10],
            *(stats.get(r["id"], {}).get(k, 0) for k in ("suggested", "used", "worked")),
            _end_note(r["retired_at"], r["retired_by"], r["retired_reason"], names, "停用"), curator(r),
        ] for r in rows]
    else:
        breaches = await decisions.breach_counts(list({r["chat_id"] for r in rows}), 0)
        header = ["编号", "群", "规矩", "理由", "对象", "设备", "件号", "定的人", "日期", "状态", "没照做被提醒次数", "结束说明"]
        out = [[
            f"D-{r['id']}", chat_of(r), r["content"], r["reason"],
            f"{r['subject_kind']}：{r['subject']}" if r.get("subject") else "", r["equipment"], r["part"],
            _who(names, r["decided_by"]), _when(r["created_at"])[:10], DEC_LABELS.get(r["status"], r["status"]),
            breaches.get(r["id"], 0),
            _end_note(r["ended_at"], r["ended_by"], r["end_reason"], names,
                      _DEC_VERBS.get(r["status"], "结束").format(r["superseded_by"])) if r["status"] != "active" else "",
        ] for r in rows]
    _log(user, kind, len(out), chat=chat, state=state, q=q)
    return _csv(kind, header, out)
