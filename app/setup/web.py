"""配置向导的网页和接口：/setup。

GET  /setup                 页面
GET  /setup/api/hello       不用登录：服务在不在设置模式、能不能用设置码进、这次启动的编号（页面等重启用）
POST /setup/api/login       {code}：设置码换会话 cookie
POST /setup/api/logout
GET  /setup/api/state       各平台、模型、基本设置的每一项：现在的值（密钥不回）、来自环境变量还是向导
POST /setup/api/test        {platforms, wecom_mode, values, clear}：用填的值查一遍写法，再在子进程里跑体检
POST /setup/api/save        同上，存进库，然后重启服务

接上平台以后（正常运行时）的几步，设置模式里回 409（见 onboard.py）：
GET  /setup/api/perms               各平台的权限和事件清单、可复制的权限清单
POST /setup/api/perms/tick          {platform, key, on}：手动勾上「已在后台配好」（事件这类查不到的）
GET  /setup/api/chats               上线的群
GET  /setup/api/chats/members       ?chat_id=：群成员（选负责人）
POST /setup/api/chats/save          {chat_id, active?, auto_extract?, owner?}
GET  /setup/api/contacts            导入通讯录的进度
POST /setup/api/contacts/import     {platform}：开始导入（后台慢慢导）
GET  /setup/api/admins              ?q=：全局管理员、按名字搜人
POST /setup/api/admins              {open_ids}
GET  /setup/api/first               最后一步「试一下」：发到哪个群、各项通没通、向导走完没有（见 first.py）
POST /setup/api/first/send          {chat_id}：往这个群发试用的欢迎卡片
POST /setup/api/first/done          走完向导（记 setup_done，之后设置码不再管用）

改动请求（POST）走 webhook 的 _csrf：Origin 必须是本站。
演示模式（app.sim）：三个平台都是模拟的，前三步（选平台、填凭据、测通保存）只能看、不能测不能存（回 409），不发设置码，
全局管理员用看板选人登录进来；后面几步对着模拟的平台照常走（见 app/sim 里模拟的权限列表、群列表、通讯录）。
"""

import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from .. import cluster, people, preflight, vault
from ..admin import auth
from ..config import get_settings, stored, trial
from . import (BY_NAME, COOKIE, FIELDS, GROUPS, PLATFORM_GROUPS, SESSION_TTL, STATE, bad_values, done, env_value,
               merge, new_session, read_stored, request_restart, revoke_sessions, session_ok, use_code, write)
from . import checks, first, onboard

log = logging.getLogger(__name__)
router = APIRouter(prefix="/setup")
PAGE = Path(__file__).parent / "static" / "setup.html"
# 输错设置码不限次数：码有 12 位（约 59 位随机），在线猜不出来；限次数反而能让别人故意输错把真正的管理员挡在外面


def _sim() -> bool:
    return get_settings().sim_mode


def _no_sim() -> None:
    """演示模式里不能测、不能存凭据（平台是模拟的；存了还会原地重启演示进程）。"""
    if _sim():
        raise HTTPException(409, "演示模式：三个平台都是模拟的，不用填凭据；正式部署时在这里选平台、填凭据、测通")


async def _who(request: Request) -> dict:
    """设置码会话，或者（正常运行时）看板登录的全局管理员。"""
    if not _sim() and await session_ok(request.cookies.get(COOKIE)):
        return {"via": "code", "name": "设置码", "open_id": ""}
    if not STATE["setup"]:
        user = auth.verify(request.cookies.get(auth.COOKIE))
        if user and people.is_admin(user["open_id"]):
            return {"via": "admin", "name": user.get("name") or "", "open_id": user["open_id"]}
        if user:
            raise HTTPException(403, "只有全局管理员能改平台配置")
    raise HTTPException(401, "没登录")


@router.get("", response_class=HTMLResponse)
async def page():
    return HTMLResponse(PAGE.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@router.get("/api/hello")
async def hello():
    finished = await done()
    return {"setup": STATE["setup"], "boot": STATE["boot"], "code": not _sim() and (STATE["setup"] or not finished),
            "admin": not STATE["setup"], "sim": _sim()}


class Login(BaseModel):
    code: str


def _https(request: Request) -> bool:
    """cookie 要不要带 Secure：对外地址是 https，或者这次请求本身是 https（反向代理传了 X-Forwarded-Proto，uvicorn 已换好）。"""
    return get_settings().public_base_url.startswith("https") or request.url.scheme == "https"


@router.post("/api/login")
async def login(body: Login, request: Request):
    if _sim():
        raise HTTPException(409, "演示模式没有设置码：用看板选全局管理员登录")
    if not (STATE["setup"] or not await done()):
        raise HTTPException(403, "向导已经走完，设置码不再管用：用看板登录（全局管理员）")
    if not await use_code(body.code[:40]):
        raise HTTPException(400, "设置码不对、已经用过或者过期了")
    log.warning("有人用设置码进了配置向导（%s）", request.client.host if request.client else "")
    resp = JSONResponse({"ok": True})
    resp.set_cookie(COOKIE, await new_session(), max_age=SESSION_TTL, httponly=True, samesite="strict", path="/setup",
                    secure=_https(request))
    return resp


@router.post("/api/logout")
async def logout(request: Request):
    if not _sim() and await session_ok(request.cookies.get(COOKIE)):
        await revoke_sessions()  # 服务端也作废（cookie 被人拷走也用不了）；没登录的请求不能借这个把别人踢出去
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/setup")
    return resp


def _field(f, cur: dict[str, str]) -> dict:
    env = env_value(f)
    have = env or cur.get(f.name, "")
    return {"name": f.name, "label": f.label, "hint": f.hint, "secret": f.secret, "mode": f.mode,
            "optional": f.optional, "default": f.default,
            "source": "env" if env else ("stored" if cur.get(f.name) else ""),
            "has": bool(have), "value": "" if f.secret else have}


@router.get("/api/state")
async def state(request: Request):
    who = await _who(request)
    cur = stored()
    groups = []
    for g, label in GROUPS.items():
        fields = [_field(f, cur) for f in FIELDS if f.group == g]
        on = g == "feishu" or g not in PLATFORM_GROUPS or any(x["has"] for x in fields if x["mode"] != "app") or _sim()
        groups.append({"key": g, "label": label, "platform": g in PLATFORM_GROUPS, "required": g == "feishu",
                       "on": on, "fields": fields})
    s = get_settings()
    return {"mode": "setup" if STATE["setup"] else "running", "boot": STATE["boot"], "problems": STATE["problems"],
            "via": who["via"], "who": who["name"], "groups": groups,
            "wecom_mode": "callback" if (s.wecom_token or s.wecom_aes_key) and not s.wecom_bot_id else "ws",
            "key": vault.source(), "shared": cluster.shared(), "sim": _sim()}


class Form(BaseModel):
    platforms: list[str] = []
    wecom_mode: str = "ws"
    values: dict[str, str] = {}
    clear: list[str] = []
    force: bool = False


async def _merged(body: Form) -> tuple[dict[str, str], set[str], dict[str, str]]:
    """（保存后库里该有的配置, 选的平台, 这次请求里填了的值）"""
    platforms = {p for p in body.platforms if p in PLATFORM_GROUPS} | {"feishu"}
    values = {k: v.strip() for k, v in body.values.items() if k in BY_NAME and isinstance(v, str)}
    try:
        current = await read_stored()
    except vault.VaultError as e:
        raise HTTPException(409, f"读不了库里存的配置：{e}") from e
    new = merge(current, platforms, "callback" if body.wecom_mode == "callback" else "ws", values,
                set(body.clear) & set(BY_NAME))
    return new, platforms, values


def _validate(new: dict[str, str], typed: dict[str, str]) -> tuple[list[str], list[str]]:
    """保存后（环境变量优先、再加上库里的）这套配置的写法问题：用启动校验的同一套判断。"""
    errors = bad_values(new)
    # 改了模型的接口地址却没重新填密钥：已经存的（或环境变量里的）密钥会被发到新地址去，看不到密钥的人能借此拿到它
    old = get_settings().llm_base_url.rstrip("/")
    with trial(new):
        s = get_settings()
        e, w = preflight.creds_problems()
    if s.llm_api_key and s.llm_base_url.rstrip("/") != old and not typed.get("LLM_API_KEY"):
        errors.append("模型的密钥在环境变量里设了，接口地址也要在环境变量里改" if env_value(BY_NAME["LLM_API_KEY"])
                      else "改了模型的接口地址，要把这个地址对应的 API Key 一起重新填上")
    return errors + e, w


@router.post("/api/test")
async def test(body: Form, request: Request):
    await _who(request)
    _no_sim()
    new, platforms, typed = await _merged(body)
    errors, warns = _validate(new, typed)
    sections = [{"title": "填写检查", "items": [{"status": "fail", "name": "写法", "detail": x, "fix": ""} for x in errors]
                 + [{"status": "warn", "name": "提醒", "detail": x, "fix": ""} for x in warns]}]
    if not sections[0]["items"]:
        sections[0]["items"].append({"status": "ok", "name": "写法", "detail": "填的都认得", "fix": ""})
    groups = [g for g in PLATFORM_GROUPS if g in platforms]
    with trial(new):
        if get_settings().llm_api_key:
            groups.append("llm")
    if errors:  # 写法不对的先改：地址这类填错了还去连，可能把密钥发到不该去的地方
        sections.append({"title": "测通", "items": [{"status": "skip", "name": "没测", "detail": "先把上面写法不对的改好", "fix": ""}]})
    else:
        try:
            sections += await checks.run(new, groups, checks.wecom_live(new, not STATE["setup"]))
        except checks.CheckError as e:
            sections.append({"title": "测通", "items": [{"status": "fail", "name": "没测成", "detail": str(e), "fix": ""}]})
    failed = sum(1 for s in sections for i in s["items"] if i["status"] == "fail")
    return {"sections": sections, "failed": failed}


@router.post("/api/save")
async def save(body: Form, request: Request):
    who = await _who(request)
    _no_sim()
    new, _, typed = await _merged(body)
    errors, _ = _validate(new, typed)
    if errors:
        raise HTTPException(400, "；".join(errors))
    by = f"{who['name']}（{who['open_id']}）" if who["via"] == "admin" else "设置码"
    try:
        await write(new, by)
    except vault.VaultError as e:
        raise HTTPException(409, str(e)) from e
    await cluster.changed("config")  # 拆成几个进程时：别的进程看到后各自重启
    # 先把回应发出去，再停 HTTP 服务、收尾、原地重启
    asyncio.get_running_loop().call_later(0.5, request_restart, "配置向导保存了新的配置")
    return {"ok": True, "restarting": True, "boot": STATE["boot"]}


# ---------- 接上平台以后的几步 ----------

async def _running(request: Request) -> dict:
    who = await _who(request)
    if STATE["setup"]:
        raise HTTPException(409, "服务还没接上平台：先把凭据填好、保存并启用")
    return who


def _by(who: dict) -> str:
    return f"{who['name']}（{who['open_id']}）" if who["via"] == "admin" else "设置码"


@router.get("/api/perms")
async def perms(request: Request):
    await _running(request)
    return {"sections": await onboard.permissions()}


class Tick(BaseModel):
    platform: str
    key: str
    on: bool = True


@router.post("/api/perms/tick")
async def perms_tick(body: Tick, request: Request):
    await _running(request)
    try:
        await onboard.tick(body.platform, body.key, body.on)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


@router.get("/api/chats")
async def chat_list(request: Request):
    await _running(request)
    return await onboard.chats()


@router.get("/api/chats/members")
async def chat_members(chat_id: str, request: Request):
    await _running(request)
    try:
        return {"members": await onboard.chat_members(chat_id[:200])}
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


class ChatForm(BaseModel):
    chat_id: str
    active: bool | None = None
    auto_extract: bool | None = None
    owner: str | None = None  # 空串是去掉负责人


@router.post("/api/chats/save")
async def chat_save(body: ChatForm, request: Request):
    who = await _running(request)
    try:
        return await onboard.save_chat(body.chat_id[:200], body.active, body.auto_extract,
                                       None if body.owner is None else body.owner[:200], who["open_id"] or "setup")
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/api/contacts")
async def contacts(request: Request):
    await _running(request)
    return await onboard.import_status()


class ImportForm(BaseModel):
    platform: str


@router.post("/api/contacts/import")
async def contacts_import(body: ImportForm, request: Request):
    who = await _running(request)
    try:
        await onboard.start_import(body.platform, _by(who))
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    return await onboard.import_status()


@router.get("/api/admins")
async def admin_list(request: Request, q: str = ""):
    await _running(request)
    return await onboard.admins(q)


class AdminsForm(BaseModel):
    open_ids: list[str]


@router.post("/api/admins")
async def admin_save(body: AdminsForm, request: Request):
    who = await _running(request)
    try:
        return await onboard.save_admins(body.open_ids[:100], who["open_id"], _by(who))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


# ---------- 最后一步：试一下、走完向导 ----------

@router.get("/api/first")
async def first_status(request: Request):
    await _running(request)
    return await first.status()


class FirstForm(BaseModel):
    chat_id: str


@router.post("/api/first/send")
async def first_send(body: FirstForm, request: Request):
    who = await _running(request)
    try:
        return await first.send(body.chat_id[:200], _by(who))
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/api/first/done")
async def first_done(request: Request):
    who = await _running(request)
    try:
        return await first.finish(_by(who))
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
