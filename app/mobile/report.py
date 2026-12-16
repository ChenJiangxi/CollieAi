"""手机工作台 · 报问题。

GET  /m/api/report/chats               能往哪些群报：他在的、上线了的群（抢修群、私聊、没接上的平台的群除外）
GET  /m/api/report/people?chat=        交给谁（选填）：那个群的成员
GET  /m/api/report/devices?chat=&q=    设备：从设备档案里按标准名和别名找；没输入时这个群最近报过的设备排前面
POST /m/api/report                     {chat, title, detail, equipment, priority, assignee, photos}：建单，卡片发到那个群

和在群里 @Collie 说「建个单」一样（assistant 的 create_ticket）：直接建成处理中，他是提出人，卡片发到群里，
派了人就在群里 @ 他；找参考、复发提醒、自动拉抢修群照常在后台跑（找参考要挑相关的，没配模型时卡片上没有参考）。
设备写进库前由 tickets.create 统一成标准名，档案里没有的写法自动建档。
照片：手机上先缩到长边不超过 1600 像素、存成 JPEG 再传（data URL），服务端认文件头，存在库里（ticket_photos）；
群里的卡片只写「照片 N 张」和打开工作台这张单的链接，不往群里发图（各平台传图片的接口没接）。
外部群（有企业外的人）里只列这个群的单上出现过的设备，不把全厂的设备档案给企业外的人看。
"""

import asyncio
import base64
import binascii
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError

from .. import channels, db, entities, identity, people, tickets, warroom
from .. import timeutil as tu
from ..expertise import norm
from . import current, todo

router = APIRouter(prefix="/m")

MAX_PHOTOS = 4
PHOTO_BYTES = 3 * 1024 * 1024  # 一张照片最多多大（手机上缩过的一般几百 KB）
BODY_BYTES = MAX_PHOTOS * (PHOTO_BYTES * 4 // 3 + 64) + 64 * 1024  # 整个请求最多多大（base64 比原文大三分之一）
DEVICES = 30  # 设备一次最多列几个
HOURLY_PHOTOS = 40  # 一个人一小时最多传几张照片（照片存在库里，挡住脚本反复提交把盘写满）
_reading = asyncio.Semaphore(2)  # 同时最多解析两个带照片的请求：一个请求解析时要占几十 MB 内存
_DATA_URL = re.compile(r"data:image/(?:jpeg|png|webp);base64")


def _sniff(raw: bytes) -> str:
    """按文件头认图片格式，不信前端说的。"""
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


async def _chats(uid: str) -> list[dict]:
    """他能往哪些群报：他（任一平台的账号）在的群，上线了的，不是抢修群、私聊，那个平台接着的。"""
    ids = identity.aliases(uid)
    mine = [r["chat_id"] for r in await db.fetchall(
        f"SELECT DISTINCT chat_id FROM members WHERE left_at=0 AND open_id IN ({todo._marks(ids)})", ids)]
    if not mine:
        return []
    on = {ch.platform for ch in channels.enabled()}
    rows = await db.fetchall(f"SELECT chat_id, name, settings, external FROM chats WHERE chat_id IN ({todo._marks(mine)}) "
                             "ORDER BY name", mine)
    return [r for r in rows if r["name"] and ":dm:" not in r["chat_id"] and people.is_active(r)
            and not warroom.is_war_room(r) and channels.platform_of(r["chat_id"]) in on]


async def _chat(uid: str, chat_id: str) -> dict:
    c = next((r for r in await _chats(uid) if r["chat_id"] == chat_id), None) if chat_id else None
    if not c:
        raise HTTPException(404, "你不在这个群里，或者这个群没上线")
    return c


@router.get("/api/report/chats")
async def chats(request: Request) -> dict:
    user = await current(request)
    return {"chats": [{"id": c["chat_id"], "name": c["name"], "platform": channels.label_of(c["chat_id"]),
                       "external": bool(c.get("external"))} for c in await _chats(user["uid"])],
            "platforms": len({ch.platform for ch in channels.enabled()}), "max_photos": MAX_PHOTOS}


@router.get("/api/report/people")
async def chat_people(request: Request, chat: str = "") -> dict:
    user = await current(request)
    c = await _chat(user["uid"], chat)
    return {"people": [{"id": r["open_id"], "name": r["name"], "me": identity.same(r["open_id"], user["uid"])}
                       for r in await people.members(c["chat_id"])
                       if r["name"] and r["open_id"] not in identity.SYSTEM]}


@router.get("/api/report/devices")
async def devices(request: Request, chat: str = "", q: str = "") -> dict:
    user = await current(request)
    c = await _chat(user["uid"], chat)
    recent = [r["equipment"] for r in await db.fetchall(
        "SELECT equipment, MAX(created_at) AS latest FROM tickets WHERE chat_id=? AND equipment!='' "
        "GROUP BY equipment ORDER BY latest DESC LIMIT 200", (c["chat_id"],))]
    pos: dict[str, int] = {}
    for i, name in enumerate(recent):  # 单子上的写法可能是别名（旧单、没统一过的）：按去掉空格符号后的写法对
        pos.setdefault(norm(name), i)

    def names_of(e: dict) -> list[str]:
        return [e["name"], *(str(x) for x in db.json_list(e.get("aliases")))]

    def rank(e: dict) -> int:
        return min((pos[norm(n)] for n in names_of(e) if norm(n) in pos), default=len(recent))

    rows = await entities.all_of("设备")
    if c.get("external"):
        rows = [e for e in rows if rank(e) < len(recent)]
    rows.sort(key=rank)  # 这个群最近报过的在前，其余按名字（all_of 已排好，sort 是稳定的）
    key = norm(todo._clean(q, 60))
    out = []
    for e in rows:
        names = names_of(e)
        if key and not any(key in norm(n) for n in names):
            continue
        out.append({"name": e["name"], "aliases": names[1:4]})
        if len(out) >= DEVICES:
            break
    return {"devices": out}


class Report(BaseModel):
    chat: str
    title: str
    detail: str = ""
    equipment: str = ""
    priority: str = "中"
    assignee: str = ""  # 这个群里成员的账号；空是先不定（卡片上会推荐处理过同类问题的人）
    photos: list[str] = []  # data:image/jpeg;base64,…


def _photo(data_url: str) -> tuple[str, str, int]:
    head, _, b64 = data_url.partition(",")
    if not _DATA_URL.fullmatch(head):
        raise HTTPException(400, "照片格式不对：只收 JPEG、PNG、WebP")
    try:
        raw = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "照片传坏了，请重新选一张")
    if len(raw) > PHOTO_BYTES:
        raise HTTPException(413, "照片太大了，请重新拍一张")
    mime = _sniff(raw)
    if not mime:
        raise HTTPException(400, "照片格式不对：只收 JPEG、PNG、WebP")
    return mime, base64.b64encode(raw).decode("ascii"), len(raw)


async def _body(request: Request) -> bytes:
    """边读边数，超过 BODY_BYTES 就停（不先把整个请求读进内存再判断）。"""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > BODY_BYTES:
        raise HTTPException(413, "照片太大了：少传几张，或者重新拍")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > BODY_BYTES:
            raise HTTPException(413, "照片太大了：少传几张，或者重新拍")
    return buf  # 不再复制成 bytes：model_validate_json 收 bytearray


@router.post("/api/report")
async def report(request: Request) -> dict:
    user = await current(request)
    uid = user["uid"]
    async with _reading:
        try:
            body = Report.model_validate_json(await _body(request))
        except ValidationError:
            raise HTTPException(400, "表单内容不对，请刷新页面再试")
        photos = [_photo(x) for x in body.photos[:MAX_PHOTOS + 1]]
    c = await _chat(uid, body.chat)
    title = todo._clean(body.title, 40)
    if not title:
        return {"ok": False, "msg": "写一句是什么问题"}
    if len(body.photos) > MAX_PHOTOS:
        return {"ok": False, "msg": f"照片最多 {MAX_PHOTOS} 张"}
    if photos:
        ids = identity.aliases(uid)
        n = (await db.fetchone(f"SELECT COUNT(*) AS n FROM ticket_photos WHERE created_by IN ({todo._marks(ids)}) "
                               "AND created_at>?", [*ids, tu.now() - 3600]) or {}).get("n", 0)
        if n + len(photos) > HOURLY_PHOTOS:
            return {"ok": False, "msg": f"一小时里传的照片太多了（最多 {HOURLY_PHOTOS} 张），这次先不带照片报，或者过一会儿再传"}
    if body.assignee and not any(r["open_id"] == body.assignee for r in await people.members(c["chat_id"])):
        return {"ok": False, "msg": "只能交给这个群里的人"}
    actor = identity.local_id(uid, c["chat_id"])
    t = await tickets.create(
        c["chat_id"], title=title, detail=str(body.detail or "").strip()[:1000],
        priority=body.priority if body.priority in ("高", "中", "低") else "中",
        equipment=todo._clean(body.equipment, 60), assignee=body.assignee, reporter=actor, status="open",
        source="mobile", actor=actor, photos=photos)
    msg = f"已建单 #{t['id']}，卡片发到「{c['name']}」了"
    if not t.get("card_message_id"):
        msg = f"已建单 #{t['id']}，卡片这会儿没发出去，会自动补发到「{c['name']}」"
    if t.get("pulled"):
        msg += f"；{t['pulled']}"
    return {"ok": True, "id": t["id"], "msg": msg}
