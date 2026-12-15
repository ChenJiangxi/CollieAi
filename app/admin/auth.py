"""管理者看板的登录：飞书网页授权拿到 open_id，签一个 cookie。

演示模式（SIM_MODE=1）不走飞书，登录页直接选一个人。
谁能看：全局管理员看全部群；群主、群负责人看自己管的群；其他人进不来。
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import db, identity, net, people, roles
from ..config import get_settings

router = APIRouter(prefix="/admin")
COOKIE = "collie_admin"
STATE_COOKIE = "collie_admin_state"
TTL = 12 * 3600


_FALLBACK_SECRET = secrets.token_bytes(32)  # 既没有 SESSION_SECRET 也没有 App Secret（只有演示会这样）：每次启动随机一个，重启后要重新登录


def _secret() -> bytes:
    s = get_settings()
    if s.session_secret:
        return s.session_secret.encode()
    if s.feishu_app_secret:
        return hmac.new(s.feishu_app_secret.encode(), b"collie-admin-session", hashlib.sha256).digest()
    return _FALLBACK_SECRET  # 以前这里用写死的 "collie-dev"，谁都能照着签出管理员的 cookie


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def sign(data: dict, aud: str = "") -> str:
    """签一个会话。aud 是用途：看板的不写（和以前发出去的 cookie 一样），手机工作台的是 "m"（见 app/mobile）。"""
    if aud:
        data = {**data, "aud": aud}
    payload = _b64(json.dumps(data, ensure_ascii=False).encode())
    sig = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def verify(token: str | None, aud: str = "") -> dict | None:
    """验签、看过没过期、用途对不对：手机工作台的会话（随便哪个员工都能登）拿来当看板的 cookie 用不了，反过来也一样。"""
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    good = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig.encode("utf-8", "replace"), good.encode()):  # cookie 里有非 ASCII 时 str 比较会抛错
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return None
    if not isinstance(data, dict) or (data.get("aud") or "") != aud:
        return None
    return data if data.get("exp", 0) > time.time() else None


def feishu_authorize_url(redirect_path: str, state: str) -> str:
    """飞书网页授权的跳转地址（看板登录、手机工作台免登共用）。redirect_path 要加进飞书后台「安全设置 → 重定向 URL」。
    在飞书客户端里打开时不用再点同意，浏览器里打开时飞书让人扫码或输账号。"""
    s = get_settings()
    accounts = s.feishu_domain.replace("://open.", "://accounts.")
    return f"{accounts}/open-apis/authen/v1/authorize?" + urlencode({
        "client_id": s.feishu_app_id, "response_type": "code",  # 文档里必填、固定 code
        "redirect_uri": s.public_base_url.rstrip("/") + redirect_path, "state": state})


async def feishu_user(code: str, redirect_path: str) -> dict:
    """飞书授权码换成用户信息（open_id、name 等）；失败抛 HTTPException（400 授权码不对，502 连不上飞书）。"""
    s = get_settings()
    redirect_uri = s.public_base_url.rstrip("/") + redirect_path
    async with net.client(base_url=s.feishu_domain) as c:
        try:
            # 登录码只能用一次：换 token 只在没发出去、被限流时重试；读用户信息是 GET，照常重试
            r = await net.request(c, "POST", "/open-apis/authen/v2/oauth/token", json={
                "grant_type": "authorization_code", "client_id": s.feishu_app_id, "client_secret": s.feishu_app_secret,
                "code": code, "redirect_uri": redirect_uri})
            tok = r.json()
            access = tok.get("access_token") or (tok.get("data") or {}).get("access_token")
            if not access:
                raise HTTPException(400, f"飞书登录失败：{tok.get('error_description') or tok.get('msg') or tok}")
            u = (await net.request(c, "GET", "/open-apis/authen/v1/user_info",
                                   headers={"Authorization": f"Bearer {access}"})).json()
        except (httpx.HTTPError, ValueError) as e:
            raise HTTPException(502, f"连不上飞书：{e}") from e
    info = u.get("data") or {}
    if not info.get("open_id"):
        raise HTTPException(400, f"读不到用户信息：{u.get('msg')}")
    return info


async def scope_for(open_id: str) -> tuple[str, list[str] | None]:
    """（角色, 能看的群）。全局管理员返回 None 表示全部；不是任何群的群主、负责人、主管、厂长返回空列表。
    全厂通用的负责人、主管、厂长能看所有群，但仍按 manager 算（看不到模型用量这类全局管理员才有的东西）。
    按人算：他在钉钉、企业微信的账号是哪个群的群主、负责人，用飞书登录看板也能看那个群。"""
    if people.is_admin(open_id):
        return "admin", None
    by_role = await roles.managed_chats(open_id)
    managed = []
    for c in await db.fetchall("SELECT * FROM chats"):
        if identity.same(c.get("owner_open_id") or "", open_id) or by_role is None or c["chat_id"] in by_role:
            managed.append(c["chat_id"])
    return "manager", managed


async def current(request: Request) -> dict:
    user = verify(request.cookies.get(COOKIE))
    if not user:
        raise HTTPException(401, "没登录")
    role, chats = await scope_for(user["open_id"])
    if chats is not None and not chats:
        raise HTTPException(403, "只有群主、群负责人和管理员能看")
    return {**user, "role": role, "chats": chats}


def _login_response(open_id: str, name: str) -> RedirectResponse:
    resp = RedirectResponse("/admin", status_code=302)
    resp.set_cookie(COOKIE, sign({"open_id": open_id, "name": name, "exp": int(time.time()) + TTL}),
                    max_age=TTL, httponly=True, samesite="lax", secure=get_settings().public_base_url.startswith("https"))
    return resp


@router.get("/login")
async def login():
    s = get_settings()
    if s.sim_mode:  # 演示：选一个人登录
        rows = await db.fetchall("SELECT DISTINCT open_id, name FROM members WHERE name!='' ORDER BY name")
        items = []
        for r in rows:
            role, chats = await scope_for(r["open_id"])
            if chats is None or chats:
                tag = "全局管理员" if role == "admin" else f"管 {len(chats)} 个群"
                items.append(f'<a href="/admin/dev-login?open_id={r["open_id"]}">{r["name"]}<span>{tag}</span></a>')
        return HTMLResponse(_LOGIN_PAGE.replace("{{items}}", "".join(items) or "没有可登录的负责人"))
    if not s.public_base_url:
        raise HTTPException(500, "没有配置 PUBLIC_BASE_URL，没法走飞书登录")
    state = secrets.token_urlsafe(16)
    resp = RedirectResponse(feishu_authorize_url("/admin/callback", state), status_code=302)
    resp.set_cookie(STATE_COOKIE, state, max_age=600, httponly=True, samesite="lax",
                    secure=s.public_base_url.startswith("https"))
    return resp


@router.get("/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    # 编码成 bytes 再比：带非 ASCII 字符的 str 交给 compare_digest 会抛 TypeError（回 500）
    if not code or not state or not hmac.compare_digest(state.encode(), (request.cookies.get(STATE_COOKIE) or "").encode()):
        raise HTTPException(400, "登录状态不对，请重新登录")
    info = await feishu_user(code, "/admin/callback")
    resp = _login_response(info["open_id"], info.get("name") or "")
    resp.delete_cookie(STATE_COOKIE)  # state 只用一次
    return resp


@router.get("/dev-login")
async def dev_login(open_id: str):
    if not get_settings().sim_mode:
        raise HTTPException(404)
    row = await db.fetchone("SELECT name FROM members WHERE open_id=? AND name!='' LIMIT 1", (open_id,))
    return _login_response(open_id, (row or {}).get("name") or "")


@router.get("/logout")
async def logout():
    resp = RedirectResponse("/admin/login", status_code=302)
    resp.delete_cookie(COOKIE)
    return resp


_LOGIN_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>登录 · 管理者看板</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{margin:0;font:14px/1.6 -apple-system,"PingFang SC",sans-serif;background:#f5f6f7;color:#1f2329;display:grid;place-items:center;min-height:100vh}
main{background:#fff;border:1px solid #e4e6ea;border-radius:12px;padding:28px 28px 20px;width:340px}
h1{font-size:17px;margin:0 0 4px}p{color:#8f959e;margin:0 0 18px;font-size:13px}
a{display:flex;justify-content:space-between;padding:10px 12px;border:1px solid #e4e6ea;border-radius:8px;margin-bottom:8px;color:#1f2329;text-decoration:none}
a:hover{background:#f2f3f5}a span{color:#8f959e;font-size:12px}</style></head>
<body><main><h1>管理者看板</h1><p>演示模式：选一个人登录</p>{{items}}</main></body></html>"""
