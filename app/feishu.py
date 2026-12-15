"""飞书开放平台的 REST 调用（异步、只写用到的接口）。收消息和卡片回调走 SDK 的长连接，见 events.py。"""

import asyncio
import copy
import json
import logging
import re
import time
import uuid
from urllib.parse import quote

import httpx

from . import net, ops
from .channels import card as card_model
from .channels.base import ChannelError
from .channels.voice import OWN_APPS, VOICES, Voice, current_voice
from .config import get_settings

log = logging.getLogger(__name__)

_client: httpx.AsyncClient | None = None
_tokens: dict[str, dict] = {}  # app_id -> {value, expires}；主机器人和各岗位助手自己的应用各一份
TOKEN_ERRORS = {99991661, 99991663, 99991664, 99991665, 99991668}


# 拿 tenant_access_token 时的常见错误码（通用错误码页，没在真实飞书里逐个试过）
TOKEN_HINTS = {10015: "App Secret 不对", 20002: "App ID 和 App Secret 不是同一个应用的", 50003: "App ID 不对"}


class FeishuError(ChannelError):
    """飞书接口出错。是 channels.ChannelError 的子类：业务代码接 ChannelError 就行。"""

    def __init__(self, code: int, msg: str, path: str = ""):
        super().__init__(code, msg, path, "feishu")


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = net.client(base_url=get_settings().feishu_domain.rstrip("/"))
    return _client


def _health(app: "Voice | None", good: bool, why: str = "") -> None:
    """主机器人的接口通不通，报给 ops（连着出错久了私信管理员）；岗位助手自己的应用不算。"""
    if app and app.app_id:
        return
    if good:
        ops.ok("feishu")
    else:
        ops.failed("feishu", why)


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def token(force: bool = False, app: "Voice | None" = None) -> str:
    """tenant_access_token。app 是岗位助手自己的飞书应用（见下面「发言身份」），不传就是主机器人。"""
    s = get_settings()
    app_id, secret = (app.app_id, app.app_secret) if app and app.app_id else (s.feishu_app_id, s.feishu_app_secret)
    cached = _tokens.get(app_id) or {}
    if not force and cached.get("value") and cached.get("expires", 0) > time.time() + 120:
        return cached["value"]
    try:
        r = await net.request(client(), "POST", "/open-apis/auth/v3/tenant_access_token/internal", retry=True,
                              json={"app_id": app_id, "app_secret": secret})
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        _health(app, False, f"拿 token 时 {e.__class__.__name__}: {e}")
        raise FeishuError(-1, f"{e.__class__.__name__}: {e}", "tenant_access_token") from e
    if data.get("code") != 0:
        _health(app, False, f"拿 token 出错 {data.get('code')} {data.get('msg', '')}")
        raise FeishuError(data.get("code", -1), data.get("msg", ""), "tenant_access_token")
    _tokens[app_id] = {"value": data["tenant_access_token"], "expires": time.time() + int(data.get("expire", 7200))}
    return _tokens[app_id]["value"]


async def call(method: str, path: str, params: dict | None = None, body: dict | None = None,
               app: "Voice | None" = None, retry: bool | None = None) -> dict:
    """retry：发出去以后没拿到结果时能不能重发（见 net.request；不传时只有 GET 重发）。被限流的一律等一下重发。"""
    refreshed = limited = 0
    while True:
        t = await token(force=refreshed == 1, app=app)
        refreshed = 2 if refreshed else 0  # 1：这次要换新 token；2：换过了，限流重试时不再换
        try:
            r = await net.request(client(), method, path, retry=retry, params=params, json=body,
                                  headers={"Authorization": f"Bearer {t}"})
        except httpx.HTTPError as e:  # 连不上、超时：统一成 FeishuError，调用方只需要接这一种
            _health(app, False, f"{e.__class__.__name__}: {e}")
            raise FeishuError(-1, f"{e.__class__.__name__}: {e}", path) from e
        try:
            data = r.json()
        except ValueError:
            _health(app, r.status_code < 500, f"HTTP {r.status_code}")
            raise FeishuError(r.status_code, r.text[:300], path)
        code = data.get("code", 0)
        if code in TOKEN_ERRORS and not refreshed:
            refreshed = 1
            continue
        if code in net.RATE_LIMITED["feishu"] and limited < get_settings().http_retries:
            await asyncio.sleep(net.backoff(limited))
            limited += 1
            continue
        _health(app, code not in TOKEN_ERRORS, f"token 刷新后仍失败 {code} {data.get('msg', '')}")
        if code != 0:
            raise FeishuError(code, data.get("msg", ""), path)
        return data.get("data") or {}


# ---------- 机器人自己 ----------

async def bot_info(app: "Voice | None" = None) -> dict:
    """机器人信息（open_id、app_name、activate_status）；app 是岗位助手自己的应用。"""
    t = await token(app=app)
    try:
        r = await net.request(client(), "GET", "/open-apis/bot/v3/info", headers={"Authorization": f"Bearer {t}"})
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise FeishuError(-1, f"{e.__class__.__name__}: {e}", "bot/v3/info") from e
    if data.get("code") != 0:
        raise FeishuError(data.get("code", -1), data.get("msg", ""), "bot/v3/info")
    return data.get("bot") or {}


# ---------- 发言身份（岗位助手，见 agents.py） ----------
# 工单归给某个岗位助手时，关于这张单的话由它来说：agents.speaking(t) 设好 SPEAKER，下面的发消息函数照它发——
# 助手配了自己的飞书应用，就用它自己的机器人发（文字和卡片里 @ 的人换成 user_id，同一企业里各应用通用）；
# 没配、或者它的机器人不在这个群、发失败了，就用主机器人发，卡片标题前加「质量助手 · 」，文字前加「【质量助手】」。
# 卡片只能由发它的机器人更新，所以用助手自己的应用发出的消息记在 agent_messages 表里，patch_card 照着找回同一个应用。
# 私信一律由主机器人发（岗位助手的应用不一定把所有人都加进了可用范围）。
# Voice、VOICES、OWN_APPS、current_voice 定义在 channels/voice.py（各渠道共用），这里照旧能用。

_AT_TEXT = re.compile(r'<at user_id="([^"]+)">')
_AT_CARD = re.compile(r"<at id=([^>\s]+)>")


def _json(card) -> dict:
    """卡片可以是飞书卡片 JSON，也可以是中间结构 channels.card.Card（渲染成飞书卡片 JSON）。"""
    return card_model.to_feishu(card) if isinstance(card, card_model.Card) else card


def labeled(content: dict, msg_type: str, v: Voice | None) -> dict:
    """主机器人替岗位助手说话：卡片标题前加「质量助手 · 」，文字前加「【质量助手】」。没有标题的卡片不动。"""
    if not v:
        return content
    if msg_type == "text":
        text = content.get("text") or ""
        return content if text.startswith(f"【{v.name}】") else {**content, "text": f"【{v.name}】{text}"}
    title = ((content.get("header") or {}).get("title") or {})
    if not title.get("content") or str(title["content"]).startswith(f"{v.name} · "):
        return content
    card = copy.deepcopy(content)
    card["header"]["title"]["content"] = f"{v.name} · {title['content']}"[:100]
    return card


def label_card(card: dict | None, key: str) -> dict | None:
    """按钮回调直接回的卡片（events 里撤销后回的灰卡）不经过发送函数，在这里补上助手名字。"""
    v = VOICES.get(key or "")
    return labeled(card, "interactive", v) if card and v and not v.app_id else card


# 主机器人命名空间里的 open_id -> user_id（同一企业里所有应用通用，@ 人时文字和卡片都认）
_user_ids: dict[str, str] = {}


async def user_id_of(open_id: str) -> str:
    """要主机器人开通讯录读取（contact:contact.base:readonly 等任一）和 contact:user.employee_id:readonly，
    并且这个人在应用的通讯录权限范围里。查不到抛 FeishuError。"""
    if open_id in _user_ids:
        return _user_ids[open_id]
    from . import db
    row = await db.fetchone("SELECT user_id FROM user_ids WHERE open_id=?", (open_id,))
    if row and row["user_id"]:
        _user_ids[open_id] = row["user_id"]
        return row["user_id"]
    d = await call("GET", f"/open-apis/contact/v3/users/{open_id}", {"user_id_type": "open_id"})
    u = d.get("user") or {}
    uid = u.get("user_id") or ""
    if not uid:
        raise FeishuError(-1, "通讯录接口没返回 user_id（缺 contact:user.employee_id:readonly 权限？）", "contact user")
    await db.execute("INSERT OR REPLACE INTO user_ids(open_id, user_id, union_id, updated_at) VALUES(?,?,?,?)",
                     (open_id, uid, u.get("union_id") or "", int(time.time())))
    _user_ids[open_id] = uid
    return uid


async def users_contacts(open_ids: list[str]) -> dict[str, dict]:
    """统一身份用：{open_id: {name, mobile, email}}（「批量获取用户信息」GET /open-apis/contact/v3/users/batch，
    SDK BatchUserRequest，user_ids 一次最多 50 个）。手机号要 contact:user.phone:readonly，邮箱要
    contact:user.email:readonly（企业邮箱 enterprise_email 优先），没开的字段飞书不返回；人要在应用的通讯录权限范围里。"""
    ids = [x for x in open_ids if x][:50]
    if not ids:
        return {}
    d = await call("GET", "/open-apis/contact/v3/users/batch", {"user_ids": ids, "user_id_type": "open_id"})
    out = {}
    for u in d.get("items") or []:
        oid = u.get("open_id") or ""
        if oid:
            out[oid] = {"name": u.get("name") or "", "mobile": u.get("mobile") or "",
                        "email": u.get("enterprise_email") or u.get("email") or ""}
    return out


MAX_DEPARTMENTS = 5000


async def _pages(path: str, params: dict, key: str = "items", limit: int = 200):
    """逐页取（page_token），逐个给出 data[key] 里的项。"""
    page = ""
    for _ in range(limit):
        q = dict(params)
        if page:
            q["page_token"] = page
        d = await call("GET", path, q)
        for x in d.get(key) or []:
            yield x
        page = d.get("page_token") or ""
        if not d.get("has_more") or not page:
            return


def _person(u: dict) -> dict | None:
    """通讯录里的一个人 -> {user_id, name, mobile, email}；离职的、没有 open_id 的给 None。"""
    if not u.get("open_id") or (u.get("status") or {}).get("is_resigned"):
        return None
    return {"user_id": u["open_id"], "name": u.get("name") or "", "mobile": u.get("mobile") or "",
            "email": u.get("enterprise_email") or u.get("email") or ""}


async def directory():
    """配置向导「导入通讯录」：应用通讯录权限范围里的人，逐个给出 {user_id（open_id）, name, mobile, email}。
    先查权限范围（GET /open-apis/contact/v3/scopes：部门和单独加进来的人），部门往下找全部子部门
    （GET /open-apis/contact/v3/departments/:id/children，fetch_child=true），再逐个部门列直属成员
    （GET /open-apis/contact/v3/users/find_by_department）；单独加的人用「批量获取用户信息」。
    要「获取通讯录基本信息」一类权限、通讯录权限范围；手机号、邮箱另要字段权限，没开的字段飞书不返回。
    按用户组（group_ids）授权进来的人不导。每查完一个部门给出一个空的 {}（调用方据此更新进度）。
    按官方文档写，没在真实飞书里跑过。"""
    depts: list[str] = []
    users: list[str] = []
    page = ""
    for _ in range(100):
        q = {"user_id_type": "open_id", "department_id_type": "open_department_id", "page_size": 100}
        if page:
            q["page_token"] = page
        d = await call("GET", "/open-apis/contact/v3/scopes", q)
        depts += [x for x in d.get("department_ids") or [] if x]
        users += [x for x in d.get("user_ids") or [] if x]
        page = d.get("page_token") or ""
        if not d.get("has_more") or not page:
            break
    known = set(depts)
    for dep in list(dict.fromkeys(depts)):  # 权限范围里的部门：往下找全部子部门
        async for c in _pages(f"/open-apis/contact/v3/departments/{quote(dep, safe='')}/children",
                              {"department_id_type": "open_department_id", "fetch_child": "true", "page_size": 50}):
            x = c.get("open_department_id") or ""
            if x and x not in known and len(known) < MAX_DEPARTMENTS:
                known.add(x)
                depts.append(x)
        yield {}  # 空的一项：让调用方知道还在干活（部门多时半天出不来一个人），它跳过没有 user_id 的
    done: set[str] = set()
    for dep in dict.fromkeys(depts):
        async for u in _pages("/open-apis/contact/v3/users/find_by_department",
                              {"department_id": dep, "department_id_type": "open_department_id", "user_id_type": "open_id",
                               "page_size": 50}, limit=1000):
            p = _person(u)
            if p and p["user_id"] not in done:
                done.add(p["user_id"])
                yield p
        yield {}
    rest = [x for x in dict.fromkeys(users) if x not in done]
    for i in range(0, len(rest), 50):  # 单独加进权限范围的人：批量获取用户信息，离职的同样跳过
        d = await call("GET", "/open-apis/contact/v3/users/batch", {"user_ids": rest[i:i + 50], "user_id_type": "open_id"})
        for u in d.get("items") or []:
            if p := _person(u):
                yield p


async def bot_chats(limit: int = 2000) -> list[dict]:
    """机器人所在的群（GET /open-apis/im/v1/chats）：[{chat_id, name, external, owner_id}]，最多 limit 个。"""
    out: list[dict] = []
    async for c in _pages("/open-apis/im/v1/chats", {"page_size": 100, "user_id_type": "open_id"}, limit=limit // 100 + 1):
        out.append(c)
        if len(out) >= limit:
            break
    return out


async def main_open_id(user_id: str = "", union_id: str = "") -> str:
    """岗位助手自己的应用收到的按钮回调：操作人换回主机器人命名空间里的 open_id（系统里记的都是它）。"""
    from . import db
    for col, val in (("user_id", user_id), ("union_id", union_id)):
        if not val:
            continue
        row = await db.fetchone(f"SELECT open_id FROM user_ids WHERE {col}=?", (val,))
        if row:
            return row["open_id"]
        try:
            d = await call("GET", f"/open-apis/contact/v3/users/{val}", {"user_id_type": col})
        except FeishuError as e:
            log.warning("按 %s 查主机器人的 open_id 失败：%s", col, e)
            continue
        u = d.get("user") or {}
        if u.get("open_id"):
            await db.execute("INSERT OR REPLACE INTO user_ids(open_id, user_id, union_id, updated_at) VALUES(?,?,?,?)",
                             (u["open_id"], u.get("user_id") or user_id, u.get("union_id") or union_id, int(time.time())))
            return u["open_id"]
    return ""


async def _for_app(content: dict) -> dict:
    """发给岗位助手自己的应用之前，把 @ 里主机器人的 open_id 换成 user_id。有一个换不了就抛 FeishuError。"""
    ids: set[str] = set()

    def collect(node) -> None:
        if isinstance(node, str):
            ids.update(_AT_TEXT.findall(node))
            ids.update(_AT_CARD.findall(node))
        elif isinstance(node, dict):
            for v in node.values():
                collect(v)
        elif isinstance(node, list):
            for v in node:
                collect(v)

    collect(content)
    ids.discard("all")
    if not ids:
        return content
    mapping = {x: await user_id_of(x) for x in ids}

    def swap(node):
        if isinstance(node, str):
            node = _AT_TEXT.sub(lambda m: f'<at user_id="{mapping.get(m.group(1), m.group(1))}">', node)
            return _AT_CARD.sub(lambda m: f"<at id={mapping.get(m.group(1), m.group(1))}>", node)
        if isinstance(node, dict):
            return {k: swap(v) for k, v in node.items()}
        if isinstance(node, list):
            return [swap(v) for v in node]
        return node

    return swap(content)


async def _sender_app(message_id: str) -> str:
    """这条消息是哪个岗位助手用自己的应用发的（空串是主机器人）。没有助手配自己的应用时不查库（体检只读）。"""
    if not OWN_APPS:
        return ""
    from . import db
    row = await db.fetchone("SELECT agent FROM agent_messages WHERE message_id=?", (message_id,))
    return (row or {}).get("agent") or ""


async def _deliver(msg_type: str, content: dict, chat_id: str = "", reply_to: str = "") -> str:
    v = current_voice()
    if v and v.app_id:
        try:
            body = await _for_app(content)
            mid = await (reply_message(reply_to, msg_type, body, app=v) if reply_to
                         else post_message("chat_id", chat_id, msg_type, body, app=v))
            if mid:
                from . import db
                await db.execute("INSERT OR REPLACE INTO agent_messages(message_id, agent, created_at) VALUES(?,?,?)",
                                 (mid, v.key, int(time.time())))
            return mid
        except FeishuError as e:  # 它的机器人不在群里、没权限、查不到 user_id：改用主机器人说
            log.info("%s 用自己的飞书应用发消息失败（%s），改用主机器人发", v.name, e)
    body = labeled(content, msg_type, v)
    return await (reply_message(reply_to, msg_type, body) if reply_to else post_message("chat_id", chat_id, msg_type, body))


async def send_text(chat_id: str, text: str) -> str:
    return await _deliver("text", {"text": text}, chat_id=chat_id)


async def reply_text(message_id: str, text: str) -> str:
    return await _deliver("text", {"text": text}, reply_to=message_id)


async def send_card(chat_id: str, card) -> str:
    return await _deliver("interactive", _json(card), chat_id=chat_id)


async def reply_card(message_id: str, card) -> str:
    return await _deliver("interactive", _json(card), reply_to=message_id)


async def send_text_to_user(open_id: str, text: str) -> str:
    """私信（用户要在应用的可用范围里）。"""
    return await post_message("open_id", open_id, "text", labeled({"text": text}, "text", current_voice()))


async def send_card_to_user(open_id: str, card) -> str:
    return await post_message("open_id", open_id, "interactive", labeled(_json(card), "interactive", current_voice()))


async def patch_card(message_id: str, card) -> None:
    """更新机器人发出的卡片（卡片 config 里要有 update_multi=true，所有人看到的都会变）。
    只能由发这张卡的机器人更新：岗位助手用自己的应用发的，仍用那个应用改。"""
    card = _json(card)
    sender = await _sender_app(message_id)
    if sender:  # 更新卡片走接口，不需要它的长连接通着，所以用 OWN_APPS（长连接断了也照样能改）
        v = OWN_APPS.get(sender)
        if not v:
            raise FeishuError(-1, f"这张卡片是岗位助手 {sender} 用自己的应用发的，它的应用现在没配，改不了", "patch card")
        await update_message(message_id, await _for_app(card), app=v)
        return
    await update_message(message_id, labeled(card, "interactive", current_voice()))


# ---------- 发消息的底层接口（演示模式替换的是这三个） ----------

# 发消息带 uuid：飞书对同一个 uuid 一小时内只发一条，所以超时、连接中途断了可以放心重发（net.request），不会在群里发两条
async def post_message(receive_id_type: str, receive_id: str, msg_type: str, content: dict,
                       app: Voice | None = None) -> str:
    d = await call("POST", "/open-apis/im/v1/messages", {"receive_id_type": receive_id_type},
                   {"receive_id": receive_id, "msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False),
                    "uuid": uuid.uuid4().hex}, app=app, retry=True)
    return d.get("message_id", "")


async def reply_message(message_id: str, msg_type: str, content: dict, app: Voice | None = None) -> str:
    d = await call("POST", f"/open-apis/im/v1/messages/{message_id}/reply", None,
                   {"msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False), "uuid": uuid.uuid4().hex},
                   app=app, retry=True)
    return d.get("message_id", "")


async def update_message(message_id: str, content: dict, app: Voice | None = None) -> None:
    await call("PATCH", f"/open-apis/im/v1/messages/{message_id}", None,
               {"content": json.dumps(content, ensure_ascii=False)}, app=app, retry=True)  # 改成同样的内容，做两遍无妨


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
        r = await net.request(client(), "GET", f"/open-apis/minutes/v1/minutes/{minute_token}/transcript",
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


async def calendar_delete_event(calendar_id: str, event_id: str, notify: bool = False) -> None:
    """删日程（工单结案、撤单、改了截止或负责人时删掉旧的）。要 calendar:calendar 或 calendar:calendar.event:delete。"""
    await call("DELETE", f"/open-apis/calendar/v4/calendars/{calendar_id}/events/{event_id}",
               {"need_notification": "true" if notify else "false"})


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


async def create_chat(name: str, user_ids: list[str], description: str = "", uuid: str = "",
                      bot_ids: list[str] | None = None) -> dict:
    """机器人建群（抢修群）。不指定群主，飞书默认建群的机器人当群主；user_ids 一次最多 50 人，要在应用的可用范围里。
    bot_ids 是一起拉进群的其他机器人的 App ID（请求体 bot_id_list，一次最多 5 个）：跟这张单的岗位助手配了自己的应用时，
    把它的机器人也拉进来，它才能在新群里用自己的身份说话。
    uuid 用来去重：同一个 uuid 10 小时内只建成一次。返回群信息，里面有 chat_id。
    权限：im:chat 或 im:chat:create（官方文档「创建群」）。建群接口没有「新成员能看历史消息」的字段，按飞书默认。"""
    params = {"user_id_type": "open_id"}
    if uuid:
        params["uuid"] = uuid[:50]
    body = {"name": name, "description": description, "user_id_list": user_ids[:50], "chat_mode": "group",
            "chat_type": "private"}
    if bot_ids:
        body["bot_id_list"] = bot_ids[:5]
    return await call("POST", "/open-apis/im/v1/chats", params, body)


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
               {"user_id_type": "open_id"}, {"fields": fields}, retry=True)


async def bitable_search_records(app_token: str, table_id: str, field_names: list[str],
                                 page_token: str = "") -> tuple[list[dict], bool, str]:
    """读一页记录（每页最多 500 行），带上最后修改人和时间。返回（记录, 还有没有, 下一页 token）。
    文本列读回来是分段列表 [{"text": "...", "type": "text"}]，日期是毫秒时间戳，单选是选项文字。"""
    params = {"page_size": 500, "user_id_type": "open_id"}
    if page_token:
        params["page_token"] = page_token
    d = await call("POST", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/search", params,
                   {"field_names": field_names, "automatic_fields": True}, retry=True)  # 只读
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
