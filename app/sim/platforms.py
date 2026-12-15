"""演示里的钉钉群、企业微信群：真的钉钉、企业微信渠道代码（app/channels/dingtalk.py、wecom.py）照常跑——
收消息、卡片渲染、「回复 1」、按钮回调、消息记录都是正式代码——只把它们调平台接口的最底层换成读写演示表：
钉钉换 api / oapi（api.dingtalk.com 的各个接口），企业微信换 _request（长连接上发的帧）。

网页上看到的是「平台发出来的样子」：钉钉卡片是通用卡片模板的标题、markdown 正文和一排按钮，投放时 @ 的人写在最上面；
企业微信是按钮交互模板卡片（引用区、短分栏、二级文本、按钮）。按钮点了走平台的回调（钉钉卡片回调、企业微信
template_card_event），和真实环境一样再由渠道代码交给 events.on_card_action。
钉钉、企业微信群里只有 @Collie 的消息会交给 Collie（机器人只收得到 @ 它的），别的话只显示在网页上。
"""

import json
import re
import time
import uuid

import httpx

from .. import db
from .. import timeutil as tu
from ..channels import ChannelError
from ..channels.dingtalk import DingTalkChannel
from ..channels.feishu import FeishuChannel
from ..channels.wecom import WeComChannel
from ..config import get_settings
from . import backend

CORP = "simcorp"
_HEX = re.compile(r"<font color=#?[0-9A-Fa-f]{6}>(.*?)</font>", re.S)


def _md_from_platform(text: str) -> str:
    """平台 markdown 换成演示页认的写法：钉钉的颜色（<font color=#8F959E>）显示成灰字，硬换行还原。"""
    text = (text or "").replace("  \n", "\n")
    return _HEX.sub(lambda m: f"<font color='grey'>{m.group(1)}</font>", text)


async def _dm_head(uid: str, platform: str) -> str:
    return f"→ {await backend._dm_name(uid)}（{platform}）"


async def _insert(chat_id: str, kind: str, content: dict, message_id: str = "", parent_id: str = "") -> str:
    mid = message_id or f"{chat_id.split(':')[0]}:sim{uuid.uuid4().hex[:16]}"
    await db.execute("INSERT INTO sim_messages(message_id, chat_id, sender_open_id, kind, content, parent_id, "
                     "created_at, version) VALUES(?,?,?,?,?,?,?,?)",
                     (mid, chat_id, backend.BOT_OPEN_ID, kind, json.dumps(content, ensure_ascii=False), parent_id,
                      tu.now(), backend._bump()))
    return mid


async def _replace(message_id: str, content: dict) -> bool:
    return bool(await db.update("UPDATE sim_messages SET content=?, version=? WHERE message_id=?",
                                (json.dumps(content, ensure_ascii=False), backend._bump(), message_id)))


# ---------- 飞书：演示里也算「接上了」（跨平台私信、统一身份按接上的平台算） ----------

class SimFeishu(FeishuChannel):
    def configured(self) -> bool:
        return True


# ---------- 钉钉 ----------

class _NoNet:
    """演示里钉钉渠道不连网：配置向导「权限和事件」用假编号试接口（ch.http().request）时回「查不到」，
    和真钉钉对假编号的回法一样，不算缺权限。"""

    async def request(self, method: str, url: str, **_k) -> httpx.Response:
        return httpx.Response(404, json={"code": "sim.NotFound", "message": "演示：假编号查不到"},
                              request=httpx.Request(method, url))

    async def post(self, url: str, **k) -> httpx.Response:
        return await self.request("POST", url, **k)


class SimDingTalk(DingTalkChannel):
    """钉钉渠道，平台接口换成演示表。"""

    def configured(self) -> bool:
        return True

    def connected(self) -> bool | None:  # 演示没有 Stream 长连接，网页直接调：一直算连着
        return True

    def http(self):
        return _NoNet()

    def robot_code(self) -> str:
        return "simrobot"

    def start(self, loop) -> None:  # 演示没有 Stream 长连接：网页直接调 on_bot_message / on_card_callback
        self.stream["connected_at"] = time.time()

    def status(self) -> str:
        return "演示"

    async def token(self, force: bool = False) -> str:
        return "sim"

    async def download_resource(self, *_a, **_k) -> tuple[bytes, str]:
        return b"", ""

    def _card_view(self, params: dict, at: dict | None = None) -> dict:
        """通用卡片模板的变量 -> 演示页画的样子（飞书卡片 JSON 的几个元素）。"""
        sys_obj = json.loads(params.get("sys_full_json_obj") or "{}")
        els: list[dict] = []
        if params.get("staticMsgContent"):
            els.append({"tag": "div", "text": {"tag": "lark_md", "content": _md_from_platform(params["staticMsgContent"])}})
        buttons = sys_obj.get("msgButtons") or []
        if buttons:
            els.append({"tag": "action", "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": b.get("text") or ""},
                 "type": {"blue": "primary", "red": "danger"}.get(b.get("color"), "default"),
                 "value": {"_sim": "dingtalk", "id": b.get("id")}} for b in buttons]})
        who = "、".join("所有人" if k == "@ALL" else (v or k) for k, v in (at or {}).items())
        els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "钉钉卡片" + (f" · 投放时 @ {who}" if who else "")}]})
        card = {"config": {"wide_screen_mode": True}, "elements": els}
        if params.get("msgTitle"):
            card["header"] = {"title": {"tag": "plain_text", "content": params["msgTitle"]}, "template": "wathet"}
        return card

    async def api(self, method: str, path: str, body: dict | None = None, retry: bool | None = None) -> dict:
        body = body or {}
        if path == "/v1.0/robot/groupMessages/send":
            param = json.loads(body.get("msgParam") or "{}")
            text = param.get("content") if body.get("msgKey") == "sampleText" else param.get("text")
            key = f"simpqk{uuid.uuid4().hex[:12]}"
            await _insert(self.wrap(body["openConversationId"]), "text", {"text": _md_from_platform(text or "")},
                          self.wrap(key))
            return {"processQueryKey": key}
        if path == "/v1.0/robot/oToMessages/batchSend":
            param = json.loads(body.get("msgParam") or "{}")
            text = param.get("content") if body.get("msgKey") == "sampleText" else param.get("text")
            key = f"simpqk{uuid.uuid4().hex[:12]}"
            for u in body.get("userIds") or []:
                await _insert(backend.DM_CHAT, "text",
                              {"text": f"{await _dm_head(self.wrap(u), '钉钉')}：{_md_from_platform(text or '')}"},
                              self.wrap(key) if u == (body.get("userIds") or [""])[0] else "")
            return {"processQueryKey": key}
        if path == "/v1.0/card/instances/createAndDeliver":
            params = (body.get("cardData") or {}).get("cardParamMap") or {}
            space = body.get("openSpaceId") or ""
            at = (body.get("imGroupOpenDeliverModel") or {}).get("atUserIds") or {}
            card = self._card_view(params, at)
            mid = self.wrap(body["outTrackId"])
            if "IM_GROUP." in space:  # dtv1.card//IM_GROUP.{群} 或 dtv1.card//IM_ROBOT.{人}
                await _insert(self.wrap(space.split("IM_GROUP.", 1)[1]), "card", card, mid)
            else:
                uid = self.wrap(space.split("IM_ROBOT.", 1)[-1])
                head = card.setdefault("header", {"title": {"tag": "plain_text", "content": ""}, "template": "wathet"})
                head["title"]["content"] = f"{await _dm_head(uid, '钉钉')}｜{head['title']['content']}"
                await _insert(backend.DM_CHAT, "card", card, mid)
            return {"result": {"deliverResults": [{"success": True}]}}
        if path == "/v1.0/card/instances" and method == "PUT":
            mid = self.wrap(body.get("outTrackId") or "")
            row = await db.fetchone("SELECT chat_id, content FROM sim_messages WHERE message_id=?", (mid,))
            if not row:
                raise ChannelError(404, "卡片不存在", path, self.platform)
            card = self._card_view((body.get("cardData") or {}).get("cardParamMap") or {})
            if row["chat_id"] == backend.DM_CHAT:  # 私信里的卡片：标题前的「→ 某某（钉钉）」留着
                old = (json.loads(row["content"]).get("header") or {}).get("title", {}).get("content", "")
                head = card.setdefault("header", {"title": {"tag": "plain_text", "content": ""}, "template": "wathet"})
                head["title"]["content"] = f"{old.split('｜', 1)[0]}｜{head['title']['content']}"
            await _replace(mid, card)
            return {}
        if path == "/v1.0/im/groups/baseInfos/query":
            row = await db.fetchone("SELECT name FROM sim_chats WHERE chat_id=?", (self.wrap(body["openConversationId"]),))
            if not row:
                raise ChannelError(404, "群不存在", path, self.platform)
            return {"result": {"title": row["name"]}}
        if path == "/v1.0/im/sceneGroups/members/batchQuery":
            rows = await db.fetchall("SELECT open_id, name FROM sim_members WHERE chat_id=?",
                                     (self.wrap(body["openConversationId"]),))
            return {"memberUserIds": [self.local(r["open_id"]) for r in rows],
                    "staffIdNickMap": {self.local(r["open_id"]): r["name"] for r in rows}, "hasMore": False}
        raise ChannelError(404, "演示里没有这个钉钉接口", path, self.platform)

    async def oapi(self, path: str, body: dict, retry: bool | None = None) -> dict:
        if path == "/topapi/v2/department/listsubid":  # 通讯录（配置向导导入用）：演示里只有根部门
            return {"result": {"dept_id_list": []}}
        if path == "/topapi/v2/user/list":  # 根部门的成员：演示里钉钉上的人，手机号按演示通讯录
            from .seed import CONTACTS, PEOPLE
            if int(body.get("dept_id") or 0) != 1:
                return {"result": {"list": [], "has_more": False}}
            return {"result": {"list": [{"userid": self.local(oid), "name": n, "mobile": CONTACTS.get(oid, "")}
                                        for oid, (n, _t) in PEOPLE.items() if oid.startswith(self.prefix)],
                               "has_more": False}}
        if path == "/topapi/v2/user/get":  # 通讯录：演示种子里的手机号（统一身份按它自动归并）
            from .seed import CONTACTS
            uid = self.wrap(body.get("userid") or "")
            if uid not in CONTACTS:
                raise ChannelError(60121, "找不到该用户", path, self.platform)
            return {"result": {"name": await backend._dm_name(uid), "mobile": CONTACTS[uid]}}
        raise ChannelError(404, "演示里没有这个钉钉接口", path, self.platform)

    # 网页上的人在钉钉群里说话、点卡片

    async def sim_message(self, chat_id: str, sender: str, text: str, mentioned: list[str], p2p: bool = False) -> str:
        """一条消息：先显示在网页上；@ 了 Collie（或是单聊）才像钉钉一样推给机器人。返回网页上这条的编号。"""
        msg = f"sim{uuid.uuid4().hex[:16]}"
        mid = self.wrap(msg)
        where = backend.DM_CHAT if p2p else chat_id
        shown = f"{await backend._dm_name(sender)} → {get_settings().bot_name}（钉钉）：{text}" if p2p else text
        await db.execute("INSERT INTO sim_messages(message_id, chat_id, sender_open_id, kind, content, parent_id, "
                         "created_at, version) VALUES(?,?,?,?,?,?,?,?)",
                         (mid, where, sender, "text", json.dumps({"text": shown}, ensure_ascii=False), "", tu.now(),
                          backend._bump()))
        bot = get_settings().bot_name
        if not p2p and f"@{bot}" not in text:
            return mid
        row = await db.fetchone("SELECT name FROM sim_chats WHERE chat_id=?", (chat_id,)) if not p2p else None
        d = {"msgId": msg, "conversationId": f"cidsimp2p{self.local(sender)}" if p2p else self.local(chat_id),
             "conversationType": "1" if p2p else "2", "conversationTitle": (row or {}).get("name") or "",
             "senderStaffId": self.local(sender), "senderNick": await backend._dm_name(sender), "senderCorpId": CORP,
             "chatbotCorpId": CORP, "chatbotUserId": "simbot", "msgtype": "text",
             "text": {"content": text.replace(f"@{bot}", "").strip()}, "createAt": tu.now() * 1000,
             "atUsers": [{"dingtalkId": f"$:{x}", "staffId": self.local(x)} for x in mentioned if x.startswith(self.prefix)]}
        await self.on_bot_message(d)
        return mid

    async def sim_click(self, message_id: str, operator: str, button_id: str) -> None:
        await self.on_card_callback({"outTrackId": self.local(message_id), "userId": self.local(operator),
                                     "content": {"cardPrivateData": {"actionIds": [button_id]}}})


# ---------- 企业微信 ----------

class SimWeCom(WeComChannel):
    """企业微信渠道（长连接方式），发出去的帧换成写演示表。"""

    def __init__(self) -> None:
        super().__init__()
        self._sim_reqs: dict[str, str] = {}  # 收到消息的 req_id -> 网页上那条的编号（回复时引用它）

    def mode(self) -> str:
        return "ws"

    def connected(self) -> bool | None:  # 演示没有长连接，网页直接调：一直算连着
        return True

    def start(self, loop) -> None:
        self.conn["connected_at"] = time.time()

    def status(self) -> str:
        return "演示"

    def _card_view(self, tc: dict) -> dict:
        """按钮交互模板卡片 -> 演示页画的样子。"""
        els: list[dict] = []
        if (tc.get("quote_area") or {}).get("quote_text"):
            els.append({"tag": "div", "text": {"tag": "lark_md", "content": tc["quote_area"]["quote_text"]}})
        if tc.get("horizontal_content_list"):
            els.append({"tag": "div", "fields": [{"is_short": True, "text": {"tag": "lark_md", "content":
                        f"**{x.get('keyname')}**\n{x.get('value')}"}} for x in tc["horizontal_content_list"]]})
        if tc.get("sub_title_text"):
            els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": tc["sub_title_text"]}]})
        if tc.get("button_list"):
            els.append({"tag": "action", "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": b.get("text") or ""},
                 "type": {1: "primary", 3: "danger"}.get(b.get("style"), "default"),
                 "value": {"_sim": "wecom", "key": b.get("key")}} for b in tc["button_list"]]})
        els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "企业微信模板卡片"}]})
        return {"config": {"wide_screen_mode": True}, "elements": els,
                "header": {"title": {"tag": "plain_text", "content": (tc.get("main_title") or {}).get("title") or ""},
                           "template": "turquoise"}}

    async def _show(self, chat_id: str, body: dict, parent: str = "") -> None:
        if body.get("msgtype") == "template_card":
            tc = body["template_card"]
            card = self._card_view(tc)
            if chat_id.startswith(f"{self.prefix}dm:"):
                card["header"]["title"]["content"] = (f"{await _dm_head(self._dm_user(chat_id), '企业微信')}｜"
                                                      f"{card['header']['title']['content']}")
                chat_id, parent = backend.DM_CHAT, parent
            await _insert(chat_id, "card", card, self.wrap(tc.get("task_id") or uuid.uuid4().hex), parent)
            return
        text = _md_from_platform(((body.get("markdown") or {}).get("content")) or ((body.get("text") or {}).get("content"))
                                 or "")
        if chat_id.startswith(f"{self.prefix}dm:"):
            text = f"{await _dm_head(self._dm_user(chat_id), '企业微信')}：{text}"
            chat_id = backend.DM_CHAT
        await _insert(chat_id, "text", {"text": text}, "", parent)

    async def _request(self, cmd: str, body: dict, req_id: str = "", timeout: float = 5) -> dict:
        if cmd == "aibot_send_msg":
            raw, ctype = body.get("chatid") or "", body.get("chat_type")
            chat = self.dm_chat(self.wrap(raw)) if ctype == 1 else self.wrap(raw)
            await self._show(chat, body)
            return {"errcode": 0}
        if cmd == "aibot_respond_msg":
            parent = self._sim_reqs.get(req_id, "")
            row = await db.fetchone("SELECT chat_id FROM channel_messages WHERE message_id=?", (parent,)) if parent else None
            if not row:
                raise ChannelError(40008, "req_id 无效", cmd, self.platform)
            await self._show(row["chat_id"], body, parent if not row["chat_id"].startswith(f"{self.prefix}dm:") else "")
            return {"errcode": 0}
        if cmd == "aibot_respond_update_msg":
            tc = body.get("template_card") or {}
            mid = self.wrap(tc.get("task_id") or "")
            row = await db.fetchone("SELECT content FROM sim_messages WHERE message_id=?", (mid,))
            if row:
                card = self._card_view(tc)
                old = (json.loads(row["content"]).get("header") or {}).get("title", {}).get("content", "")
                if "｜" in old and old.startswith("→"):
                    card["header"]["title"]["content"] = f"{old.split('｜', 1)[0]}｜{card['header']['title']['content']}"
                await _replace(mid, card)
            return {"errcode": 0}
        if cmd == "aibot_respond_welcome_msg":
            return {"errcode": 0}
        raise ChannelError(-1, f"演示里没有 {cmd}", cmd, self.platform)

    async def sim_message(self, chat_id: str, sender: str, text: str, mentioned: list[str], p2p: bool = False) -> str:
        msg = f"sim{uuid.uuid4().hex[:16]}"
        mid = self.wrap(msg)
        where = backend.DM_CHAT if p2p else chat_id
        shown = f"{await backend._dm_name(sender)} → {get_settings().bot_name}（企业微信）：{text}" if p2p else text
        await db.execute("INSERT INTO sim_messages(message_id, chat_id, sender_open_id, kind, content, parent_id, "
                         "created_at, version) VALUES(?,?,?,?,?,?,?,?)",
                         (mid, where, sender, "text", json.dumps({"text": shown}, ensure_ascii=False), "", tu.now(),
                          backend._bump()))
        bot = get_settings().bot_name
        if not p2p and f"@{bot}" not in text:
            return mid
        req = f"simreq{uuid.uuid4().hex[:12]}"
        self._sim_reqs[req] = mid
        d = {"msgid": msg, "aibotid": "simbot", "chattype": "single" if p2p else "group",
             "from": {"userid": self.local(sender)}, "msgtype": "text", "text": {"content": text},
             "create_time": tu.now()}
        if not p2p:
            d["chatid"] = self.local(chat_id)
        await self.on_message(d, req)
        return mid

    async def sim_click(self, message_id: str, operator: str, key: str) -> None:
        row = await db.fetchone("SELECT chat_id FROM channel_messages WHERE message_id=?", (message_id,))
        chat = (row or {}).get("chat_id") or ""
        d = {"msgid": f"simev{uuid.uuid4().hex[:12]}", "msgtype": "event", "from": {"userid": self.local(operator)},
             "event": {"eventtype": "template_card_event",
                       "template_card_event": {"card_type": "button_interaction", "task_id": self.local(message_id),
                                               "event_key": key}}}
        if chat and not chat.startswith(f"{self.prefix}dm:"):
            d.update(chattype="group", chatid=self.local(chat))
        else:
            d["chattype"] = "single"
        req = f"simreq{uuid.uuid4().hex[:12]}"
        await self.on_event(d, req)


def install() -> dict:
    """把三个平台的渠道换成演示版，返回 {平台: 渠道}。"""
    from .. import channels
    out = {"feishu": SimFeishu(), "dingtalk": SimDingTalk(), "wecom": SimWeCom()}
    for ch in out.values():
        channels.register(ch)
    return out
