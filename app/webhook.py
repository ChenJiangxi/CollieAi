"""HTTP 入口：健康检查，以及给设备、MES、巡检系统推告警用的接口（推进来变成待确认的工单）。

POST /api/alarm
  请求头 X-Alarm-Token: <ALARM_TOKEN>
  {"chat_id": "oc_xxx", "title": "540T 滑块温度连续超阈值", "detail": "...", "equipment": "冲压 B 线 540T",
   "part": "", "process": "", "priority": "高", "assignee_open_id": "", "due_minutes": 30}
"""

import hmac

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from . import events, tickets
from . import timeutil as tu
from .config import get_settings

app = FastAPI(title="collieAi", docs_url=None, redoc_url=None)

from .admin import api as admin_api, auth as admin_auth, knowledge as admin_knowledge, pages as admin_pages  # noqa: E402  管理者看板 /admin

app.include_router(admin_auth.router)
app.include_router(admin_api.router)
app.include_router(admin_pages.router)
app.include_router(admin_knowledge.router)


class Alarm(BaseModel):
    chat_id: str
    title: str
    detail: str = ""
    equipment: str = ""
    part: str = ""
    process: str = ""
    priority: str = "高"
    assignee_open_id: str = ""
    due_minutes: int | None = None


@app.get("/healthz")
async def healthz() -> dict:
    alive = events.ws_alive()
    if not alive:
        raise HTTPException(503, "飞书长连接没在运行")
    return {"ok": True, "feishu_ws": alive, "time": tu.fmt_model(tu.now())}


@app.post("/api/alarm")
async def alarm(body: Alarm, x_alarm_token: str = Header(default="")) -> dict:
    token = get_settings().alarm_token
    if not token:
        raise HTTPException(404, "没有配置 ALARM_TOKEN，告警接口未开启")
    if not hmac.compare_digest(x_alarm_token, token):
        raise HTTPException(401, "token 不对")
    due = tu.now() + body.due_minutes * 60 if body.due_minutes else None
    t = await tickets.create(
        body.chat_id, title=body.title[:40], detail=body.detail, priority=body.priority, category="设备",
        equipment=body.equipment, part=body.part, process=body.process, assignee=body.assignee_open_id,
        due_at=due, status="draft", source="alarm")
    return {"ticket": t["id"], "card_message_id": t.get("card_message_id", "")}
