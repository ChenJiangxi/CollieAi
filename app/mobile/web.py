"""手机工作台的页面和接口（登录见 auth.py）。

GET  /m                 页面（没登录跳 /m/login，登录后回来）；页面内用 #/… 切换各个视图
GET  /m/assets/{name}   样式
GET  /m/api/me          我是谁：名字、这次用哪个平台登录、各平台账号（统一身份）
待办、我提的和每张单上的操作在 todo.py；工单详情、标准做法逐条勾、照片在 detail.py；报问题在 report.py；知识速查在 kb.py；设备档案（扫设备上的二维码打开）在 equipment.py。

接口没登录回 401（页面收到就去 /m/login）；改动请求（POST）走 webhook 的 _csrf：Origin 必须是本站。
"""

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from .. import channels, identity
from ..config import get_settings
from . import current, login_url, session

router = APIRouter(prefix="/m")
STATIC = Path(__file__).parent / "static"
PAGE = STATIC / "m.html"
ASSETS = {"m.css": "text/css; charset=utf-8"}


@router.get("", response_class=HTMLResponse)
async def page(request: Request):
    if not session(request):
        return RedirectResponse(login_url(request), status_code=302)
    return HTMLResponse(PAGE.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@router.get("/assets/{name}")
async def asset(name: str):
    if name not in ASSETS:
        raise HTTPException(404)
    return FileResponse(STATIC / name, media_type=ASSETS[name])


@router.get("/api/me")
async def me(request: Request) -> dict:
    user = await current(request)
    uid = user["uid"]
    s = get_settings()
    name = user.get("name") or await identity.name_of_person(identity.person_id(uid))
    accounts = [{"platform": a["platform"], "label": a["label"], "name": a["name"], "current": a["user_id"] == uid}
                for a in await identity.accounts(uid)]
    return {"name": name, "platform": channels.platform_of(uid), "label": channels.label_of(uid),
            "accounts": accounts, "platforms": [ch.platform for ch in channels.enabled()], "bot": s.bot_name,
            "sim": s.sim_mode}
