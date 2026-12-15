"""配置向导接上平台以后的几步（服务正常运行时才有，用的是服务正在用的凭据和连接）：

- 权限和事件：逐项打勾。飞书已开通的权限从权限列表接口读（application/v6/scopes），读不到名字的几类接口用假编号试；
  钉钉用假编号试，缺权限时钉钉回包里列出权限点；事件订阅、Stream 模式这类没有接口能查的，服务收到过一次就自动打勾
  （seen.py），还没收到过的管理员可以手动勾上「已配好」。缺的权限汇总成可复制的清单：飞书是「权限管理 → 批量导入」
  用的 JSON，钉钉是权限点一行一个。
- 上线的群：飞书列机器人所在的群（im/v1/chats），钉钉、企业微信没有这种接口，列收到过消息的群；每个群设上线、
  自动识别和负责人（角色「负责人」）。
- 导入通讯录：把平台通讯录里的人登记进统一身份（identity.observe），按手机号邮箱归并要开着 IDENTITY_MATCH；
  后台慢慢导，进度记在 kv。企业微信不导（见 import_support）。
- 全局管理员：从登记过的飞书账号里选，明文存在 kv（setup.ADMINS_KEY，不是密钥），马上生效。
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass

from .. import bg, channels, cluster, db, feishu, identity, people, roles, seen, warroom
from ..config import get_settings
from . import save_admins as _store_admins

log = logging.getLogger(__name__)

TICKS_KEY = "setup_ticks"          # 管理员手动勾上的「已配好」：{平台:项: 时刻}
IMPORT_KEY = "setup_import:{}"     # 导入通讯录的进度
IMPORT_LIMIT = 20000               # 一个平台最多导多少人
IMPORT_BEAT = 20                   # 导入时每隔几秒报一次进度
IMPORT_STALE = 180                 # 进度这么久没动就当中断了（进程重启），可以重新导
SEEN_RECENT = 30 * 86400           # 30 天内收到过的事件才算数


# ---------- 权限和事件 ----------

@dataclass(frozen=True)
class Need:
    key: str
    label: str
    purpose: str
    required: bool = False
    scopes: tuple[str, ...] = ()   # 飞书权限名：开了其中任一个就算
    events: tuple[str, ...] = ()   # seen.py 的事件名：收到过其中任一类就算
    code: str = ""                 # 后台里要填、要找的名字（事件名、回调名）
    sure: bool = True              # 第一个权限名有把握：放进可复制的清单（名字不对时飞书批量导入会整段报错）


FEISHU_SCOPES = (
    Need("group_msg", "获取群组中所有消息", "自动识别群里的工单", True, ("im:message.group_msg",)),
    Need("at_msg", "接收群里 @ 机器人的消息", "群里 @Collie", True,
         ("im:message.group_at_msg:readonly", "im:message.group_at_msg", "im:message.group_msg")),
    Need("p2p", "读取用户发给机器人的单聊消息", "私聊问 Collie", False, ("im:message.p2p_msg:readonly", "im:message.p2p_msg")),
    Need("send", "以应用的身份发消息", "回复、卡片、提醒、私信", True, ("im:message:send_as_bot", "im:message")),
    Need("chat_read", "获取群组信息", "群名、群成员（谁能看哪些单）", True, ("im:chat:readonly", "im:chat")),
    Need("resource", "获取与上传图片或文件资源", "看群里的现场照片", False, ("im:resource",)),
    # 建群、改群名、拉人：细分权限也行，清单里放「获取与更新群组信息」im:chat（一项全管，名字有把握）
    Need("chat_create", "创建群", "拉抢修群", False, ("im:chat", "im:chat:create")),
    Need("chat_update", "更新群信息", "抢修群结案后改群名", False, ("im:chat", "im:chat:update")),
    Need("chat_members", "将用户或机器人拉入群聊", "改派时把不在群里的人拉进来", False, ("im:chat", "im:chat.members:write_only")),
    Need("bot_msg", "获取群组中用户和机器人消息", "收设备监控机器人发的告警", False,
         ("im:message.group_msg.include_bot:read", "im:message.group_bot_msg:readonly"), sure=False),
    Need("contact", "获取通讯录基本信息", "导入通讯录（部门和成员）", False,
         ("contact:contact.base:readonly", "contact:contact:readonly_as_app")),
    Need("user_base", "获取用户基本信息", "导入通讯录时的人名、看板登录", False,
         ("contact:user.base:readonly", "contact:contact:readonly_as_app")),
    Need("phone", "获取用户手机号", "统一身份按手机号归并几个平台的账号", False, ("contact:user.phone:readonly",)),
    Need("email", "获取用户邮箱信息", "统一身份按邮箱归并", False, ("contact:user.email:readonly",)),
)
FEISHU_EVENTS = (
    Need("ev_message", "接收消息", "收群消息和私聊（没有它什么都收不到）", True,
         events=("group_msg", "at_msg", "p2p", "bot_msg"), code="im.message.receive_v1"),
    Need("ev_card", "卡片回传交互（回调）", "工单卡片上的按钮", True, events=("card",), code="card.action.trigger"),
    Need("ev_bot_added", "机器人进群", "进群时发欢迎卡片", False, events=("bot_added",), code="im.chat.member.bot.added_v1"),
    Need("ev_user_added", "用户进群", "新人进群发入门卡片", False, events=("user_added",), code="im.chat.member.user.added_v1"),
    Need("ev_minutes", "妙记生成", "会开完自动整理待办（群设置里配了会议关键字才用）", False, events=("minutes",),
         code="minutes.minute.generated_v1"),
)
DING_EVENTS = (
    Need("ev_message", "机器人收消息（Stream 模式）", "群里 @Collie、单聊", True, events=("at_msg", "p2p"),
         code="机器人配置 → 消息接收模式 → Stream 模式"),
    Need("ev_card", "卡片回调", "卡片上的按钮", False, events=("card",), code="/v1.0/card/instances/callback"),
)
WECOM_EVENTS = (
    Need("ev_message", "收消息", "群里 @Collie、单聊", True, events=("at_msg", "p2p")),
    Need("ev_card", "模板卡片按钮", "卡片上的按钮", False, events=("card",)),
)
# 导入通讯录要读部门和成员：只读接口，用根部门试（权限范围不含根部门时也会报，报错里写着原因）
CONTACT_PROBES = [
    ("读通讯录的部门", "导入通讯录", "GET", "/open-apis/contact/v3/departments/0/children",
     {"department_id_type": "open_department_id", "page_size": 1}, False),
    ("读部门成员", "导入通讯录", "GET", "/open-apis/contact/v3/users/find_by_department",
     {"department_id": "0", "department_id_type": "open_department_id", "user_id_type": "open_id", "page_size": 1}, False),
]
_SCOPE_IN_MSG = re.compile(r"\[([^\[\]]+)\]")


def _scopes_in(msg: str) -> list[str]:
    """飞书缺权限的报错里列着要开的权限名（[im:resource, ...]），拿出来放进可复制的清单。"""
    out: list[str] = []
    for grp in _SCOPE_IN_MSG.findall(msg or ""):
        out += [x.strip() for x in grp.split(",") if re.fullmatch(r"[a-z0-9_]+(:[a-z0-9_.-]+)+", x.strip())]
    return list(dict.fromkeys(out))


def _item(key: str, label: str, purpose: str, required: bool, status: str, detail: str = "", *, kind: str = "scope",
          code: str = "", tickable: bool = False, ticked: int = 0) -> dict:
    """status：ok 好了、todo 还没配、warn 没试成或说不准、skip 用不上。"""
    return {"key": key, "label": label, "purpose": purpose, "required": required, "status": status, "detail": detail,
            "kind": kind, "code": code, "tickable": tickable, "ticked": ticked}


async def _events(platform: str, needs: tuple[Need, ...], ticks: dict) -> list[dict]:
    now = time.time()
    out = []
    for n in needs:
        at = max([await seen.when(platform, e) for e in n.events] or [0])
        tick = int(ticks.get(f"{platform}:{n.key}") or 0)
        if at and now - at < SEEN_RECENT:
            out.append(_item(n.key, n.label, n.purpose, n.required, "ok",
                             f"{_ago(now - at)}收到过", kind="event", code=n.code))
        else:
            out.append(_item(n.key, n.label, n.purpose, n.required, "ok" if tick else "todo",
                             "已在后台配好，还没收到过" if tick else "还没收到过", kind="event", code=n.code,
                             tickable=True, ticked=tick))
    return out


async def _conn(platform: str, ch) -> tuple[str, str]:
    """收消息的长连接现在怎么样：(ok/todo/warn, 说明)。拆成几个进程时连接在 connector 进程上，这个进程看不到
    它连没连上：看报到记录里谁拿着这个平台的连接，再看最近一天收没收到过消息。"""
    if not cluster.shared() or cluster.holds_conn(platform):
        st = ch.connected()
        return ("ok", "连着") if st else ("todo", ch.status() or "没连上")
    holder = ""
    for p in await cluster.alive():
        try:
            held = json.loads(p.get("holds") or "[]")
        except ValueError:
            held = []
        if f"conn:{platform}" in held:
            holder = p.get("name") or ""
            break
    if not holder:
        return "todo", "没有进程拿着这个平台的连接：看 connector 进程起来没有（--role connector）"
    recent = max([await seen.when(platform, e) for e in ("at_msg", "p2p", "group_msg")])
    if recent and time.time() - recent < 86400:
        return "ok", f"在进程 {holder} 上，{_ago(time.time() - recent)}收到过消息"
    return "warn", f"在进程 {holder} 上，这里看不到连没连上：用 python -m app.doctor 或那个进程的 /healthz 看"


def _ago(sec: float) -> str:
    if sec < 3600:
        return "一小时内"
    if sec < 86400:
        return f"{int(sec // 3600)} 小时前"
    return f"{int(sec // 86400)} 天前"


async def _feishu(ticks: dict) -> dict:
    from ..doctor.feishu_check import CALENDAR_PROBES, NO_SCOPE, PROBES, console_url
    s = get_settings()
    items: list[dict] = []
    copy: list[str] = []
    try:
        bot = await feishu.bot_info()
        ok = bot.get("activate_status") == 2
        items.append(_item("bot", "机器人能力已启用、版本已发布", "收发消息", True, "ok" if ok else "todo",
                           "" if ok else "到「版本管理与发布」发布版本，请企业管理员审批", kind="console"))
    except feishu.FeishuError as e:
        items.append(_item("bot", "机器人能力已启用、版本已发布", "收发消息", True, "todo", f"{e.code} {e.msg}", kind="console"))
    try:
        d = await feishu.call("GET", "/open-apis/application/v6/scopes")
        scopes = d.get("scopes") or []
        granted = {x.get("scope_name") for x in scopes if x.get("grant_status") == 1}
        pending = {x.get("scope_name") for x in scopes if x.get("grant_status") != 1}
    except feishu.FeishuError as e:
        granted = pending = None
        items.append(_item("scopes", "已开通的权限", "", False, "warn", f"查不到权限列表（{e.code} {e.msg}），下面几项要自己对着后台看"))
    want_contact = identity.lookup_enabled()
    for n in FEISHU_SCOPES:
        if n.key in ("phone", "email") and not want_contact:
            items.append(_item(n.key, n.label, n.purpose, False, "skip", "只接了一个平台，用不上（IDENTITY_MATCH）",
                               code=n.scopes[0]))
            continue
        if granted is None:
            items.append(_item(n.key, n.label, n.purpose, n.required, "warn", "", code=n.scopes[0]))
            copy += n.scopes[:1] if n.sure else []
            continue
        have = next((x for x in n.scopes if x in granted), "")
        wait = next((x for x in n.scopes if x in pending), "")
        if have:
            items.append(_item(n.key, n.label, n.purpose, n.required, "ok", have, code=have))
        else:
            items.append(_item(n.key, n.label, n.purpose, n.required, "todo",
                               f"申请了，等发布版本、管理员审批（{wait}）" if wait else
                               "没开" if n.sure else "没开（权限名以后台为准，没放进下面的清单）", code=n.scopes[0]))
            copy += n.scopes[:1] if n.sure else []
    probes = list(PROBES) + CONTACT_PROBES
    if s.calendar_sync:  # 开了会议待办写日程才查，查了就算必需
        probes += [(*p, True) for p in CALENDAR_PROBES]
    for name, purpose, method, path, params, required in probes:
        try:
            await feishu.call(method, path, params)
            items.append(_item("probe:" + name, name, purpose, required, "ok", "权限正常", kind="probe"))
        except feishu.FeishuError as e:
            if e.code in NO_SCOPE:
                need = _scopes_in(e.msg)
                copy += need[:1]
                items.append(_item("probe:" + name, name, purpose, required, "todo",
                                   f"缺权限（开其中任一个：{'、'.join(need)}）" if need else f"缺权限：{e.msg[:200]}",
                                   kind="probe", code=need[0] if need else ""))
            elif e.code == -1:
                items.append(_item("probe:" + name, name, purpose, required, "warn", f"没试成：{e.msg[:200]}", kind="probe"))
            else:
                items.append(_item("probe:" + name, name, purpose, required, "ok", f"没报缺权限（假编号试的，回 {e.code}）",
                                   kind="probe"))
    items += await _events("feishu", FEISHU_EVENTS, ticks)
    console = console_url()
    return {"platform": "feishu", "label": "飞书", "items": items,
            "links": [{"label": "权限管理", "url": f"{console}/auth"}, {"label": "应用后台", "url": console}],
            "copy": json.dumps({"scopes": {"tenant": list(dict.fromkeys(copy)), "user": []}}, ensure_ascii=False, indent=2)
            if copy else "",
            "copy_hint": "飞书开放平台 → 应用 →「权限管理」→「批量导入/导出权限」→ 导入，粘贴这段，然后创建版本并发布",
            "event_hint": "「事件与回调」里订阅方式选「使用长连接接收事件」，添加下面的事件；回调也选长连接，添加 card.action.trigger"}


async def _dingtalk(ticks: dict) -> dict:
    import httpx

    from ..channels import dingtalk as dt
    from ..doctor.ding_check import DING_CONSOLE, DING_PROBES, _ding_denied
    ch = channels.get("dingtalk")
    items: list[dict] = []
    copy: list[str] = []
    try:
        t = await ch.token()
        items.append(_item("token", "应用凭据", "", True, "ok", "拿到了 accessToken", kind="console"))
    except channels.ChannelError as e:
        items.append(_item("token", "应用凭据", "", True, "todo", f"{e.code} {e.msg}", kind="console"))
        return {"platform": "dingtalk", "label": "钉钉", "items": items, "links": [{"label": "开发者后台", "url": DING_CONSOLE}],
                "copy": "", "copy_hint": "", "event_hint": ""}
    st, detail = await _conn("dingtalk", ch)
    items.append(_item("stream", "Stream 长连接", "收消息、卡片回调", True, st, detail, kind="console"))
    tpl = ch.template()
    for name, purpose, method, path, body, required in DING_PROBES:
        if name == "卡片" and not tpl:
            continue
        payload = {**body, "robotCode": ch.robot_code()} if "robot" in path else body
        try:
            resp = await ch.http().request(method, f"{dt.API}{path}", json=payload, headers={"x-acs-dingtalk-access-token": t})
            data = resp.json() if resp.content else {}
        except (httpx.HTTPError, ValueError) as e:
            items.append(_item("probe:" + name, name, purpose, required, "warn", f"没试成：{e.__class__.__name__}", kind="probe"))
            continue
        denied = _ding_denied(resp.status_code, data if isinstance(data, dict) else {})
        if denied:
            need = ((data.get("accessdenieddetail") or {}).get("requiredScopes") or []) if isinstance(data, dict) else []
            copy += [x for x in need if isinstance(x, str)]
            items.append(_item("probe:" + name, name, purpose, required, "todo", f"缺权限：{denied}", kind="probe",
                               code=need[0] if need else ""))
        else:
            items.append(_item("probe:" + name, name, purpose, required, "ok", f"权限已开（假编号回 HTTP {resp.status_code}）",
                               kind="probe"))
    try:  # 导入通讯录要读部门：只读，用根部门试
        await ch.oapi("/topapi/v2/department/listsubid", {"dept_id": 1})
        items.append(_item("probe:通讯录", "读通讯录", "导入通讯录", False, "ok", "能读部门", kind="probe"))
    except channels.ChannelError as e:
        items.append(_item("probe:通讯录", "读通讯录", "导入通讯录", False, "todo",
                           f"{e.code} {e.msg[:200]}：开通讯录「成员信息读权限」「部门信息读权限」（以后台写法为准）", kind="probe"))
    items += await _events("dingtalk", DING_EVENTS if tpl else DING_EVENTS[:1], ticks)
    return {"platform": "dingtalk", "label": "钉钉", "items": items, "links": [{"label": "开发者后台", "url": DING_CONSOLE}],
            "copy": "\n".join(dict.fromkeys(copy)),
            "copy_hint": "钉钉开发者后台 → 应用 →「权限管理」里逐个搜这些权限点申请开通，再发布版本",
            "event_hint": "应用加「机器人」能力，消息接收模式选「Stream 模式」，然后发布"}


async def _wecom(ticks: dict) -> dict:
    from ..doctor.wecom_check import WECOM_CONSOLE
    ch = channels.get("wecom")
    items: list[dict] = []
    mode = ch.mode()
    if mode == "ws":
        st, detail = await _conn("wecom", ch)
        items.append(_item("conn", "智能机器人 API 模式、长连接", "收消息、主动发提醒", True, st, detail, kind="console"))
    else:
        items.append(_item("conn", "智能机器人 API 模式、回调", "收消息", True, "ok", "回调模式：收到过消息才算通（见下面）",
                           kind="console"))
    if ch.app_configured():
        try:
            await ch.qyapi("GET", "/cgi-bin/user/get", params={"userid": "collie_doctor_nobody"})
            items.append(_item("app", "自建应用读成员", "查群里的人叫什么", False, "ok", "", kind="probe"))
        except channels.ChannelError as e:
            ok = e.code in (60111,)
            items.append(_item("app", "自建应用读成员", "查群里的人叫什么", False, "ok" if ok else "todo",
                               "权限正常（假编号回找不到人）" if ok else f"{e.code} {e.msg[:200]}：应用的可见范围要包含群里的人",
                               kind="probe"))
    else:
        items.append(_item("app", "自建应用（可选）", "查群里的人叫什么", False, "skip", "没配：群里的人按编号显示，说过「本人叫……」的除外",
                           kind="probe"))
    items += await _events("wecom", WECOM_EVENTS, ticks)
    return {"platform": "wecom", "label": "企业微信", "items": items, "links": [{"label": "管理后台", "url": WECOM_CONSOLE}],
            "copy": "", "copy_hint": "",
            "event_hint": "智能机器人开「API 模式」，接收方式选长连接（或回调），然后把机器人拉进群"}


async def permissions() -> list[dict]:
    """各平台的权限和事件清单（按接上的平台）。"""
    ticks = await db.kv_get(TICKS_KEY, {}) or {}
    ticks = ticks if isinstance(ticks, dict) else {}
    out = []
    for ch in channels.enabled():
        fn = {"feishu": _feishu, "dingtalk": _dingtalk, "wecom": _wecom}.get(ch.platform)
        if fn is None:
            continue
        try:
            sec = await fn(ticks)
        except Exception as e:  # noqa: BLE001  一个平台查出错不挡别的平台
            log.exception("配置向导查 %s 的权限出错", ch.label)
            sec = {"platform": ch.platform, "label": ch.label, "copy": "", "copy_hint": "", "event_hint": "", "links": [],
                   "items": [_item("error", "没查成", "", True, "warn", f"{e.__class__.__name__}，详情见服务日志")]}
        n = [i for i in sec["items"] if i["required"]]
        sec["done"] = sum(1 for i in n if i["status"] == "ok")
        sec["total"] = len(n)
        out.append(sec)
    return out


async def tick(platform: str, key: str, on: bool) -> None:
    """管理员手动勾上（或取消）「已在后台配好」：只给事件这类查不到的项用。"""
    allowed = {"feishu": FEISHU_EVENTS, "dingtalk": DING_EVENTS, "wecom": WECOM_EVENTS}.get(platform, ())
    if key not in {n.key for n in allowed}:
        raise ValueError("这一项不用手动勾")
    ticks = await db.kv_get(TICKS_KEY, {}) or {}
    ticks = ticks if isinstance(ticks, dict) else {}
    if on:
        ticks[f"{platform}:{key}"] = int(time.time())
    else:
        ticks.pop(f"{platform}:{key}", None)
    await db.kv_set(TICKS_KEY, ticks)


# ---------- 上线的群 ----------

async def chats() -> dict:
    """[{chat_id, name, platform, external, active, auto_extract, owners: [{open_id, name}], members, known}]。
    飞书列机器人所在的群；钉钉、企业微信列收到过消息的群。抢修群、单聊不列。"""
    rows = {r["chat_id"]: r for r in await db.fetchall("SELECT * FROM chats")}
    listed: dict[str, dict] = {}
    note = ""
    if channels.get("feishu").configured():
        try:
            for c in await feishu.bot_chats():
                if c.get("chat_id"):
                    listed[c["chat_id"]] = c
        except feishu.FeishuError as e:
            note = f"读不到飞书机器人所在的群（{e.code} {e.msg[:120]}），下面只列登记过的群"
    counts = {r["chat_id"]: r["n"] for r in await db.fetchall(
        "SELECT chat_id, COUNT(*) AS n FROM members WHERE left_at=0 GROUP BY chat_id")}
    owners: dict[str, list[str]] = {}
    for r in await db.fetchall("SELECT chat_id, open_id FROM roles WHERE role=? ORDER BY created_at", ("负责人",)):
        owners.setdefault(r["chat_id"], []).append(r["open_id"])
    out = []
    for cid in dict.fromkeys([*listed, *rows]):
        row, api = rows.get(cid), listed.get(cid) or {}
        if ":dm:" in cid or (row and warroom.is_war_room(row)):
            continue
        if channels.platform_of(cid) == "feishu" and listed and cid not in listed:
            continue  # 机器人已经不在这个飞书群里了
        if not row and not api:
            continue
        if not ((row or {}).get("name") or api.get("name")) and not api:
            continue  # 没有名字的（私聊记录）
        out.append(await _shape(cid, row, api, counts.get(cid, 0), owners.get(cid, [])))
    out.sort(key=lambda c: (c["platform"] != "飞书", not c["active"], c["name"]))
    others = [ch.label for ch in channels.enabled() if ch.platform != "feishu"]
    return {"chats": out, "note": note,
            "others": f"{'、'.join(others)}没有接口列出机器人在哪些群：在群里 @{get_settings().bot_name} 说一句话，刷新就能看到"
            if others else ""}


async def _shape(cid: str, row: dict | None, api: dict, members: int, owner_ids: list[str]) -> dict:
    s = people.settings_of(row)
    return {"chat_id": cid, "name": (row or {}).get("name") or api.get("name") or cid, "platform": channels.label_of(cid),
            "external": bool((row or {}).get("external") or api.get("external")),
            "active": people.is_active(row), "auto_extract": bool(s.get("auto_extract", True)),
            "read_all": channels.supports(cid, "read_all"),
            "owners": [{"open_id": x, "name": await people.name_of(x, cid)} for x in owner_ids],
            "members": members, "known": bool(row)}


async def _known_chat(chat_id: str) -> dict:
    """确认这个群能设：登记过，或者是机器人所在的群（第一次设时顺便登记、读成员）。"""
    row = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
    if row is None:
        if channels.platform_of(chat_id) != "feishu" or not chat_id.startswith("oc_"):
            raise LookupError("没有这个群")
        try:
            await feishu.chat_info(chat_id)
        except feishu.FeishuError as e:
            raise LookupError(f"读不到这个群（{e.code}）：机器人要在群里") from e
        row = await people.ensure_chat(chat_id, force=True)
    if warroom.is_war_room(row):
        raise LookupError("抢修群不用设")
    return row


async def chat_members(chat_id: str) -> list[dict]:
    await _known_chat(chat_id)
    await people.ensure_chat(chat_id)
    return [m for m in await people.members(chat_id) if m["name"]]


async def save_chat(chat_id: str, active: bool | None, auto_extract: bool | None, owner: str | None, by: str) -> dict:
    """改一个群：上线、自动识别、负责人（owner 为空串是去掉负责人，None 是不改）。"""
    row = await _known_chat(chat_id)
    if owner is not None:  # 先查负责人，不行就什么都不改
        current = [r["open_id"] for r in await db.fetchall("SELECT open_id FROM roles WHERE chat_id=? AND role=?",
                                                            (chat_id, "负责人"))]
        if len(current) > 1:
            raise ValueError("这个群设了几个负责人，到看板的群设置页改")
        if owner and owner not in {m["open_id"] for m in await people.members(chat_id)}:
            raise ValueError("负责人要从群成员里选")
    changes = {}
    if active is not None:
        changes["active"] = bool(active)
    if auto_extract is not None:
        changes["auto_extract"] = bool(auto_extract)
    if changes:
        await people.update_settings(chat_id, changes)
    if owner is not None:
        await roles.replace(chat_id, "负责人", [owner] if owner else [], by)
    log.info("配置向导改了群 %s（%s）：%s%s", row.get("name") or chat_id, by, changes,
             f" 负责人={owner or '去掉'}" if owner is not None else "")
    row = await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
    n = (await db.fetchone("SELECT COUNT(*) AS n FROM members WHERE chat_id=? AND left_at=0", (chat_id,)) or {}).get("n") or 0
    ids = [r["open_id"] for r in await db.fetchall("SELECT open_id FROM roles WHERE chat_id=? AND role=? ORDER BY created_at",
                                                   (chat_id, "负责人"))]
    return await _shape(chat_id, row, {}, n, ids)


# ---------- 导入通讯录 ----------

def import_support(platform: str) -> str:
    """不能导的原因；能导返回空串。"""
    if platform == "wecom":
        return ("企业微信不导：智能机器人收到的编号可能是加密过的，和通讯录里的对不上，导进来会多出一批对不上的人；"
                "大家在群里说过话就登记上了，名字靠自建应用查")
    if platform not in ("feishu", "dingtalk"):
        return "这个平台不支持"
    return ""


async def import_status() -> dict:
    """{linked: 几个人打通了两个以上平台, match: 按手机号邮箱归并开没开, platforms: [各平台的进度]}"""
    out = []
    now = time.time()
    for ch in channels.enabled():
        st = await db.kv_get(IMPORT_KEY.format(ch.platform), {}) or {}
        st = st if isinstance(st, dict) else {}
        if st.get("state") == "running" and now - (st.get("beat") or 0) > IMPORT_STALE:
            st = {**st, "state": "stopped"}
        n = (await db.fetchone("SELECT COUNT(*) AS n FROM identities WHERE platform=?", (ch.platform,)) or {}).get("n") or 0
        out.append({"platform": ch.platform, "label": ch.label, "why_not": import_support(ch.platform), "accounts": n, **st})
    return {"linked": await _linked(), "match": identity.lookup_enabled(), "platforms": out}


async def start_import(platform: str, by: str) -> None:
    why = import_support(platform)
    if why:
        raise ValueError(why)
    if platform not in {ch.platform for ch in channels.enabled()}:
        raise ValueError("这个平台没接上")
    key = IMPORT_KEY.format(platform)
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (key,))
    st = db.json_dict(row["value"]) if row else {}
    if st.get("state") == "running" and time.time() - (st.get("beat") or 0) <= IMPORT_STALE:
        raise ValueError("正在导")
    now = int(time.time())
    new = json.dumps({"state": "running", "started": now, "beat": now, "seen": 0, "new": 0, "by": by[:100]},
                     ensure_ascii=False)
    # 按读到的旧值改（两个人同时点、两个 web 进程同时收到，只有一个改得到）
    if row:
        ok = await db.update("UPDATE kv SET value=? WHERE key=? AND value=?", (new, key, row["value"]))
    else:
        ok = await db.insert_ignore("INSERT OR IGNORE INTO kv(key, value) VALUES(?, ?)", (key, new))
    if not ok:
        raise ValueError("正在导")
    bg.spawn(_import(platform), f"contacts_import_{platform}")


async def _linked() -> int:
    r = await db.fetchone("SELECT COUNT(*) AS n FROM (SELECT person_id FROM identities GROUP BY person_id "
                          "HAVING COUNT(DISTINCT platform) > 1) AS x")
    return (r or {}).get("n") or 0


async def _import(platform: str) -> None:
    key = IMPORT_KEY.format(platform)
    st = await db.kv_get(key, {}) or {}
    contacts = identity.lookup_enabled()  # 按手机号邮箱归并开着才读、才存（只存哈希）
    before = await _linked()
    seen_n = new = 0
    beat = time.time()
    try:
        async for u in channels.get(platform).directory():
            if time.time() - beat > IMPORT_BEAT:  # 按时间报进度：查部门时半天出不来一个人，也不能被当成中断
                beat = time.time()
                await db.kv_set(key, {**st, "beat": int(beat), "seen": seen_n, "new": new})
            uid = u.get("user_id") or ""
            if not uid:
                continue
            had = identity.person_id(uid)
            mobile, email = (u.get("mobile") or "", u.get("email") or "") if contacts else ("", "")
            await identity.observe(uid, u.get("name") or "", mobile, email)
            if contacts:
                await db.execute("UPDATE identities SET checked_at=? WHERE user_id=?", (int(time.time()), uid))
            seen_n += 1
            new += 0 if had else 1
            if seen_n >= IMPORT_LIMIT:
                st["truncated"] = IMPORT_LIMIT
                break
    except channels.ChannelError as e:
        log.warning("导入%s通讯录失败：%s", channels.label_of(platform), e)
        await db.kv_set(key, {**st, "state": "failed", "beat": int(time.time()), "seen": seen_n, "new": new,
                              "error": f"{e.code} {str(e.msg)[:200]}", "finished": int(time.time())})
        return
    except Exception as e:  # noqa: BLE001
        log.exception("导入%s通讯录出错", channels.label_of(platform))
        await db.kv_set(key, {**st, "state": "failed", "beat": int(time.time()), "seen": seen_n, "new": new,
                              "error": f"程序出错（{e.__class__.__name__}），详情见服务日志", "finished": int(time.time())})
        return
    linked = await _linked() - before
    log.info("导入%s通讯录：%s 人，新登记 %s 人，新打通 %s 人", channels.label_of(platform), seen_n, new, linked)
    await db.kv_set(key, {**st, "state": "done", "beat": int(time.time()), "seen": seen_n, "new": new, "linked": linked,
                          "finished": int(time.time()), "contacts": contacts})


# ---------- 全局管理员 ----------

def _env_admins() -> bool:
    import os
    return bool((os.environ.get("ADMIN_OPEN_IDS") or "").strip())


async def admins(q: str = "") -> dict:
    """现在的全局管理员，和按名字搜到的人（登记过的飞书账号，最多 30 个）。"""
    cur = list(get_settings().admin_open_ids)
    q = q.strip()[:20]
    rows = await db.fetchall("SELECT user_id, name FROM identities WHERE platform='feishu' AND name!='' AND name LIKE ? "
                             "ORDER BY name LIMIT 30", (f"%{q}%",))
    total = (await db.fetchone("SELECT COUNT(*) AS n FROM identities WHERE platform='feishu' AND name!=''") or {}).get("n") or 0
    return {"env": _env_admins(), "total": total,
            "current": [{"open_id": x, "name": await _name(x)} for x in cur],
            "people": [{"open_id": r["user_id"], "name": r["name"]} for r in rows]}


async def _name(uid: str) -> str:
    """导进来、还没在群里说过话的人，群成员表里没有名字：先看统一身份登记的名字。"""
    r = await db.fetchone("SELECT name FROM identities WHERE user_id=? AND name!=''", (uid,))
    return (r or {}).get("name") or await people.name_of(uid)


async def save_admins(open_ids: list[str], me: str, by: str) -> dict:
    """存全局管理员。me 是看板登录进来的管理员自己（设置码进来的为空）：不能把自己去掉。"""
    if _env_admins():
        raise ValueError("全局管理员在环境变量 ADMIN_OPEN_IDS 里设了，要在那里改")
    ids = list(dict.fromkeys(x.strip() for x in open_ids if x and x.strip()))
    if not ids:
        raise ValueError("至少要有一个全局管理员")
    if len(ids) > 50:
        raise ValueError("全局管理员太多了")
    known = {r["user_id"] for r in await db.fetchall(
        f"SELECT user_id FROM identities WHERE platform='feishu' AND user_id IN ({','.join('?' * len(ids))})", ids)}
    known |= set(get_settings().admin_open_ids)
    if any(x not in known for x in ids):
        raise ValueError("只能从登记过的飞书账号里选")
    if me and not any(identity.same(me, x) for x in ids):
        raise ValueError("不能把自己去掉：要换人，请让留下的管理员来改")
    await _store_admins(",".join(ids), by)
    return await admins()
