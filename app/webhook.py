"""HTTP 入口：健康检查，以及给设备、MES、巡检系统推告警用的接口（按群设置 auto_dispatch 直接派单或出待确认卡，见 alarms.py）。

GET /healthz：飞书长连接在跑、数据库能读、提醒轮询最近 10 分钟内跑完过一轮，才回 200，否则 503 并写明哪项不对。
  还没配平台、在设置模式里（只开着配置向导，见 app/setup）时回 200，返回里 setup 写明在等向导。
  拆成多进程（app/cluster.py）时每个进程只看自己做的那部分，返回里 role 是这个进程的分工，备着的写 standby。
  接了钉钉、企业微信的，返回里多一项 dingtalk / wecom（长连接的状态：已连上、正在连或出错原因；企业微信回调模式是
  最近一次收到回调的时间），它们不影响 200 / 503。
  Docker 的 HEALTHCHECK 用 python -m app.healthcheck 调它。

POST /api/alarm
  请求头 X-Alarm-Token: <ALARM_TOKEN>
  {"chat_id": "oc_xxx", "title": "540T 滑块温度连续超阈值", "detail": "...", "equipment": "冲压 B 线 540T",
   "summary": "540T 压力机滑块温度 63.2℃，连续 3 个周期超过阈值 60℃",
   "part": "", "process": "", "priority": "高", "assignee_open_id": "", "due_minutes": 30}
  summary 是群里那句「⚠️ 设备数据异常：……」的内容，不填就用设备、标题和描述拼；
  assignee_open_id、due_minutes 不填时，处理人按「设备」角色和谁懂这台设备选，要求完成取本班次结束或 4 小时后。
  返回 {"ticket": 单号, "card_message_id": ..., "dispatched": 是否直接派单, "repeat": 是否记进了这台设备还没结的告警单}

GET/POST /wecom/callback：企业微信智能机器人选「设置接收消息回调地址」时的回调地址（PUBLIC_BASE_URL/wecom/callback，
  要公网 HTTPS）。GET 是保存地址时的校验（验签、解出 echostr 原样回去），POST 是加密推来的消息和事件；
  加解密见 app/channels/wecom_crypto.py，处理见 app/channels/wecom.py。没配 WECOM_TOKEN、WECOM_ENCODING_AES_KEY
  或用的是长连接时回 404。
"""

import asyncio
import hmac
import json
import logging
import re
from urllib.parse import urlsplit

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from . import alarms, db, events, logsetup, ops, worker
from . import timeutil as tu
from .config import get_settings

app = FastAPI(title="collieAi", docs_url=None, redoc_url=None)

from .admin import agents as admin_agents, api as admin_api, auth as admin_auth, collab as admin_collab, equipment as admin_equipment, export as admin_export, knowledge as admin_knowledge, pages as admin_pages, persons as admin_persons  # noqa: E402  管理者看板 /admin

app.include_router(admin_auth.router)
app.include_router(admin_api.router)
app.include_router(admin_pages.router)
app.include_router(admin_knowledge.router)
app.include_router(admin_collab.router)
app.include_router(admin_agents.router)
app.include_router(admin_export.router)
app.include_router(admin_persons.router)
app.include_router(admin_equipment.router)
from .setup import web as setup_web  # noqa: E402  配置向导 /setup

app.include_router(setup_web.router)
from .mobile import (auth as mobile_auth, detail as mobile_detail, equipment as mobile_equipment, kb as mobile_kb,  # noqa: E402
                     report as mobile_report, todo as mobile_todo, web as mobile_web)  # 员工手机工作台 /m

app.include_router(mobile_auth.router)
app.include_router(mobile_web.router)
app.include_router(mobile_todo.router)
app.include_router(mobile_detail.router)
app.include_router(mobile_report.router)
app.include_router(mobile_kb.router)
app.include_router(mobile_equipment.router)


_UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
_SERVER_TO_SERVER = ("/api/alarm", "/wecom/callback")  # 设备系统、企业微信服务器调的：靠 token、签名鉴权，不看来源


def _same_origin(request: Request) -> bool:
    """浏览器发来的改动请求（看板、演示页，以后的 /setup、/m）：Origin（没有就看 Referer）必须是本站。
    登录 cookie 已是 SameSite=Lax，这一步再挡住同站别的子域名、老浏览器发来的跨站请求。
    两个头都没有的不是浏览器跨站发的（浏览器跨站 POST 一定带 Origin），照常靠 cookie 鉴权。"""
    src = request.headers.get("origin") or request.headers.get("referer") or ""
    if not src:
        return True
    host = urlsplit(src).netloc.lower()  # Origin 是 "null"（沙箱 iframe、data: 页面）时为空，拒绝
    own = {request.headers.get("host", "").lower(),
           request.headers.get("x-forwarded-host", "").split(",")[0].strip().lower()}
    base = get_settings().public_base_url
    if base:
        own.add(urlsplit(base).netloc.lower())
    return bool(host) and host in own


async def _csrf(request: Request, call_next):
    # 演示模式本来谁都能选人登录，也常经预览代理打开（Origin 和 Host 对不上），不查
    if (request.method in _UNSAFE and not request.url.path.startswith(_SERVER_TO_SERVER)
            and not get_settings().sim_mode and not _same_origin(request)):
        return JSONResponse({"detail": "不是从本站页面发出的请求，拒绝"}, status_code=403)
    return await call_next(request)


_TICKET_PATH = re.compile(r"/tickets?/(\d+)(?:/|$)")


async def _request_id(request: Request, call_next):
    """每个请求一个请求号（反向代理带了 X-Request-ID 就用它），这次请求引出的日志都带上，也写回响应头；
    路径里有工单号（/admin/api/tickets/17）的记上工单号。没接住的异常在这里记日志，回 500 时告诉对方请求号，方便对日志。"""
    rid = logsetup.clean_id(request.headers.get("x-request-id", "")) or logsetup.new_id("h")
    m = _TICKET_PATH.search(request.url.path)
    with logsetup.scope(req=rid, ticket=int(m.group(1)) if m else None):
        try:
            response = await call_next(request)
        except Exception:
            logging.getLogger(__name__).exception("%s %s 出错", request.method, request.url.path)
            response = JSONResponse({"detail": f"服务出错了，请把请求号 {rid} 告诉管理员"}, status_code=500)
    response.headers["X-Request-ID"] = rid
    return response


app.middleware("http")(_csrf)
app.middleware("http")(_request_id)  # 后加的在外层：拒绝跨站请求的日志也带请求号


class Alarm(BaseModel):
    chat_id: str
    title: str
    detail: str = ""
    equipment: str = ""
    summary: str = ""
    part: str = ""
    process: str = ""
    priority: str = "高"
    assignee_open_id: str = ""
    due_minutes: int | None = None


WORKER_STALL = 10 * 60  # 提醒轮询多久没跑完一轮算卡住（备份和调模型的摘要、体检另走一条循环，提醒这条正常几秒就跑完）


async def healthz() -> dict:
    """这个进程做的事（cluster.ROLE）是不是都正常。拆成多进程时每个进程都有自己的 /healthz：web 看数据库；connector 看它
    拿着的收消息连接（没拿到、备着的不算不健康）；worker 主看提醒轮询，备着的 worker 只报一下主那边多久前跑完一轮。"""
    from . import channels, cluster

    problems = []
    sim = get_settings().sim_mode
    out: dict = {"ok": True, "role": cluster.ROLE}
    if cluster.connects("feishu") and not sim:  # 演示模式不连飞书
        if cluster.holds_conn("feishu"):
            out["feishu_ws"] = events.ws_alive()
            if not events.ws_alive():
                problems.append("飞书长连接没在运行")
        else:
            out["feishu_ws"] = "standby"  # 飞书长连接在别的 connector 进程上，这个备着
    try:
        await asyncio.wait_for(db.fetchone("SELECT 1"), timeout=5)
    except Exception as e:  # noqa: BLE001  库没连上、被锁住、超时都算
        # 接口不登录就能访问：只说哪项不对，异常原文（可能带库文件路径）写日志
        logging.getLogger(__name__).warning("健康检查读数据库失败：%s %s", e.__class__.__name__, e)
        problems.append(f"数据库读不了（{e.__class__.__name__}，详情见日志）")
    if cluster.runs("worker"):
        idle = await worker.last_beat() if not problems else None
        out["worker"] = "leader" if cluster.holds("worker") else "standby"
        out["worker_idle_seconds"] = int(idle) if idle is not None else None
        if cluster.holds("worker") and idle is not None and idle > WORKER_STALL:
            problems.append(f"提醒轮询 {int(idle // 60)} 分钟没跑完一轮，可能卡住了")
    if problems:
        raise HTTPException(503, "；".join(problems))
    out["time"] = tu.fmt_model(tu.now())
    if failing := ops.failing():  # 模型服务、平台接口连着出错的（只报，不算不健康；久了会私信管理员）
        out["failing"] = failing
    for ch in channels.enabled():  # 钉钉 Stream、企业微信长连接等：只报状态，不算不健康（断了自己重连，不该连飞书一起重启）
        if ch.platform == "feishu":
            continue
        if ch.connected() is None:  # 企业微信回调模式：没有连接，回调打到 web 进程，在 web 进程里报最近一次收到的时间
            if cluster.runs("web") and ch.status():
                out[ch.platform] = ch.status()
        elif cluster.connects(ch.platform):
            out[ch.platform] = (ch.status() or "没在运行") if cluster.holds_conn(ch.platform) else "standby"
    return out


app.add_api_route("/healthz", healthz, methods=["GET"])
# connector、worker 进程只开 /healthz（Docker 的 HEALTHCHECK 用），不开看板和接口
health_app = FastAPI(title="collieAi", docs_url=None, redoc_url=None)
health_app.add_api_route("/healthz", healthz, methods=["GET"])


async def setup_healthz() -> dict:
    """设置模式里的 /healthz：只看数据库能不能读；没配平台不算不健康（Docker 别把它标成 unhealthy）。"""
    from . import cluster

    try:
        await asyncio.wait_for(db.fetchone("SELECT 1"), timeout=5)
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning("健康检查读数据库失败：%s %s", e.__class__.__name__, e)
        raise HTTPException(503, f"数据库读不了（{e.__class__.__name__}，详情见日志）") from e
    from .setup import STATE

    if STATE["problems"]:  # 向导存的配置不能用（比如飞书拒了凭据）：服务实际上停着，要有人去改
        raise HTTPException(503, "配置向导存的配置不能用，服务没接上平台，打开 /setup 看原因")
    return {"ok": True, "role": cluster.ROLE, "setup": "还没接上平台，在等配置向导（/setup）", "time": tu.fmt_model(tu.now())}


# 设置模式（还没配平台）：web 进程只开配置向导和 /healthz，connector、worker 只开 /healthz
setup_app = FastAPI(title="collieAi", docs_url=None, redoc_url=None)
setup_app.include_router(setup_web.router)
setup_app.add_api_route("/healthz", setup_healthz, methods=["GET"])
setup_app.add_api_route("/", lambda: RedirectResponse("/setup", status_code=302), methods=["GET"])
setup_app.middleware("http")(_csrf)
setup_app.middleware("http")(_request_id)
setup_health_app = FastAPI(title="collieAi", docs_url=None, redoc_url=None)
setup_health_app.add_api_route("/healthz", setup_healthz, methods=["GET"])


@app.post("/api/alarm")
async def alarm(body: Alarm, x_alarm_token: str = Header(default="")) -> dict:
    token = get_settings().alarm_token
    if not token:
        raise HTTPException(404, "没有配置 ALARM_TOKEN，告警接口未开启")
    if not hmac.compare_digest(x_alarm_token, token):
        raise HTTPException(401, "token 不对")
    return await alarms.receive(
        body.chat_id, {"title": body.title[:40], "detail": body.detail, "summary": body.summary, "priority": body.priority,
                       "equipment": body.equipment, "part": body.part, "process": body.process},
        via="api", assignee=body.assignee_open_id, due_minutes=body.due_minutes)


def _wecom_callback_channel():
    """回调模式的企业微信渠道；没配或用的是长连接时 404。"""
    from . import channels
    ch = channels.get("wecom")
    if ch.mode() != "callback":
        raise HTTPException(404, "没有配置企业微信回调（WECOM_TOKEN、WECOM_ENCODING_AES_KEY），或用的是长连接")
    return ch


@app.get("/wecom/callback", response_class=PlainTextResponse)
async def wecom_verify(msg_signature: str = "", timestamp: str = "", nonce: str = "", echostr: str = "") -> str:
    from .channels.wecom_crypto import CryptoError
    ch = _wecom_callback_channel()
    try:
        return ch.verify_url(msg_signature, timestamp, nonce, echostr)  # 要在 1 秒内原样回明文
    except CryptoError as e:
        logging.getLogger(__name__).warning("企业微信回调地址校验失败：%s", e)
        raise HTTPException(403, "校验失败") from e


@app.post("/wecom/callback")
async def wecom_callback(request: Request, msg_signature: str = "", timestamp: str = "", nonce: str = ""):
    from .channels.wecom_crypto import CryptoError
    ch = _wecom_callback_channel()
    try:
        payload = json.loads(await request.body() or b"{}")
        reply = await ch.callback(msg_signature, timestamp, nonce, payload if isinstance(payload, dict) else {})
    except CryptoError as e:
        logging.getLogger(__name__).warning("企业微信回调验签或解密失败：%s", e)
        raise HTTPException(403, "验签或解密失败") from e
    except ValueError as e:
        raise HTTPException(400, "不是 JSON") from e
    if reply:  # 欢迎语、点按钮后换的新卡片：加密后放在响应里
        return JSONResponse(reply)
    return PlainTextResponse("")  # 空包：消息在后台处理，回复用 response_url 发
