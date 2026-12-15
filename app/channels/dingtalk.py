"""钉钉渠道：企业内部应用的机器人，Stream 模式（官方 dingtalk-stream SDK，长连接收消息和卡片回调，不需要公网地址）。

编号：群是 ding:{openConversationId}（cid 开头），人是 ding:{userId}（企业里的 userid，消息里的 senderStaffId），
收到的消息是 ding:{msgId}，发出的文字是 ding:{processQueryKey}，发出的卡片是 ding:{outTrackId}（我们自己生成）。
钉钉接口不认「回复某条消息」「改某条消息」，所以发出和收到的消息都记在 channel_messages 表里（消息号 -> 群或私聊对象、
卡片上的按钮）：回复就是发到同一个群，改卡片按 outTrackId 更新，「回复 1」按表里记的按钮回调。

接口路径和字段按官方 SDK 源码核对（dingtalk_stream 0.24.3；alibabacloud_dingtalk 2.2 里 robot_1_0、im_1_0、card_1_0、
oauth2_1_0 的请求和返回模型），钉钉开放平台的文档页抓不下来，没逐页对过，也还没在真实钉钉里跑过：
  换 token     POST api.dingtalk.com/v1.0/oauth2/accessToken {appKey, appSecret} -> accessToken、expireIn（秒）
  群里发消息    POST /v1.0/robot/groupMessages/send {robotCode, openConversationId, msgKey, msgParam（JSON 字符串）}
               -> processQueryKey；msgKey 用 sampleText {"content"}、sampleMarkdown {"title", "text"}
  私信         POST /v1.0/robot/oToMessages/batchSend {robotCode, userIds, msgKey, msgParam}
               -> processQueryKey、invalidStaffIdList、flowControlledStaffIdList
  卡片         POST /v1.0/card/instances/createAndDeliver {cardTemplateId, outTrackId, cardData.cardParamMap,
               callbackType STREAM, userIdType 1, openSpaceId dtv1.card//IM_GROUP.{cid} 或 dtv1.card//IM_ROBOT.{userId},
               imGroupOpenDeliverModel {robotCode, atUserIds {userId: 名字}} 或 imRobotOpenDeliverModel {spaceType, robotCode}}
               -> result.deliverResults[].success、errorMsg；更新 PUT /v1.0/card/instances {outTrackId, cardData, cardUpdateOptions}
  群信息       POST /v1.0/im/groups/baseInfos/query {openConversationId} -> result.title
  群成员       POST /v1.0/im/sceneGroups/members/batchQuery {openConversationId, maxResults, nextToken}
               -> memberUserIds、staffIdNickMap、hasMore、nextToken（普通群能不能读，没实测；读不到就用发过言的人）
  下载图片     POST /v1.0/robot/messageFiles/download {downloadCode, robotCode} -> downloadUrl
  通讯录       POST oapi.dingtalk.com/topapi/v2/user/get?access_token= {userid} -> result.name、mobile、email、org_email
               （旧版接口，不在上面那个 SDK 里，按记得的官方写法写的，最没把握）
  收消息       Stream 回调 topic /v1.0/im/bot/messages/get（ChatbotMessage：msgId、conversationId、conversationType
               1 单聊 2 群聊、conversationTitle、senderStaffId、senderNick、isInAtList、atUsers、chatbotUserId、
               msgtype text / picture / richText、sessionWebhook、sessionWebhookExpiredTime）
  卡片回调     Stream 回调 topic /v1.0/card/instances/callback（outTrackId、userId、content）。点的是哪个按钮按官方
               示例的写法从 content.cardPrivateData.actionIds 取，没实测，认不出时日志里留下原样

钉钉的限制（docs/SETUP.md「钉钉」写清了）：
- 机器人只收得到 @ 它的群消息和单聊消息，钉钉群不能自动识别整段聊天（能力表里没有 read_all）：
  降级为 @Collie 建单、问答，以及卡片按钮流转。
- 机器人在普通群里不能建群、拉人、改群名：不建抢修群，改派给不在群里的人时私信通知他。
- 用接口发的群消息不能真正 @ 人：要 @ 人的文字，有人刚 @ 过 Collie（那条消息带的 sessionWebhook 还没过期）就用它发，
  能 @ 到；否则发成卡片、投放时 @ 他们（atUserIds）；卡片也发不了，只写「@名字」。
- 卡片里没有输入框：审批意见、会商结论这类，@Collie 回复「编号 意见」，比如「@Collie 1 同意，注意二次确认」。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid

import httpx

from .. import net, ops
from ..config import get_settings
from . import card as card_model
from . import markup
from .common import (REPLY_WINDOW, ApiChannel, card_text as _card_text, digest as _digest, localize, localize_card,
                     names as _names, reply_target)
from .base import ChannelError, inbound_message
from .voice import current_voice, label_text, label_title

log = logging.getLogger(__name__)

API = "https://api.dingtalk.com"
OAPI = "https://oapi.dingtalk.com"
# 钉钉 SDK 里 AIMarkdownCardInstance 用的通用卡片模板（dingtalk_stream/card_instance.py）：
# 变量 msgTitle、staticMsgContent（markdown）、flowStatus（3 是完成）、sys_full_json_obj 里的 msgButtons（request 为真的按钮回传）
DEFAULT_CARD_TEMPLATE = "382e4302-551d-4880-bf29-a30acfab2e71.schema"
WEBHOOK_MARGIN = 60          # sessionWebhook 过期前 1 分钟就不用了
WEBHOOK_KV = "ding_webhook:"  # 拆成多进程时 sessionWebhook 记进 kv（键后面接群号）
CORP_KV = "dingtalk_corp_id"   # 机器人所在企业的 corpId（手机工作台在钉钉里免登要用，见 app/mobile/auth.py）
MEMBERS_RETRY = 3600         # 读群成员失败后，一小时内不再试（每条 @ 消息都会触发读群）
MAX_DEPARTMENTS = 5000      # 导入通讯录最多找多少个部门
USER_NOT_FOUND = {60121}     # 通讯录里找不到这个人（离职、外部联系人）
TOKEN_EXPIRED = {40014, 42001}
_COLORS = {"grey": "#8F959E", "gray": "#8F959E", "red": "#F54A45", "green": "#34C724", "orange": "#FF8800",
           "yellow": "#FFC60A", "blue": "#3370FF", "wathet": "#3370FF", "turquoise": "#2DBEAB", "purple": "#7F3BF5"}
_BUTTON_COLORS = {"primary": "blue", "danger": "red"}
_ACTION = re.compile(r"^b(\d{1,2})$")


def _log_failure(fut) -> None:
    if not fut.cancelled() and fut.exception() is not None:
        log.error("处理钉钉事件出错", exc_info=fut.exception())


def _content(d: dict) -> tuple[str, list[str]]:
    """收到的消息 -> （文字, 图片的下载编号）。图片由 inbound_message 写成「[图片]」。"""
    t = d.get("msgtype") or ""
    c = d.get("content") or {}
    if isinstance(c, str):
        try:
            c = json.loads(c)
        except ValueError:
            c = {}
    if t == "text":
        return ((d.get("text") or {}).get("content") or "").strip(), []
    if t == "picture":
        return "", [c["downloadCode"]] if c.get("downloadCode") else []
    if t == "richText":
        parts, images = [], []
        for x in c.get("richText") or []:
            if x.get("text"):
                parts.append(x["text"])
            code = x.get("downloadCode") or x.get("pictureDownloadCode")
            if code:
                images.append(code)
        return "".join(parts).strip(), images[:3]
    if t == "audio" and c.get("recognition"):  # 语音消息带的转写（SDK 里没有这个字段，按开放平台的消息格式写的）
        return str(c["recognition"]).strip(), []
    if t == "file":
        return f"[文件 {c.get('fileName') or ''}]", []
    return {"audio": "[语音]", "video": "[视频]"}.get(t, f"[{t or '消息'}]"), []


class DingTalkChannel(ApiChannel):
    platform = "dingtalk"
    label = "钉钉"
    prefix = "ding:"

    def __init__(self) -> None:
        self._http: httpx.AsyncClient | None = None
        self._token: dict = {}
        self._webhooks: dict[str, tuple[str, float]] = {}  # 群 -> (sessionWebhook, 过期时刻)
        self._titles: dict[str, str] = {}                   # 群 -> 消息里带的群名
        self._external: set[str] = set()                    # 有别的企业的人说过话的群
        self._members_failed: dict[str, float] = {}
        self._p2p: dict[str, str] = {}                      # 单聊会话 -> 对方
        self._card_ok = True                                # 卡片模板不能用时，本次运行改发文字
        self._corp_id = ""                                  # 记进 kv 的 corpId（变了才再写）
        self._thread: threading.Thread | None = None
        self._stream_cli = None  # SDK 的 Stream 客户端（看它的 websocket 是不是开着）
        self.stream = {"connected_at": 0.0, "error": ""}

    # ---------- 配置和能力 ----------

    def configured(self) -> bool:
        s = get_settings()
        return bool(s.dingtalk_client_id and s.dingtalk_client_secret)

    def template(self) -> str:
        t = get_settings().dingtalk_card_template
        return "" if t.lower() == "off" else (t or DEFAULT_CARD_TEMPLATE)

    def cards_on(self) -> bool:
        return self._card_ok and bool(self.template())

    @property
    def capabilities(self) -> frozenset[str]:
        # 不能：建群、拉人、改群名、读全部群消息、卡片里的输入框（意见用「回复 1 意见」）
        base = {"dm", "download"}
        return frozenset(base | {"card", "patch", "buttons"} if self.cards_on() else base)

    def robot_code(self) -> str:
        s = get_settings()
        return s.dingtalk_robot_code or s.dingtalk_client_id

    # ---------- 调接口 ----------

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def token(self, force: bool = False) -> str:
        if not force and self._token.get("value") and self._token.get("expires", 0) > time.time() + 120:
            return self._token["value"]
        s = get_settings()
        path = "/v1.0/oauth2/accessToken"
        try:
            r = await net.request(self.http(), "POST", f"{API}{path}", retry=True,
                                  json={"appKey": s.dingtalk_client_id, "appSecret": s.dingtalk_client_secret})
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            ops.failed("dingtalk", f"拿 token 时 {e.__class__.__name__}: {e}")
            raise self._err(-1, f"{e.__class__.__name__}: {e}", path) from e
        if r.status_code >= 400 or not data.get("accessToken"):
            ops.failed("dingtalk", f"拿 token 出错 HTTP {r.status_code} {data.get('code') or ''}")
            raise self._err(r.status_code, f"{data.get('code') or ''} {data.get('message') or ''}".strip(), path)
        self._token = {"value": data["accessToken"], "expires": time.time() + int(data.get("expireIn") or 7200)}
        return self._token["value"]

    async def api(self, method: str, path: str, body: dict | None = None, retry: bool | None = None) -> dict:
        """新版接口（api.dingtalk.com/v1.0）：token 放请求头；出错是 HTTP 4xx/5xx 加 {code, message}。
        retry：发出去以后没拿到结果时能不能重发（见 net.request）。"""
        refreshed = limited = 0
        while True:
            t = await self.token(force=refreshed == 1)
            refreshed = 2 if refreshed else 0  # 1：这次要换新 token；2：换过了，限流重试时不再换
            try:
                r = await net.request(self.http(), method, f"{API}{path}", retry=retry, json=body,
                                      headers={"x-acs-dingtalk-access-token": t})
            except httpx.HTTPError as e:
                ops.failed("dingtalk", f"{e.__class__.__name__}: {e}")
                raise self._err(-1, f"{e.__class__.__name__}: {e}", path) from e
            try:
                data = r.json() if r.content else {}
            except ValueError:
                if r.status_code >= 500:
                    ops.failed("dingtalk", f"HTTP {r.status_code}")
                raise self._err(r.status_code, r.text[:300], path)
            d = data if isinstance(data, dict) else {}
            if r.status_code == 401 and not refreshed:
                refreshed = 1
                continue
            # 限流：新版接口报 HTTP 429（net.request 已经重试过）或者 code 里带 QpsLimit（按钉钉文档写的，没实测）
            if "QpsLimit" in str(d.get("code") or "") and limited < get_settings().http_retries:
                await asyncio.sleep(net.backoff(limited))
                limited += 1
                continue
            if r.status_code >= 500 or r.status_code == 401:
                ops.failed("dingtalk", f"HTTP {r.status_code} {d.get('code') or ''}")
            else:
                ops.ok("dingtalk")
            if r.status_code >= 400:
                raise self._err(r.status_code, f"{d.get('code') or ''} {d.get('message') or ''}".strip(), path)
            return d

    async def oapi(self, path: str, body: dict, retry: bool | None = None) -> dict:
        """旧版接口（oapi.dingtalk.com）：token 放查询参数 access_token；出错是 errcode 不为 0。"""
        refreshed = limited = 0
        while True:
            t = await self.token(force=refreshed == 1)
            refreshed = 2 if refreshed else 0  # 1：这次要换新 token；2：换过了，限流重试时不再换
            try:
                r = await net.request(self.http(), "POST", f"{OAPI}{path}", retry=retry, params={"access_token": t},
                                      json=body)
                data = r.json()
            except (httpx.HTTPError, ValueError) as e:
                ops.failed("dingtalk", f"{e.__class__.__name__}: {e}")
                raise self._err(-1, f"{e.__class__.__name__}: {e}", path) from e
            code = int(data.get("errcode") or 0)
            if code in TOKEN_EXPIRED and not refreshed:
                refreshed = 1
                continue
            if code in net.RATE_LIMITED["dingtalk"] and limited < get_settings().http_retries:
                await asyncio.sleep(net.backoff(limited))
                limited += 1
                continue
            if code in TOKEN_EXPIRED:
                ops.failed("dingtalk", f"token 刷新后仍失败 {code}")
            else:
                ops.ok("dingtalk")
            if code:
                raise self._err(code, str(data.get("errmsg") or ""), path)
            return data

    # ---------- 消息记录（channel_messages） ----------

    async def _record(self, message_id: str, chat_id: str, user_id: str, kind: str, chat_type: str = "group",
                      buttons: list | None = None, digest: str = "") -> None:
        from .. import db
        await db.execute(
            "INSERT OR REPLACE INTO channel_messages(message_id, platform, chat_id, chat_type, user_id, kind, buttons,"
            " digest, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (message_id, self.platform, chat_id, chat_type, user_id, kind,
             json.dumps(buttons, ensure_ascii=False) if buttons else "", digest, int(time.time())))

    async def _dm_user(self, chat_id: str) -> str:
        """chat_id 是不是一个单聊会话（有人私聊过 Collie）；是的话返回对方。"""
        if chat_id in self._p2p:
            return self._p2p[chat_id]
        from .. import db
        row = await db.fetchone("SELECT user_id FROM channel_messages WHERE chat_id=? AND chat_type='p2p' "
                                "ORDER BY created_at DESC LIMIT 1", (chat_id,))
        if row and row["user_id"]:
            self._p2p[chat_id] = row["user_id"]
            return row["user_id"]
        return ""

    # ---------- 文字的写法 ----------

    def _render(self, text: str, names: dict[str, str], ids: bool = False, md: bool = True,
                keep_at: bool = False) -> str:
        """飞书写法 -> 钉钉的。ids：@ 写成「@userId」（配合 atUserIds，钉钉显示成名字并提醒）；
        md：颜色换成钉钉 markdown 的 <font color=#…>，否则去掉颜色和加粗；keep_at：@ 原样留着（交给 _group_text 去 @）。"""
        def mention(uid: str) -> str:
            if keep_at:
                return f"\x03{uid}\x04"
            if uid == "all":
                return "@所有人"
            if ids and uid.startswith(self.prefix):
                return f"@{self.local(uid)}"
            return f"@{names.get(uid) or '同事'}"

        out = markup.render(text, mention, lambda c, body: f"\x00{_COLORS.get(c.lower(), c)}\x01{body}\x02" if md else body)
        if keep_at:
            out = re.sub(r"\x03([^\x04]*)\x04", lambda m: markup.at(m.group(1)), out)
        if not md:
            return out.replace("**", "")
        return re.sub(r"\x00([^\x01]*)\x01(.*?)\x02", r"<font color=\1>\2</font>", out, flags=re.S)

    def _message(self, text: str, names: dict[str, str], ids: bool = False) -> tuple[str, dict]:
        """一段文字 -> （msgKey, msgParam）。带加粗、颜色、链接的发 markdown（换行写成硬换行），其余发纯文字。"""
        if any(x in text for x in ("**", "<font", "](")):
            body = self._render(text, names, ids).replace("\n", "  \n")
            first = self._render(text.split("\n", 1)[0], names, md=False).strip()
            return "sampleMarkdown", {"title": (first or self.bot_name())[:30], "text": body}
        return "sampleText", {"content": self._render(text, names, ids, md=False)}

    # ---------- 发消息 ----------

    async def send_text(self, chat_id: str, text: str) -> str:
        text = label_text(text, current_voice())
        user = await self._dm_user(chat_id)
        if user:
            return await self.send_to_user(user, text)
        return await self._group_text(chat_id, text)

    async def reply_text(self, message_id: str, text: str) -> str:
        row = await self._row(message_id)
        if not row:
            raise self._err(-1, "不知道这条消息在哪个群（消息记录过期了？）", "reply")
        text = label_text(text, current_voice())
        if row["chat_type"] == "p2p" or not row["chat_id"]:
            return await self.send_to_user(row["user_id"], text)
        # 飞书的回复会引用原消息；钉钉没有，回复别人的提问时 @ 他一下
        if row["kind"] == "in" and row["user_id"] and row["user_id"] not in markup.mentions(text):
            text = f"{markup.at(row['user_id'])} {text}"
        return await self._group_text(row["chat_id"], text)

    async def _group_text(self, chat_id: str, text: str) -> str:
        text = localize(text, self.platform)  # 别的平台的账号换成他的钉钉账号；没有钉钉账号的只写名字
        at = [x for x in markup.mentions(text) if x == "all" or x.startswith(self.prefix)]
        names = await _names(markup.mentions(text))
        if at:
            mid = await self._via_webhook(chat_id, text, at, names)
            if mid:
                return mid
            if self.cards_on():  # 接口发的文字 @ 不到人：发成一张只有正文的卡片，投放时 @ 他们
                try:
                    who = {self.local(x): names.get(x, "") for x in at if x != "all"}
                    if "all" in at:
                        who["@ALL"] = "@ALL"  # SDK 里 @所有人 的写法
                    return await self._deliver_card(chat_id, "", card_model.Card(blocks=[card_model.Markdown(text)]),
                                                    at=who, names=names)
                except ChannelError as e:
                    if e.code == -1:
                        raise
                    log.info("钉钉群 %s 用卡片 @ 人没发出去（%s），改发文字", chat_id, e)
        key, param = self._message(text, names)
        path = "/v1.0/robot/groupMessages/send"
        d = await self.api("POST", path, {"robotCode": self.robot_code(), "openConversationId": self.local(chat_id),
                                          "msgKey": key, "msgParam": json.dumps(param, ensure_ascii=False)})
        mid = self.wrap(d.get("processQueryKey") or f"gm{uuid.uuid4().hex}")
        await self._record(mid, chat_id, "", "text")
        return mid

    async def _via_webhook(self, chat_id: str, text: str, at: list[str], names: dict[str, str]) -> str:
        """有人刚 @ 过 Collie：用那条消息带的 sessionWebhook 发，能真正 @ 到人。过期了或发失败返回空串。"""
        from .. import cluster, db
        url, expires = self._webhooks.get(chat_id, ("", 0.0))
        if (not url or expires < time.time() + WEBHOOK_MARGIN) and cluster.shared():
            # 拆成多进程时消息是收消息的进程收的：它记进库的 sessionWebhook 别的进程（worker 发提醒）也能用
            got = await db.kv_get(f"{WEBHOOK_KV}{chat_id}")
            if isinstance(got, list) and len(got) == 2:
                url, expires = str(got[0]), float(got[1] or 0)
        if not url or expires < time.time() + WEBHOOK_MARGIN:
            return ""
        key, param = self._message(text, names, ids=True)
        body = {"at": {"atUserIds": [self.local(x) for x in at if x != "all"], "isAtAll": "all" in at}}
        if key == "sampleMarkdown":
            body.update(msgtype="markdown", markdown=param)
        else:
            body.update(msgtype="text", text=param)
        try:
            r = await self.http().post(url, json=body)
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            log.info("钉钉 sessionWebhook 发送失败：%s", e)
            return ""
        if r.status_code >= 400 or int(data.get("errcode") or 0):
            log.info("钉钉 sessionWebhook 发送失败：%s %s", r.status_code, str(data)[:200])
            self._webhooks.pop(chat_id, None)
            if cluster.shared():
                await db.execute("DELETE FROM kv WHERE key=?", (f"{WEBHOOK_KV}{chat_id}",))
            return ""
        mid = self.wrap(f"wh{uuid.uuid4().hex}")  # webhook 不回消息号，自己编一个
        await self._record(mid, chat_id, "", "text")
        return mid

    async def send_to_user(self, user_id: str, msg) -> str:
        if not isinstance(msg, str):
            return await self._card_or_text("", user_id, card_model.of(msg))
        text = label_text(msg, current_voice())
        names = await _names(markup.mentions(text))
        key, param = self._message(text, names)
        uid = self.local(user_id)
        path = "/v1.0/robot/oToMessages/batchSend"
        d = await self.api("POST", path, {"robotCode": self.robot_code(), "userIds": [uid], "msgKey": key,
                                          "msgParam": json.dumps(param, ensure_ascii=False)})
        if uid in (d.get("invalidStaffIdList") or []):
            raise self._err(400, "这个人不是本企业成员，或不在应用的可见范围里", path)
        if uid in (d.get("flowControlledStaffIdList") or []):
            raise self._err(429, "给这个人发得太频繁，被钉钉限流了", path)
        mid = self.wrap(d.get("processQueryKey") or f"dm{uuid.uuid4().hex}")
        await self._record(mid, "", user_id, "text")
        return mid

    # ---------- 卡片 ----------

    async def send_card(self, chat_id: str, card) -> str:
        user = await self._dm_user(chat_id)
        if user:
            return await self._card_or_text("", user, card_model.of(card))
        return await self._card_or_text(chat_id, "", card_model.of(card))

    async def reply_card(self, message_id: str, card) -> str:
        row = await self._row(message_id)
        if not row:
            raise self._err(-1, "不知道这条消息在哪个群（消息记录过期了？）", "reply")
        if row["chat_type"] == "p2p" or not row["chat_id"]:
            return await self._card_or_text("", row["user_id"], card_model.of(card))
        return await self._card_or_text(row["chat_id"], "", card_model.of(card))

    def _card_params(self, c: card_model.Card, title: str, names: dict[str, str], group: bool) -> dict:
        """中间结构 -> 通用卡片模板的变量（都是字符串）。"""
        parts: list[str] = []
        for b in c.blocks:
            if isinstance(b, card_model.Markdown):
                if b.text.strip():
                    parts.append(self._render(b.text, names).replace("\n", "  \n"))
            elif isinstance(b, card_model.Fields):
                parts.append("  \n".join(f"**{self._render(k, names)}**：{self._render(v, names)}".replace("\n", "；")
                                         if k else self._render(v, names) for k, v in b.items))
            elif isinstance(b, card_model.Note):
                parts.append(f"<font color={_COLORS['grey']}>{self._render(b.text, names, md=False)}</font>")
        hint = self._hint(c, group)
        if hint:
            parts.append(f"<font color={_COLORS['grey']}>{hint}</font>")
        buttons = [{"text": b.text[:20], "color": _BUTTON_COLORS.get(b.style, "gray"), "id": f"b{i}", "request": True}
                   for i, b in enumerate(c.buttons())]
        sys_obj = {"order": ["msgTitle", "staticMsgContent", "msgButtons"], "msgButtons": buttons}
        return {"msgTitle": title, "staticMsgContent": "\n\n".join(parts), "flowStatus": "3",
                "sys_full_json_obj": json.dumps(sys_obj, ensure_ascii=False)}

    def _as_text(self, c: card_model.Card, title: str, names: dict[str, str], group: bool) -> str:
        """卡片退化成文字：按钮写成「回复 1 确认建单」。"""
        c2 = card_model.Card(title=title, color=c.color, blocks=c.blocks)
        text, buttons = card_model.to_text(c2, md=lambda t: self._render(t, names, keep_at=True))
        if buttons and group:
            text += f"\n（在群里回复要先 @{self.bot_name()}，比如「@{self.bot_name()} 1」）"
        return text

    async def _card_or_text(self, chat_id: str, user_id: str, c: card_model.Card) -> str:
        """发一张卡片（群或私信）；模板不能用就发成文字，按钮写成「回复 1」。"""
        v = current_voice()
        title = label_title(c.title, v) if c.title else (v.name if v else "")
        c = localize_card(c, self.platform)
        ids = [x for x in markup.mentions(_card_text(c)) if x.startswith(self.prefix)]
        names = await _names(markup.mentions(_card_text(c)))
        # 和飞书卡片里的 @ 一样提醒到人：发到群里时 @ 卡片上提到的人
        at = {self.local(x): names.get(x, "") for x in ids} if chat_id else None
        if self.cards_on():
            try:
                return await self._deliver_card(chat_id, user_id, c, title=title, at=at, names=names)
            except ChannelError as e:
                if e.code == -1:
                    raise
                if e.code in (403, 404) or "emplate" in e.msg:  # 没权限、模板不存在：这次运行都别再试
                    self._card_ok = False
                    log.warning("钉钉卡片发不出去（%s），本次运行改发文字；检查卡片权限和 DINGTALK_CARD_TEMPLATE_ID", e)
                else:
                    log.info("钉钉卡片没发出去（%s），这张改发文字", e)
        text = self._as_text(c, title, names, group=bool(chat_id))
        mid = await (self._group_text(chat_id, text) if chat_id else self.send_to_user(user_id, text))
        await self._record(mid, chat_id, user_id, "text", buttons=self._buttons(c), digest=_digest(text))
        return mid

    async def _deliver_card(self, chat_id: str, user_id: str, c: card_model.Card, title: str = "",
                            at: dict[str, str] | None = None, names: dict[str, str] | None = None) -> str:
        if names is None:
            names = await _names(markup.mentions(_card_text(c)))
        params = self._card_params(c, title, names, group=bool(chat_id))
        out_id = await self.create_card(chat_id, user_id, params, at)
        mid = self.wrap(out_id)
        await self._record(mid, chat_id, user_id, "card", buttons=self._buttons(c), digest=_digest(params))
        return mid

    async def create_card(self, chat_id: str, user_id: str, params: dict, at: dict[str, str] | None = None) -> str:
        """建卡片并投放到群（chat_id）或和机器人的单聊（user_id），返回 outTrackId。不记库（体检也用）。"""
        out_id = f"collie{uuid.uuid4().hex}"
        body: dict = {"cardTemplateId": self.template(), "outTrackId": out_id, "callbackType": "STREAM",
                      "userIdType": 1, "cardData": {"cardParamMap": params}}
        if chat_id:
            deliver = {"robotCode": self.robot_code()}
            if at:
                deliver["atUserIds"] = {k: v or k for k, v in at.items()}
            body.update(openSpaceId=f"dtv1.card//IM_GROUP.{self.local(chat_id)}",
                        imGroupOpenSpaceModel={"supportForward": True}, imGroupOpenDeliverModel=deliver)
        else:
            body.update(openSpaceId=f"dtv1.card//IM_ROBOT.{self.local(user_id)}",
                        imRobotOpenSpaceModel={"supportForward": True},
                        imRobotOpenDeliverModel={"spaceType": "IM_ROBOT", "robotCode": self.robot_code()})
        path = "/v1.0/card/instances/createAndDeliver"
        d = await self.api("POST", path, body)
        failed = [x for x in (d.get("result") or {}).get("deliverResults") or [] if not x.get("success")]
        if failed:
            raise self._err(400, str(failed[0].get("errorMsg") or "卡片投放失败"), path)
        return out_id

    async def update_card(self, out_id: str, params: dict) -> None:
        await self.api("PUT", "/v1.0/card/instances", {"outTrackId": out_id, "userIdType": 1,
                                                       "cardData": {"cardParamMap": params},
                                                       "cardUpdateOptions": {"updateCardDataByKey": True}},
                       retry=True)  # 改成同样的内容，做两遍无妨

    async def patch_card(self, message_id: str, card) -> None:
        row = await self._row(message_id)
        if not row:
            raise self._err(-1, "找不到这张卡片（消息记录过期了？）", "patch")
        c = localize_card(card_model.of(card), self.platform)
        v = current_voice()
        title = label_title(c.title, v) if c.title else (v.name if v else "")
        names = await _names(markup.mentions(_card_text(c)))
        from .. import db
        if row["kind"] == "card":
            params = self._card_params(c, title, names, group=bool(row["chat_id"]))
            digest = _digest(params)
            if digest == row["digest"]:
                return
            await self.update_card(self.local(message_id), params)
            # 更新过的卡片算「最近的」：「回复 1」点它（比如刚变成待验收、多了「验收通过」）
            await db.execute("UPDATE channel_messages SET buttons=?, digest=?, created_at=? WHERE message_id=?",
                             (json.dumps(self._buttons(c), ensure_ascii=False), digest, int(time.time()), message_id))
            return
        # 当初发成了文字：钉钉改不了已发的消息，内容变了就再发一条（按钮对应记到新消息上）
        text = self._as_text(c, title, names, group=bool(row["chat_id"]))
        digest = _digest(text)
        if digest == row["digest"]:
            return
        mid = await (self._group_text(row["chat_id"], text) if row["chat_id"] else self.send_to_user(row["user_id"], text))
        await self._record(mid, row["chat_id"], row["user_id"], "text", buttons=self._buttons(c), digest=digest)
        await db.execute("UPDATE channel_messages SET digest=?, buttons='' WHERE message_id=?", (digest, message_id))

    # ---------- 图片、通讯录、群 ----------

    async def download_resource(self, message_id: str, key: str, kind: str = "image",
                                max_bytes: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
        try:
            d = await self.api("POST", "/v1.0/robot/messageFiles/download", {"downloadCode": key,
                                                                             "robotCode": self.robot_code()},
                               retry=True)  # 只读
            url = d.get("downloadUrl") or ""
            if not url:
                return b"", ""
            async with self.http().stream("GET", url) as r:
                mime = r.headers.get("content-type", "").split(";")[0]
                if r.status_code != 200:
                    log.warning("下载钉钉图片失败：HTTP %s", r.status_code)
                    return b"", ""
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        log.info("图片超过 %s 字节，不看", max_bytes)
                        return b"", ""
                return bytes(buf), mime or "image/jpeg"
        except (ChannelError, httpx.HTTPError) as e:
            log.warning("下载钉钉图片出错：%s", e)
            return b"", ""

    async def user_contacts(self, user_ids: list[str]) -> dict[str, dict]:
        """统一身份用：通讯录里的手机号、邮箱（企业邮箱 org_email 优先）。一次查一个人；
        要开通讯录「成员信息读权限」和手机号、邮箱的字段权限，没开的字段不返回（按官方文档写，没实测）。"""
        out: dict[str, dict] = {}
        for uid in [x for x in user_ids if x][:50]:
            try:
                d = await self.oapi("/topapi/v2/user/get", {"userid": self.local(uid), "language": "zh_CN"}, retry=True)
            except ChannelError as e:
                if e.code in USER_NOT_FOUND:
                    continue
                raise
            r = d.get("result") or {}
            out[uid] = {"name": r.get("name") or "", "mobile": r.get("mobile") or "",
                        "email": r.get("org_email") or r.get("email") or ""}
        return out

    async def directory(self):
        """配置向导「导入通讯录」：从根部门（1）往下找全部子部门（topapi/v2/department/listsubid），逐个部门分页列成员
        （topapi/v2/user/list，一页 100 人，带手机号、邮箱：要开对应的字段权限，没开的不返回）。
        通讯录权限范围要包含根部门（全部员工），只授权了部分部门时根部门读不到、整次导入报错。每查一个部门给出一个空的 {}。
        旧版通讯录接口，按记得的官方写法写的，没实测。"""
        depts, i = [1], 0
        known = {1}
        while i < len(depts) and len(depts) < MAX_DEPARTMENTS:
            d = await self.oapi("/topapi/v2/department/listsubid", {"dept_id": depts[i]}, retry=True)
            for x in (d.get("result") or {}).get("dept_id_list") or []:
                if x not in known:
                    known.add(x)
                    depts.append(x)
            i += 1
            yield {}  # 空的一项：让调用方知道还在干活（部门多时半天出不来一个人），它跳过没有 user_id 的
        done: set[str] = set()
        for dep in depts:
            yield {}
            cursor = 0
            for _ in range(1000):
                d = await self.oapi("/topapi/v2/user/list", {"dept_id": dep, "cursor": cursor, "size": 100,
                                                             "language": "zh_CN"}, retry=True)
                r = d.get("result") or {}
                for u in r.get("list") or []:
                    uid = u.get("userid") or ""
                    if uid and uid not in done:
                        done.add(uid)
                        yield {"user_id": self.wrap(uid), "name": u.get("name") or "", "mobile": u.get("mobile") or "",
                               "email": u.get("org_email") or u.get("email") or ""}
                if not r.get("has_more") or r.get("next_cursor") is None:
                    break
                cursor = r["next_cursor"]

    async def chat_info(self, chat_id: str) -> dict:
        from .. import db
        name = self._titles.get(chat_id, "")
        try:
            d = await self.api("POST", "/v1.0/im/groups/baseInfos/query", {"openConversationId": self.local(chat_id)},
                               retry=True)
            name = (d.get("result") or {}).get("title") or name
        except ChannelError as e:
            if not name:
                raise
            log.info("读钉钉群 %s 的信息失败（%s），用消息里带的群名", chat_id, e)
        row = await db.fetchone("SELECT external FROM chats WHERE chat_id=?", (chat_id,))
        return {"name": name, "owner_id": "", "external": chat_id in self._external or bool((row or {}).get("external"))}

    async def chat_members(self, chat_id: str) -> list[dict]:
        if time.time() - self._members_failed.get(chat_id, 0) < MEMBERS_RETRY:
            raise self._err(-1, "一小时内读过群成员但失败了，先不读", "members")
        items: list[dict] = []
        token = ""
        try:
            for _ in range(50):
                body = {"openConversationId": self.local(chat_id), "maxResults": 100}
                if token:
                    body["nextToken"] = token
                d = await self.api("POST", "/v1.0/im/sceneGroups/members/batchQuery", body, retry=True)
                nick = d.get("staffIdNickMap") or {}
                items.extend({"member_id": self.wrap(u), "name": nick.get(u) or ""} for u in d.get("memberUserIds") or [])
                token = d.get("nextToken") or ""
                if not d.get("hasMore") or not token:
                    break
        except ChannelError:
            self._members_failed[chat_id] = time.time()
            raise
        return items

    # ---------- 收消息（主事件循环里跑） ----------

    async def on_bot_message(self, d: dict) -> None:
        """Stream 推来的一条机器人消息（ChatbotMessage 的原始字段）。"""
        from .. import cluster, db, events, identity, people
        msg_id, cid = d.get("msgId") or "", d.get("conversationId") or ""
        if not msg_id or not cid:
            return
        p2p = str(d.get("conversationType")) == "1"
        chat_id, mid = self.wrap(cid), self.wrap(msg_id)
        sender = self.wrap(d.get("senderStaffId") or d.get("senderId") or "")
        # 先记下这条消息在哪（回复时要用）；记过了说明是钉钉重推的
        if not await db.insert_ignore(
                "INSERT OR IGNORE INTO channel_messages(message_id, platform, chat_id, chat_type, user_id, kind, created_at)"
                " VALUES(?,?,?,?,?,?,?)", (mid, self.platform, chat_id, "p2p" if p2p else "group", sender, "in",
                                           int(time.time()))):
            return
        if (corp_id := d.get("chatbotCorpId") or "") and corp_id != self._corp_id:
            self._corp_id = corp_id
            await db.kv_set(CORP_KV, corp_id)  # 工作台地址没带 corpId=$CORPID$ 时，手机工作台靠它在钉钉里免登
        if d.get("sessionWebhook"):
            self._webhooks[chat_id] = (d["sessionWebhook"], int(d.get("sessionWebhookExpiredTime") or 0) / 1000)
            if cluster.shared():
                await db.kv_set(f"{WEBHOOK_KV}{chat_id}", list(self._webhooks[chat_id]))
        nick = d.get("senderNick") or ""
        if p2p:
            self._p2p[chat_id] = sender
        else:
            title = d.get("conversationTitle") or ""
            await db.execute("INSERT OR IGNORE INTO chats(chat_id, platform, created_at) VALUES(?,?,?)",
                             (chat_id, self.platform, int(time.time())))
            if title:
                self._titles[chat_id] = title
                await db.execute("UPDATE chats SET name=? WHERE chat_id=? AND name!=?", (title, chat_id, title))
            corp, bot_corp = d.get("senderCorpId") or "", d.get("chatbotCorpId") or ""
            if corp and bot_corp and corp != bot_corp:  # 有别的企业的人：按外部群处理（回复打码）
                self._external.add(chat_id)
                await db.execute("UPDATE chats SET external=1 WHERE chat_id=?", (chat_id,))
            await people.remember_name(chat_id, sender, nick)
        if nick:
            try:
                await identity.observe(sender, nick)
            except Exception:
                log.exception("登记钉钉账号 %s 失败", sender)

        text, images = _content(d)
        # 钉钉给机器人的文字一般已经去掉了「@机器人」；万一还在开头，去掉，免得「@Collie 2」认不出是点按钮
        text = re.sub(rf"^\s*@{re.escape(self.bot_name())}\s*", "", text)
        bot = d.get("chatbotUserId") or ""
        ats = [u for u in d.get("atUsers") or [] if u.get("staffId") and u.get("dingtalkId") != bot]
        names = await _names([self.wrap(u["staffId"]) for u in ats])
        mentions = [{"id": self.wrap(u["staffId"]), "name": names.get(self.wrap(u["staffId"]), "")} for u in ats]

        reply = card_model.parse_reply(text) if not images else None
        if reply:  # 「1」「回复 2」「1 同意，……」：点这个群（或私聊）里最近一张卡片上的按钮
            row = reply_target(await db.fetchall(
                "SELECT * FROM channel_messages WHERE platform=? AND buttons!='' AND created_at>? AND "
                + ("chat_id='' AND user_id=?" if p2p else "chat_id=?") + " ORDER BY created_at DESC, rowid DESC LIMIT 5",
                (self.platform, int(time.time()) - REPLY_WINDOW, sender if p2p else chat_id)))
            buttons = json.loads((row or {}).get("buttons") or "[]")
            idx = reply[0] - 1
            # 「3 号线冲压机漏油」不是点第 3 个按钮：后面带了话的，只有那个按钮要填意见时才算
            if row and (not reply[1] or (0 <= idx < len(buttons) and buttons[idx].get("f"))):
                await self.click(row, idx, sender, reply[1], typed=mid)
                return
        ev = inbound_message(mid, chat_id, sender, text, chat_type="p2p" if p2p else "group", mentions=mentions,
                             mentions_bot=not p2p, create_time=int(d.get("createAt") or 0) // 1000, images=images)
        await events.on_message(ev)

    async def on_card_callback(self, d: dict, stream_id: str = "") -> None:
        """卡片上的按钮被点了（Stream 回调 /v1.0/card/instances/callback）。stream_id 是 Stream 消息头的 messageId，
        没收到确认会按同一个编号重推。"""
        from .. import db
        content = d.get("content") or {}
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                content = {}
        private = (content.get("cardPrivateData") or {}) if isinstance(content, dict) else {}
        actions = private.get("actionIds") or []
        m = _ACTION.match(str(actions[0] if actions else (private.get("params") or {}).get("id") or ""))
        row = await self._row(self.wrap(d.get("outTrackId") or ""))
        if not m or not row or not d.get("userId"):
            log.info("钉钉卡片回调没认出是哪张卡片的哪个按钮：outTrackId=%s content=%s", d.get("outTrackId"),
                     json.dumps(content, ensure_ascii=False)[:300])
            return
        # 同一次点击重推：按 Stream 消息编号去重（和企业微信一样记在 channel_messages，到期跟群消息一起清）
        if stream_id and not await db.insert_ignore(
                "INSERT OR IGNORE INTO channel_messages(message_id, platform, chat_id, chat_type, user_id, kind, created_at)"
                " VALUES(?,?,?,?,?,?,?)", (self.wrap(f"cb_{stream_id}"), self.platform, row["chat_id"], row["chat_type"],
                                           self.wrap(d["userId"]), "event", int(time.time()))):
            return
        await self.click(row, int(m.group(1)), self.wrap(d["userId"]))

    async def click(self, row: dict, idx: int, operator: str, comment: str = "", typed: str = "") -> None:
        """按卡片上第 idx 个按钮（从 0 起）。typed：是有人回复编号点的（他发的那条消息号），结果回一句给他；
        卡片上直接点的只在出错时说一声（钉钉没有飞书那种按钮提示）。"""
        from .. import events
        buttons = json.loads(row.get("buttons") or "[]")
        if not 0 <= idx < len(buttons):
            if typed:
                await self._answer(typed, f"最近那张卡片上没有第 {idx + 1} 个按钮（有 {len(buttons)} 个）")
            return
        b = buttons[idx]
        value = dict(b.get("v") or {})
        if comment and b.get("f"):
            value["_form"] = {name: comment for name in b["f"]}
        text, kind, new_card = await events.on_card_action(value, operator, row.get("chat_id") or "", button=not typed)
        if new_card is not None:
            try:
                await self.patch_card(row["message_id"], new_card)
            except ChannelError as e:
                log.warning("更新钉钉卡片失败：%s", e)
        if typed:
            await self._answer(typed, f"「{b.get('t') or idx + 1}」{text}")
        elif kind == "error":
            where = row.get("chat_id") or ""
            try:
                if where:
                    await self._group_text(where, f"{markup.at(operator)} {text}")
                else:
                    await self.send_to_user(operator, text)
            except ChannelError as e:
                log.warning("钉钉按钮结果没发出去：%s", e)

    # ---------- Stream 长连接（单独线程） ----------

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """起 Stream 长连接。SDK 自己断线重连（连不上 10 秒后再试），这里不让它拖垮进程：飞书照常工作。"""
        if not self.configured() or (self._thread and self._thread.is_alive()):
            return
        try:
            import dingtalk_stream  # noqa: F401
        except ImportError:
            self.stream["error"] = "没装 dingtalk-stream（pip install -r requirements.txt）"
            log.error("钉钉：%s", self.stream["error"])
            return

        def runner() -> None:
            try:
                asyncio.run(self._stream_client(loop).start())
                self.stream["error"] = "Stream 长连接意外结束"
            except BaseException as e:  # noqa: BLE001
                self.stream["error"] = f"Stream 长连接出错退出：{e.__class__.__name__} {e}"
                log.exception("钉钉 Stream 长连接出错退出")
            log.critical("钉钉 Stream 长连接停了，钉钉群收不到消息了，重启进程恢复")

        self._thread = threading.Thread(target=runner, name="dingtalk-stream", daemon=True)
        self._thread.start()

    def status(self) -> str:
        if not self.configured():
            return ""
        if not self._thread or not self._thread.is_alive():
            return self.stream["error"] or "Stream 长连接没在运行"
        if self.stream["error"] and not self.stream["connected_at"]:
            return self.stream["error"]
        if not self.stream["connected_at"]:
            return "正在连"
        return "已连上" if self.connected() else "拿到了连接地址，websocket 还没连上（刚断开在重连，或者网络、代理挡了 wss）"

    def connected(self) -> bool | None:
        """SDK 拿到连接地址（connected_at）不等于连上了：地址拿到了、websocket 却一直连不上（比如代理挡了 wss）时
        connected_at 照样每次刷新。所以再看 SDK 记下的 websocket 是不是开着（websockets 15 的 state，按名字比）。"""
        if not self.configured():
            return None
        ws = getattr(self._stream_cli, "websocket", None)
        is_open = getattr(getattr(ws, "state", None), "name", "") == "OPEN"
        return bool(self._thread and self._thread.is_alive() and self.stream["connected_at"] and is_open)

    def _stream_client(self, loop: asyncio.AbstractEventLoop):
        import dingtalk_stream as ds

        ch = self
        s = get_settings()

        def submit(coro, name: str, kind: str) -> None:  # 登记成后台任务（退出时等它做完），日志带请求号
            from .. import bg
            asyncio.run_coroutine_threadsafe(bg.tracked(coro, name, kind), loop).add_done_callback(_log_failure)

        class Client(ds.DingTalkStreamClient):
            def open_connection(self):  # SDK 每次（重）连都先调它拿地址：记下连没连上
                conn = super().open_connection()
                if conn:
                    ch.stream.update(connected_at=time.time(), error="")
                else:
                    ch.stream.update(connected_at=0.0, error="拿不到钉钉 Stream 连接地址（凭据不对、应用没开机器人"
                                                              "或没选 Stream 模式、网络不通），10 秒后重试")
                return conn

        class BotHandler(ds.CallbackHandler):
            async def process(self, message):
                submit(ch.on_bot_message(message.data or {}), "dingtalk_message", "m")
                return ds.AckMessage.STATUS_OK, "OK"

        class CardHandler(ds.CallbackHandler):
            async def process(self, message):
                submit(ch.on_card_callback(message.data or {}, getattr(message.headers, "message_id", "") or ""),
                       "dingtalk_card", "c")
                return ds.AckMessage.STATUS_OK, {}  # 卡片由 patch_card 用接口更新，回调里不带新卡片

        cli = Client(ds.Credential(s.dingtalk_client_id, s.dingtalk_client_secret), logger=log)
        ch._stream_cli = cli
        cli.register_callback_handler(ds.ChatbotMessage.TOPIC, BotHandler())
        cli.register_callback_handler(ds.Card_Callback_Router_Topic, CardHandler())
        return cli
