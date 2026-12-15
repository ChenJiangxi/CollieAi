"""企业微信渠道：企业微信的「智能机器人」（API 模式），能拉进内部群，群里 @ 它、单聊发给它的消息会推过来。

两种接收方式（企业微信后台二选一，config 里两种都配了按长连接算）：
- 长连接（推荐）：wss://openws.work.weixin.qq.com，BotID + 长连接 Secret 订阅，不需要公网地址；
  收消息 aibot_msg_callback、收事件 aibot_event_callback；回复 aibot_respond_msg（带收到的 req_id，24 小时内）；
  主动发 aibot_send_msg（群或单聊，markdown、模板卡片，前提是这个会话里有人给机器人发过消息）；
  点了卡片按钮 5 秒内用 aibot_respond_update_msg 换成新卡片；每 30 秒 ping 一次。同一个机器人同时只能有一个长连接，
  新连接会把旧的顶掉（旧的收到 disconnected_event）。
- 回调：企业微信把加密的 JSON 推到 PUBLIC_BASE_URL/wecom/callback（webhook.py），Token + EncodingAESKey 验签解密
  （wecom_crypto.py）。只能回复：每条消息、每次点按钮各带一个 response_url（一小时内能用一次），点按钮时还能在 5 秒内的
  HTTP 响应里换卡片。不能主动发：到期提醒、日报这些发不出去，所以推荐长连接。回调模式下，处理一条消息时要发的几条
  合成一条，用它的 response_url 发出去（_Batch）。

编号：群是 wecom:{chatid}；单聊没有 chatid，用 wecom:dm:{userid}；人是 wecom:{userid}（机器人由企业超级管理员创建时
是明文 userid，否则是企业主体下的密文 userid，两种都能当编号用）；收到的消息 wecom:{msgid}；发出的卡片 wecom:{task_id}
（我们生成，点按钮的回调里带回来）；发出的文字没有消息号，自己编一个 wecom:out…。收发的消息记在 channel_messages
（钉钉也用这张表）：回复、「回复 1」、按钮回调都靠它。

接口按官方文档（developer.work.weixin.qq.com 智能机器人：接收消息、接收事件、被动回复消息、模板卡片类型、回调和回复的
加解密方案、主动回复消息、智能机器人长连接；自建应用：获取 access_token、读取成员、自建应用与智能机器人的对接）和官方
@wecom/aibot-node-sdk 1.0.7 的源码核对，没在真实企业微信里跑过。

企业微信的限制（docs/SETUP.md「企业微信」写清了）：
- 机器人只收得到群里 @ 它的消息和单聊消息，不能自动识别整段群聊（要读全部群消息得开「会话内容存档」，不在这里做）；
  图片、语音（转成文字）、文件只在单聊里收得到，群里只收文字和图文混排。
- 消息里没有发言人的名字、群名：配了自建应用（WECOM_CORP_ID、WECOM_APP_SECRET）才查得到人名；群名默认「企业微信群 …」，
  群里 @Collie「本群叫……」改。
- 发出的消息 @ 不到人（官方文档没写智能机器人怎么 @ 人），只写「@名字」。
- 不能建群、拉人、改群名；卡片只能在有人点按钮的那 5 秒内更新，别的时候状态变了卡片不变（点按钮时按最新状态处理）。
- 每个会话每分钟最多 30 条、每小时 1000 条（回复和主动发一起算）。
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field

import httpx

from .. import net, ops
from .. import timeutil as tu
from ..config import get_settings
from . import card as card_model
from . import markup
from .base import ChannelError, inbound_message
from .common import REPLY_WINDOW, ApiChannel, card_text as _card_text, digest as _digest, names as _names, reply_target
from .voice import current_voice, label_text, label_title

log = logging.getLogger(__name__)

QYAPI = "https://qyapi.weixin.qq.com"
HEARTBEAT = 30               # 心跳间隔（秒），官方建议 30 秒
ACK_TIMEOUT = 5              # 发出去等回执最多几秒（官方 SDK 也是 5 秒）
CLICK_BUDGET = 3.5           # 点按钮后 5 秒内要把新卡片发回去，留点余量
RESPOND_WINDOW = 23 * 3600   # 收到消息后 24 小时内能带它的 req_id 回复
URL_WINDOW = 3300            # response_url 一小时内有效，提前 5 分钟不用
MEDIA_WINDOW = 280           # 图片、文件的下载链接 5 分钟内有效
KICKED_WAIT = 300            # 被同一个机器人的另一个长连接顶掉后，5 分钟后再连
RELAY_POLL = 1               # 拆成多进程时：拿着长连接的进程多久看一次别的进程要发的（outbox）
RELAY_TTL = 3600             # outbox 里放了多久还没发出去就不发了
NAME_RETRY = 86400           # 查人名失败后一天内不再查
MAX_BUTTONS = 6              # 按钮交互卡片最多 6 个按钮
TOKEN_EXPIRED = {40001, 40014, 42001}
USER_NOT_FOUND = {60111}
NO_PUSH = "回调模式下机器人只能回复刚收到的消息（每条一次、一小时内），不能主动发；要发提醒、日报请改用长连接"
# 按钮样式只能填 1~4（不填是 1），各是什么颜色官方文档里是图，按示例猜的：1 主按钮，2 普通，3 警示
_STYLE = {"primary": 1, "default": 2, "danger": 3}
_ACTION = re.compile(r"^b(\d{1,2})$")
_IMAGE_MAGIC = ((b"\x89PNG", "image/png"), (b"\xff\xd8", "image/jpeg"), (b"GIF8", "image/gif"), (b"RIFF", "image/webp"))


@dataclass
class _Item:
    mid: str
    body: dict
    card: card_model.Card | None = None
    title: str = ""
    names: dict = field(default_factory=dict)


@dataclass
class _Batch:
    """回调模式：处理一条消息（或一次点按钮）时要往这个会话发的几条，攒起来用它的 response_url 合成一条发。"""
    chat_id: str
    url: str
    items: list[_Item] = field(default_factory=list)
    open: bool = True


_BATCH: contextvars.ContextVar[_Batch | None] = contextvars.ContextVar("wecom_batch", default=None)


class WeComChannel(ApiChannel):
    platform = "wecom"
    label = "企业微信"
    prefix = "wecom:"

    def __init__(self) -> None:
        self._http: httpx.AsyncClient | None = None
        self._ws = None
        self._task: asyncio.Task | None = None
        self._closing = False
        self._acks: dict[str, asyncio.Future] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._missed = 0
        self._reqs: dict[str, tuple[str, float]] = {}        # 收到的消息 -> (req_id, 收到时刻)：长连接回复用
        self._urls: dict[str, tuple[str, str, float]] = {}   # 收到的消息或事件 -> (会话, response_url, 收到时刻)：回调模式
        self._media: dict[str, tuple[str, str, float]] = {}  # 图片下载编号 -> (链接, aeskey, 收到时刻)
        self._clicks: dict[str, dict] = {}                   # 正在处理按钮的卡片 -> {"card": 处理中要换成的新卡片}
        self._app_token: dict = {}
        self._plain_ids: dict[str, str] = {}                 # 密文 userid -> 明文
        self._name_tried: dict[str, float] = {}
        self._tasks: set[asyncio.Task] = set()
        self.conn = {"connected_at": 0.0, "error": "", "last_callback": 0.0}

    # ---------- 配置和能力 ----------

    def mode(self) -> str:
        """ws 长连接、callback 回调；没配是空串。"""
        s = get_settings()
        if s.wecom_bot_id and s.wecom_bot_secret:
            return "ws"
        if s.wecom_token and s.wecom_aes_key:
            return "callback"
        return ""

    def configured(self) -> bool:
        return bool(self.mode())

    def app_configured(self) -> bool:
        s = get_settings()
        return bool(s.wecom_corp_id and s.wecom_app_secret)

    @property
    def capabilities(self) -> frozenset[str]:
        # 不能：建群、拉人、改群名、读全部群消息、卡片里的输入框；回调模式不能主动私信
        base = {"card", "buttons", "download"}
        return frozenset(base | {"dm"} if self.mode() == "ws" else base)

    def crypto(self):
        from .wecom_crypto import WeComCrypto
        s = get_settings()
        return WeComCrypto(s.wecom_token, s.wecom_aes_key, "")  # 企业内部的智能机器人 receiveid 是空串

    # ---------- 编号 ----------

    def dm_chat(self, user_id: str) -> str:
        """和这个人的单聊（智能机器人的单聊没有 chatid）。"""
        return f"{self.prefix}dm:{self.local(user_id)}"

    def _dm_user(self, chat_id: str) -> str:
        raw = self.local(chat_id)
        return self.wrap(raw[3:]) if raw.startswith("dm:") else ""

    def _target(self, chat_id: str) -> tuple[str, int]:
        """会话编号 -> (aibot_send_msg 的 chatid, chat_type)：单聊填 userid、1，群聊填 chatid、2。"""
        user = self._dm_user(chat_id)
        return (self.local(user), 1) if user else (self.local(chat_id), 2)

    def _new_id(self) -> str:
        return self.wrap(f"out{uuid.uuid4().hex}")

    # ---------- HTTP ----------

    async def close(self) -> None:
        self._closing = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001  退出时不管它怎么结束的
                pass
            self._task = None
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # ---------- 自建应用（可选）：查人名、密文 userid 换明文 ----------

    async def app_token(self, force: bool = False) -> str:
        if not force and self._app_token.get("value") and self._app_token.get("expires", 0) > time.time() + 120:
            return self._app_token["value"]
        s = get_settings()
        path = "/cgi-bin/gettoken"
        try:
            r = await net.request(self.http(), "GET", f"{QYAPI}{path}",
                                  params={"corpid": s.wecom_corp_id, "corpsecret": s.wecom_app_secret})
            d = r.json()
        except (httpx.HTTPError, ValueError) as e:
            ops.failed("wecom", f"拿 token 时 {e.__class__.__name__}: {e}")
            raise self._err(-1, f"{e.__class__.__name__}: {e}", path) from e
        if int(d.get("errcode") or 0) or not d.get("access_token"):
            ops.failed("wecom", f"拿 token 出错 {d.get('errcode')} {d.get('errmsg') or ''}")
            raise self._err(int(d.get("errcode") or r.status_code), str(d.get("errmsg") or ""), path)
        self._app_token = {"value": d["access_token"], "expires": time.time() + int(d.get("expires_in") or 7200)}
        return self._app_token["value"]

    async def qyapi(self, method: str, path: str, params: dict | None = None, body: dict | None = None,
                    retry: bool | None = None) -> dict:
        """自建应用的接口（qyapi.weixin.qq.com/cgi-bin）：access_token 放查询参数，出错是 errcode 不为 0。
        retry：发出去以后没拿到结果时能不能重发（见 net.request）。"""
        refreshed = limited = 0
        while True:
            t = await self.app_token(force=refreshed == 1)
            refreshed = 2 if refreshed else 0  # 1：这次要换新 token；2：换过了，限流重试时不再换
            try:
                r = await net.request(self.http(), method, f"{QYAPI}{path}", retry=retry,
                                      params={**(params or {}), "access_token": t}, json=body)
                d = r.json()
            except (httpx.HTTPError, ValueError) as e:
                ops.failed("wecom", f"{e.__class__.__name__}: {e}")
                raise self._err(-1, f"{e.__class__.__name__}: {e}", path) from e
            code = int(d.get("errcode") or 0)
            if code in TOKEN_EXPIRED and not refreshed:
                refreshed = 1
                continue
            if code in net.RATE_LIMITED["wecom"] and limited < get_settings().http_retries:
                await asyncio.sleep(net.backoff(limited))
                limited += 1
                continue
            if code in TOKEN_EXPIRED:
                ops.failed("wecom", f"access_token 刷新后仍失败 {code}")
            else:
                ops.ok("wecom")
            if code:
                raise self._err(code, str(d.get("errmsg") or ""), path)
            return d

    async def plain_userid(self, user_id: str) -> str:
        """机器人收到的 userid -> 明文 userid（本来就是明文的原样返回）。"""
        return (await self.plain_userids([user_id])).get(user_id) or self.local(user_id)

    async def plain_userids(self, user_ids: list[str]) -> dict[str, str]:
        """一批 userid 换明文（换过的记在内存里），{传进来的编号: 明文 userid}。手机工作台免登拿到的是明文，
        要和机器人记下的密文账号对上时用（见 app/mobile/auth.py）。接口一次最多 1000 个。"""
        todo = list(dict.fromkeys(r for r in (self.local(u) for u in user_ids if u) if r not in self._plain_ids))
        for i in range(0, len(todo), 1000):
            chunk = todo[i:i + 1000]
            d = await self.qyapi("POST", "/cgi-bin/batch/openuserid_to_userid", body={"open_userid_list": chunk},
                                 retry=True)  # 只读的换算
            got = {x.get("open_userid"): x.get("userid") for x in d.get("userid_list") or []}
            for raw in chunk:
                self._plain_ids[raw] = got.get(raw) or raw  # 已经是明文的会出现在 invalid_open_userid_list 里
        return {u: self._plain_ids.get(self.local(u), self.local(u)) for u in user_ids if u}

    async def user_contacts(self, user_ids: list[str]) -> dict[str, dict]:
        """统一身份、查人名用：通讯录里的名字；手机号、邮箱只有 2022 年 6 月以前建的自建应用才拿得到（之后建的
        企业微信不再返回），拿不到就只能靠绑定码手动绑。没配自建应用返回空。"""
        if not self.app_configured():
            return {}
        out: dict[str, dict] = {}
        for uid in [x for x in user_ids if x][:50]:
            try:
                d = await self.qyapi("GET", "/cgi-bin/user/get", params={"userid": await self.plain_userid(uid)})
            except ChannelError as e:
                if e.code in USER_NOT_FOUND:
                    continue
                raise
            out[uid] = {"name": d.get("name") or "", "mobile": d.get("mobile") or "",
                        "email": d.get("biz_mail") or d.get("email") or ""}
        return out

    async def _learn_name(self, chat_id: str, user_id: str) -> None:
        """消息里没有名字：配了自建应用就去通讯录查一次，记进群成员和统一身份。"""
        if not self.app_configured() or time.time() - self._name_tried.get(user_id, 0) < NAME_RETRY:
            return
        self._name_tried[user_id] = time.time()
        from .. import identity, people
        try:
            info = (await self.user_contacts([user_id])).get(user_id) or {}
        except ChannelError as e:
            log.info("查企业微信 %s 的名字失败：%s", user_id, e)
            return
        if not info.get("name"):
            return
        if chat_id and not self._dm_user(chat_id):
            await people.remember_name(chat_id, user_id, info["name"])
        await identity.observe(user_id, info["name"], info.get("mobile") or "", info.get("email") or "")

    # ---------- 消息记录（channel_messages） ----------

    async def _record(self, message_id: str, chat_id: str, kind: str, buttons: list | None = None,
                      digest: str = "") -> None:
        from .. import db
        dm = self._dm_user(chat_id)
        await db.execute(
            "INSERT OR REPLACE INTO channel_messages(message_id, platform, chat_id, chat_type, user_id, kind, buttons,"
            " digest, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (message_id, self.platform, chat_id, "p2p" if dm else "group", dm, kind,
             json.dumps(buttons, ensure_ascii=False) if buttons else "", digest, int(time.time())))

    def _prune(self) -> None:
        now = time.time()
        for k, (_, at) in list(self._reqs.items()):
            if now - at > RESPOND_WINDOW:
                self._reqs.pop(k, None)
        for k, (_, _, at) in list(self._urls.items()):
            if now - at > URL_WINDOW:
                self._urls.pop(k, None)
        for k, (_, _, at) in list(self._media.items()):
            if now - at > MEDIA_WINDOW:
                self._media.pop(k, None)
        live = {r for r, _ in self._reqs.values()}
        for k, lock in list(self._locks.items()):
            if k not in live and not lock.locked():
                self._locks.pop(k, None)

    # ---------- 文字和卡片的写法 ----------

    def _plain(self, text: str, names: dict[str, str]) -> str:
        return markup.plain(text, names)

    def _markdown(self, text: str, names: dict[str, str]) -> str:
        """飞书写法 -> 企业微信 markdown：@ 写成「@名字」（@ 不到人），颜色去掉，加粗、链接留着；换行写成硬换行。"""
        out = markup.render(text, lambda uid: "@所有人" if uid == "all" else f"@{names.get(uid) or '同事'}")
        return out.replace("\n", "  \n")

    def _template(self, c: card_model.Card, title: str, names: dict[str, str], task_id: str, group: bool) -> dict:
        """中间结构 -> 按钮交互模板卡片（button_interaction）。正文放引用区（能换行），分栏里短的放「二级标题 + 文本」
        （最多 6 行，标题 5 个字、内容 26 个字以内），小字放二级文本；按钮最多 6 个，多的写成「回复 7 …」。"""
        lines: list[str] = []
        fields: list[dict] = []
        notes: list[str] = []
        for b in c.blocks:
            if isinstance(b, card_model.Markdown):
                t = self._plain(b.text, names).strip()
                if t:
                    lines.append(t)
            elif isinstance(b, card_model.Fields):
                for k, v in b.items:
                    k2, v2 = self._plain(k, names).strip(), self._plain(v, names).strip().replace("\n", "；")
                    if k2 and len(k2) <= 5 and len(v2) <= 26 and len(fields) < 6:
                        fields.append({"keyname": k2, "value": v2})
                    elif k2 or v2:
                        lines.append(f"{k2}：{v2}" if k2 else v2)
            elif isinstance(b, card_model.Note):
                t = self._plain(b.text, names).strip()
                if t:
                    notes.append(t)
        buttons = c.buttons()
        extra = buttons[MAX_BUTTONS:]
        if extra:
            lead = f"@{self.bot_name()} " if group else ""
            lines.append("\n".join(f"{lead}回复 {i} {x.text}" for i, x in enumerate(extra, MAX_BUTTONS + 1)))
        hint = self._hint(c, group)
        if hint:
            notes.append(hint)
        tc: dict = {"card_type": "button_interaction", "main_title": {"title": (title or self.bot_name())[:40]},
                    "task_id": task_id,
                    "button_list": [{"text": x.text[:12], "style": _STYLE.get(x.style, 2), "key": f"b{i}"}
                                    for i, x in enumerate(buttons[:MAX_BUTTONS])]}
        body = "\n".join(lines).strip()
        if body:
            tc["quote_area"] = {"type": 0, "quote_text": body[:1500]}
        if fields:
            tc["horizontal_content_list"] = fields
        if notes:
            tc["sub_title_text"] = "；".join(notes)[:300]
        return tc

    def _card_markdown(self, c: card_model.Card, title: str, names: dict[str, str], numbered: bool, group: bool) -> str:
        """卡片写成一段 markdown：没按钮的卡片直接这样发；模板卡片发不了时按钮写成「回复 1 确认建单」。"""
        c2 = card_model.Card(title="", color=c.color, blocks=c.blocks)
        text, buttons = card_model.to_text(c2, md=lambda t: markup.plain(t, names), numbered=numbered)
        if buttons and group:
            text += f"\n（在群里回复要先 @{self.bot_name()}，比如「@{self.bot_name()} 1」）"
        head = f"**{title}**\n" if title else ""
        return (head + text).replace("\n", "  \n")

    def _title(self, c: card_model.Card) -> str:
        v = current_voice()
        return label_title(c.title, v) if c.title else (v.name if v else "")

    # ---------- 发出去 ----------

    async def _deliver(self, chat_id: str, item: _Item, reply_to: str = "") -> None:
        """一条消息发到会话：回调模式处理中的攒起来；长连接能回复就回复（群里会引用原消息），否则主动发。"""
        batch = _BATCH.get()
        if batch is not None and batch.open and batch.chat_id == chat_id:
            batch.items.append(item)
            return
        if self.mode() == "ws":
            if self._relayed():  # 长连接在别的进程上：放进 outbox，由那个进程发
                await self._to_outbox(chat_id, item.body, reply_to)
                return
            if reply_to:
                req = self._reqs.get(reply_to)
                if req and time.time() - req[1] < RESPOND_WINDOW:
                    try:
                        await self._request("aibot_respond_msg", item.body, req_id=req[0])
                        return
                    except ChannelError as e:
                        if e.code == -1:
                            raise
                        log.info("企业微信回复没发出去（%s），改成主动发", e)
            raw, ctype = self._target(chat_id)
            await self._request("aibot_send_msg", {"chatid": raw, "chat_type": ctype, **item.body})
            return
        url = self._take_url(chat_id, reply_to)
        if not url:
            raise self._err(403, NO_PUSH, "aibot/response")
        await self._post_url(url, item.body)

    # ---------- 拆成多进程：经拿着长连接的进程发 ----------

    def _relayed(self) -> bool:
        """这个进程没拿着企业微信长连接（PostgreSQL 上拆成多进程：worker 发提醒、web 的看板操作），要经拿着的进程发。"""
        from .. import cluster

        return cluster.shared() and not cluster.holds_conn("wecom")

    async def _to_outbox(self, chat_id: str, body: dict, reply_to: str) -> None:
        from .. import db

        await db.execute("INSERT INTO outbox(platform, chat_id, body, reply_to, created_at) VALUES(?,?,?,?,?)",
                         (self.platform, chat_id, json.dumps(body, ensure_ascii=False), reply_to, time.time()))

    async def relay(self) -> None:
        """拿着长连接的进程一直跑：别的进程放进 outbox 的消息，按放进去的先后经长连接发出去（每秒看一次）。
        先发再删：连接断着时不取，发到一半断了的留着，连上再发；放了一小时还没发出去的丢掉（记日志）。
        发失败（平台回了错误）只记日志、照样删掉：放的那边早已当成发出去了，不像直接发那样能当场改发文字。
        回执超时也删掉（多半已经发出去了，免得重复）。只有拿着长连接租约的一个进程在跑，不会两个进程同时发同一条。"""
        from .. import db

        while True:
            await asyncio.sleep(RELAY_POLL)
            if self._ws is None or not self.conn["connected_at"]:
                continue
            try:
                rows = await db.fetchall("SELECT id, chat_id, body, reply_to, created_at FROM outbox WHERE platform=? "
                                         "ORDER BY id LIMIT 20", (self.platform,))
                for r in rows:
                    if time.time() - float(r["created_at"] or 0) <= RELAY_TTL:
                        try:
                            await self._deliver(r["chat_id"], _Item("", json.loads(r["body"])), r["reply_to"] or "")
                        except ChannelError as e:
                            if e.code == -1 and (self._ws is None or not self.conn["connected_at"]):
                                break  # 连接断了：这条和后面的留着，连上再发
                            log.warning("企业微信：别的进程要发到 %s 的一条没发出去：%s", r["chat_id"], e)
                        except Exception:  # noqa: BLE001  内容坏了这类：记日志，删掉，别卡住后面的
                            log.exception("企业微信：别的进程要发到 %s 的一条发送出错", r["chat_id"])
                    else:
                        log.warning("企业微信：别的进程要发到 %s 的一条放了一小时还没发出去（长连接一直没连上），丢掉",
                                    r["chat_id"])
                    await db.execute("DELETE FROM outbox WHERE id=?", (r["id"],))
            except Exception:  # noqa: BLE001  库暂时连不上：下一秒再取
                log.warning("企业微信：取别的进程要发的消息出错", exc_info=True)

    def _take_url(self, chat_id: str, prefer: str = "") -> str:
        """回调模式：这个会话里最近一个还没用过、没过期的 response_url（用一次就作废）。"""
        self._prune()
        if prefer in self._urls and self._urls[prefer][0] == chat_id:
            return self._urls.pop(prefer)[1]
        for k, (chat, url, _) in sorted(self._urls.items(), key=lambda x: -x[1][2]):
            if chat == chat_id:
                self._urls.pop(k, None)
                return url
        return ""

    async def _post_url(self, url: str, body: dict) -> None:
        path = "aibot/response"
        try:
            r = await self.http().post(url, json=body)
            d = r.json() if r.content else {}
        except (httpx.HTTPError, ValueError) as e:
            raise self._err(-1, f"{e.__class__.__name__}: {e}", path) from e
        code = int((d or {}).get("errcode") or 0)
        if r.status_code >= 400 or code:
            raise self._err(code or r.status_code, str((d or {}).get("errmsg") or r.text[:200]), path)

    async def _flush(self, batch: _Batch) -> None:
        """回调模式：把攒下的几条合成一条，用 response_url 发出去。只有一张卡片就发卡片；几条就合成一段 markdown，
        其中最后一张有按钮的卡片按钮写成「回复 1」（「回复 1」只认最近那张）。"""
        from .. import db
        batch.open = False
        items = batch.items
        if not items:  # 这次没话要说：response_url 留着，处理中后台要发的还能用一次
            if batch.url:
                self._urls[f"spare{uuid.uuid4().hex}"] = (batch.chat_id, batch.url, time.time())
            return
        if not batch.url:
            log.warning("企业微信回调模式：%s 条消息没有可用的 response_url，发不出去", len(items))
            return
        group = not self._dm_user(batch.chat_id)
        if len(items) == 1:
            body = items[0].body
        else:
            numbered = next((x for x in reversed(items) if x.card is not None and x.card.buttons()), None)
            parts = []
            for x in items:
                if x.card is None:
                    parts.append(x.body["markdown"]["content"])
                    continue
                text = self._card_markdown(x.card, x.title, x.names, numbered=x is numbered, group=group)
                parts.append(text)
                await db.execute("UPDATE channel_messages SET kind='text', buttons=?, digest=? WHERE message_id=?",
                                 (json.dumps(self._buttons(x.card), ensure_ascii=False) if x is numbered else "",
                                  _digest(text), x.mid))
            body = {"msgtype": "markdown", "markdown": {"content": "  \n\n".join(parts)[:6000]}}
        try:
            await self._post_url(batch.url, body)
        except ChannelError as e:
            log.warning("企业微信回调模式的回复没发出去：%s", e)

    async def send_text(self, chat_id: str, text: str, reply_to: str = "") -> str:
        text = label_text(text, current_voice())
        names = await _names(markup.mentions(text))
        mid = self._new_id()
        await self._deliver(chat_id, _Item(mid, {"msgtype": "markdown", "markdown": {"content": self._markdown(text, names)}}),
                            reply_to)
        await self._record(mid, chat_id, "text")
        return mid

    async def reply_text(self, message_id: str, text: str) -> str:
        row = await self._row(message_id)
        if not row:
            raise self._err(-1, "不知道这条消息在哪个会话（消息记录过期了？）", "reply")
        chat = row["chat_id"]
        reply_to = message_id if row["kind"] == "in" else ""
        # 回复别人的提问：长连接能带 req_id 回复（群里会引用他那条），回调模式用他那条的 response_url；
        # 都不行、改成主动发时，群里 @ 他一下（只写名字）
        quoted = bool(reply_to) and (message_id in self._reqs or message_id in self._urls or _BATCH.get() is not None)
        if reply_to and not quoted and not self._dm_user(chat) and row["user_id"] \
                and row["user_id"] not in markup.mentions(text):
            text = f"{markup.at(row['user_id'])} {text}"
        return await self.send_text(chat, text, reply_to=reply_to)

    async def send_card(self, chat_id: str, card, reply_to: str = "") -> str:
        c = card_model.of(card)
        title = self._title(c)
        names = await _names(markup.mentions(_card_text(c)))
        group = not self._dm_user(chat_id)
        if c.buttons():
            task = f"collie{uuid.uuid4().hex}"
            tc = self._template(c, title, names, task, group)
            mid = self.wrap(task)
            try:
                await self._deliver(chat_id, _Item(mid, {"msgtype": "template_card", "template_card": tc}, c, title, names),
                                    reply_to)
                await self._record(mid, chat_id, "card", buttons=self._buttons(c), digest=_digest(tc))
                return mid
            except ChannelError as e:
                if e.code in (-1, 403):
                    raise
                log.info("企业微信模板卡片没发出去（%s），这张改发文字", e)
        text = self._card_markdown(c, title, names, numbered=True, group=group)
        mid = self._new_id()
        await self._deliver(chat_id, _Item(mid, {"msgtype": "markdown", "markdown": {"content": text}}), reply_to)
        await self._record(mid, chat_id, "text", buttons=self._buttons(c) or None, digest=_digest(text))
        return mid

    async def reply_card(self, message_id: str, card) -> str:
        row = await self._row(message_id)
        if not row:
            raise self._err(-1, "不知道这条消息在哪个会话（消息记录过期了？）", "reply")
        return await self.send_card(row["chat_id"], card, reply_to=message_id if row["kind"] == "in" else "")

    async def send_to_user(self, user_id: str, msg) -> str:
        chat = self.dm_chat(user_id)
        if isinstance(msg, str):
            return await self.send_text(chat, msg)
        return await self.send_card(chat, msg)

    async def patch_card(self, message_id: str, card) -> None:
        """企业微信的卡片只能在有人点按钮后的 5 秒内换（click 里收集，点完一起发）。别的时候：模板卡片不动；
        当初发成文字、带「回复 1」的，内容变了再发一条（按钮对应记到新消息上）。"""
        cap = self._clicks.get(message_id)
        if cap is not None:
            cap["card"] = card
            return
        row = await self._row(message_id)
        if not row:
            raise self._err(-1, "找不到这张卡片（消息记录过期了？）", "patch")
        if row["kind"] != "text" or not row["buttons"]:
            log.debug("企业微信卡片 %s 不在点按钮的时候，改不了，跳过", message_id)
            return
        c = card_model.of(card)
        text = self._card_markdown(c, self._title(c), await _names(markup.mentions(_card_text(c))), numbered=True,
                                   group=not self._dm_user(row["chat_id"]))
        digest = _digest(text)
        if digest == row["digest"]:
            return
        from .. import db
        mid = self._new_id()
        await self._deliver(row["chat_id"], _Item(mid, {"msgtype": "markdown", "markdown": {"content": text}}))
        await self._record(mid, row["chat_id"], "text", buttons=self._buttons(c) or None, digest=digest)
        await db.execute("UPDATE channel_messages SET digest=?, buttons='' WHERE message_id=?", (digest, message_id))

    # ---------- 图片、群 ----------

    async def download_resource(self, message_id: str, key: str, kind: str = "image",
                                max_bytes: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
        """消息里的图片：链接 5 分钟内有效，下载下来是加密的（AES-256-CBC，回调模式用 EncodingAESKey，长连接每个链接带
        自己的 aeskey）。"""
        from .wecom_crypto import CryptoError, decrypt_file
        url, aeskey, _ = self._media.get(key) or ("", "", 0.0)
        if not url:
            return b"", ""
        try:
            async with self.http().stream("GET", url) as r:
                if r.status_code != 200:
                    log.warning("下载企业微信图片失败：HTTP %s", r.status_code)
                    return b"", ""
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes + 64:
                        log.info("图片超过 %s 字节，不看", max_bytes)
                        return b"", ""
            data = decrypt_file(bytes(buf), aeskey) if aeskey else bytes(buf)
        except (httpx.HTTPError, CryptoError) as e:
            log.warning("下载企业微信图片出错：%s", e)
            return b"", ""
        mime = next((m for magic, m in _IMAGE_MAGIC if data.startswith(magic)), "image/jpeg")
        return data, mime

    def _default_name(self, chat_id: str) -> str:
        return f"企业微信群 {self.local(chat_id)[-6:]}"

    async def chat_info(self, chat_id: str) -> dict:
        """智能机器人读不到群名：用库里的名字（第一次见到时记成「企业微信群 …」，群里 @Collie「本群叫……」改）。"""
        from .. import db
        row = await db.fetchone("SELECT name, external FROM chats WHERE chat_id=?", (chat_id,))
        return {"name": (row or {}).get("name") or self._default_name(chat_id), "owner_id": "",
                "external": bool((row or {}).get("external"))}

    async def chat_members(self, chat_id: str) -> list[dict]:
        """智能机器人读不到群成员：返回在这个群里说过话、被记下来的人（改派给别人时按「不在群里」私信通知）。"""
        from .. import db
        return [{"member_id": r["open_id"], "name": r["name"] or ""} for r in await db.fetchall(
            "SELECT open_id, name FROM members WHERE chat_id=? AND left_at=0", (chat_id,))]

    # ---------- 收消息 ----------

    def _chat_of(self, d: dict) -> tuple[str, str, bool]:
        """回调里的会话 -> (会话编号, 发消息的人, 是不是群)。"""
        user = self.wrap(((d.get("from") or {}).get("userid")) or "")
        group = d.get("chattype") == "group" and bool(d.get("chatid"))
        return (self.wrap(d["chatid"]) if group else (self.dm_chat(user) if user else "")), user, group

    def _media_key(self, url: str, aeskey: str) -> str:
        key = "m" + _digest(url)
        self._media[key] = (url, aeskey or (get_settings().wecom_aes_key if self.mode() == "callback" else ""), time.time())
        return key

    def _content(self, d: dict) -> tuple[str, list[str]]:
        """收到的消息 -> （文字, 图片的下载编号）。图片由 inbound_message 写成「[图片]」。"""
        t = d.get("msgtype") or ""
        text, images = "", []
        if t == "text":
            text = (d.get("text") or {}).get("content") or ""
        elif t == "mixed":
            parts = []
            for x in (d.get("mixed") or {}).get("msg_item") or []:
                if x.get("msgtype") == "text":
                    parts.append((x.get("text") or {}).get("content") or "")
                elif x.get("msgtype") == "image" and (x.get("image") or {}).get("url"):
                    images.append(self._media_key(x["image"]["url"], x["image"].get("aeskey") or ""))
            text = "".join(parts)
        elif t == "image" and (d.get("image") or {}).get("url"):
            images.append(self._media_key(d["image"]["url"], d["image"].get("aeskey") or ""))
        elif t == "voice":
            text = (d.get("voice") or {}).get("content") or "[语音]"  # 企业微信已经转成文字
        else:
            text = {"file": "[文件]", "video": "[视频]"}.get(t, f"[{t or '消息'}]")
        q = d.get("quote") or {}
        quoted = (q.get("text") or {}).get("content") if q.get("msgtype") == "text" else ""
        if q.get("msgtype") == "mixed":
            quoted = "".join((x.get("text") or {}).get("content") or "" for x in (q.get("mixed") or {}).get("msg_item") or [])
        if quoted:
            text = f"{text}\n（引用的消息：{quoted.strip()[:200]}）"
        return text.strip(), images[:3]

    async def callback_message(self, d: dict) -> None:
        """回调模式收到一条消息：处理时要发的攒起来，处理完用这条的 response_url 合成一条发。"""
        chat_id, _, _ = self._chat_of(d)
        batch = _Batch(chat_id, d.get("response_url") or "")
        token = _BATCH.set(batch)
        try:
            await self.on_message(d)
        finally:
            _BATCH.reset(token)
            await self._flush(batch)

    async def on_message(self, d: dict, req_id: str = "") -> None:
        """一条消息（长连接 aibot_msg_callback 的 body，或回调解密后的 JSON）。"""
        from .. import db, events
        msgid = d.get("msgid") or ""
        chat_id, user, group = self._chat_of(d)
        if not msgid or not chat_id or not user:
            return
        if d.get("compat_info"):  # 智能助理、频道转来的，不是群里或单聊里的人发的
            log.info("企业微信：跳过来自 %s 的消息", (d.get("compat_info") or {}).get("source"))
            return
        mid = self.wrap(msgid)
        # 先记下这条消息在哪（回复时要用）；记过了说明是企业微信重推的
        if not await db.insert_ignore(
                "INSERT OR IGNORE INTO channel_messages(message_id, platform, chat_id, chat_type, user_id, kind, created_at)"
                " VALUES(?,?,?,?,?,?,?)", (mid, self.platform, chat_id, "group" if group else "p2p", user, "in",
                                           int(time.time()))):
            return
        self._prune()
        if req_id:
            self._reqs[mid] = (req_id, time.time())
        if d.get("response_url") and _BATCH.get() is None:
            self._urls[mid] = (chat_id, d["response_url"], time.time())
        if group:
            await db.execute("INSERT OR IGNORE INTO chats(chat_id, platform, name, created_at) VALUES(?,?,?,?)",
                             (chat_id, self.platform, self._default_name(chat_id), int(time.time())))
        if not (await _names([user])).get(user):
            self._spawn(self._learn_name(chat_id, user))

        text, images = self._content(d)
        bot = re.escape(self.bot_name())
        text = re.sub(rf"\s*@{bot}(?=\s|$)", " ", text).strip()  # 群里的文字带着「@Collie」

        reply = card_model.parse_reply(text) if not images else None
        if reply:  # 「1」「回复 2」「1 同意，……」：点这个会话里最近一张卡片上的按钮
            row = reply_target(await db.fetchall(
                "SELECT * FROM channel_messages WHERE platform=? AND chat_id=? AND buttons!='' AND created_at>? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 5", (self.platform, chat_id, int(time.time()) - REPLY_WINDOW)))
            buttons = json.loads((row or {}).get("buttons") or "[]")
            idx = reply[0] - 1
            # 「3 号线冲压机漏油」不是点第 3 个按钮：后面带了话的，只有那个按钮要填意见时才算
            if row and (not reply[1] or (0 <= idx < len(buttons) and buttons[idx].get("f"))):
                await self.click(row, idx, user, reply[1], typed=mid)
                return
        ev = inbound_message(mid, chat_id, user, text, chat_type="group" if group else "p2p", mentions_bot=group,
                             create_time=int(d.get("create_time") or 0), images=images)
        await events.on_message(ev)

    async def on_event(self, d: dict, req_id: str = "") -> dict | None:
        """事件（长连接 aibot_event_callback 的 body，或回调解密后的 JSON）。回调模式下返回要放进 HTTP 响应里的
        明文回复（欢迎语、换卡片），没有返回 None。"""
        ev = d.get("event") or {}
        kind = ev.get("eventtype") or ""
        if kind == "template_card_event":
            return await self.on_card_event(d, req_id)
        if kind == "enter_chat":  # 有人当天第一次打开和机器人的单聊：说一句能做什么
            welcome = {"msgtype": "text", "text": {"content": (
                f"你好，我是 {self.bot_name()}。在群里 @我 说要处理的事，我来建单、派人、到点提醒；"
                "私聊我可以查自己手上的单。说「绑定账号」能把你在飞书、钉钉上的账号打通。")}}
            if self.mode() == "ws" and req_id:
                try:
                    await self._request("aibot_respond_welcome_msg", welcome, req_id=req_id)
                except ChannelError as e:
                    log.info("企业微信欢迎语没发出去：%s", e)
                return None
            return welcome
        return None

    async def on_card_event(self, d: dict, req_id: str = "") -> dict | None:
        from .. import db
        tc = (d.get("event") or {}).get("template_card_event") or {}
        _, user, _ = self._chat_of(d)
        m = _ACTION.match(str(tc.get("event_key") or ""))
        row = await self._row(self.wrap(str(tc.get("task_id") or "")))
        if not m or not row or not user:
            log.info("企业微信卡片回调没认出是哪张卡片的哪个按钮：task_id=%s event_key=%s", tc.get("task_id"),
                     tc.get("event_key"))
            return None
        # 同一次点击可能重推：按回调的 msgid 去重
        if d.get("msgid") and not await db.insert_ignore(
                "INSERT OR IGNORE INTO channel_messages(message_id, platform, chat_id, chat_type, user_id, kind, created_at)"
                " VALUES(?,?,?,?,?,?,?)", (self.wrap(d["msgid"]), self.platform, row["chat_id"], row["chat_type"], user,
                                           "event", int(time.time()))):
            return None
        if self.mode() != "callback":
            return await self.click(row, int(m.group(1)), user, req_id=req_id)
        batch = _Batch(row["chat_id"], d.get("response_url") or "")
        token = _BATCH.set(batch)
        try:
            update = await self.click(row, int(m.group(1)), user)
        finally:
            _BATCH.reset(token)
        self._spawn(self._flush(batch))  # 先把换卡片的响应回给企业微信，攒下的文字随后用 response_url 发
        return update

    async def click(self, row: dict, idx: int, operator: str, comment: str = "", typed: str = "",
                    req_id: str = "") -> dict | None:
        """按卡片上第 idx 个按钮（从 0 起）。typed：是有人回复编号点的（他发的那条消息号），结果回一句给他；
        卡片上直接点的：5 秒内把卡片换成新的（长连接用 aibot_respond_update_msg，回调模式返回给 HTTP 响应），
        出错时在会话里说一声。"""
        from .. import events
        buttons = json.loads(row.get("buttons") or "[]")
        if not 0 <= idx < len(buttons):
            if typed:
                await self._answer(typed, f"最近那张卡片上没有第 {idx + 1} 个按钮（有 {len(buttons)} 个）")
            return None
        b = buttons[idx]
        value = dict(b.get("v") or {})
        if comment and b.get("f"):
            value["_form"] = {name: comment for name in b["f"]}
        mid = row["message_id"]
        live = row.get("kind") == "card" and not typed
        cap = self._clicks.setdefault(mid, {"card": None}) if live else None
        where = "" if self._dm_user(row.get("chat_id") or "") else (row.get("chat_id") or "")  # 单聊里的卡片不算哪个群
        task = asyncio.ensure_future(events.on_card_action(value, operator, where, button=not typed))
        try:
            text, kind, new_card = await asyncio.wait_for(asyncio.shield(task), CLICK_BUDGET if live else None)
        except asyncio.TimeoutError:  # 5 秒内换不了卡片了：做完以后有错再说
            self._clicks.pop(mid, None)
            task.add_done_callback(lambda f: self._spawn(self._after_slow_click(row, f, operator)))
            return None
        finally:
            if live:
                self._clicks.pop(mid, None)
        card = new_card if new_card is not None else (cap or {}).get("card")
        update = None
        if card is not None and live:
            c = card_model.of(card)
            names = await _names(markup.mentions(_card_text(c)))
            tc = self._template(c, self._title(c), names, self.local(mid), not self._dm_user(row["chat_id"]))
            update = {"response_type": "update_template_card", "template_card": tc}
            from .. import db
            # 换过的卡片算「最近的」：「回复 1」点它
            await db.execute("UPDATE channel_messages SET buttons=?, digest=?, created_at=? WHERE message_id=?",
                             (json.dumps(self._buttons(c), ensure_ascii=False), _digest(tc), int(time.time()), mid))
            if self.mode() == "ws" and req_id:
                try:
                    await self._request("aibot_respond_update_msg", update, req_id=req_id)
                except ChannelError as e:
                    log.warning("更新企业微信卡片失败：%s", e)
                update = None
        elif card is not None:
            try:
                await self.patch_card(mid, card)
            except ChannelError as e:
                log.warning("更新企业微信卡片失败：%s", e)
        if typed:
            await self._answer(typed, f"「{b.get('t') or idx + 1}」{text}")
        elif kind == "error":
            await self._tell(row, operator, text)
        return update

    async def _after_slow_click(self, row: dict, fut: asyncio.Future, operator: str) -> None:
        if fut.cancelled() or fut.exception() is not None:
            return
        text, kind, _ = fut.result()
        if kind == "error":
            await self._tell(row, operator, text)

    async def _tell(self, row: dict, operator: str, text: str) -> None:
        where = row.get("chat_id") or self.dm_chat(operator)
        try:
            await self.send_text(where, text if self._dm_user(where) else f"{markup.at(operator)} {text}")
        except ChannelError as e:
            log.warning("企业微信按钮结果没发出去：%s", e)

    def _spawn(self, coro, kind: str = "") -> None:
        """在后台处理：登记成后台任务（退出时等它做完，出错记日志），kind 是日志请求号的来源（logsetup.scope）。"""
        from .. import bg, logsetup

        async def run():
            with logsetup.scope(kind):
                await coro

        t = bg.spawn(run(), "wecom_event")
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    # ---------- 回调模式的 HTTP 入口（webhook.py 的 /wecom/callback 调） ----------

    def verify_url(self, signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        """保存回调地址时企业微信发的 GET：验签、解出 echostr 原样回去。不对抛 CryptoError。"""
        return self.crypto().unwrap(signature, timestamp, nonce, echostr)

    async def callback(self, signature: str, timestamp: str, nonce: str, payload: dict) -> dict | None:
        """企业微信推来的 POST：验签解密，消息转后台处理（马上回空包），事件当场处理（点按钮要在 5 秒内回新卡片）。
        返回加密好的回复包，或 None（回空包）。签名、密文不对抛 CryptoError。"""
        cr = self.crypto()
        d = json.loads(cr.unwrap(signature, timestamp, nonce, str(payload.get("encrypt") or "")))
        self.conn["last_callback"] = time.time()
        if d.get("msgtype") == "event":
            reply = await self.on_event(d)
            return cr.wrap(json.dumps(reply, ensure_ascii=False), nonce, timestamp) if reply else None
        if d.get("msgtype") == "stream":  # 流式消息的刷新回调：我们不发流式消息
            return None
        self._spawn(self.callback_message(d), "m")
        return None

    # ---------- 长连接 ----------

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """长连接模式：在主事件循环里起一个任务连企业微信，断了自己重连，连不上不影响飞书。回调模式什么都不做。"""
        if self.mode() != "ws" or (self._task and not self._task.done()):
            return
        try:
            import websockets  # noqa: F401
        except ImportError:
            self.conn["error"] = "没装 websockets（pip install -r requirements.txt）"
            log.error("企业微信：%s", self.conn["error"])
            return
        self._closing = False
        self._task = loop.create_task(self._run(), name="wecom-ws")

    def status(self) -> str:
        m = self.mode()
        if m == "callback":
            at = self.conn["last_callback"]
            return (f"回调模式，最近一次收到回调 {tu.local(at).strftime('%m-%d %H:%M')}" if at
                    else "回调模式，还没收到过回调")
        if m != "ws":
            return ""
        if self._task is None or self._task.done():
            return self.conn["error"] or "长连接没在运行"
        if self._ws is not None and self.conn["connected_at"]:
            return "已连上"
        return self.conn["error"] or "正在连"

    def connected(self) -> bool | None:
        if self.mode() != "ws":  # 回调模式没有连接可看
            return None
        return bool(self._ws is not None and self.conn["connected_at"])

    async def _request(self, cmd: str, body: dict, req_id: str = "", timeout: float = ACK_TIMEOUT) -> dict:
        """发一帧并等回执（回执是同一个 req_id、没有 cmd 的帧）；errcode 不为 0 抛 ChannelError。
        同一个 req_id 的几条（对同一条消息的几次回复）一条一条发，等上一条的回执再发下一条（官方 SDK 也这样）。"""
        ws = self._ws
        if ws is None:
            raise self._err(-1, "企业微信长连接没连上", cmd)
        rid = req_id or f"{cmd}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
        lock = self._locks.setdefault(rid, asyncio.Lock())
        try:
            async with lock:
                fut = asyncio.get_running_loop().create_future()
                self._acks[rid] = fut
                try:
                    await ws.send(json.dumps({"cmd": cmd, "headers": {"req_id": rid}, "body": body}, ensure_ascii=False))
                    frame = await asyncio.wait_for(fut, timeout)
                except asyncio.TimeoutError as e:
                    raise self._err(-1, f"等企业微信回执超时（{timeout} 秒）", cmd) from e
                except ChannelError:
                    raise
                except Exception as e:  # noqa: BLE001  连接断了等
                    raise self._err(-1, f"{e.__class__.__name__}: {e}", cmd) from e
                finally:
                    self._acks.pop(rid, None)
        finally:
            if not req_id:
                self._locks.pop(rid, None)
        code = int(frame.get("errcode") or 0)
        if code:
            raise self._err(code, str(frame.get("errmsg") or ""), cmd)
        return frame

    async def _run(self) -> None:
        import websockets
        s = get_settings()
        delay = 1.0
        while not self._closing:
            kicked = False
            try:
                async with websockets.connect(s.wecom_ws_url, open_timeout=15, ping_interval=None, close_timeout=5,
                                              max_size=16 * 1024 * 1024) as ws:
                    await self._subscribe(ws)
                    self._ws, self._missed = ws, 0
                    self.conn.update(connected_at=time.time(), error="")
                    log.info("企业微信长连接已连上")
                    delay = 1.0
                    hb = asyncio.create_task(self._heartbeat(ws))
                    try:
                        async for raw in ws:
                            if self._on_frame(raw):
                                kicked = True
                                break
                    finally:
                        hb.cancel()
            except asyncio.CancelledError:
                raise
            except ChannelError as e:  # 订阅失败：多半是 BotID、Secret 不对，或后台没选长连接
                self.conn["error"] = f"订阅失败 {e.code} {e.msg}（检查 WECOM_BOT_ID、WECOM_BOT_SECRET，机器人要开 API 模式、选长连接）"
                delay = max(delay, 60.0)
            except Exception as e:  # noqa: BLE001  网络断了、握手失败
                self.conn["error"] = f"连接断了：{e.__class__.__name__} {e}".strip()
            finally:
                self._ws = None
                self.conn["connected_at"] = 0.0
                for fut in list(self._acks.values()):
                    if not fut.done():
                        fut.set_exception(self._err(-1, "企业微信长连接断了", "ws"))
            if self._closing:
                break
            if kicked:
                self.conn["error"] = ("被同一个机器人的另一个长连接顶掉了（同时只能有一个连接：别处是不是也在跑 Collie？），"
                                      f"{KICKED_WAIT // 60} 分钟后再连")
                log.warning("企业微信：%s", self.conn["error"])
                await asyncio.sleep(KICKED_WAIT)
                continue
            log.warning("企业微信长连接：%s，%.0f 秒后重连", self.conn["error"], delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def _subscribe(self, ws) -> None:
        """连上后先发订阅（aibot_subscribe，带 BotID 和 Secret），等它的回执。"""
        s = get_settings()
        rid = f"aibot_subscribe_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
        await ws.send(json.dumps({"cmd": "aibot_subscribe", "headers": {"req_id": rid},
                                  "body": {"bot_id": s.wecom_bot_id, "secret": s.wecom_bot_secret}}))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            raw = await asyncio.wait_for(ws.recv(), max(0.1, deadline - time.monotonic()))
            frame = json.loads(raw)
            if (frame.get("headers") or {}).get("req_id") == rid and not frame.get("cmd"):
                code = int(frame.get("errcode") or 0)
                if code:
                    raise self._err(code, str(frame.get("errmsg") or ""), "aibot_subscribe")
                return
        raise self._err(-1, "10 秒没等到订阅回执", "aibot_subscribe")

    async def _heartbeat(self, ws) -> None:
        """每 30 秒 ping 一次；连着两次没回就当连接死了，关掉重连。"""
        while True:
            await asyncio.sleep(HEARTBEAT)
            if self._missed >= 2:
                log.warning("企业微信长连接两次心跳没回，重连")
                await ws.close()
                return
            self._missed += 1
            try:
                await ws.send(json.dumps({"cmd": "ping", "headers": {"req_id": f"ping_{int(time.time() * 1000)}"}}))
            except Exception:  # noqa: BLE001  连接已经断了，交给主循环
                return

    def _on_frame(self, raw) -> bool:
        """处理一帧。返回 True 表示被顶掉了（disconnected_event），要断开。"""
        try:
            frame = json.loads(raw)
        except ValueError:
            log.info("企业微信长连接收到认不出的帧：%s", str(raw)[:200])
            return False
        cmd = frame.get("cmd") or ""
        rid = (frame.get("headers") or {}).get("req_id") or ""
        body = frame.get("body") or {}
        if cmd == "aibot_msg_callback":
            self._spawn(self.on_message(body, req_id=rid), "m")
        elif cmd == "aibot_event_callback":
            if (body.get("event") or {}).get("eventtype") == "disconnected_event":
                return True
            self._spawn(self.on_event(body, req_id=rid), "e")
        elif rid.startswith("ping"):
            self._missed = 0
        elif rid in self._acks:
            fut = self._acks[rid]
            if not fut.done():
                fut.set_result(frame)
        else:
            log.debug("企业微信长连接收到没人等的帧：%s", str(frame)[:200])
        return False
