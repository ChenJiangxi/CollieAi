"""各聊天平台（飞书、钉钉、企业微信）的统一接口 Channel。

约定：
- 编号（群号、人、消息号）：飞书的保持原样；其他平台的加前缀（「ding:」「wecom:」），进库、进卡片按钮、
  进工单都用带前缀的，渠道实现里自己去掉前缀再调平台接口。看前缀就知道是哪个平台的（channels.platform_of）。
- 文字里的 @ 和颜色沿用飞书的写法（channels.markup）：文字 <at user_id="编号"></at>，卡片 <at id=编号></at>，
  <font color='grey'>…</font>。飞书照发；其他平台发之前换成自己的写法（markup.render）。
- 卡片：业务代码给飞书卡片 JSON（cards.py 生成）或 channels.card.Card，渠道各自渲染；
  平台不支持的按钮、输入框退化成「回复 1 / 回复 2」文字指令（card.to_text）。
- 收消息：其他平台的事件整理成飞书事件的样子（inbound_message）交给 events.on_message，业务代码只认这一种。
- 出错统一抛 ChannelError（飞书的 FeishuError 是它的子类），平台不支持的操作抛 Unsupported。
"""

from __future__ import annotations

import json


class ChannelError(Exception):
    """调聊天平台接口出错。code 是平台的错误码（连不上等本地错误是 -1），msg 是平台原文。"""

    def __init__(self, code: int, msg: str, path: str = "", platform: str = ""):
        label = {"dingtalk": "钉钉", "wecom": "企业微信"}.get(platform, "飞书" if platform == "feishu" else "平台")
        super().__init__(f"{label}接口 {path} 出错 {code}: {msg}")
        self.code = code
        self.msg = msg
        self.path = path
        self.platform = platform


class Unsupported(ChannelError):
    """这个平台没有这项能力（比如钉钉群里的机器人不能建抢修群）。"""

    def __init__(self, platform: str, what: str):
        super().__init__(-2, f"{what}：这个平台不支持", what, platform)


# 渠道能力：业务代码按需问 channels.supports(编号, 能力)，不支持的就不放对应的按钮、不做对应的事
CAPABILITIES = (
    "card",          # 能发卡片（不能的退化成文字）
    "patch",         # 能改已发出的卡片（不能的发一条新的）
    "buttons",       # 卡片按钮能回调（不能的退化成「回复 1」）
    "form",          # 卡片里能放输入框（审批意见、会商结论）
    "dm",            # 能私信
    "create_chat",   # 能建群（抢修群）
    "add_members",   # 能拉人进群
    "rename_chat",   # 能改群名
    "read_all",      # 机器人能收到群里所有消息（能自动识别聊天）；钉钉、企微机器人只收 @ 它的
    "download",      # 能下载消息里的图片
)


class Channel:
    """一个聊天平台。子类实现用得到的方法；没实现的抛 Unsupported。
    参数里的编号都是带前缀的（飞书没有前缀），返回的消息号、群号也带前缀。"""

    platform = ""      # feishu / dingtalk / wecom
    label = ""         # 飞书 / 钉钉 / 企业微信
    prefix = ""        # 编号前缀：飞书为空，「ding:」「wecom:」
    capabilities: frozenset[str] = frozenset()

    def configured(self) -> bool:
        """凭据配齐了没有（没配的平台不启动、不发消息）。"""
        return False

    def supports(self, what: str) -> bool:
        return what in self.capabilities

    def local(self, id_: str) -> str:
        """去掉前缀，平台接口用的原始编号。"""
        return id_[len(self.prefix):] if self.prefix and id_.startswith(self.prefix) else id_

    def wrap(self, raw: str) -> str:
        """平台原始编号加上前缀。"""
        return f"{self.prefix}{raw}" if raw and self.prefix and not raw.startswith(self.prefix) else raw

    def _no(self, what: str):
        raise Unsupported(self.platform, what)

    # ---- 收消息 ----
    def start(self, loop) -> None:
        """起收消息的长连接（钉钉 Stream）；loop 是主事件循环，收到的消息转交给它处理。
        飞书的长连接在 events.start_ws 里起；企业微信走 HTTP 回调，挂在 webhook.py 上，这里什么都不做。"""

    def status(self) -> str:
        """收消息的连接现在怎么样（/healthz、体检显示用）；空串表示没起或不适用。"""
        return ""

    def connected(self) -> bool | None:
        """收消息的连接通不通（ops.py 断开久了私信管理员）；None 表示不适用（飞书长连接断了进程就退出，企业微信回调模式）。"""
        return None

    async def close(self) -> None:
        """退出前关掉自己的 HTTP 连接（飞书的由 app.feishu.close 关）。"""

    # ---- 消息 ----
    async def send_text(self, chat_id: str, text: str) -> str:
        self._no("发文字")

    async def reply_text(self, message_id: str, text: str) -> str:
        self._no("回复文字")

    async def send_card(self, chat_id: str, card) -> str:
        self._no("发卡片")

    async def reply_card(self, message_id: str, card) -> str:
        self._no("回复卡片")

    async def patch_card(self, message_id: str, card) -> None:
        self._no("更新卡片")

    async def send_to_user(self, user_id: str, msg) -> str:
        """私信：msg 是文字（str）或卡片（飞书卡片 JSON 或 Card）。"""
        self._no("私信")

    async def download_resource(self, message_id: str, key: str, kind: str = "image",
                                max_bytes: int = 8 * 1024 * 1024) -> tuple[bytes, str]:
        return b"", ""

    # ---- 人 ----
    async def user_contacts(self, user_ids: list[str]) -> dict[str, dict]:
        """统一身份用：这些人在通讯录里的 {编号: {name, mobile, email}}。读不到的（没权限、平台不给）不放进结果；
        平台不支持就返回空，只能靠绑定码手动绑（identity.py）。一次最多 50 个。"""
        return {}

    async def directory(self):
        """配置向导「导入通讯录」：通讯录里的人逐个给出 {user_id（带前缀）, name, mobile, email}；中间可以给空的 {}
        表示还在干活（查部门时），调用方跳过。平台不支持抛 Unsupported。"""
        self._no("导入通讯录")
        yield {}  # 只是让它成为异步生成器，走不到

    # ---- 群 ----
    async def chat_info(self, chat_id: str) -> dict:
        """{name, owner_id, external}：和飞书「获取群信息」返回的这几项同名。"""
        self._no("读群信息")

    async def chat_members(self, chat_id: str) -> list[dict]:
        """[{member_id, name}]：和飞书「获取群成员列表」同名。"""
        self._no("读群成员")

    async def create_chat(self, name: str, user_ids: list[str], description: str = "", uuid: str = "",
                          bot_ids: list[str] | None = None) -> dict:
        """建群，返回 {chat_id}（带前缀）。"""
        self._no("建群")

    async def add_chat_members(self, chat_id: str, user_ids: list[str]) -> dict:
        """拉人进群，返回和飞书同名的 invalid_id_list、not_existed_id_list、pending_approval_id_list。"""
        self._no("拉人进群")

    async def rename_chat(self, chat_id: str, name: str) -> None:
        self._no("改群名")


def inbound_message(message_id: str, chat_id: str, sender: str, text: str, *, chat_type: str = "group",
                    sender_type: str = "user", mentions: list[dict] | None = None, mentions_bot: bool = False,
                    create_time: int = 0, parent_id: str = "", root_id: str = "",
                    images: list[str] | None = None) -> dict:
    """其他平台收到的一条消息，整理成飞书 im.message.receive_v1 事件的样子交给 events.on_message。
    编号都要带前缀；mentions 是 [{name, id}]（id 是被 @ 的人的编号）；mentions_bot：这条 @ 了我们的机器人
    （钉钉、企微机器人只收得到 @ 它的消息，适配层自己判断，events 不再按飞书的机器人编号比）。
    文字里的 @ 写成「@名字」就行：这里给每个 @ 编一个飞书那样的占位 key，events.message_text 再换回「@名字」。
    images：消息里图片的下载编号（渠道的 download_resource 认的那种），整理成飞书富文本（post）里的 img，
    events 照样把它写成「[图片]」、配了看图模型时下载来看。"""
    wire, ms = text, []
    for i, m in enumerate(mentions or []):
        key = f"@_user_{i + 1}"
        name = m.get("name") or ""
        if name and f"@{name}" in wire:
            wire = wire.replace(f"@{name}", key, 1)
        ms.append({"key": key, "id": {"open_id": m.get("id") or ""}, "name": name})
    msg_type, content = "text", {"text": wire}
    if images:
        msg_type = "post"
        content = {"title": "", "content": [[{"tag": "text", "text": wire}] if wire else [],
                                            [{"tag": "img", "image_key": k} for k in images if k]]}
    return {
        "message": {"message_id": message_id, "chat_id": chat_id, "chat_type": chat_type, "message_type": msg_type,
                    "content": json.dumps(content, ensure_ascii=False), "mentions": ms,
                    "create_time": str(int(create_time) * 1000) if create_time else "",
                    "parent_id": parent_id, "root_id": root_id, "mentions_bot": bool(mentions_bot)},
        "sender": {"sender_id": {"open_id": sender}, "sender_type": sender_type},
    }
