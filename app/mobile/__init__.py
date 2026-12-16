"""员工手机工作台 /m：移动端优先的网页，和看板同一个服务提供，给每个员工（不只是管理者）用。

登录（见 auth.py）：
- 飞书：网页应用免登。跳到飞书网页授权（和看板登录同一个接口），在飞书客户端里打开不用再点同意，拿授权码换 open_id；
- 钉钉：H5 微应用免登。页面里用钉钉 JSAPI 的 dd.getAuthCode（要企业的 corpId：工作台地址带 ?corpId=$CORPID$，
  钉钉打开时替换成真的；没带就用机器人收消息时记下的），把免登码交给服务端调 topapi/v2/user/getuserinfo 换 userid；
- 企业微信：网页授权（snsapi_base，静默授权），要配自建应用（WECOM_CORP_ID、WECOM_APP_SECRET），
  授权码调 /cgi-bin/auth/getuserinfo 换 userid（明文）；机器人记下的是密文账号时换算后对上；
- 演示模式（SIM_MODE=1）：选一个人登录。
三种都按官方文档写，没在真实平台上跑过。换到人以后发会话 cookie（collie_m，path=/m），签名和看板的一样
（admin/auth.sign，用途写 "m"：手机工作台的会话当不了看板的，看板的也当不了这里的），12 小时；过期后页面
回到 /m/login，在平台客户端里会自动再免登一次。

会话里记的是这次登录用的平台账号（飞书 open_id、ding:…、wecom:…），业务上按人算的地方（待我处理等）用
identity.aliases 把这个人在别的平台的账号一起算上。
"""

import re
import time
from urllib.parse import quote, unquote

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

# 起别名：包里的名字 auth 要留给子模块 mobile/auth.py。写成 auth 的话，webhook 里 from .mobile import auth
# 拿到的是看板的登录模块，手机工作台的登录路由挂不上（/m/login 404）
from ..admin import auth as admin_auth
from ..config import get_settings

COOKIE = "collie_m"
STATE_COOKIE = "collie_m_state"
AUD = "m"
TTL = 12 * 3600
_NEXT = re.compile(r"^/m(?:[/?#]|$)")


def https(request: Request) -> bool:
    """cookie 要不要带 Secure：对外地址是 https，或者这次请求本身是 https。"""
    return get_settings().public_base_url.startswith("https") or request.url.scheme == "https"


def safe_next(n: str | None) -> str:
    """登录后回到哪：只认本站 /m 下面的路径（防开放跳转），别的一律回 /m。"""
    n = (n or "").strip()
    u = unquote(n)  # 浏览器会把 %2e%2e 当成 ..：解码后再看
    if not _NEXT.match(n) or "\\" in u or ".." in u or any(ord(c) < 32 for c in u):
        return "/m"
    return n[:500]


def login_url(request: Request) -> str:
    """没登录时去的登录页，登录后回到现在这个地址。"""
    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return "/m/login?next=" + quote(safe_next(here), safe="")


def session(request: Request) -> dict | None:
    user = admin_auth.verify(request.cookies.get(COOKIE), aud=AUD)
    return user if user and user.get("uid") else None


async def current(request: Request) -> dict:
    """接口用：{uid, name, via, exp}；没登录 401（页面收到 401 就去 /m/login）。"""
    user = session(request)
    if not user:
        raise HTTPException(401, "没登录")
    return user


def set_session(resp, request: Request, uid: str, name: str, via: str) -> None:
    resp.set_cookie(COOKIE, admin_auth.sign({"uid": uid, "name": name, "via": via, "exp": int(time.time()) + TTL}, aud=AUD),
                    max_age=TTL, httponly=True, samesite="lax", path="/m", secure=https(request))


def login_redirect(request: Request, uid: str, name: str, via: str, next_: str) -> RedirectResponse:
    """发会话，先到 /m/login/done 看 cookie 存下没有，再回 next（见 auth.login_done）。"""
    resp = RedirectResponse("/m/login/done?next=" + quote(safe_next(next_), safe=""), status_code=302)
    set_session(resp, request, uid, name, via)
    resp.delete_cookie(STATE_COOKIE, path="/m")  # state 只用一次
    return resp
