"""飞书开放平台的 REST 调用（异步、只写用到的接口）。收消息和卡片回调走 SDK 的长连接，见 events.py。"""

import json
import logging
import time

import httpx

from .config import get_settings

log = logging.getLogger(__name__)

_client: httpx.AsyncClient | None = None
_token: dict = {"value": "", "expires": 0.0}
TOKEN_ERRORS = {99991661, 99991663, 99991664, 99991665, 99991668}


# 拿 tenant_access_token 时的常见错误码（通用错误码页，没在真实飞书里逐个试过）
TOKEN_HINTS = {10015: "App Secret 不对", 20002: "App ID 和 App Secret 不是同一个应用的", 50003: "App ID 不对"}


class FeishuError(Exception):
    def __init__(self, code: int, msg: str, path: str = ""):
        super().__init__(f"飞书接口 {path} 出错 {code}: {msg}")
        self.code = code
        self.msg = msg


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=get_settings().feishu_domain.rstrip("/"),
                                    timeout=httpx.Timeout(20.0, connect=10.0))
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def token(force: bool = False) -> str:
    if not force and _token["value"] and _token["expires"] > time.time() + 120:
        return _token["value"]
    s = get_settings()
    try:
        r = await client().post("/open-apis/auth/v3/tenant_access_token/internal",
                                json={"app_id": s.feishu_app_id, "app_secret": s.feishu_app_secret})
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise FeishuError(-1, f"{e.__class__.__name__}: {e}", "tenant_access_token") from e
    if data.get("code") != 0:
        raise FeishuError(data.get("code", -1), data.get("msg", ""), "tenant_access_token")
    _token["value"] = data["tenant_access_token"]
    _token["expires"] = time.time() + int(data.get("expire", 7200))
    return _token["value"]


async def call(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    for attempt in range(2):
        t = await token(force=attempt > 0)
        try:
            r = await client().request(method, path, params=params, json=body,
                                       headers={"Authorization": f"Bearer {t}"})
        except httpx.HTTPError as e:  # 连不上、超时：统一成 FeishuError，调用方只需要接这一种
            raise FeishuError(-1, f"{e.__class__.__name__}: {e}", path) from e
        try:
            data = r.json()
        except ValueError:
            raise FeishuError(r.status_code, r.text[:300], path)
        code = data.get("code", 0)
        if code in TOKEN_ERRORS and attempt == 0:
            continue
        if code != 0:
            raise FeishuError(code, data.get("msg", ""), path)
        return data.get("data") or {}
    raise FeishuError(-1, "token 刷新后仍失败", path)


# ---------- 机器人自己 ----------

async def bot_info() -> dict:
    t = await token()
    try:
        r = await client().get("/open-apis/bot/v3/info", headers={"Authorization": f"Bearer {t}"})
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise FeishuError(-1, f"{e.__class__.__name__}: {e}", "bot/v3/info") from e
    if data.get("code") != 0:
        raise FeishuError(data.get("code", -1), data.get("msg", ""), "bot/v3/info")
    return data.get("bot") or {}


# ---------- 消息 ----------

def at(open_id: str) -> str:
    """文本消息里的 @。"""
    return f'<at user_id="{open_id}"></at>' if open_id else ""


def card_at(open_id: str) -> str:
    """卡片 lark_md 里的 @。"""
    return f"<at id={open_id}></at>" if open_id else "未定"


async def send_text(chat_id: str, text: str) -> str:
    d = await call("POST", "/open-apis/im/v1/messages", {"receive_id_type": "chat_id"},
                   {"receive_id": chat_id, "msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)})
    return d.get("message_id", "")


async def reply_text(message_id: str, text: str) -> str:
    d = await call("POST", f"/open-apis/im/v1/messages/{message_id}/reply", None,
                   {"msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)})
    return d.get("message_id", "")


async def send_card(chat_id: str, card: dict) -> str:
    d = await call("POST", "/open-apis/im/v1/messages", {"receive_id_type": "chat_id"},
                   {"receive_id": chat_id, "msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False)})
    return d.get("message_id", "")


async def reply_card(message_id: str, card: dict) -> str:
    d = await call("POST", f"/open-apis/im/v1/messages/{message_id}/reply", None,
                   {"msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False)})
    return d.get("message_id", "")


async def send_text_to_user(open_id: str, text: str) -> str:
    """私信（用户要在应用的可用范围里）。"""
    d = await call("POST", "/open-apis/im/v1/messages", {"receive_id_type": "open_id"},
                   {"receive_id": open_id, "msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)})
    return d.get("message_id", "")


async def send_card_to_user(open_id: str, card: dict) -> str:
    d = await call("POST", "/open-apis/im/v1/messages", {"receive_id_type": "open_id"},
                   {"receive_id": open_id, "msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False)})
    return d.get("message_id", "")


async def patch_card(message_id: str, card: dict) -> None:
    """更新机器人发出的卡片（卡片 config 里要有 update_multi=true，所有人看到的都会变）。"""
    await call("PATCH", f"/open-apis/im/v1/messages/{message_id}", None,
               {"content": json.dumps(card, ensure_ascii=False)})


async def download_resource(message_id: str, file_key: str, kind: str = "image",
                            max_bytes: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
    """下载消息里的图片或文件，返回（内容, MIME）。太大或出错返回 (b"", "")。"""
    try:
        t = await token()
    except FeishuError as e:
        log.warning("下载 %s 前取 token 失败：%s", file_key, e)
        return b"", ""
    try:
        async with client().stream("GET", f"/open-apis/im/v1/messages/{message_id}/resources/{file_key}",
                                   params={"type": kind}, headers={"Authorization": f"Bearer {t}"}) as r:
            mime = r.headers.get("content-type", "").split(";")[0]
            if r.status_code != 200 or mime.startswith("application/json"):
                log.warning("下载 %s 失败：HTTP %s %s", file_key, r.status_code, (await r.aread())[:200])
                return b"", ""
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    log.info("图片超过 %s 字节，不看", max_bytes)
                    return b"", ""
            return bytes(buf), mime or "image/jpeg"
    except httpx.HTTPError as e:
        log.warning("下载 %s 出错：%s", file_key, e)
        return b"", ""


# ---------- 妙记 ----------

async def minute_artifacts(minute_token: str) -> dict:
    """妙记的 AI 产物：summary、minute_todos、minute_chapters、keywords。"""
    return await call("GET", f"/open-apis/minutes/v1/minutes/{minute_token}/artifacts")


async def minute_transcript(minute_token: str) -> str:
    """妙记逐字稿（纯文本，带说话人和时间）。成功时接口直接返回文件内容，出错时返回 JSON。"""
    t = await token()
    try:
        r = await client().get(f"/open-apis/minutes/v1/minutes/{minute_token}/transcript",
                               params={"need_speaker": "true", "need_timestamp": "true", "file_format": "txt"},
                               headers={"Authorization": f"Bearer {t}"})
        if r.headers.get("content-type", "").startswith("application/json"):
            data = r.json()
            raise FeishuError(data.get("code", -1), data.get("msg", ""), "minutes transcript")
    except (httpx.HTTPError, ValueError) as e:
        raise FeishuError(-1, f"{e.__class__.__name__}: {e}", "minutes transcript") from e
    if r.status_code != 200:
        raise FeishuError(r.status_code, r.text[:200], "minutes transcript")
    return r.content.decode("utf-8", "replace")


async def minute_info(minute_token: str) -> dict:
    d = await call("GET", f"/open-apis/minutes/v1/minutes/{minute_token}", {"user_id_type": "open_id"})
    return d.get("minute") or {}


# ---------- 日历（会议待办写进责任人的日程） ----------
# 接口按官方 SDK（lark_oapi.api.calendar.v4）和官方文档核对过路径和字段，没在真实飞书里试过。
# 用应用身份在机器人自己的主日历上建日程，再把责任人加成参与人，日程就出现在他的日历里。

_calendar: dict[str, str] = {}


async def calendar_primary() -> str:
    """机器人自己的主日历 id（POST calendars/primary，要 calendar:calendar:read 或 calendar:calendar:readonly）。"""
    if not _calendar.get("id"):
        d = await call("POST", "/open-apis/calendar/v4/calendars/primary", {"user_id_type": "open_id"})
        cals = d.get("calendars") or []
        cid = ((cals[0] if cals else {}).get("calendar") or {}).get("calendar_id") or ""
        if not cid:
            raise FeishuError(-1, "没拿到机器人的主日历", "calendar primary")
        _calendar["id"] = cid
    return _calendar["id"]


async def calendar_create_event(calendar_id: str, summary: str, description: str, start: int, end: int,
                                idempotency_key: str = "") -> str:
    """建日程，返回 event_id。start、end 是秒级时间戳；idempotency_key 32–128 位，同一个键重复调用只建一次。
    要 calendar:calendar 或 calendar:calendar.event:create。"""
    tz = get_settings().tz_name
    body = {"summary": summary[:200], "description": description[:2000],
            "start_time": {"timestamp": str(int(start)), "timezone": tz},
            "end_time": {"timestamp": str(int(end)), "timezone": tz}}
    params = {"user_id_type": "open_id", **({"idempotency_key": idempotency_key} if idempotency_key else {})}
    d = await call("POST", f"/open-apis/calendar/v4/calendars/{calendar_id}/events", params, body)
    return (d.get("event") or {}).get("event_id") or ""


async def calendar_add_attendees(calendar_id: str, event_id: str, open_ids: list[str], notify: bool = True) -> None:
    """把人加成日程参与人（要 calendar:calendar 或 calendar:calendar.event:update；人要在本企业里）。"""
    await call("POST", f"/open-apis/calendar/v4/calendars/{calendar_id}/events/{event_id}/attendees",
               {"user_id_type": "open_id"},
               {"attendees": [{"type": "user", "user_id": x} for x in open_ids], "need_notification": notify})


# ---------- 云文档 ----------

async def docx_raw(document_id: str) -> str:
    d = await call("GET", f"/open-apis/docx/v1/documents/{document_id}/raw_content")
    return d.get("content") or ""


async def docx_meta(document_id: str) -> dict:
    d = await call("GET", f"/open-apis/docx/v1/documents/{document_id}")
    return d.get("document") or {}


async def wiki_node(token: str) -> dict:
    """知识库链接里的 token 换成实际文档：{obj_token, obj_type, title}。"""
    d = await call("GET", "/open-apis/wiki/v2/spaces/get_node", {"token": token})
    return d.get("node") or {}


# ---------- 群 ----------

async def chat_info(chat_id: str) -> dict:
    return await call("GET", f"/open-apis/im/v1/chats/{chat_id}", {"user_id_type": "open_id"})


async def chat_members(chat_id: str) -> list[dict]:
    items: list[dict] = []
    page = ""
    for _ in range(50):
        params = {"member_id_type": "open_id", "page_size": 100}
        if page:
            params["page_token"] = page
        d = await call("GET", f"/open-apis/im/v1/chats/{chat_id}/members", params)
        items.extend(d.get("items") or [])
        if not d.get("has_more"):
            break
        page = d.get("page_token", "")
    return items


async def create_chat(name: str, user_ids: list[str], description: str = "", uuid: str = "") -> dict:
    """机器人建群（抢修群）。不指定群主，飞书默认建群的机器人当群主；user_ids 一次最多 50 人，要在应用的可用范围里。
    uuid 用来去重：同一个 uuid 10 小时内只建成一次。返回群信息，里面有 chat_id。
    权限：im:chat 或 im:chat:create（官方文档「创建群」）。建群接口没有「新成员能看历史消息」的字段，按飞书默认。"""
    params = {"user_id_type": "open_id"}
    if uuid:
        params["uuid"] = uuid[:50]
    return await call("POST", "/open-apis/im/v1/chats", params,
                      {"name": name, "description": description, "user_id_list": user_ids[:50],
                       "chat_mode": "group", "chat_type": "private"})


async def rename_chat(chat_id: str, name: str) -> None:
    """改群名。群主、群管理员能改；权限 im:chat 或 im:chat:update（官方文档「更新群信息」）。"""
    await call("PUT", f"/open-apis/im/v1/chats/{chat_id}", {"user_id_type": "open_id"}, {"name": name})


async def add_chat_members(chat_id: str, user_ids: list[str]) -> dict:
    """把人拉进群（机器人要在群里），一次最多 50 人。succeed_type=1：能拉的照拉，拉不了的跳过并列在返回里——
    invalid_id_list（不在应用可用范围、已离职等）、not_existed_id_list（编号不对）、
    pending_approval_id_list（群开了入群审批，等群主或管理员同意）。
    群设了「仅群主和管理员可添加群成员」时报 232017（应用自己建的群开了 im:chat:operate_as_owner 能拉）；
    同一个群并发调会报 232019，调用方要串行。权限 im:chat 或 im:chat.members:write_only（官方文档「将用户或机器人拉入群聊」）。"""
    return await call("POST", f"/open-apis/im/v1/chats/{chat_id}/members",
                      {"member_id_type": "open_id", "succeed_type": 1}, {"id_list": user_ids[:50]})


# ---------- 多维表 ----------

async def bitable_create_app(name: str) -> dict:
    d = await call("POST", "/open-apis/bitable/v1/apps", None, {"name": name})
    return d.get("app") or {}


async def bitable_list_tables(app_token: str) -> list[dict]:
    d = await call("GET", f"/open-apis/bitable/v1/apps/{app_token}/tables", {"page_size": 100})
    return d.get("items") or []


async def bitable_create_table(app_token: str, name: str, fields: list[dict]) -> str:
    d = await call("POST", f"/open-apis/bitable/v1/apps/{app_token}/tables", None,
                   {"table": {"name": name, "default_view_name": "全部", "fields": fields}})
    return d.get("table_id", "")


async def bitable_delete_table(app_token: str, table_id: str) -> None:
    await call("DELETE", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}")


async def bitable_create_record(app_token: str, table_id: str, fields: dict) -> str:
    d = await call("POST", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                   {"user_id_type": "open_id"}, {"fields": fields})
    return (d.get("record") or {}).get("record_id", "")


async def bitable_update_record(app_token: str, table_id: str, record_id: str, fields: dict) -> None:
    """只改传进去的列；某列传 None 会清空那一格。"""
    await call("PUT", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}",
               {"user_id_type": "open_id"}, {"fields": fields})


async def bitable_search_records(app_token: str, table_id: str, field_names: list[str],
                                 page_token: str = "") -> tuple[list[dict], bool, str]:
    """读一页记录（每页最多 500 行），带上最后修改人和时间。返回（记录, 还有没有, 下一页 token）。
    文本列读回来是分段列表 [{"text": "...", "type": "text"}]，日期是毫秒时间戳，单选是选项文字。"""
    params = {"page_size": 500, "user_id_type": "open_id"}
    if page_token:
        params["page_token"] = page_token
    d = await call("POST", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/search", params,
                   {"field_names": field_names, "automatic_fields": True})
    return d.get("items") or [], bool(d.get("has_more")), d.get("page_token") or ""


async def bitable_list_fields(app_token: str, table_id: str) -> list[dict]:
    items: list[dict] = []
    page = ""
    for _ in range(10):
        params = {"page_size": 100}
        if page:
            params["page_token"] = page
        d = await call("GET", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields", params)
        items.extend(d.get("items") or [])
        if not d.get("has_more"):
            break
        page = d.get("page_token", "")
    return items


async def bitable_create_field(app_token: str, table_id: str, field: dict) -> None:
    await call("POST", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields", None, field)


async def grant(token_: str, doc_type: str, open_id: str, perm: str) -> None:
    """给某人开云文档权限（perm: view / edit / full_access）。"""
    await call("POST", f"/open-apis/drive/v1/permissions/{token_}/members",
               {"type": doc_type, "need_notification": "false"},
               {"member_type": "openid", "member_id": open_id, "perm": perm})
