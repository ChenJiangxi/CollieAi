"""体检 · 飞书：凭据、机器人、长连接、权限（用假编号试探），--chat、--dm 时查群和发测试消息。"""

import httpx

from .. import cards, feishu
from ..config import get_settings
from .report import FAIL, OK, Report, SKIP, WARN

NO_SCOPE = {99991672, 230027}  # 应用没开通接口要的权限（99991672 的报错里带权限名和申请链接）
ACTIVATE = {0: "租户待安装", 1: "租户停用", 2: "租户启用", 3: "安装后待启用", 4: "升级待启用",
            5: "license 过期停用", 6: "套餐到期或降级停用"}


# 只能靠事件收到、或者一试就真的改了数据（建群）的权限，按名字在已开通列表里找（列了几个写法的，开通任一个就行）
EVENT_SCOPES = [
    ("读群里所有消息（自动识别工单靠它）", ("im:message.group_msg",), True),
    ("收私聊消息（私聊问 Collie）", ("im:message.p2p_msg:readonly", "im:message.p2p_msg"), False),
    ("以应用身份发消息", ("im:message:send_as_bot", "im:message"), True),
    ("建抢修群（停线、高优先级设备单）", ("im:chat", "im:chat:create"), False),
    ("抢修群结案后改群名", ("im:chat", "im:chat:update"), False),
    ("改派时把不在群里的人拉进群", ("im:chat", "im:chat.members:write_only"), False),
    # 「获取群组中所有消息」不含机器人发的；要收设备监控等其他机器人发的告警，得另开这项（官方文档，未实测）
    ("收其他机器人发的设备告警（告警自动派单）", ("im:message.group_msg.include_bot:read", "im:message.group_bot_msg:readonly"),
     False),
]

# 用假编号试探的接口：(名称, 用途, 方法, 路径, 参数, 缺了算不算「没配好」)
PROBES = [
    ("下载群里的图片", "看现场照片", "GET", "/open-apis/im/v1/messages/om_collie_doctor/resources/img_collie_doctor",
     {"type": "image"}, False),
    ("读妙记", "会议妙记整理成工单", "GET", "/open-apis/minutes/v1/minutes/obcncolliedoctor", None, False),
    ("读云文档", "群里分享的文档进检索", "GET", "/open-apis/docx/v1/documents/doxcncolliedoctor/raw_content", None, False),
    ("读知识库", "群里分享的知识库链接进检索", "GET", "/open-apis/wiki/v2/spaces/get_node", {"token": "wikcncolliedoctor"},
     False),
    ("多维表", "「开通多维表」同步工单", "GET", "/open-apis/bitable/v1/apps/bascncolliedoctor/tables", {"page_size": 1},
     False),
]


# 会议待办写日程（CALENDAR_SYNC=1）：读机器人主日历是真调用（只读）；建日程、加参与人用假日历号试
_FAKE_CAL = "feishu.cn_colliedoctor@group.calendar.feishu.cn"
CALENDAR_PROBES = [
    ("读机器人主日历", "会议待办写日程", "POST", "/open-apis/calendar/v4/calendars/primary", None),
    ("建日程", "会议待办写日程", "POST", f"/open-apis/calendar/v4/calendars/{_FAKE_CAL}/events", None),
    ("加日程参与人", "会议待办写日程", "POST",
     f"/open-apis/calendar/v4/calendars/{_FAKE_CAL}/events/colliedoctor_0/attendees", {"user_id_type": "open_id"}),
    # 工单改截止、换负责人、结案时删旧日程（假编号，删不到真日程）
    ("删日程", "会议待办写日程", "DELETE", f"/open-apis/calendar/v4/calendars/{_FAKE_CAL}/events/colliedoctor_0",
     {"need_notification": "false"}),
]


def console_url() -> str:
    s = get_settings()
    base = "https://open.larksuite.com" if "larksuite" in s.feishu_domain else "https://open.feishu.cn"
    return f"{base}/app/{s.feishu_app_id}" if s.feishu_app_id else f"{base}/app"


def _no_scope_fix(purpose: str) -> str:
    return (f"{purpose}要这项权限：到 {console_url()} 「权限管理」开通报错里列的任一权限，\n"
            "然后在「版本管理与发布」创建版本并发布（企业管理员审批后生效）")


async def check_feishu(r: Report, chat_id: str = "", send: bool = False, dm: str = "") -> None:
    s = get_settings()
    r.head("飞书")
    if not (s.feishu_app_id and s.feishu_app_secret):
        r.add(SKIP, "飞书", "没配 App ID 和 App Secret，跳过")
        return

    try:
        await feishu.token(force=True)
        r.add(OK, "应用凭据", "拿到了 tenant_access_token")
    except feishu.FeishuError as e:
        if e.code == -1:
            r.add(FAIL, "应用凭据", f"连不上 {s.feishu_domain}：{e.msg}",
                  "检查网络和代理；海外 Lark 要把 FEISHU_DOMAIN 设成 https://open.larksuite.com")
        else:
            hint = feishu.TOKEN_HINTS.get(e.code, "")
            r.add(FAIL, "应用凭据", f"{e.code} {e.msg}" + (f"（{hint}）" if hint else ""),
                  f"到 {console_url()} 「凭证与基础信息」重新复制 App ID 和 App Secret；要用企业自建应用")
        return  # 凭据不对，后面都试不了

    try:
        bot = await feishu.bot_info()
        st = bot.get("activate_status")
        if st == 2:
            r.add(OK, "机器人", f"{bot.get('app_name') or ''}（{bot.get('open_id') or ''}），已启用")
        else:
            r.add(FAIL, "机器人", f"{bot.get('app_name') or ''} 状态是「{ACTIVATE.get(st, st)}」",
                  "到应用后台「版本管理与发布」发布版本，并请企业管理员在管理后台审批、启用这个应用")
    except feishu.FeishuError as e:
        r.add(FAIL, "机器人", f"{e.code} {e.msg}",
              f"到 {console_url()} 「添加应用能力」加上「机器人」，然后创建版本并发布")

    try:
        async with httpx.AsyncClient(timeout=15) as c:
            resp = await c.post(s.feishu_domain.rstrip("/") + "/callback/ws/endpoint", headers={"locale": "zh"},
                                json={"AppID": s.feishu_app_id, "AppSecret": s.feishu_app_secret})
        data = resp.json() if resp.status_code == 200 else {"code": resp.status_code, "msg": resp.text[:200]}
        if data.get("code") == 0 and (data.get("data") or {}).get("URL"):
            r.add(OK, "长连接", "能拿到长连接地址")
        else:
            r.add(FAIL, "长连接", f"{data.get('code')} {data.get('msg')}",
                  "核对应用凭据；连接数超限（1000040350）说明同一个应用已经有别的进程连着，先停掉旧进程")
    except (httpx.HTTPError, ValueError) as e:
        r.add(FAIL, "长连接", f"{e.__class__.__name__} {e}", "检查到飞书的网络（长连接要能出公网访问 wss）")

    await _check_scopes(r)

    chats: list[dict] = []
    try:
        page = ""
        for _ in range(10):
            params: dict = {"page_size": 100}
            if page:
                params["page_token"] = page
            d = await feishu.call("GET", "/open-apis/im/v1/chats", params)
            chats.extend(d.get("items") or [])
            if not d.get("has_more"):
                break
            page = d.get("page_token", "")
        if chats:
            names = "、".join((c.get("name") or c.get("chat_id", ""))[:12] for c in chats[:5])
            ext = sum(1 for c in chats if c.get("external"))
            r.add(OK, "所在的群", f"{len(chats)} 个（{names}{' 等' if len(chats) > 5 else ''}）"
                  + (f"，其中 {ext} 个外部群" if ext else ""))
        else:
            r.add(WARN, "所在的群", "机器人还没进任何群",
                  "在飞书群「设置 → 群机器人 → 添加机器人」选这个应用（应用要已发布，自己在可用范围内）")
    except feishu.FeishuError as e:
        if e.code in NO_SCOPE:
            r.add(FAIL, "所在的群", f"缺权限：{e.msg}", _no_scope_fix("读群信息"))
        else:
            r.add(FAIL, "所在的群", f"{e.code} {e.msg}", "机器人能力没启用时也会这样：先确认上面「机器人」一项正常")

    for probe in PROBES:
        await _probe(r, *probe)
    if get_settings().calendar_sync:  # 开了会议待办写日程才查，查了就算必需
        for probe in CALENDAR_PROBES:
            await _probe(r, *probe, True)
    else:
        r.add(SKIP, "日历", "CALENDAR_SYNC 没开，不查日历权限")

    if chat_id:
        await _check_chat(r, chat_id, send)
    if dm:
        try:
            await feishu.send_text_to_user(dm, "Collie 体检：私信正常，这条可以忽略。")
            r.add(OK, "私信", f"已发给 {dm}")
        except feishu.FeishuError as e:
            r.add(FAIL, "私信", f"{e.code} {e.msg}",
                  "对方要在应用的「可用范围」里，open_id 要是这个应用下的（ou_ 开头，群里 @Collie「我的ID」可查）")


async def _probe(r: Report, name: str, purpose: str, method: str, path: str, params: dict | None,
                 required: bool) -> None:
    try:
        await feishu.call(method, path, params)
        r.add(OK, name, "权限正常")
    except feishu.FeishuError as e:
        if e.code in NO_SCOPE:
            r.add(FAIL if required else WARN, name, f"缺权限：{e.msg}", _no_scope_fix(purpose))
        elif e.code == -1:
            r.add(WARN, name, f"没试成：{e.msg}")
        else:
            r.add(OK, name, f"没报缺权限（用假编号试的，接口回 {e.code}）")


async def _check_scopes(r: Report) -> None:
    try:
        d = await feishu.call("GET", "/open-apis/application/v6/scopes")
    except feishu.FeishuError as e:
        r.add(SKIP, "已开通的权限", f"查不到权限列表（{e.code} {e.msg}），下面逐个接口试")
        return
    scopes = d.get("scopes") or []
    granted = {x.get("scope_name") for x in scopes if x.get("grant_status") == 1}
    pending = sorted(x.get("scope_name") or "" for x in scopes if x.get("grant_status") != 1)
    r.add(OK, "已开通的权限", f"{len(granted)} 项")
    if pending:
        r.add(WARN, "还没生效的权限", "、".join(pending[:12]) + (" 等" if len(pending) > 12 else ""),
              "这些申请了但还没授权：到应用后台创建版本并发布，等企业管理员审批")
    for label, names, required in EVENT_SCOPES:
        if granted & set(names):
            r.add(OK, label, next(n for n in names if n in granted))
        else:
            r.add(FAIL if required else WARN, label, f"已开通的权限里没有 {' / '.join(names)}",
                  f"到 {console_url()} 「权限管理」搜索开通（权限名以后台为准），然后创建版本并发布")


async def _check_chat(r: Report, chat_id: str, send: bool) -> None:
    r.head(f"群 {chat_id}")
    try:
        info = await feishu.chat_info(chat_id)
        r.add(OK, "群信息", f"「{info.get('name') or ''}」" + ("，外部群（有企业外的人）" if info.get("external") else ""))
    except feishu.FeishuError as e:
        fix = "机器人不在这个群里，或者群 ID 写错了（群里 @Collie「我的ID」可查）"
        r.add(FAIL, "群信息", f"{e.code} {e.msg}", _no_scope_fix("读群信息") if e.code in NO_SCOPE else fix)
        return
    try:
        members = await feishu.chat_members(chat_id)
        r.add(OK, "群成员", f"{len(members)} 人")
    except feishu.FeishuError as e:
        r.add(FAIL, "群成员", f"{e.code} {e.msg}", _no_scope_fix("读群成员（判断谁能看哪些单）"))
    try:
        d = await feishu.call("GET", "/open-apis/im/v1/messages", {
            "container_id_type": "chat", "container_id": chat_id, "page_size": 5, "sort_type": "ByCreateTimeDesc"})
        r.add(OK, "读群消息", f"能读到群里的消息（最近 {len(d.get('items') or [])} 条）")
    except feishu.FeishuError as e:
        if e.code in NO_SCOPE:
            r.add(FAIL, "读群消息", f"缺权限：{e.msg}",
                  "读群消息要「获取群组中所有消息」im:message.group_msg，外加 im:message、im:message:readonly、\n"
                  f"im:message.history:readonly 中的任一个：到 {console_url()} 「权限管理」开通，然后创建版本并发布")
        else:
            r.add(FAIL, "读群消息", f"{e.code} {e.msg}", "机器人要在群里，机器人能力要已启用")
    if not send:
        r.add(SKIP, "发消息", "没加 --send，不发")
        return
    try:
        mid = await feishu.send_card(chat_id, cards.plain_card("发消息正常，正在试更新卡片……", "Collie 体检", "blue"))
        r.add(OK, "发卡片", "已发到群里")
    except feishu.FeishuError as e:
        r.add(FAIL, "发卡片", f"{e.code} {e.msg}",
              _no_scope_fix("发消息") if e.code in NO_SCOPE else "机器人可能被移出群，或者群设置了仅群主可发言")
        return
    try:
        await feishu.patch_card(mid, cards.plain_card("发消息、更新卡片都正常。这条可以忽略。", "Collie 体检", "green"))
        r.add(OK, "更新卡片", "正常")
    except feishu.FeishuError as e:
        r.add(FAIL, "更新卡片", f"{e.code} {e.msg}", _no_scope_fix("按钮点完后更新卡片"))
