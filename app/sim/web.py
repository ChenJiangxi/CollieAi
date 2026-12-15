"""演示网页的接口：/sim 页面，/sim/api/* 数据。"""

import json
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .. import agents, alarms, bg, channels, db, events, feishu, jobs, llm, minutes, people, worker
from .. import timeutil as tu
from ..cards import status_label
from ..config import get_settings
from . import backend, seed

router = APIRouter(prefix="/sim")
PAGE = Path(__file__).parent / "static" / "index.html"

# 岗位助手机器人的头像底色（内置五个固定，自定义的用灰色）
AGENT_COLORS = {"plan": "#3370ff", "quality": "#7f3bf5", "equipment": "#ff8800", "material": "#04b49c",
                "safety": "#f54a45"}


def _agent_bots() -> list[dict]:
    """演示里各岗位助手「自己的机器人」：open_id、名字、头像底色；at 表示现在能 @ 它（在用、配了应用）。"""
    return [{"open_id": backend.agent_bot(a["key"]), "name": a["name"], "color": AGENT_COLORS.get(a["key"], "#646a73"),
             "at": a["key"] in feishu.OWN_APPS} for a in agents.all_agents()]


@router.get("", response_class=HTMLResponse)
async def page() -> str:
    return PAGE.read_text(encoding="utf-8")


@router.get("/api/bootstrap")
async def bootstrap() -> dict:
    chats = await db.fetchall("SELECT * FROM sim_chats ORDER BY sort")
    members = await db.fetchall("SELECT * FROM sim_members")
    names = {oid: n for oid, (n, _t) in seed.PEOPLE.items()}
    names.update(seed.APPS)
    bots = _agent_bots()
    names.update({b["open_id"]: b["name"] for b in bots})
    names[backend.BOT_OPEN_ID] = get_settings().bot_name
    war = {r["chat_id"] for r in await db.fetchall("SELECT chat_id FROM ticket_links WHERE kind='war_room'")}
    # 「私信（演示）」窗口：谁都能在这里私聊 Collie（按发言人的平台走飞书、钉钉或企业微信的单聊）
    everyone = [{"open_id": oid, "name": n, "title": f"{t} · {channels.label_of(oid)}" if t else channels.label_of(oid)}
                for oid, (n, t) in seed.PEOPLE.items()]
    return {
        "bot": {"open_id": backend.BOT_OPEN_ID, "name": get_settings().bot_name},
        "model": llm.enabled(),
        "apps": list(seed.APPS),
        "agents": bots,
        "roster": backend.roster(),
        "chats": [{"chat_id": c["chat_id"], "name": c["name"], "external": bool(c["external"]),
                   "owner": c["owner_open_id"], "war_room": c["chat_id"] in war,
                   "platform": channels.label_of(c["chat_id"]), "dm": c["chat_id"] == backend.DM_CHAT,
                   "only_at": not channels.supports(c["chat_id"], "read_all"),
                   "members": everyone if c["chat_id"] == backend.DM_CHAT else
                   [{"open_id": m["open_id"], "name": m["name"], "title": m["title"]}
                    for m in members if m["chat_id"] == c["chat_id"]]} for c in chats],
        "names": names,
        "scripts": [{"title": s["title"], "chat_id": s["chat_id"],
                     "lines": [{"sender": a, "text": b} for a, b in s["lines"]]} for s in seed.SCRIPTS],
        "now": tu.fmt_model(tu.now()),
    }


@router.get("/api/messages")
async def messages(chat_id: str, since: int = 0) -> dict:
    rows = await db.fetchall("SELECT * FROM sim_messages WHERE chat_id=? AND version>? ORDER BY id", (chat_id, since))
    parents = {}
    pids = [r["parent_id"] for r in rows if r["parent_id"]]
    if pids:
        for p in await db.fetchall(f"SELECT * FROM sim_messages WHERE message_id IN ({','.join('?' * len(pids))})", pids):
            parents[p["message_id"]] = p
    out = []
    marks = await _button_actions([r["message_id"] for r in rows if r["kind"] == "card"])
    for r in rows:
        content = json.loads(r["content"])
        if r["message_id"] in marks:
            _mark_buttons(content, marks[r["message_id"]])
        parent = parents.get(r["parent_id"])
        quote = None
        if parent:
            pc = json.loads(parent["content"])
            quote = {"sender": parent["sender_open_id"],
                     "text": pc.get("text") if parent["kind"] == "text"
                     else ((pc.get("header") or {}).get("title") or {}).get("content", "卡片")}
        out.append({"id": r["id"], "message_id": r["message_id"], "sender": r["sender_open_id"], "kind": r["kind"],
                    "content": content, "quote": quote, "time": tu.local(r["created_at"]).strftime("%H:%M")})
    return {"messages": out, "version": backend.version(), "roster": backend.roster(), "now": tu.fmt_model(tu.now())}


async def _button_actions(ids: list[str]) -> dict[str, list[str]]:
    """钉钉、企业微信卡片上每个按钮原本是什么动作（channel_messages 里记的），网页自动播放按动作找按钮用。"""
    ids = [x for x in ids if channels.platform_of(x) != "feishu"]
    if not ids:
        return {}
    rows = await db.fetchall(f"SELECT message_id, buttons FROM channel_messages WHERE message_id IN "
                             f"({','.join('?' * len(ids))}) AND buttons!=''", ids)
    return {r["message_id"]: [str((b.get("v") or {}).get("a") or "") for b in json.loads(r["buttons"])] for r in rows}


def _mark_buttons(card: dict, acts: list[str]) -> None:
    for el in card.get("elements") or []:
        for b in el.get("actions") or []:
            v = b.get("value") or {}
            key = str(v.get("id") or v.get("key") or "")
            if key.startswith("b") and key[1:].isdigit() and int(key[1:]) < len(acts):
                v["a"] = acts[int(key[1:])]


# 不算「还在处理」的后台任务：模型出错后 60 秒再试、预算提醒、多维表补推
IDLE_TASKS = ("extract_retry_", "llm_budget_notice", "bitable_backfill")


@router.get("/api/busy")
async def busy() -> dict:
    """自动播放用：Collie 还有没有在跑的识别、回复、找类似、整理经验等后台任务。
    PostgreSQL 上这些排在库里的任务队列：排着的、正在做的也算（出错等着重试的不算，和上面的 extract_retry_ 一样）。"""
    names = bg.running(IDLE_TASKS + ("job_",))
    if jobs.queued():
        names += [f"{r['kind']}_{r['key']}" for r in await db.fetchall(
            "SELECT kind, key FROM jobs WHERE fails=0 ORDER BY run_at")]
    return {"busy": bool(names), "tasks": names}


class SendBody(BaseModel):
    chat_id: str
    sender: str
    text: str
    parent_id: str = ""


@router.post("/api/send")
async def send(body: SendBody) -> dict:
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "空消息")
    if body.chat_id == backend.DM_CHAT:  # 私聊 Collie：按发言人的平台走那个平台的单聊
        if body.sender not in seed.PEOPLE:
            raise HTTPException(400, "没有这个人")
        if channels.platform_of(body.sender) == "feishu":
            return {"message_id": await backend.post_p2p_message(body.sender, text)}
        mid = await channels.of(body.sender).sim_message("", body.sender, text, [], p2p=True)
        return {"message_id": mid}
    member = await db.fetchone("SELECT 1 FROM sim_members WHERE chat_id=? AND open_id=?", (body.chat_id, body.sender))
    if not member:
        raise HTTPException(400, "这个人不在这个群里")
    if channels.platform_of(body.chat_id) != "feishu":  # 钉钉群、企业微信群：走那个平台的渠道代码
        names = {r["name"]: r["open_id"] for r in await db.fetchall(
            "SELECT open_id, name FROM sim_members WHERE chat_id=?", (body.chat_id,))}
        mentioned = [oid for n, oid in names.items() if f"@{n}" in text]
        ch = channels.of(body.chat_id)
        bg.spawn(ch.sim_message(body.chat_id, body.sender, text, mentioned), f"sim_message_{ch.platform}")
        return {"message_id": ""}
    mid = await backend.post_user_message(body.chat_id, body.sender, text, body.parent_id)
    return {"message_id": mid}


class ActionBody(BaseModel):
    message_id: str
    operator: str
    value: dict


@router.post("/api/card_action")
async def card_action(body: ActionBody) -> dict:
    where = body.value.get("_sim")
    if where in ("dingtalk", "wecom"):  # 钉钉、企业微信卡片上的按钮：走平台的卡片回调，结果由渠道代码说在群里
        ch = channels.get(where)
        button = str(body.value.get("id") or body.value.get("key") or "")
        await ch.sim_click(body.message_id, body.operator, button)
        return {"toast": f"已点（{channels.label_of(where)}卡片回调）", "kind": "info"}
    chat = await db.fetchone("SELECT chat_id FROM sim_messages WHERE message_id=?", (body.message_id,))
    text, kind, card = await events.on_card_action(body.value, body.operator, (chat or {}).get("chat_id", ""))
    if card is not None:
        await backend.patch_card(body.message_id, card)
    return {"toast": text, "kind": kind}


class ForwardBody(BaseModel):
    minutes: int = 0
    until: str = ""  # 「08:35」：快进到下一个这个钟点


@router.post("/api/forward")
async def forward(body: ForwardBody) -> dict:
    """快进时间，然后马上跑一轮提醒（到期、超时、验收、交接班、早间私信、日报）。"""
    minutes = body.minutes
    if body.until:
        try:
            h, m = (int(x) for x in body.until.split(":"))
            target = tu.local().replace(hour=h, minute=m, second=0, microsecond=0)
        except ValueError:
            raise HTTPException(400, "时间要写成 HH:MM")
        if target.timestamp() <= tu.now():
            target = target + timedelta(days=1)
        minutes = int((target.timestamp() - tu.now()) / 60) + 1
    tu.shift(max(0, min(minutes, 7 * 24 * 60)) * 60)
    await worker.tick()
    return {"now": tu.fmt_model(tu.now())}


@router.post("/api/meeting")
async def meeting() -> dict:
    """「模拟班前会结束」：登记一条新妙记，走和飞书「妙记生成」事件一样的流程（按群设置的会议关键字找群）。"""
    if not llm.enabled():
        raise HTTPException(409, "没配模型，整理不了会上的待办")
    title = f"{tu.local().month}月{tu.local().day}日 {seed.MEETING['title']}"
    token = backend.new_minute({**seed.MEETING, "title": title})
    chats = await minutes.chats_for(title)
    bg.spawn(minutes.on_generated({"minute_token": token, "minute_source": {"source_type": "meeting"}}),
             f"sim_minute_{token}")
    return {"title": title, "chat_id": chats[0] if chats else ""}


class AlarmBody(BaseModel):
    via: str = "api"  # api：设备监控调告警接口；bot：监控平台的机器人在群里发


@router.post("/api/alarm")
async def alarm(body: AlarmBody) -> dict:
    """「模拟设备告警」「监控机器人报警」：走和告警接口、其他机器人发消息一样的流程，按群设置 auto_dispatch 派单。"""
    if body.via == "bot":
        a = seed.ALARM_BOT
        await backend.post_app_message(a["chat_id"], a["sender"], a["text"])
        return {"chat_id": a["chat_id"], "title": a["text"].split("\n")[0],
                "note": "" if llm.enabled() else "没配模型：群里的告警消息拆不出字段，不派单（「模拟设备告警」走告警接口，照常派单）"}
    a = seed.ALARM
    bg.spawn(alarms.receive(a["chat_id"], {k: v for k, v in a.items() if k != "chat_id"}, via="api"), "sim_alarm")
    return {"chat_id": a["chat_id"], "title": a["title"]}


@router.get("/api/tickets")
async def tickets(chat_id: str) -> dict:
    rows = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND status!='dropped' ORDER BY "
                             "CASE status WHEN 'draft' THEN 0 WHEN 'open' THEN 1 WHEN 'resolved' THEN 2 ELSE 3 END, id DESC",
                             (chat_id,))
    now = tu.now()
    out = []
    meeting_cards = {r["ticket_id"]: r["card_message_id"] for r in await db.fetchall(  # 会议待办没确认前只在汇总卡上
        "SELECT i.ticket_id, m.card_message_id FROM meeting_items i JOIN meetings m ON m.id=i.meeting_id "
        "WHERE m.chat_id=? AND i.kind='new'", (chat_id,))}
    for t in rows[:30]:
        out.append({
            "id": t["id"], "title": t["title"], "status": t["status"], "status_label": status_label(t),
            "assignee": await people.name_of(t["assignee_open_id"], chat_id) if t["assignee_open_id"] else "未定",
            "due": tu.fmt(t["due_at"]) if t["due_at"] else "",
            "overdue": bool(t["due_at"] and t["status"] == "open" and t["due_at"] < now),
            "card_message_id": t["card_message_id"] or meeting_cards.get(t["id"], ""),
        })
    exp = await db.fetchone("SELECT COUNT(*) AS n FROM experiences")
    return {"tickets": out, "experiences": (exp or {}).get("n", 0)}
