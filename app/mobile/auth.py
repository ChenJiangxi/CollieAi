"""手机工作台的登录：三个平台的免登、演示里选人登录（说明见 app/mobile/__init__.py）。

GET  /m/login                       登录页：在飞书、钉钉、企业微信客户端里打开时直接跳到对应的免登；浏览器里打开时
                                    能用飞书网页授权登录；?out=1（退出后）不自动跳；演示模式列出所有人选一个
GET  /m/login/feishu                跳到飞书网页授权，回来是 /m/login/feishu/callback
GET  /m/login/wecom                 跳到企业微信网页授权（snsapi_base），回来是 /m/login/wecom/callback
GET  /m/login/dingtalk              页面里用钉钉 JSAPI 拿免登码（?corpId=$CORPID$），交给下面这个接口
POST /m/api/login/dingtalk          {code}：免登码换 userid，发会话 cookie
GET  /m/dev-login                   演示模式：?uid= 直接登录
POST /m/api/logout

都带 ?next=：登录后回到哪（只认 /m 下面的路径）。飞书、企业微信的跳回地址要在平台后台登记（docs/SETUP.md「手机工作台」）。
"""

import hmac
import html
import json
import logging
import re
import secrets
from urllib.parse import quote, unquote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from .. import channels, db, identity
from ..admin import auth as admin_auth
from ..channels import ChannelError
from ..config import get_settings
from . import COOKIE, STATE_COOKIE, https, login_redirect, safe_next, session, set_session

log = logging.getLogger(__name__)
router = APIRouter(prefix="/m")

FEISHU_BACK = "/m/login/feishu/callback"
WECOM_BACK = "/m/login/wecom/callback"
WECOM_OAUTH = "https://open.weixin.qq.com/connect/oauth2/authorize"
DINGTALK_JSAPI = "https://g.alicdn.com/dingding/dingtalk-jsapi/3.0.25/dingtalk.open.js"
# 这个文件的摘要（子资源完整性）：CDN 上的文件被换掉就不执行——它和看板同源，能带着看板的 cookie 调接口。
# 升级版本时一起换：curl -s 地址 | openssl dgst -sha384 -binary | openssl base64 -A
DINGTALK_JSAPI_SRI = "sha384-5Q/QwpJN1l+R0DEnucpoNxjVfVcAwu5mxWyTLUy4AzDtPvRWquIyVuanXVa7buOs"
CORP_COOKIE = "collie_m_corp"  # 钉钉里上次免登用的 corpId（只影响这个手机自己）
_CORP = re.compile(r"^[A-Za-z0-9_-]{4,64}$")  # 钉钉 corpId；地址里的 $CORPID$ 没被替换（不在钉钉里打开）时不算


def _sim() -> bool:
    return get_settings().sim_mode


def _no_sim() -> None:
    if _sim():
        raise HTTPException(404, "演示模式：在 /m/login 选人登录")


def client_of(ua: str) -> str:
    """看 User-Agent 是在哪个平台的客户端里打开的；浏览器里是空串。"""
    u = (ua or "").lower()
    if "wxwork" in u:
        return "wecom"
    if "dingtalk" in u:
        return "dingtalk"
    if "lark" in u or "feishu" in u:
        return "feishu"
    return ""


def problem(platform: str) -> str:
    """这个平台的免登能不能用；能用返回空串，不能用说缺什么。"""
    s = get_settings()
    if platform == "feishu":
        if not (s.feishu_app_id and s.feishu_app_secret):
            return "没接飞书"
        if not s.public_base_url:
            return "没配对外访问地址 PUBLIC_BASE_URL（飞书授权后要跳回来）"
    elif platform == "dingtalk":
        if not channels.get("dingtalk").configured():
            return "没接钉钉"
    elif platform == "wecom":
        if not channels.get("wecom").app_configured():
            return "企业微信要配自建应用（WECOM_CORP_ID、WECOM_APP_SECRET）才能免登"
        if not s.public_base_url:
            return "没配对外访问地址 PUBLIC_BASE_URL（企业微信授权后要跳回来）"
    else:
        return "不认识的平台"
    return ""


# ---------- 页面 ----------

def _js(v) -> str:
    """放进 <script> 里的值：JSON，再把 < 转义（防 </script> 截断）。"""
    return json.dumps(v, ensure_ascii=False).replace("<", "\\u003c")


def _page(title: str, body: str, script: str = "", status: int = 200) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="referrer" content="same-origin"><title>{html.escape(title)} · {html.escape(get_settings().bot_name)}</title>
<link rel="stylesheet" href="/m/assets/m.css"></head>
<body><main class="center"><div class="login">{body}</div></main>{script}</body></html>""",
                        status_code=status, headers={"Cache-Control": "no-store"})


def _fail(msg: str, retry: str = "", status: int = 400) -> HTMLResponse:
    """登录出错时给人看的页面（在平台客户端里打开，JSON 报错看不懂）。"""
    again = f'<a class="btn primary" href="{html.escape(retry)}">重试</a>' if retry else ""
    return _page("登录失败", f'<h1>没登录上</h1><p class="err">{html.escape(msg)}</p>{again}', status=status)


def _q(nxt: str) -> str:
    return quote(nxt, safe="")


@router.get("/login", response_class=HTMLResponse)
async def login(request: Request, next_: str = Query("", alias="next"), out: int = 0,
                corp_id: str = Query("", alias="corpId")):
    nxt = safe_next(next_)
    if session(request) and not out:
        return RedirectResponse(nxt, status_code=302)
    if _sim():
        return _page("登录", await _sim_people(nxt))
    client = client_of(request.headers.get("user-agent", ""))
    if client and not out and not problem(client):
        corp = f"&corpId={_q(corp_id)}" if client == "dingtalk" and _CORP.match(corp_id) else ""
        return RedirectResponse(f"/m/login/{client}?next={_q(nxt)}{corp}", status_code=302)
    rows = []
    for p in channels.PLATFORMS:  # 没接的平台不提；正在用的这个客户端登不了时说清缺什么
        why, label = problem(p), channels.label_of(p)
        if not why and p in ("feishu", client):  # 飞书网页授权在浏览器里也能用（扫码或输账号）；退出后在客户端里重新登
            rows.append(f'<a class="btn primary" href="/m/login/{p}?next={_q(nxt)}">用{label}登录</a>')
        elif not why:
            rows.append(f'<p class="hint">{label}：从{label}的工作台里打开 {html.escape(get_settings().bot_name)}</p>')
        elif p == client:
            rows.append(f'<p class="err">{label}里还不能免登：{html.escape(why)}。请告诉管理员。</p>')
    body = "".join(rows) or '<p class="err">手机工作台还没配好登录方式，请告诉管理员。</p>'
    return _page("登录", f"<h1>手机工作台</h1>{body}")


async def _sim_people(nxt: str) -> str:
    """演示：每个人一行（几个平台的账号归成一个人），优先用飞书账号登录。"""
    groups: dict = {}
    for r in await db.fetchall("SELECT DISTINCT open_id, name FROM members WHERE name!='' ORDER BY name"):
        uid = r["open_id"]
        if uid in identity.SYSTEM:
            continue
        g = groups.setdefault(identity.person_id(uid) or uid, {"name": r["name"], "ids": []})
        if uid not in g["ids"]:
            g["ids"].append(uid)
    items = []
    for g in sorted(groups.values(), key=lambda x: x["name"]):
        uid = next((x for x in g["ids"] if channels.platform_of(x) == "feishu"), g["ids"][0])
        where = " · ".join(dict.fromkeys(channels.label_of(x) for x in g["ids"]))
        items.append(f'<a href="/m/dev-login?uid={_q(uid)}&amp;next={_q(nxt)}"><b>{html.escape(g["name"])}</b>'
                     f'<span>{html.escape(where)}</span></a>')
    return ("<h1>手机工作台</h1><p>演示模式：选一个人登录</p>"
            f'<nav class="people" aria-label="选人登录">{"".join(items) or "<p class=empty>演示里还没有人</p>"}</nav>')


@router.get("/dev-login")
async def dev_login(request: Request, uid: str = "", next_: str = Query("", alias="next")):
    if not _sim():
        raise HTTPException(404)
    row = await db.fetchone("SELECT name FROM members WHERE open_id=? AND name!='' LIMIT 1", (uid,))
    if not row or uid in identity.SYSTEM:
        raise HTTPException(404, "演示里没有这个人")
    return login_redirect(request, uid, row["name"], "sim", next_)


@router.get("/login/done")
async def login_done(request: Request, next_: str = Query("", alias="next")):
    """登录成功后先到这里看 cookie 存下没有：存下了回 next；没存下（客户端拦了 cookie，或者 https 的 cookie 走了 http）
    就停在这说清楚，免得 /m 又跳去登录、平台又免登回来，一直转圈。"""
    if session(request):
        return RedirectResponse(safe_next(next_), status_code=302)
    return _fail("登录成功了，但这个浏览器没存下登录状态（cookie 被拦了）。换手机自带的浏览器打开，"
                 "或者请管理员检查对外地址 PUBLIC_BASE_URL 和浏览器里打开的地址是不是同一个（含 https）。", status=409)


@router.post("/api/logout")
async def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/m")
    return resp


# ---------- 登录成功 ----------

async def _finish(request: Request, uid: str, name: str, via: str, nxt: str):
    """登记账号（新员工第一次来，统一身份里就有他了），发会话，跳回去。"""
    try:
        await identity.observe(uid, name)
    except Exception:  # noqa: BLE001  登记不上不挡登录
        log.exception("手机工作台登录时登记账号 %s 失败", uid)
    if not name:
        name = await identity.name_of_person(identity.person_id(uid))
    log.info("手机工作台：%s 用%s登录", uid, channels.label_of(via))
    return login_redirect(request, uid, name, via, nxt)


def _to_platform(request: Request, url_for, next_: str) -> RedirectResponse:
    """跳去平台授权：发一个 state（防别人拿他的授权码让你登成他），和登录后要回的地址一起存 cookie，10 分钟。
    url_for(state) 给出平台授权页的地址。"""
    state = secrets.token_hex(16)  # 企业微信的 state 只收 a-zA-Z0-9
    resp = RedirectResponse(url_for(state), status_code=302)
    resp.set_cookie(STATE_COOKIE, f"{state}.{_q(safe_next(next_))}", max_age=600, httponly=True, samesite="lax",
                    path="/m", secure=https(request))
    return resp


def _check_state(request: Request, state: str) -> str | None:
    """state 对得上就返回登录后要回的地址，对不上返回 None。"""
    want, _, nxt = (request.cookies.get(STATE_COOKIE) or "").partition(".")
    if not state or not want or not hmac.compare_digest(state.encode(), want.encode()):  # 带非 ASCII 的 str 会抛错
        return None
    return safe_next(unquote(nxt))


# ---------- 飞书：网页授权 ----------

@router.get("/login/feishu")
async def feishu_login(request: Request, next_: str = Query("", alias="next")):
    _no_sim()
    if why := problem("feishu"):
        return _fail(why, status=409)
    return _to_platform(request, lambda state: admin_auth.feishu_authorize_url(FEISHU_BACK, state), next_)


@router.get("/login/feishu/callback")
async def feishu_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    _no_sim()
    nxt = _check_state(request, state)
    if nxt is None:
        return _fail("登录状态对不上（隔太久或开了两个页面），重新登录一次", "/m/login/feishu")
    if not code:
        return _fail("飞书没给授权" + (f"（{error}）" if error else ""), f"/m/login/feishu?next={_q(nxt)}")
    try:
        info = await admin_auth.feishu_user(code, FEISHU_BACK)
    except HTTPException as e:
        return _fail(str(e.detail), f"/m/login/feishu?next={_q(nxt)}", status=e.status_code)
    return await _finish(request, info["open_id"], info.get("name") or "", "feishu", nxt)


# ---------- 企业微信：网页授权（自建应用） ----------

@router.get("/login/wecom")
async def wecom_login(request: Request, next_: str = Query("", alias="next")):
    _no_sim()
    if why := problem("wecom"):
        return _fail(why, status=409)
    s = get_settings()
    # 参数顺序按官方文档：appid、redirect_uri、response_type、scope、state，最后接 #wechat_redirect
    return _to_platform(request, lambda state: WECOM_OAUTH + "?" + urlencode({
        "appid": s.wecom_corp_id, "redirect_uri": s.public_base_url.rstrip("/") + WECOM_BACK,
        "response_type": "code", "scope": "snsapi_base", "state": state}) + "#wechat_redirect", next_)


async def wecom_account(ch, plain: str) -> str:
    """网页授权拿到的明文 userid -> 系统里的企业微信账号。机器人不是企业超级管理员建的，群里收到的是密文 userid，
    那就把登记过的企业微信账号换成明文比一比，对上的用原来那个（工单、角色都记在它名下）。"""
    uid = ch.wrap(plain)
    if await db.fetchone("SELECT 1 FROM identities WHERE user_id=?", (uid,)):
        return uid
    rows = await db.fetchall("SELECT user_id FROM identities WHERE platform='wecom' AND user_id!=? "
                             "ORDER BY created_at DESC LIMIT 5000", (uid,))
    ids = [r["user_id"] for r in rows]
    if ids:
        try:
            for k, v in (await ch.plain_userids(ids)).items():
                if v == plain:
                    return k
        except ChannelError as e:
            log.warning("企业微信密文 userid 换明文失败，按明文账号登录：%s", e)
    return uid


@router.get("/login/wecom/callback")
async def wecom_callback(request: Request, code: str = "", state: str = ""):
    _no_sim()
    nxt = _check_state(request, state)
    if nxt is None:
        return _fail("登录状态对不上（隔太久或开了两个页面），重新登录一次", "/m/login/wecom")
    if why := problem("wecom"):
        return _fail(why, status=409)
    retry = f"/m/login/wecom?next={_q(nxt)}"
    if not code:
        return _fail("企业微信没给授权", retry)
    ch = channels.get("wecom")
    try:  # 授权码只能用一次：发出去以后没拿到结果不重发
        d = await ch.qyapi("GET", "/cgi-bin/auth/getuserinfo", params={"code": code[:512]}, retry=False)
    except ChannelError as e:
        return _fail(f"企业微信登录失败：{e.msg or e}", retry, status=502 if e.code == -1 else 400)
    plain = d.get("userid") or d.get("UserId") or ""
    if not plain:  # 不是企业成员时只给 openid / external_userid
        return _fail("只有本企业的成员能用手机工作台", status=403)
    uid = await wecom_account(ch, plain)
    name = ""
    try:
        name = ((await ch.user_contacts([uid])).get(uid) or {}).get("name") or ""
    except ChannelError as e:
        log.warning("手机工作台登录时查企业微信名字失败：%s", e)
    return await _finish(request, uid, name, "wecom", nxt)


# ---------- 钉钉：H5 微应用免登 ----------

@router.get("/login/dingtalk", response_class=HTMLResponse)
async def dingtalk_login(request: Request, next_: str = Query("", alias="next"),
                         corp_id: str = Query("", alias="corpId")):
    _no_sim()
    if why := problem("dingtalk"):
        return _fail(why, status=409)
    from ..channels.dingtalk import CORP_KV
    # corpId：首页地址带的 → 这个手机上次带过的（会话过期后从 /m 回来重新登录时地址里没有）→ 机器人收消息时记下的
    remembered = request.cookies.get(CORP_COOKIE) or ""
    corp = next((c for c in (corp_id, remembered) if _CORP.match(c)), "") or (await db.kv_get(CORP_KV, "") or "")
    if not corp:
        return _fail("钉钉免登要知道企业的 corpId：请管理员把工作台里应用首页地址写成 …/m/login/dingtalk?corpId=$CORPID$",
                     status=409)
    nxt = safe_next(next_)
    script = f"""<script src="{DINGTALK_JSAPI}" integrity="{DINGTALK_JSAPI_SRI}" crossorigin="anonymous"></script>
<script>
const CORP = {_js(corp)}, NEXT = {_js(nxt)};
const msg = document.getElementById("msg"), retry = document.getElementById("retry");
function fail(t) {{ msg.textContent = t; msg.className = "err"; retry.hidden = false; }}
function authCode() {{
  return new Promise((ok, no) => {{
    if (typeof dd === "undefined") return no(new Error("钉钉的脚本没加载上，检查网络后重试"));
    if (dd.env && dd.env.platform === "notInDingTalk") return no(new Error("请从钉钉工作台里打开"));
    const got = r => {{ const c = r && (r.code || r.authCode); c ? ok(c) : no(new Error("钉钉没给免登码")); }};
    const args = {{corpId: CORP, success: got, fail: no, onSuccess: got, onFail: no}};
    setTimeout(() => no(new Error("钉钉一直没响应，请从钉钉工作台里打开")), 15000);
    if (dd.error) dd.error(no);
    dd.ready(() => {{
      const fn = dd.getAuthCode || (dd.runtime && dd.runtime.permission && dd.runtime.permission.requestAuthCode);
      if (!fn) return no(new Error("这个版本的钉钉不支持免登，请升级钉钉"));
      try {{ const p = fn(args); if (p && p.then) p.then(got, no); }} catch (e) {{ no(e); }}
    }});
  }});
}}
authCode()
  .then(code => fetch("/m/api/login/dingtalk", {{method: "POST", headers: {{"Content-Type": "application/json"}},
                                                 body: JSON.stringify({{code}})}}))
  .then(async r => {{
    if (!r.ok) throw new Error((await r.json().catch(() => ({{}}))).detail || "登录失败（" + r.status + "）");
    location.replace("/m/login/done?next=" + encodeURIComponent(NEXT));
  }})
  .catch(e => fail((e && (e.message || e.errorMessage)) || "钉钉免登失败"));
retry.addEventListener("click", () => location.reload());
</script>"""
    body = ('<h1>手机工作台</h1><p id="msg" role="status">正在用钉钉登录…</p>'
            '<button id="retry" class="btn primary" type="button" hidden>重试</button>')
    resp = _page("登录", body, script)
    if _CORP.match(corp_id) and corp_id != remembered:
        resp.set_cookie(CORP_COOKIE, corp_id, max_age=365 * 86400, httponly=True, samesite="lax", path="/m",
                        secure=https(request))
    return resp


class DingCode(BaseModel):
    code: str


@router.post("/api/login/dingtalk")
async def dingtalk_code(body: DingCode, request: Request):
    _no_sim()
    if why := problem("dingtalk"):
        raise HTTPException(409, why)
    ch = channels.get("dingtalk")
    try:  # 免登码只能用一次（5 分钟内有效）：发出去以后没拿到结果不重发
        d = await ch.oapi("/topapi/v2/user/getuserinfo", {"code": body.code[:512]}, retry=False)
    except ChannelError as e:
        raise HTTPException(502 if e.code == -1 else 400, f"钉钉免登失败：{e.msg or e}") from e
    r = d.get("result") or {}
    if not r.get("userid"):
        raise HTTPException(403, "钉钉没给出 userid：只有本企业的成员能用手机工作台")
    uid, name = ch.wrap(r["userid"]), r.get("name") or ""
    try:
        await identity.observe(uid, name)
    except Exception:  # noqa: BLE001
        log.exception("手机工作台登录时登记账号 %s 失败", uid)
    log.info("手机工作台：%s 用钉钉登录", uid)
    resp = JSONResponse({"ok": True})
    set_session(resp, request, uid, name or await identity.name_of_person(identity.person_id(uid)), "dingtalk")
    return resp
