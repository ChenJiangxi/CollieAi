"""体检：逐项检查配置、数据库、模型接口、飞书凭据和权限，打印哪项没配好、去哪里配。

  .venv/bin/python -m app.doctor                          # 配置、数据库、模型、飞书凭据与权限、业务数据
  .venv/bin/python -m app.doctor --chat oc_xxx            # 另外查这个群：群信息、成员、能不能读群消息
  .venv/bin/python -m app.doctor --chat oc_xxx --send     # 再往这个群发一张测试卡片，并更新一次
  .venv/bin/python -m app.doctor --dm ou_xxx              # 给这个人发一条测试私信（早间待办、组织体检要用）
  .venv/bin/python -m app.doctor --chat ding:cidxxx --send  # 钉钉的群（ding: 加 openConversationId），--dm ding:userid 同理
  .venv/bin/python -m app.doctor --chat wecom:chatid --send # 企业微信的群（服务没在跑时临时连长连接发），--dm wecom:userid 同理
  .venv/bin/python -m app.doctor --no-llm                 # 不调模型

岗位助手配了自己飞书应用的（AGENT_QUALITY_APP_ID 这类环境变量有值），另外查它的凭据、机器人、长连接和权限，
以及主机器人读通讯录换 user_id 的权限（助手用自己的机器人 @ 人、收按钮回调时要换算）。
统一身份（IDENTITY_MATCH）要按手机号邮箱归并时，查飞书读手机号、邮箱的权限，以及库里已经打通了几个人。
配了钉钉（DINGTALK_CLIENT_ID）的，另外查钉钉凭据、Stream 连接地址和各接口的权限（假编号试探，钉钉缺权限回 403 并列出
权限点）；--chat、--dm 给 ding: 开头的编号时查钉钉的群、发钉钉的测试卡片和私信。
配了企业微信（WECOM_BOT_ID 或 WECOM_TOKEN 等）的，另外查企业微信：配置配齐没有；长连接模式下服务在跑就看服务报的连接状态
（同一个机器人同时只能有一个长连接，体检另连会把服务顶掉），没在跑才临时订阅一下；回调模式下按企业微信保存回调地址的样子
造一个校验请求去访问 PUBLIC_BASE_URL/wecom/callback，看地址通不通、加解密对不对得上；配了自建应用的查查人名的权限。

密钥照常从环境变量读（比如 secret exec FEISHU_APP_ID FEISHU_APP_SECRET DEEPSEEK_API_KEY -- ...）。
只读：不建库、不改库；只有加了 --send、--dm 才会真的发消息。模型每家调两次，每次几十个 token。
有「没配好」的项退出码为 1，只有提醒时为 0。

飞书接口按官方文档写（权限列表 application/v6/scopes、机器人信息 bot/v3/info、长连接地址 /callback/ws/endpoint），
还没在真实企业飞书里跑过。权限是用假编号去调接口试出来的：飞书在缺权限时回 99991672 并列出要开的权限名，
回别的错（比如「找不到」）说明权限已开。
"""

import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import struct
import sys
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from . import backup, cards, feishu, preflight
from .config import ROOT, get_settings
from .llm import parse_json

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
MARK = {OK: "✓", WARN: "!", FAIL: "✗", SKIP: "-"}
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


@dataclass
class Item:
    status: str
    name: str
    detail: str = ""


class Report:
    def __init__(self) -> None:
        self.items: list[Item] = []

    @staticmethod
    def head(title: str) -> None:
        print(f"\n【{title}】", flush=True)

    def add(self, status: str, name: str, detail: str = "", fix: str = "") -> None:
        self.items.append(Item(status, name, detail))
        print(f"  {MARK[status]} {name}" + (f"：{detail}" if detail else ""), flush=True)
        if fix and status in (WARN, FAIL):
            for line in fix.splitlines():
                print(f"      → {line}", flush=True)

    def failed(self) -> bool:
        return any(i.status == FAIL for i in self.items)

    def summary(self) -> str:
        n = {k: sum(1 for i in self.items if i.status == k) for k in MARK}
        return (f"共 {len(self.items)} 项：{n[OK]} 项正常，{n[FAIL]} 项没配好，{n[WARN]} 项提醒，{n[SKIP]} 项跳过。"
                + ("先处理标 ✗ 的。" if n[FAIL] else ""))


def _console() -> str:
    s = get_settings()
    base = "https://open.larksuite.com" if "larksuite" in s.feishu_domain else "https://open.feishu.cn"
    return f"{base}/app/{s.feishu_app_id}" if s.feishu_app_id else f"{base}/app"


# ---------- 配置 ----------

def check_config(r: Report) -> None:
    s = get_settings()
    r.head("基本配置")
    env_file = ROOT / ".env"
    r.add(OK if env_file.exists() else SKIP, ".env", str(env_file) if env_file.exists() else "没有，全部从环境变量读")

    if not s.feishu_app_id:
        r.add(FAIL, "FEISHU_APP_ID", "没设",
              "飞书开放平台建「企业自建应用」，在「凭证与基础信息」复制 App ID，设成环境变量 FEISHU_APP_ID")
    elif not s.feishu_app_id.startswith("cli_"):
        r.add(WARN, "FEISHU_APP_ID", f"{s.feishu_app_id[:8]}… 不是 cli_ 开头",
              "App ID 一般以 cli_ 开头，看看是不是复制成了别的字段")
    else:
        r.add(OK, "FEISHU_APP_ID", f"{s.feishu_app_id[:8]}…")
    if not s.feishu_app_secret:
        r.add(FAIL, "FEISHU_APP_SECRET", "没设", "在应用后台「凭证与基础信息」复制 App Secret，设成环境变量（不要写进提交的文件）")
    else:
        r.add(OK, "FEISHU_APP_SECRET", "已设置（不显示）")
    if s.feishu_domain.rstrip("/") not in ("https://open.feishu.cn", "https://open.larksuite.com"):
        r.add(WARN, "FEISHU_DOMAIN", s.feishu_domain, "国内飞书用 https://open.feishu.cn，海外 Lark 用 https://open.larksuite.com")

    if not s.llm_api_key:
        r.add(FAIL, "模型密钥", "LLM_API_KEY（或 DEEPSEEK_API_KEY）没设", "到模型服务后台建一个 API Key，设成环境变量 LLM_API_KEY")
    else:
        r.add(OK, "模型", f"{s.llm_model} @ {s.llm_base_url}")
    partial = {label: (names, missing) for label, names, missing in preflight.partial_models()}
    for label, base, model in (("备用模型", s.llm_fallback_base_url, s.llm_fallback_model),
                               ("看图模型", s.vision_base_url, s.vision_model)):
        if label in partial:
            names, missing = partial[label]
            r.add(FAIL, label, f"只配了一部分，缺 {'、'.join(missing)}，服务会拒绝启动",
                  f"{'、'.join(names)} 三个要一起配，不用就三个都不设")
        elif not model:
            r.add(SKIP, label, "没配" + ("，现场照片只记「[图片]」" if label == "看图模型" else "，主模型出错时没有替补"))
        else:
            r.add(OK, label, f"{model} @ {base}")
    _check_price(r, s)

    try:
        ZoneInfo(s.tz_name)
        r.add(OK, "时区", s.tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        r.add(FAIL, "时区", f"TZ_NAME={s.tz_name} 认不出", "写成 Asia/Shanghai 这样的时区名")

    bad_int = preflight.bad_ints()
    if bad_int:
        r.add(FAIL, "数字配置", "；".join(bad_int) + "，服务会拒绝启动", "改成范围内的整数，不要带单位")
    bad_time = preflight.bad_times()
    for name, v, what in bad_time:
        r.add(FAIL, name, f"{v} 认不出，服务会拒绝启动", f"写成 HH:MM（比如 08:30），不要{what}就写 off")
    if not bad_time:
        r.add(OK, "定时", "，".join(f"{what} {getattr(s, attr)}" for _, attr, what in preflight.TIME_VARS))

    if not s.admin_open_ids:
        r.add(WARN, "全局管理员", "ADMIN_OPEN_IDS 没设：没人能开通多维表、在看板里看全部群",
              "在群里 @Collie 说「我的ID」，把回复里的 open_id（ou_ 开头）填进 ADMIN_OPEN_IDS，多个用逗号隔开")
    else:
        odd = [x for x in s.admin_open_ids if not x.startswith("ou_")]
        if odd:
            r.add(WARN, "全局管理员", f"{', '.join(odd)} 不像 open_id",
                  "open_id 以 ou_ 开头，而且每个应用不一样：换了应用要在群里 @Collie「我的ID」重新查")
        else:
            r.add(OK, "全局管理员", f"{len(s.admin_open_ids)} 人")

    if s.sim_mode:
        r.add(FAIL, "SIM_MODE", "开着：看板不走飞书登录，谁都能选人登录",
              "SIM_MODE 只给本地演示用（python -m app.sim 会自己打开），正式环境把它从 .env 和环境变量里去掉")
    r.add(OK if s.calendar_sync else SKIP, "会议待办写日程",
          "CALENDAR_SYNC=1，确认建单后写进责任人的飞书日程" if s.calendar_sync else "CALENDAR_SYNC 没开，会议待办只在群里提醒")
    if not s.alarm_token:
        r.add(SKIP, "设备告警接口", "ALARM_TOKEN 没设，接口关闭")
    elif len(s.alarm_token) < 16:
        r.add(WARN, "设备告警接口", "ALARM_TOKEN 太短，容易被猜到", "换成 32 位以上的随机串")
    else:
        r.add(OK, "设备告警接口", "已开启（POST /api/alarm）")
    if not s.public_base_url:
        r.add(WARN, "看板登录", "PUBLIC_BASE_URL 没设，看板的飞书登录用不了",
              "设成看板的对外地址（比如 https://collie.example.com），再在飞书应用后台「安全设置 → 重定向 URL」\n"
              "加上 {PUBLIC_BASE_URL}/admin/callback")
    else:
        base = s.public_base_url.rstrip("/")
        r.add(OK, "看板登录", f"飞书后台「安全设置 → 重定向 URL」里要有 {base}/admin/callback")
    if not s.session_secret:
        r.add(SKIP, "SESSION_SECRET", "没设，看板登录用 App Secret 派生的密钥签名；换 App Secret 后所有人要重新登录")
    elif len(s.session_secret) < 16:
        r.add(FAIL, "SESSION_SECRET", "太短（至少 16 位），看板登录的 cookie 容易被伪造，服务会拒绝启动",
              "换成 32 位以上的随机串，用 secret exec 注入")


def _check_price(r: Report, s) -> None:
    """单价（看板估算费用用）和每天的 token 预算。"""
    from . import usage

    bad = preflight.bad_prices()
    used = [("主模型", "primary", bool(s.llm_model)), ("备用模型", "fallback", bool(s.llm_fallback_model)),
            ("看图模型", "vision", bool(s.vision_model))]
    missing = [label for label, provider, on in used if on and usage.price_of(provider) is None]
    if bad:
        r.add(FAIL, "单价", f"{'、'.join(bad)} 写法认不出，服务会拒绝启动",
              "写成「输入,输出」或「输入,输出,缓存命中的输入」，单位是元 / 百万 token，比如 2,8,0.04")
    elif missing:
        r.add(SKIP, "单价", f"{'、'.join(missing)}没配单价，看板只记 token、不算钱；要估算费用就照价目表设 "
              "LLM_PRICE、LLM_FALLBACK_PRICE、VISION_PRICE（元 / 百万 token，写成「输入,输出」）")
    else:
        p = usage.price_of("primary")
        r.add(OK, "单价", f"主模型输入 {p[0]:g} 元、输出 {p[1]:g} 元 / 百万 token"
              + ("（没设 LLM_PRICE，用的是 DeepSeek 工作日高峰价，估出来偏高）" if not s.llm_price else ""))
    if s.llm_daily_token_budget > 0:
        r.add(OK, "每天预算", f"{usage.fmt_tokens(s.llm_daily_token_budget)} token，用到了就暂停群聊自动识别、看图和监控摘要，"
              "私信全局管理员")
    else:
        r.add(SKIP, "每天预算", "LLM_DAILY_TOKEN_BUDGET 没设，不限用量")


# ---------- 数据库 ----------

def check_db(r: Report) -> None:
    s = get_settings()
    r.head("数据库")
    ver = sqlite3.sqlite_version
    try:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE t USING fts5(body, tokenize='trigram')")
        con.close()
        r.add(OK, "SQLite", f"{ver}，支持全文检索")
    except sqlite3.OperationalError as e:
        r.add(FAIL, "SQLite", f"{ver} 不支持 trigram 全文检索（要 3.34 以上）：{e}",
              "升级系统的 SQLite，或者用 Docker 部署（镜像里的版本够新）")

    path = Path(s.db_path)
    parent = path.parent
    if not path.exists():
        probe = parent
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if os.access(probe, os.W_OK):
            r.add(OK, "数据文件", f"还没有，第一次启动会建在 {path}")
        else:
            r.add(FAIL, "数据文件", f"{probe} 不能写，建不了 {path}", "换个能写的 DB_PATH，或者给运行用户这个目录的写权限")
        _check_backup(r)
        return
    if not (os.access(path, os.W_OK) and os.access(parent, os.W_OK)):
        r.add(FAIL, "写权限", f"{path} 或所在目录不能写", "给运行用户写权限（WAL 模式要在同一目录建 -wal、-shm 文件）")
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            n_chats = con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            n_open = con.execute("SELECT COUNT(*) FROM tickets WHERE status IN ('draft','open','resolved')").fetchone()[0]
            n_exp = con.execute("SELECT COUNT(*) FROM experiences").fetchone()[0]
        finally:
            con.close()
        size = path.stat().st_size / 1024 / 1024
        r.add(OK, "数据文件", f"{path}，{size:.1f} MB；{n_chats} 个群，{n_open} 张没结束的单，{n_exp} 条经验")
    except sqlite3.Error as e:
        r.add(FAIL, "数据文件", f"{path} 打不开：{e}", "文件可能损坏或不是 Collie 的库；先备份，再核对 DB_PATH")
    free = shutil.disk_usage(parent).free / 1024 / 1024 / 1024
    if free < 1:
        r.add(WARN, "磁盘", f"{parent} 所在磁盘只剩 {free:.1f} GB", "清理磁盘，或者把 DB_PATH 放到大一点的盘上")
    _check_approval_roles(r, path)
    _check_backup(r)


def _identity_counts() -> tuple[int, int] | None:
    """（登记的人数, 有几个平台账号的人数）；库还没有或没有这张表返回 None。"""
    path = Path(get_settings().db_path)
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            n = con.execute("SELECT COUNT(DISTINCT person_id) FROM identities").fetchone()[0]
            multi = con.execute("SELECT COUNT(*) FROM (SELECT person_id FROM identities GROUP BY person_id "
                                "HAVING COUNT(*) > 1)").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return n, multi


async def check_identity(r: Report) -> None:
    from . import channels
    s = get_settings()
    r.head("统一身份")
    counts = _identity_counts()
    if counts:
        r.add(OK, "已登记", f"{counts[0]} 人，其中 {counts[1]} 人打通了几个平台的账号")
    labels = [c.label for c in channels.enabled()]
    if s.identity_match == "off":
        r.add(OK, "按手机号邮箱自动归并", "关着（IDENTITY_MATCH=off），只靠绑定码和看板人员页合并")
        return
    if s.identity_match == "auto" and len(labels) <= 1:
        r.add(OK, "按手机号邮箱自动归并", f"只接了{''.join(labels) or '飞书'}，先不读；接上第二个平台后自动开始")
        return
    r.add(OK, "按手机号邮箱自动归并", f"开着（{'、'.join(labels)}），手机号、邮箱只存哈希")
    if not (s.feishu_app_id and s.feishu_app_secret):
        return
    try:
        d = await feishu.call("GET", "/open-apis/application/v6/scopes")
    except feishu.FeishuError as e:
        r.add(SKIP, "飞书读手机号邮箱", f"查不到权限列表（{e.code} {e.msg}）")
        return
    granted = {x.get("scope_name") for x in d.get("scopes") or [] if x.get("grant_status") == 1}
    got = [label for label, name in (("手机号", "contact:user.phone:readonly"), ("邮箱", "contact:user.email:readonly"))
           if name in granted]
    base = granted & {"contact:contact.base:readonly", "contact:user.base:readonly", "contact:contact:readonly_as_app"}
    if got and base:
        r.add(OK, "飞书读手机号邮箱", "、".join(got))
    else:
        r.add(WARN, "飞书读手机号邮箱", "已开通的权限里没有" + ("读用户基本信息" if not base else "手机号、邮箱"),
              f"到 {_console()} 「权限管理」开通「获取用户手机号」contact:user.phone:readonly 或「获取用户邮箱信息」"
              "contact:user.email:readonly，以及「获取用户基本信息」contact:user.base:readonly，通讯录权限范围选全部成员；\n"
              "不开也能用：本人在一个平台对 Collie 说「绑定账号」，再到另一个平台说「绑定 码」")


def _check_approval_roles(r: Report, path: Path) -> None:
    """审批链里的角色本群和全厂都没人担任：这一级由群主、负责人、主管代批，提醒一下（不算没配好）。"""
    from . import approvals

    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            chats = con.execute("SELECT chat_id, name, settings FROM chats").fetchall()
            held = {(c, role) for c, role in con.execute("SELECT chat_id, role FROM roles").fetchall()}
        finally:
            con.close()
    except sqlite3.Error:
        return  # 旧库还没有 roles 表：启动一次就有了
    gaps = []
    for chat_id, name, raw in chats:
        try:
            st = json.loads(raw or "{}")
        except ValueError:
            st = {}
        if st.get("war_room_of"):  # 抢修群用原群的审批链
            continue
        chains = approvals.chains_of({"settings": raw or "{}"})
        missing = sorted({role for chain in chains.values() for role in chain
                          if role != approvals.REPORTER and (chat_id, role) not in held and ("*", role) not in held})
        if missing:
            gaps.append(f"「{name or chat_id}」{'、'.join(missing)}")
    if gaps:
        r.add(WARN, "审批角色", "审批链里这些角色本群和全厂都没人担任，轮到时由群主或主管代批：" + "；".join(gaps[:8]) +
              (f" 等 {len(gaps)} 个群" if len(gaps) > 8 else ""),
              "在群里 @Collie「王强是本群的质量」设角色，或 @Collie 改审批链（「报废只要主管批」）")
    elif chats:
        r.add(OK, "审批角色", "各群审批链里的角色都有人担任")


def _check_backup(r: Report) -> None:
    """每天备份：目录能不能写、最近一份是什么时候的。"""
    s = get_settings()
    if s.backup_time == "off":
        r.add(SKIP, "备份", "BACKUP_TIME=off，不自动备份；要备份就设成 HH:MM（默认 03:30）")
        return
    d = backup.folder()
    if p := preflight.unwritable(d):
        r.add(FAIL, "备份", f"备份目录 {p}，服务会拒绝启动",
              "设 BACKUP_DIR 换个能写的目录，或者给运行用户写权限；不备份就设 BACKUP_TIME=off")
        return
    files = backup.existing()
    if not files:
        if Path(s.db_path).exists():
            r.add(WARN, "备份", f"还没有备份；服务开着时每天 {s.backup_time} 备份到 {d}",
                  "现在就要一份可以运行 python -m app.backup（服务在跑也可以）")
        else:
            r.add(OK, "备份", f"每天 {s.backup_time} 备份到 {d}，只留最新一份")
        return
    f = files[0]
    age = time.time() - f.stat().st_mtime
    ago = "不到 1 小时前" if age < 3600 else f"{age // 3600:.0f} 小时前" if age < 2 * 86400 else f"{age // 86400:.0f} 天前"
    detail = f"最近一份 {f.name}（{f.stat().st_size / 1024 / 1024:.1f} MB，{ago}）；每天 {s.backup_time} 备份到 {d}，只留最新一份"
    if age > 2 * 86400:
        r.add(WARN, "备份", detail, "两天多没有新备份：服务可能没在跑，或者看日志里的「数据库备份失败」；"
              "可以运行 python -m app.backup 手动备份")
    else:
        r.add(OK, "备份", detail)


# ---------- 模型 ----------

def _llm_fix(status: int | None, base: str) -> str:
    if status in (401, 403):
        return "密钥不对或没权限：核对密钥和地址是不是同一家服务的"
    if status == 402:
        return "余额不足：去模型服务后台充值"
    if status == 404:
        return f"地址或模型名不对：地址要写到 /chat/completions 的上一级（现在是 {base}），再核对模型名"
    if status == 429:
        return "限流或额度用完：稍后再试，或者配一个备用模型"
    if status == 400:
        return "请求被拒：如果报错提到 response_format，说明这个模型不支持 JSON 输出，换一个模型"
    if status and status >= 500:
        return "模型服务自己出错：稍后再试，或者配一个备用模型"
    return "检查网络和地址；在内网部署时确认能访问这个地址（或配代理）"


async def _llm_one(r: Report, label: str, base: str, key: str, model: str) -> None:
    s = get_settings()
    async with httpx.AsyncClient(base_url=base.rstrip("/"), headers={"Authorization": f"Bearer {key}"},
                                 timeout=httpx.Timeout(min(s.llm_timeout, 60), connect=10.0)) as c:
        t0 = time.monotonic()
        body = {"model": model, "temperature": 0, "max_tokens": 200, "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": '只输出 JSON：{"ok": true}'}, {"role": "user", "content": "体检"}]}
        try:
            resp = await c.post("/chat/completions", json=body)
        except httpx.HTTPError as e:
            r.add(FAIL, label, f"连不上 {base}：{e.__class__.__name__} {e}", _llm_fix(None, base))
            return
        if resp.status_code != 200:
            r.add(FAIL, label, f"HTTP {resp.status_code}：{resp.text[:200]}", _llm_fix(resp.status_code, base))
            return
        try:
            content = ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        except ValueError:
            r.add(FAIL, label, f"返回的不是 JSON：{resp.text[:200]}", "地址可能指到了网页而不是接口")
            return
        if parse_json(content).get("ok") is not True:
            r.add(WARN, label, f"能调通，但没按要求输出 JSON（回了「{content[:60]}」），识别工单会受影响",
                  "换一个支持 JSON 输出（response_format=json_object）的模型")
        else:
            r.add(OK, label, f"{model} 回复正常，用时 {time.monotonic() - t0:.1f} 秒")

        tool = {"type": "function", "function": {"name": "ping", "description": "体检用，直接调用",
                                                 "parameters": {"type": "object", "properties": {}}}}
        try:
            resp = await c.post("/chat/completions", json={
                "model": model, "temperature": 0, "max_tokens": 200, "tools": [tool], "tool_choice": "auto",
                "messages": [{"role": "user", "content": "调用 ping 工具，不要说别的。"}]})
            calls = []
            if resp.status_code == 200:
                calls = ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("tool_calls") or []
        except (httpx.HTTPError, ValueError) as e:
            r.add(WARN, f"{label}：工具调用", f"没试成：{e.__class__.__name__} {e}")
            return
        if resp.status_code != 200:
            r.add(FAIL, f"{label}：工具调用", f"HTTP {resp.status_code}：{resp.text[:200]}",
                  "@Collie 问答要用工具调用（function calling），换一个支持它的模型")
        elif not calls:
            r.add(WARN, f"{label}：工具调用", "模型没调用工具，@Collie 问答可能查不了单、改不了单",
                  "换一个支持工具调用（function calling）的模型")
        else:
            r.add(OK, f"{label}：工具调用", "正常")


def _png(w: int = 64, h: int = 64, rgb: tuple[int, int, int] = (220, 40, 40)) -> bytes:
    """生成一张纯色 PNG，给看图模型试一下。"""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


async def _vision(r: Report) -> None:
    import base64
    s = get_settings()
    url = "data:image/png;base64," + base64.b64encode(_png()).decode()
    body = {"model": s.vision_model, "temperature": 0, "max_tokens": 50, "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": "这张图是什么颜色？只回答颜色。"}]}]}
    try:
        async with httpx.AsyncClient(base_url=s.vision_base_url.rstrip("/"), timeout=httpx.Timeout(60, connect=10),
                                     headers={"Authorization": f"Bearer {s.vision_api_key}"}) as c:
            resp = await c.post("/chat/completions", json=body)
    except httpx.HTTPError as e:
        r.add(FAIL, "看图模型", f"连不上：{e.__class__.__name__} {e}", _llm_fix(None, s.vision_base_url))
        return
    if resp.status_code != 200:
        r.add(FAIL, "看图模型", f"HTTP {resp.status_code}：{resp.text[:200]}",
              _llm_fix(resp.status_code, s.vision_base_url) + "\n也可能是这个模型不收图片（要支持 image_url）")
        return
    try:
        text = ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    except ValueError:
        text = ""
    r.add(OK if text else WARN, "看图模型", f"试了一张红色图片，回答「{text.strip()[:20]}」" if text else "调通了但没回内容")


async def check_llm(r: Report) -> None:
    s = get_settings()
    r.head("模型接口")
    if not s.llm_api_key:
        r.add(SKIP, "主模型", "没配密钥，跳过")
    else:
        await _llm_one(r, "主模型", s.llm_base_url, s.llm_api_key, s.llm_model)
    if s.llm_fallback_base_url and s.llm_fallback_api_key and s.llm_fallback_model:
        await _llm_one(r, "备用模型", s.llm_fallback_base_url, s.llm_fallback_api_key, s.llm_fallback_model)
    if s.vision_base_url and s.vision_api_key and s.vision_model:
        await _vision(r)


# ---------- 飞书 ----------

def _no_scope_fix(purpose: str) -> str:
    return (f"{purpose}要这项权限：到 {_console()} 「权限管理」开通报错里列的任一权限，\n"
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
                  f"到 {_console()} 「凭证与基础信息」重新复制 App ID 和 App Secret；要用企业自建应用")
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
              f"到 {_console()} 「添加应用能力」加上「机器人」，然后创建版本并发布")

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


# ---------- 钉钉 ----------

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
    from .channels import dingtalk as dt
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

        from . import identity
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
    from .channels import dingtalk as dt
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
    from .channels import card as card_model
    c = card_model.Card(title="Collie 体检", blocks=[card_model.Markdown("这是一张测试卡片，马上会更新一次。")])
    try:
        out_id = await ch.create_card(chat_id, "", ch._card_params(c, c.title, {}, True))
        c.blocks = [card_model.Markdown("测试卡片已更新：发卡片和更新卡片都正常，这张可以忽略。")]
        await ch.update_card(out_id, ch._card_params(c, c.title, {}, True))
        r.add(OK, "发卡片并更新", "群里应该看到一张「Collie 体检」卡片，内容已更新过一次")
    except dt.ChannelError as e:
        r.add(FAIL, "发卡片并更新", f"{e.code} {e.msg}",
              "开通卡片相关权限（互动卡片实例写权限等，以后台为准），机器人要在群里；模板不能用就设 DINGTALK_CARD_TEMPLATE_ID=off")


# ---------- 企业微信 ----------

WECOM_CONSOLE = "https://work.weixin.qq.com/wework_admin/frame"


async def _service_health() -> dict | None:
    """本机在跑的 Collie 的 /healthz（200 或 503 都返回它的内容）；没在跑返回 None。"""
    s = get_settings()
    host = "127.0.0.1" if s.http_host in ("0.0.0.0", "::", "") else s.http_host
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            resp = await c.get(f"http://{host}:{s.http_port}/healthz")
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {}
    except (httpx.HTTPError, ValueError):
        return None


async def check_wecom(r: Report, chat_id: str = "", send: bool = False, dm: str = "") -> None:
    """配了企业微信才查：配置是否配齐、长连接能不能订阅（或回调地址能不能通、加解密对不对）、自建应用查人名的权限；
    --chat wecom:… --send、--dm wecom:… 在服务没跑时临时连一下长连接发测试消息。"""
    from . import preflight
    from .channels import wecom as wc
    s = get_settings()
    if not any((s.wecom_bot_id, s.wecom_bot_secret, s.wecom_token, s.wecom_aes_key, s.wecom_corp_id, s.wecom_app_secret)):
        if chat_id or dm:
            r.head("企业微信")
            r.add(FAIL, "企业微信", "没配企业微信（WECOM_BOT_ID 等），查不了 wecom: 开头的群和人")
        return
    r.head("企业微信")
    errors, warns = preflight.wecom_problems()
    for e in errors:
        r.add(FAIL, "配置", e)
    for w in warns:
        r.add(WARN, "配置", w)
    ch = wc.WeComChannel()
    mode = ch.mode()
    health = await _service_health()
    try:
        if mode == "ws":
            r.add(OK, "接收方式", f"长连接（{s.wecom_ws_url}），不需要公网地址")
            await _check_wecom_ws(r, ch, health, chat_id if send else "", dm)
        elif mode == "callback":
            r.add(OK, "接收方式", "回调（企业微信推到 PUBLIC_BASE_URL/wecom/callback）")
            await _check_wecom_callback(r, ch, health)
            if (chat_id and send) or dm:
                r.add(SKIP, "发测试消息", "回调模式不能主动发消息：在群里 @Collie 说句话，看它回不回")
        if ch.app_configured():  # 没配的，上面「配置」里已经提醒过
            await _check_wecom_app(r, ch)
    finally:
        await ch.close()


async def _check_wecom_ws(r: Report, ch, health: dict | None, chat_id: str, dm: str) -> None:
    """服务在跑就看它报的连接状态（同一个机器人同时只能有一个长连接，体检另连会把服务的连接顶掉）；
    没在跑才自己连一下：订阅，要发测试消息就发，然后断开。"""
    if health is not None:
        st = health.get("wecom") or ""
        if st == "已连上":
            r.add(OK, "长连接", "服务里的长连接已连上")
        elif st:
            r.add(FAIL, "长连接", f"服务里报：{st}",
                  "检查 WECOM_BOT_ID、WECOM_BOT_SECRET；智能机器人要开「API 模式」并选「长连接」；能出公网访问 wss")
        else:
            r.add(WARN, "长连接", "服务在跑，但没报企业微信的状态（配置改了没重启？）", "重启服务让新配置生效")
        if chat_id or dm:
            r.add(SKIP, "发测试消息", "服务正在用长连接，体检不另开连接（会把服务顶掉）：在群里 @Collie 说句话，看它回不回")
        return
    try:
        import websockets
    except ImportError:
        r.add(FAIL, "长连接", "没装 websockets", "pip install -r requirements.txt")
        return
    from .channels import ChannelError
    s = get_settings()
    try:
        async with websockets.connect(s.wecom_ws_url, open_timeout=15, ping_interval=None, close_timeout=3) as ws:
            try:
                await ch._subscribe(ws)
            except ChannelError as e:
                r.add(FAIL, "长连接", f"订阅失败 {e.code} {e.msg}",
                      "检查 WECOM_BOT_ID、WECOM_BOT_SECRET（长连接专用的 Secret，不是回调的 Token）；"
                      "机器人要开「API 模式」并选「长连接」")
                return
            r.add(OK, "长连接", "订阅成功（体检用完马上断开；服务启动后由服务连）")
            if not (chat_id or dm):
                return
            ch._ws = ws  # noqa: SLF001  借这条连接发测试消息，只认回执，不处理推来的消息

            async def acks() -> None:
                async for raw in ws:
                    try:
                        f = json.loads(raw)
                    except ValueError:
                        continue
                    rid = (f.get("headers") or {}).get("req_id") or ""
                    fut = ch._acks.get(rid)  # noqa: SLF001
                    if fut and not fut.done() and not f.get("cmd"):
                        fut.set_result(f)

            reader = asyncio.create_task(acks())
            try:
                if chat_id:
                    await _wecom_send(r, ch, chat_id, "群里发消息")
                if dm:
                    await _wecom_send(r, ch, ch.dm_chat(dm), "私信")
            finally:
                reader.cancel()
                ch._ws = None  # noqa: SLF001
    except (OSError, asyncio.TimeoutError) as e:
        r.add(FAIL, "长连接", f"连不上 {s.wecom_ws_url}：{e.__class__.__name__} {e}",
              "检查到企业微信的网络（要能出公网访问 wss）；私有部署的企业微信到管理端查长连接地址，填进 WECOM_WS_URL")
    except Exception as e:  # noqa: BLE001  握手被拒等
        r.add(FAIL, "长连接", f"{e.__class__.__name__} {e}", "检查 WECOM_WS_URL 和网络")


async def _wecom_send(r: Report, ch, where: str, what: str) -> None:
    """发一条 markdown 和一张带按钮的模板卡片（体检的连接马上断开，按钮点了没反应是正常的）。"""
    from .channels import ChannelError
    raw, ctype = ch._target(where)  # noqa: SLF001
    try:
        await ch._request("aibot_send_msg", {"chatid": raw, "chat_type": ctype, "msgtype": "markdown",  # noqa: SLF001
                                             "markdown": {"content": "**Collie 体检**：发消息正常，这条可以忽略。"}})
        await ch._request("aibot_send_msg", {"chatid": raw, "chat_type": ctype, "msgtype": "template_card",  # noqa: SLF001
                                             "template_card": {
                                                 "card_type": "button_interaction", "task_id": f"collie_doctor_{int(time.time())}",
                                                 "main_title": {"title": "Collie 体检"},
                                                 "sub_title_text": "测试卡片：能看到就说明卡片格式对。体检的连接已经断开，按钮点了没反应是正常的。",
                                                 "button_list": [{"text": "知道了", "style": 1, "key": "b0"}]}})
        r.add(OK, what, f"已发到 {where}：一条文字、一张带按钮的卡片")
    except ChannelError as e:
        r.add(FAIL, what, f"{e.code} {e.msg}",
              "这个会话里要先有人给机器人发过消息，机器人才能主动发（群里先 @Collie 说句话，单聊先给它发一句）；"
              "编号是 wecom: 加群的 chatid，或 wecom: 加 userid（在那个会话里 @Collie「我的ID」查）")


async def _check_wecom_callback(r: Report, ch, health: dict | None) -> None:
    """自己造一个合法的校验请求，按企业微信保存回调地址时的样子 GET 一次：通了说明地址能访问、Token 和
    EncodingAESKey 和服务里的一致。PUBLIC_BASE_URL 没设就只试本机。"""
    from .channels.wecom_crypto import CryptoError
    s = get_settings()
    try:
        cr = ch.crypto()
    except CryptoError as e:
        r.add(FAIL, "回调加解密", str(e), "WECOM_ENCODING_AES_KEY 要和企业微信后台的 EncodingAESKey 一字不差（43 位）")
        return
    plain = f"collie-doctor-{os.urandom(4).hex()}"
    enc = cr.encrypt(plain)
    ts, nonce = str(int(time.time())), os.urandom(5).hex()
    params = {"msg_signature": cr.signature(ts, nonce, enc), "timestamp": ts, "nonce": nonce, "echostr": enc}
    targets = []
    if s.public_base_url:
        targets.append(("回调地址", f"{s.public_base_url.rstrip('/')}/wecom/callback"))
    host = "127.0.0.1" if s.http_host in ("0.0.0.0", "::", "") else s.http_host
    if health is not None:
        targets.append(("本机回调", f"http://{host}:{s.http_port}/wecom/callback"))
    if not targets:
        r.add(SKIP, "回调地址", "服务没在跑、PUBLIC_BASE_URL 也没设，试不了", "设好 PUBLIC_BASE_URL、起服务后再体检")
    async with httpx.AsyncClient(timeout=10) as c:
        for name, url in targets:
            try:
                resp = await c.get(url, params=params)
            except httpx.HTTPError as e:
                r.add(FAIL, name, f"访问不到 {url}：{e.__class__.__name__} {e}",
                      "企业微信要能从公网用 HTTPS 访问到这个地址（反向代理把 /wecom/callback 转给 Collie）")
                continue
            if resp.status_code == 200 and resp.text == plain:
                r.add(OK, name, f"{url} 能通，加解密和服务里的配置对得上")
            elif resp.status_code == 404:
                r.add(FAIL, name, f"{url} 回 404：服务没开回调模式", "服务的环境变量里要有 WECOM_TOKEN、WECOM_ENCODING_AES_KEY，"
                      "并且没配长连接；改了要重启")
            elif resp.status_code == 403:
                r.add(FAIL, name, f"{url} 验签或解密失败", "服务里的 WECOM_TOKEN、WECOM_ENCODING_AES_KEY 和这里的不一样")
            else:
                r.add(WARN, name, f"{url} 回了 HTTP {resp.status_code}：{resp.text[:100]}", "反向代理有没有把请求原样转给 Collie")
    st = (health or {}).get("wecom") or ""
    if st:
        r.add(OK if "最近一次" in st else WARN, "收到的回调", st,
              "" if "最近一次" in st else "企业微信后台保存回调地址后，在群里 @Collie 说句话再看")


async def _check_wecom_app(r: Report, ch) -> None:
    """自建应用：能不能拿到 access_token、读成员（查名字）、密文 userid 换明文的权限。用假编号试。"""
    from .channels import ChannelError
    try:
        await ch.app_token(force=True)
        r.add(OK, "自建应用", "拿到了 access_token")
    except ChannelError as e:
        r.add(FAIL, "自建应用", f"{e.code} {e.msg}",
              f"WECOM_CORP_ID 是「我的企业 → 企业信息」里的企业 ID，WECOM_APP_SECRET 是自建应用的 Secret；"
              f"企业微信后台 {WECOM_CONSOLE}；还要把这台机器的出口 IP 加进应用的「企业可信 IP」")
        return
    try:
        await ch.qyapi("GET", "/cgi-bin/user/get", params={"userid": "collie_doctor_nobody"})
        r.add(OK, "读成员名字", "权限已开")
    except ChannelError as e:
        if e.code in (60111, 46004):
            r.add(OK, "读成员名字", f"权限已开（假编号回 {e.code} 找不到人）")
        else:
            r.add(WARN, "读成员名字", f"{e.code} {e.msg}", "自建应用的「可见范围」要包含群里的人；"
                  "出口 IP 要在应用的「企业可信 IP」里")
    try:
        await ch.qyapi("POST", "/cgi-bin/batch/openuserid_to_userid", body={"open_userid_list": ["collie_doctor_nobody"]})
        r.add(OK, "密文 userid 换明文", "能调（机器人不是超级管理员建的时候要用）")
    except ChannelError as e:
        r.add(WARN, "密文 userid 换明文", f"{e.code} {e.msg}",
              "机器人由企业超级管理员创建时收到的就是明文 userid，用不到这个接口；否则查名字会失败")


# ---------- 岗位助手 ----------

def _agent_rows() -> list[dict]:
    """库里的岗位助手设置（只读）；还没有库或旧库没有这张表时，用内置的默认设置。"""
    from . import agents
    path = Path(get_settings().db_path)
    if path.exists():
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            con.row_factory = sqlite3.Row
            try:
                return [dict(x) for x in con.execute(
                    "SELECT key, name, enabled, app_id_env, app_secret_env FROM agents ORDER BY sort, key").fetchall()]
            finally:
                con.close()
        except sqlite3.Error:
            pass
    out = []
    for b in agents.BUILTIN:
        id_env, secret_env = agents._env_names(b["key"])
        out.append({"key": b["key"], "name": b["name"], "enabled": 1, "app_id_env": id_env, "app_secret_env": secret_env})
    return out


async def check_agents(r: Report) -> None:
    from . import agents
    s = get_settings()
    r.head("岗位助手")
    rows = _agent_rows()
    on = [a for a in rows if a.get("enabled")]
    if not on:
        r.add(OK, "岗位助手", "都停用了，工单和问答都由 Collie 自己跟")
        return
    shared, own = [], []
    for a in on:
        state = agents.app_state(a)
        if state == "ready":
            own.append(a)
        elif state == "partial":
            r.add(FAIL, a["name"], f"{a['app_id_env']}、{a['app_secret_env']} 只有一个有值",
                  "两个都配上它才用自己的机器人发言；不想单独建应用就两个都不配（用主机器人发，标题前加名字）")
        else:
            shared.append(a["name"])
    if shared:
        r.add(OK, "用主机器人发言", "、".join(shared) + "（卡片标题前加助手名字）")
    if not own:
        return
    if not (s.feishu_app_id and s.feishu_app_secret):
        r.add(SKIP, "自己的机器人", "主机器人没配，先配好再查岗位助手的应用")
        return
    try:  # 主机器人：open_id 换 user_id（助手的机器人 @ 人、收回调都靠它）
        await feishu.call("GET", "/open-apis/contact/v3/users/ou_colliedoctor", {"user_id_type": "open_id"})
        r.add(OK, "主机器人读通讯录", "没报缺权限（用假编号试的）")
    except feishu.FeishuError as e:
        if e.code in NO_SCOPE:
            r.add(FAIL, "主机器人读通讯录", f"缺权限：{e.msg}",
                  "主机器人开通「获取通讯录基本信息」（contact:contact.base:readonly）和「获取用户 user ID」"
                  "（contact:user.employee_id:readonly），通讯录权限范围选全部成员；不然助手发的消息 @ 不到人，会改用主机器人发")
        else:
            r.add(OK, "主机器人读通讯录", f"没报缺权限（用假编号试的，接口回 {e.code}）")
    for a in own:
        app_id, secret = agents.app_credentials(a)
        v = feishu.Voice(a["key"], a["name"], app_id, secret)
        try:
            await feishu.token(force=True, app=v)
        except feishu.FeishuError as e:
            hint = feishu.TOKEN_HINTS.get(e.code, "")
            r.add(FAIL, a["name"], f"凭据不对：{e.code} {e.msg}" + (f"（{hint}）" if hint else ""),
                  f"核对 {a['app_id_env']}、{a['app_secret_env']}；用不了时它会自动改用主机器人发")
            continue
        try:
            bot = await feishu.bot_info(app=v)
            st = bot.get("activate_status")
            if st == 2:
                r.add(OK, a["name"], f"用自己的机器人「{bot.get('app_name') or ''}」发言")
            else:
                r.add(FAIL, a["name"], f"机器人状态是「{ACTIVATE.get(st, st)}」", "到它的应用后台发布版本，请管理员启用")
        except feishu.FeishuError as e:
            r.add(FAIL, a["name"], f"拿不到机器人信息：{e.code} {e.msg}", "它的应用要加「机器人」能力并发布")
            continue
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                resp = await c.post(s.feishu_domain.rstrip("/") + "/callback/ws/endpoint", headers={"locale": "zh"},
                                    json={"AppID": app_id, "AppSecret": secret})
            data = resp.json() if resp.status_code == 200 else {"code": resp.status_code, "msg": resp.text[:200]}
            if not (data.get("code") == 0 and (data.get("data") or {}).get("URL")):
                r.add(FAIL, f"{a['name']} 长连接", f"{data.get('code')} {data.get('msg')}",
                      "它发的卡片按钮要靠这条长连接收回调：回调订阅选长连接；已有别的进程连着时先停掉")
        except (httpx.HTTPError, ValueError) as e:
            r.add(WARN, f"{a['name']} 长连接", f"没试成：{e}")
        try:
            d = await feishu.call("GET", "/open-apis/application/v6/scopes", app=v)
            granted = {x.get("scope_name") for x in d.get("scopes") or [] if x.get("grant_status") == 1}
            need = [("发消息", ("im:message:send_as_bot", "im:message")),
                    ("按钮回调里认人", ("contact:user.employee_id:readonly",))]
            for label, names in need:
                if not granted & set(names):
                    r.add(FAIL, f"{a['name']} {label}", f"已开通的权限里没有 {' / '.join(names)}",
                          f"到它的应用后台「权限管理」开通，创建版本并发布")
        except feishu.FeishuError as e:
            r.add(SKIP, f"{a['name']} 权限", f"查不到权限列表（{e.code} {e.msg}）")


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
                  f"到 {_console()} 「权限管理」搜索开通（权限名以后台为准），然后创建版本并发布")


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
                  f"im:message.history:readonly 中的任一个：到 {_console()} 「权限管理」开通，然后创建版本并发布")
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


# ---------- 业务数据 ----------

async def check_datasources(r: Report) -> None:
    from . import datasources
    r.head("业务数据")
    path = Path(os.environ.get("DATASOURCES_FILE") or ROOT / "data" / "datasources.json")
    if not path.exists():
        r.add(SKIP, "数据源", f"没配（{path}）")
        return
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        r.add(FAIL, "数据源配置", f"{path} 读不了：{e}", "格式见 app/datasources.py 开头的说明")
        return
    if not isinstance(cfg, dict):
        r.add(FAIL, "数据源配置", f"{path} 最外层不是对象", '写成 {"sources": [...], "watches": [...]}，格式见 app/datasources.py 开头的说明')
        return
    names = set()
    for src in cfg.get("sources") or []:
        name = src.get("name") or "（没写 name）"
        names.add(src.get("name"))
        kind = src.get("type", "sqlite")
        if kind not in ("sqlite", "postgres", "mysql"):
            r.add(FAIL, f"数据源 {name}", f"不支持的类型 {kind}", "type 只能是 sqlite、postgres、mysql")
            continue
        if not datasources._dsn(src):
            r.add(FAIL, f"数据源 {name}", f"没有连接串（{'环境变量 ' + src['dsn_env'] + ' 没设' if src.get('dsn_env') else 'dsn 为空'}）",
                  "带密码的连接串放进环境变量，用 dsn_env 指定变量名")
            continue
        try:
            await asyncio.wait_for(datasources.execute(src, "SELECT 1 AS ok"), 20)
            scope = "所有内部群" if src.get("chats") == "*" else f"{len(src.get('chats') or [])} 个群"
            r.add(OK, f"数据源 {name}", f"{kind} 连得上，开放给{scope}")
        except ImportError as e:
            r.add(FAIL, f"数据源 {name}", f"缺驱动：{e}", "PostgreSQL 装 asyncpg，MySQL 装 aiomysql（.venv/bin/pip install ...）")
        except Exception as e:  # 连接失败的异常类型因驱动而异
            r.add(FAIL, f"数据源 {name}", f"连不上：{e.__class__.__name__} {str(e)[:150]}", "核对地址、账号和网络；建议用只读账号")
    agent_names = {a["key"]: (a["name"], a.get("enabled")) for a in _agent_rows()}
    for w in cfg.get("watches") or []:
        label = f"监控「{w.get('name') or ''}」"
        who = agent_names.get(str(w.get("agent") or ""))
        if w.get("source") not in names:
            r.add(FAIL, label, f"数据源 {w.get('source')} 不存在", "source 要写 sources 里的 name")
        elif not w.get("chat"):
            r.add(WARN, label, "没写 chat，查到风险不知道发到哪个群", "填上要发的群 ID")
        elif w.get("agent") and not who:
            r.add(WARN, label, f"agent 写的 {w['agent']} 不是岗位助手的 key，查到风险由 Collie 发",
                  "写 plan、quality、equipment、material、safety 或看板上自定义助手的 key；不写就按监控名字自动归")
        else:
            r.add(OK, label, f"每 {w.get('every_minutes') or 60} 分钟一次，发到 {w['chat']}"
                  + ("，查到的数据按设备告警派单" if w.get("alarm") else "")
                  + (f"，由{who[0]}发" + ("" if who[1] else "（已停用，由 Collie 发）") if who else ""))


# ---------- 服务 ----------

async def check_service(r: Report) -> None:
    s = get_settings()
    r.head("服务")
    host = "127.0.0.1" if s.http_host in ("0.0.0.0", "::", "") else s.http_host
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            resp = await c.get(f"http://{host}:{s.http_port}/healthz")
    except httpx.HTTPError:
        r.add(SKIP, "运行状态", f"{host}:{s.http_port} 没有服务在跑")
        return
    if resp.status_code == 200:
        r.add(OK, "运行状态", f"{host}:{s.http_port} 在跑，飞书长连接、数据库、提醒轮询都正常")
    elif resp.status_code == 503:
        try:
            why = resp.json().get("detail") or resp.text
        except ValueError:
            why = resp.text
        r.add(FAIL, "运行状态", f"服务在跑，但不正常：{str(why)[:200]}",
              "长连接断了进程会自己退出、交给守护进程重启；数据库读不了或提醒轮询卡住，看服务日志里的报错，必要时重启服务")
    else:
        r.add(WARN, "运行状态", f"{host}:{s.http_port} 回了 HTTP {resp.status_code}，可能不是 Collie", "核对 HTTP_PORT")


# ---------- 入口 ----------

async def amain(args: argparse.Namespace) -> int:
    r = Report()
    print(f"Collie 体检 · {time.strftime('%Y-%m-%d %H:%M')}")
    check_config(r)
    check_db(r)
    if args.no_llm:
        r.head("模型接口")
        r.add(SKIP, "模型", "加了 --no-llm，没调")
    else:
        await check_llm(r)
    ding, wecom, other = ("ding:",), ("wecom:",), ("ding:", "wecom:")
    try:
        await check_feishu(r, "" if args.chat.startswith(other) else args.chat, args.send,
                           "" if args.dm.startswith(other) else args.dm)
        await check_dingtalk(r, args.chat if args.chat.startswith(ding) else "", args.send,
                             args.dm if args.dm.startswith(ding) else "")
        await check_wecom(r, args.chat if args.chat.startswith(wecom) else "", args.send,
                          args.dm if args.dm.startswith(wecom) else "")
        await check_agents(r)
        await check_identity(r)
    finally:
        await feishu.close()
    await check_datasources(r)
    await check_service(r)
    print("\n体检查不到、要到飞书后台手动核对的：")
    print("  · 事件订阅选「长连接」，订阅 im.message.receive_v1、im.chat.member.bot.added_v1、im.chat.member.user.added_v1")
    print("  · 要会开完自动整理待办：事件订阅再加 minutes.minute.generated_v1（妙记生成），群设置里写会议标题关键字；"
          "妙记要对应用可见")
    print("  · 设备监控等其他机器人发进群的告警要自动派单：开通「获取群组中用户和机器人消息」，并把那个机器人和 Collie "
          "拉进同一个群；自定义机器人（Webhook）发的能不能收到没实测，收不到就改用 POST /api/alarm")
    print("  · 回调订阅选「长连接」，订阅 card.action.trigger")
    print("  · 「可用范围」包含要用 Collie 的人（私信、看板登录都要求在范围内）")
    print("  · 岗位助手用自己的机器人发言的：它的应用也要加机器人能力、回调订阅选长连接并订阅 card.action.trigger、"
          "可用范围和通讯录权限范围包含群里的人，并把它的机器人拉进要它说话的群（不在群里的会自动改用主机器人发）")
    print("  · 改过权限、事件之后，创建版本并发布，等企业管理员审批")
    if get_settings().dingtalk_client_id:
        print("  · 钉钉：应用加「机器人」能力、消息接收模式选「Stream 模式」并发布；把机器人加进要用的群"
              "（群设置 → 机器人 → 添加机器人，选企业内部机器人）；可见范围包含要私信的人")
    s = get_settings()
    if s.wecom_bot_id or s.wecom_token:
        print("  · 企业微信：智能机器人开「API 模式」（长连接，或回调地址填 PUBLIC_BASE_URL/wecom/callback），机器人名字和 "
              f"BOT_NAME（{s.bot_name}）一样；把机器人拉进要用的群，并在群里先 @它 说一句（企业微信要求有人先给机器人发过消息，"
              "它才能往这个会话主动发提醒）；要私信谁，那个人先在单聊里给机器人发一句")
    print("\n" + r.summary())
    return 1 if r.failed() else 0


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m app.doctor", description="Collie 体检：查配置、模型、飞书凭据和权限")
    p.add_argument("--chat", default="", help="另外检查这个群（飞书 oc_ 开头，钉钉 ding:cid 开头，企业微信 wecom: 开头）：群信息、成员、能不能读消息")
    p.add_argument("--send", action="store_true", help="配合 --chat：往群里发一张测试卡片并更新一次")
    p.add_argument("--dm", default="", help="给这个人发一条测试私信（飞书 ou_ 开头，钉钉 ding: 加 userid，企业微信 wecom: 加 userid）")
    p.add_argument("--no-llm", action="store_true", help="不调模型")
    args = p.parse_args()
    if args.send and not args.chat:
        p.error("--send 要和 --chat 一起用")
    sys.exit(asyncio.run(amain(args)))


if __name__ == "__main__":
    main()
