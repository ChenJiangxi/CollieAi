"""体检 · 配置、数据库、统一身份、备份、业务数据、运行中的服务。"""

import asyncio
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from .. import backup, db, feishu, fulltext, preflight
from ..config import ROOT, get_settings
from .report import FAIL, OK, Report, SKIP, WARN
from .feishu_check import console_url
from .agents_check import agent_rows


def check_config(r: Report, stored: tuple[str, str] = ("", "")) -> None:
    s = get_settings()
    r.head("基本配置")
    env_file = ROOT / ".env"
    r.add(OK if env_file.exists() else SKIP, ".env", str(env_file) if env_file.exists() else "没有，全部从环境变量读")
    if stored[0] == "fail":
        r.add(FAIL, "配置向导存的配置", stored[1],
              "主密钥（data/master.key 或环境变量 COLLIE_MASTER_KEY）要和存的时候是同一个；确定丢了就运行\n"
              "python -m app.setup clear 清掉，再用配置向导（/setup）重新填")
    elif stored[0]:
        r.add(OK, "配置向导存的配置", stored[1])

    if not s.feishu_app_id:
        r.add(FAIL, "FEISHU_APP_ID", "没设",
              "飞书开放平台建「企业自建应用」，在「凭证与基础信息」复制 App ID，在配置向导（/setup）里填，\n"
              "或者设成环境变量 FEISHU_APP_ID")
    elif not s.feishu_app_id.startswith("cli_"):
        r.add(WARN, "FEISHU_APP_ID", f"{s.feishu_app_id[:8]}… 不是 cli_ 开头",
              "App ID 一般以 cli_ 开头，看看是不是复制成了别的字段")
    else:
        r.add(OK, "FEISHU_APP_ID", f"{s.feishu_app_id[:8]}…")
    if not s.feishu_app_secret:
        r.add(FAIL, "FEISHU_APP_SECRET", "没设", "在应用后台「凭证与基础信息」复制 App Secret，在配置向导（/setup）里填，\n"
              "或者设成环境变量（不要写进提交的文件）")
    else:
        r.add(OK, "FEISHU_APP_SECRET", "已设置（不显示）")
    if s.feishu_domain.rstrip("/") not in ("https://open.feishu.cn", "https://open.larksuite.com"):
        r.add(WARN, "FEISHU_DOMAIN", s.feishu_domain, "国内飞书用 https://open.feishu.cn，海外 Lark 用 https://open.larksuite.com")

    if not s.llm_api_key:
        r.add(FAIL, "模型密钥", "LLM_API_KEY（或 DEEPSEEK_API_KEY）没设：服务能启动，但群聊识别、@Collie 问答这些靠模型的功能都关着",
              "到模型服务后台建一个 API Key，在配置向导（/setup）里填，或者设成环境变量 LLM_API_KEY")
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
    from .. import usage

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


def check_db(r: Report) -> None:
    s = get_settings()
    r.head("数据库")
    if p := preflight.database_problem():
        r.add(FAIL, "DATABASE_URL", p)
        return
    if db.is_pg():
        _check_pg(r)
        return
    r.add(OK, "SQLite", sqlite3.sqlite_version)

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
        counts = _counts()
        size = path.stat().st_size / 1024 / 1024
        r.add(OK, "数据文件", f"{path}，{size:.1f} MB；{counts}")
    except sqlite3.Error as e:
        r.add(FAIL, "数据文件", f"{path} 打不开：{e}", "文件可能损坏或不是 Collie 的库；先备份，再核对 DB_PATH")
    _check_fulltext(r)
    free = shutil.disk_usage(parent).free / 1024 / 1024 / 1024
    if free < 1:
        r.add(WARN, "磁盘", f"{parent} 所在磁盘只剩 {free:.1f} GB", "清理磁盘，或者把 DB_PATH 放到大一点的盘上")
    _check_approval_roles(r)
    _check_backup(r)


def _counts() -> str:
    con = db.readonly()
    try:
        n_chats = con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        n_open = con.execute("SELECT COUNT(*) FROM tickets WHERE status IN ('draft','open','resolved')").fetchone()[0]
        n_exp = con.execute("SELECT COUNT(*) FROM experiences").fetchone()[0]
    finally:
        con.close()
    return f"{n_chats} 个群，{n_open} 张没结束的单，{n_exp} 条经验"


def _check_pg(r: Report) -> None:
    try:
        con = db.readonly()
    except db.errors() as e:
        r.add(FAIL, "PostgreSQL", f"{db.where()} 连不上：{e.__class__.__name__}: {str(e).strip()[:200]}",
              "核对 DATABASE_URL 里的主机、端口、用户名、密码和库名，以及库能不能从这台机器连到；库要先建好（CREATE DATABASE）")
        return
    try:
        ver = con.execute("SHOW server_version").fetchone()[0]
        has = con.execute("SELECT to_regclass('tickets') IS NOT NULL").fetchone()[0]
    finally:
        con.close()
    r.add(OK, "PostgreSQL", f"{ver}，{db.where()}")
    if not has:
        r.add(OK, "数据表", "还没有，第一次启动时自动建")
    else:
        try:
            r.add(OK, "数据表", _counts())
        except db.errors() as e:
            r.add(FAIL, "数据表", f"读不了：{e.__class__.__name__}: {str(e)[:120]}", "核对 DATABASE_URL 里的用户对这个库有没有读写权限")
        _check_fulltext(r)
        _check_approval_roles(r)
        _check_procs(r)
    _check_backup(r)


def _check_procs(r: Report) -> None:
    """PostgreSQL 上在跑的进程（可能拆成了几个）：谁当着 worker 主、各平台的连接在哪个进程上、任务队列排着几件。"""
    try:
        con = db.readonly()
        try:
            now = time.time()
            procs = con.execute("SELECT role, COUNT(*) FROM procs WHERE seen_at>%s GROUP BY role ORDER BY role",
                                (now - 60,)).fetchall()
            leases = dict(con.execute("SELECT name, owner FROM leases WHERE expires_at>%s "
                                      "AND (name='worker' OR name LIKE 'conn:%%')", (now,)).fetchall())
            jobs = dict(con.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state").fetchall())
            oldest = con.execute("SELECT MIN(run_at) FROM jobs WHERE state='wait'").fetchone()[0]
        finally:
            con.close()
    except db.errors():
        return  # 旧库还没有这几张表：启动一次服务就有了
    if not procs:
        r.add(WARN, "进程", "没有进程在报到：服务没在跑（或者刚停）", "启动服务（python -m app.main，拆进程的按 SETUP「多进程」起）")
        return
    def where(owner: str) -> str:  # 主机名:进程号
        return ":".join(owner.split(":")[:2])

    names = {"feishu": "飞书", "dingtalk": "钉钉", "wecom": "企业微信"}
    conns = "；".join(f"{names.get(k[5:], k[5:])}连接在 {where(v)}" for k, v in sorted(leases.items()) if k.startswith("conn:"))
    r.add(OK, "进程", "、".join(f"{role} {n} 个" for role, n in procs) + (f"；{conns}" if conns else ""))
    if "worker" in leases:
        r.add(OK, "定时轮询", f"worker 主在 {where(leases['worker'])}")
    else:
        r.add(WARN, "定时轮询", "没有进程当 worker 主：到期提醒、日报、备份都没在跑",
              "起一个 python -m app.main --role worker 的进程（或者不写 --role，一个进程全做）")
    waiting, running = int(jobs.get("wait") or 0), int(jobs.get("run") or 0)
    late = now - float(oldest) if oldest else 0
    text = f"排着 {waiting} 件、正在做 {running} 件（群聊识别、整理经验等）"
    if late > 600:
        r.add(WARN, "任务队列", f"{text}，最早一件到点 {int(late // 60)} 分钟了还没人做",
              "worker 进程没在跑，或者模型慢、忙不过来：看 worker 的日志，必要时多起一个 worker 或调大 JOB_CONCURRENCY")
    else:
        r.add(OK, "任务队列", text)


def _check_fulltext(r: Report) -> None:
    """全文索引是不是这一版的（升级后第一次启动服务时从原文重建）。"""
    try:
        con = db.readonly()
        try:
            row = con.execute("SELECT value FROM kv WHERE key='fulltext_version'").fetchone()
        finally:
            con.close()
    except db.errors():
        return
    if row and row[0] == str(fulltext.VERSION):
        r.add(OK, "全文索引", "三字索引表，两种库通用")
    else:
        r.add(WARN, "全文索引", "还是旧版的或还没建：下次启动服务时自动从原文重建（经验、文档多时要几十秒），重建前找以前类似的经验可能找不到",
              "启动一次服务（python -m app.main）")


def _identity_counts() -> tuple[int, int] | None:
    """（登记的人数, 有几个平台账号的人数）；库还没有或没有这张表返回 None。"""
    try:
        con = db.readonly()
        if con is None:
            return None
        try:
            n = con.execute("SELECT COUNT(DISTINCT person_id) FROM identities").fetchone()[0]
            multi = con.execute("SELECT COUNT(*) FROM (SELECT person_id FROM identities GROUP BY person_id "
                                "HAVING COUNT(*) > 1) x").fetchone()[0]
        finally:
            con.close()
    except db.errors():
        return None
    return n, multi


async def check_identity(r: Report) -> None:
    from .. import channels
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
              f"到 {console_url()} 「权限管理」开通「获取用户手机号」contact:user.phone:readonly 或「获取用户邮箱信息」"
              "contact:user.email:readonly，以及「获取用户基本信息」contact:user.base:readonly，通讯录权限范围选全部成员；\n"
              "不开也能用：本人在一个平台对 Collie 说「绑定账号」，再到另一个平台说「绑定 码」")


def _check_approval_roles(r: Report) -> None:
    """审批链里的角色本群和全厂都没人担任：这一级由群主、负责人、主管代批，提醒一下（不算没配好）。"""
    from .. import approvals

    try:
        con = db.readonly()
        if con is None:
            return
        try:
            chats = con.execute("SELECT chat_id, name, settings FROM chats").fetchall()
            held = {(c, role) for c, role in con.execute("SELECT chat_id, role FROM roles").fetchall()}
        finally:
            con.close()
    except db.errors():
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
    if db.is_pg() and not shutil.which("pg_dump"):
        r.add(FAIL, "备份", "用 PostgreSQL 时每天备份要调 pg_dump，本机没装，到点会失败并私信管理员",
              "装 postgresql-client（版本不低于数据库服务器）；托管数据库自带备份的设 BACKUP_TIME=off")
        return
    files = backup.existing()
    if not files:
        if db.is_pg() or Path(s.db_path).exists():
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


async def check_datasources(r: Report) -> None:
    from .. import datasources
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
    agent_names = {a["key"]: (a["name"], a.get("enabled")) for a in agent_rows()}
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
