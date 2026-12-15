"""体检 · 钉钉：凭据、Stream 连接地址、各接口权限（假编号试探），--chat、--dm 给 ding: 编号时查群、发测试卡片和私信。"""

import json

import httpx

from ..config import get_settings
from .report import FAIL, OK, Report, SKIP, WARN

DING_CONSOLE = "https://open-dev.dingtalk.com/fe/app"
# 用假编号试探的钉钉接口：(名称, 用途, 方法, 路径, 请求体, 缺了算不算「没配好」)。机器人编码在调用时填
DING_PROBES = [
    ("群里发消息", "回复、提醒、日报", "POST", "/v1.0/robot/groupMessages/send",
     {"openConversationId": "cidColliedoctor", "msgKey": "sampleText", "msgParam": '{"content": "体检"}'}, True),
    ("私信", "私聊回复、早间待办", "POST", "/v1.0/robot/oToMessages/batchSend",
     {"userIds": ["collie_doctor_nobody"], "msgKey": "sampleText", "msgParam": '{"content": "体检"}'}, False),
    ("卡片", "工单卡片和按钮", "PUT", "/v1.0/card/instances",
     {"outTrackId": "collie_doctor_nonexistent", "cardData": {"cardParamMap": {}}}, False),
    ("读群信息", "群名", "POST", "/v1.0/im/groups/baseInfos/query", {"openConversationId": "cidColliedoctor"}, False),
    ("读群成员", "谁在群里、名字", "POST", "/v1.0/im/sceneGroups/members/batchQuery",
     {"openConversationId": "cidColliedoctor", "maxResults": 1}, False),
    ("下载图片", "看现场照片", "POST", "/v1.0/robot/messageFiles/download", {"downloadCode": "colliedoctor"}, False),
]


def _ding_denied(status: int, data: dict) -> str:
    """钉钉回的是不是「缺权限」：是的话返回要开的权限（回包里 accessdenieddetail.requiredScopes），否则空串。"""
    code = str(data.get("code") or "")
    if status == 403 or "AccessDenied" in code or "PermissionDenied" in code:
        scopes = ((data.get("accessdenieddetail") or {}).get("requiredScopes")) or []
        return "、".join(scopes) or f"{code} {data.get('message') or ''}".strip() or f"HTTP {status}"
    return ""


async def check_dingtalk(r: Report, chat_id: str = "", send: bool = False, dm: str = "") -> None:
    """配了钉钉才查：凭据、Stream 连接地址、各接口的权限；--chat ding:… / --dm ding:… 另外查群、发卡片和私信。"""
    s = get_settings()
    if not (s.dingtalk_client_id or s.dingtalk_client_secret):
        if chat_id or dm:
            r.head("钉钉")
            r.add(FAIL, "钉钉", "没配 DINGTALK_CLIENT_ID 和 DINGTALK_CLIENT_SECRET，查不了 ding: 开头的群和人")
        return
    from ..channels import dingtalk as dt
    r.head("钉钉")
    if not (s.dingtalk_client_id and s.dingtalk_client_secret):
        r.add(FAIL, "应用凭据", "DINGTALK_CLIENT_ID、DINGTALK_CLIENT_SECRET 只配了一个",
              f"到钉钉开发者后台 {DING_CONSOLE} 应用的「凭证与基础信息」复制 Client ID 和 Client Secret，两个都要配")
        return
    try:
        import dingtalk_stream  # noqa: F401
        r.add(OK, "dingtalk-stream", "已安装")
    except ImportError:
        r.add(FAIL, "dingtalk-stream", "没装，收不到钉钉消息", "pip install -r requirements.txt")
    ch = dt.DingTalkChannel()
    try:
        try:
            await ch.token(force=True)
            r.add(OK, "应用凭据", "拿到了 accessToken")
        except dt.ChannelError as e:
            r.add(FAIL, "应用凭据", f"{e.code} {e.msg}",
                  "连不上就检查网络；否则到钉钉开发者后台重新复制 Client ID（原 AppKey）和 Client Secret（原 AppSecret），"
                  "要用企业内部应用")
            return
        try:
            resp = await ch.http().post(f"{dt.API}/v1.0/gateway/connections/open", json={
                "clientId": s.dingtalk_client_id, "clientSecret": s.dingtalk_client_secret, "ua": "collie-doctor",
                "localIp": "", "subscriptions": [{"type": "CALLBACK", "topic": "/v1.0/im/bot/messages/get"},
                                                 {"type": "CALLBACK", "topic": "/v1.0/card/instances/callback"}]})
            data = resp.json() if resp.content else {}
            if resp.status_code == 200 and data.get("endpoint"):
                r.add(OK, "Stream 长连接", "能拿到连接地址（收消息、卡片回调都走它，不需要公网地址）")
            else:
                r.add(FAIL, "Stream 长连接", f"HTTP {resp.status_code} {str(data)[:200]}",
                      "应用要加「机器人」能力，消息接收模式选「Stream 模式」，然后发布")
        except (httpx.HTTPError, ValueError) as e:
            r.add(FAIL, "Stream 长连接", f"{e.__class__.__name__} {e}", "检查到 api.dingtalk.com 的网络（要能出公网访问 wss）")
        tpl = ch.template()
        r.add(OK, "卡片", f"模板 {tpl}" + ("（钉钉 SDK 的通用卡片模板）" if tpl == dt.DEFAULT_CARD_TEMPLATE else "")
              if tpl else "DINGTALK_CARD_TEMPLATE_ID=off：不发卡片，按钮写成「回复 1」")

        t = await ch.token()
        for name, purpose, method, path, body, required in DING_PROBES:
            if name == "卡片" and not tpl:
                continue
            payload = {**body, "robotCode": ch.robot_code()} if "robot" in path else body
            try:
                resp = await ch.http().request(method, f"{dt.API}{path}", json=payload,
                                               headers={"x-acs-dingtalk-access-token": t})
                data = resp.json() if resp.content else {}
            except (httpx.HTTPError, ValueError) as e:
                r.add(WARN, name, f"试不了：{e.__class__.__name__} {e}")
                continue
            denied = _ding_denied(resp.status_code, data if isinstance(data, dict) else {})
            if denied:
                r.add(FAIL if required else WARN, name, f"缺权限（{purpose}）：{denied}",
                      f"到钉钉开发者后台 {DING_CONSOLE} 应用的「权限管理」搜这个权限点申请开通，再发布版本")
            else:
                r.add(OK, name, f"权限已开（假编号回 HTTP {resp.status_code}）")

        from .. import identity
        if identity.lookup_enabled():
            try:
                await ch.oapi("/topapi/v2/user/get", {"userid": "collie_doctor_nobody"})
                r.add(OK, "读手机号邮箱", "权限已开")
            except dt.ChannelError as e:
                if e.code in dt.USER_NOT_FOUND:
                    r.add(OK, "读手机号邮箱", f"权限已开（假编号回 {e.code} 找不到人）")
                else:
                    r.add(WARN, "读手机号邮箱", f"{e.code} {e.msg}",
                          "统一身份要按手机号邮箱归并钉钉账号：开通「通讯录个人信息读权限」「成员信息读权限」，"
                          "以及手机号、邮箱的字段权限（以后台写法为准）；\n不开也能用：本人说「绑定账号」拿码到另一个平台绑")
        if chat_id:
            await _check_ding_chat(r, ch, chat_id, send and bool(tpl))
            if send and not tpl:
                r.add(SKIP, "发卡片", "DINGTALK_CARD_TEMPLATE_ID=off，不发卡片")
        if dm:
            try:
                await ch.api("POST", "/v1.0/robot/oToMessages/batchSend", {
                    "robotCode": ch.robot_code(), "userIds": [ch.local(dm)], "msgKey": "sampleText",
                    "msgParam": json.dumps({"content": "Collie 体检：私信正常，这条可以忽略。"}, ensure_ascii=False)})
                r.add(OK, "私信", f"已发给 {dm}")
            except dt.ChannelError as e:
                r.add(FAIL, "私信", f"{e.code} {e.msg}", "对方要是本企业成员、在应用的可见范围里；编号是 ding: 加 userid")
    finally:
        await ch.close()


async def _check_ding_chat(r: Report, ch, chat_id: str, send: bool) -> None:
    from ..channels import dingtalk as dt
    try:
        d = await ch.api("POST", "/v1.0/im/groups/baseInfos/query", {"openConversationId": ch.local(chat_id)})
        res = d.get("result") or {}
        r.add(OK, "群信息", f"{res.get('title') or ''}（{res.get('memberCount') or '?'} 人）")
    except dt.ChannelError as e:
        r.add(WARN, "群信息", f"{e.code} {e.msg}", "群名会改用消息里带的群名；编号是 ding: 加 openConversationId（cid 开头）")
    try:
        members = await ch.chat_members(chat_id)
        r.add(OK, "群成员", f"读到 {len(members)} 人")
    except dt.ChannelError as e:
        r.add(WARN, "群成员", f"{e.code} {e.msg}",
              "读不到也能用：发过言、被 @ 过的人会记下来；只是没说过话的人按名字找不到")
    if not send:
        return
    from ..channels import card as card_model
    c = card_model.Card(title="Collie 体检", blocks=[card_model.Markdown("这是一张测试卡片，马上会更新一次。")])
    try:
        out_id = await ch.create_card(chat_id, "", ch._card_params(c, c.title, {}, True))
        c.blocks = [card_model.Markdown("测试卡片已更新：发卡片和更新卡片都正常，这张可以忽略。")]
        await ch.update_card(out_id, ch._card_params(c, c.title, {}, True))
        r.add(OK, "发卡片并更新", "群里应该看到一张「Collie 体检」卡片，内容已更新过一次")
    except dt.ChannelError as e:
        r.add(FAIL, "发卡片并更新", f"{e.code} {e.msg}",
              "开通卡片相关权限（互动卡片实例写权限等，以后台为准），机器人要在群里；模板不能用就设 DINGTALK_CARD_TEMPLATE_ID=off")
