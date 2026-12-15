"""启动前校验配置：服务（python -m app.main）和演示（python -m app.sim）启动时先跑一遍，
有错就一次列出全部问题并退出，不带着写错的配置跑起来——比如每天预算写成「50万」，
以前会悄悄按 0（不限）处理；日报时间写成「18点」，以前日报就一直不发。

只查本机就能判断的：必填项、写法、目录能不能写、SQLite 版本（用 PostgreSQL 时查地址写法和驱动）、危险开关。
飞书凭据对不对，main.py 在启动时试拿一次 token；权限够不够、模型能不能调通，用体检命令 python -m app.doctor。
体检命令也用这里的函数，两边的判断保持一致。
"""

import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import ROOT, get_settings

# （环境变量, Settings 字段, 最小值, 最大值）
INT_VARS = [
    ("LLM_TIMEOUT", "llm_timeout", 1, None), ("LLM_DAILY_TOKEN_BUDGET", "llm_daily_token_budget", 0, None),
    ("EXTRACT_QUIET_SECONDS", "extract_quiet_seconds", 0, None),
    ("EXTRACT_MAX_WAIT_SECONDS", "extract_max_wait_seconds", 0, None),
    ("REMIND_BEFORE_MINUTES", "remind_before_minutes", 0, None),
    ("ESCALATE_AFTER_MINUTES", "escalate_after_minutes", 0, None), ("DRAFT_TTL_HOURS", "draft_ttl_hours", 1, None),
    ("MESSAGE_RETENTION_DAYS", "message_retention_days", 0, None),
    ("BITABLE_PULL_MINUTES", "bitable_pull_minutes", 0, None), ("HTTP_PORT", "http_port", 1, 65535),
    ("LOG_MAX_MB", "log_max_mb", 1, None), ("LOG_BACKUPS", "log_backups", 0, None),
    ("HTTP_TIMEOUT", "http_timeout", 1, None), ("HTTP_RETRIES", "http_retries", 0, 5),
    ("SHUTDOWN_GRACE_SECONDS", "shutdown_grace_seconds", 0, None), ("ALERT_AFTER_MINUTES", "alert_after_minutes", 0, None),
    ("DB_POOL_SIZE", "db_pool_size", 2, None),
    ("JOB_CONCURRENCY", "job_concurrency", 1, 64),
]
# （环境变量, Settings 字段, 管什么）；写 off 表示不做
TIME_VARS = [("DAILY_REPORT_TIME", "daily_report_time", "群日报"), ("WEEKLY_REPORT_TIME", "weekly_report_time", "周一周报"),
             ("PERSONAL_DIGEST_TIME", "personal_digest_time", "早间待办私信"), ("BACKUP_TIME", "backup_time", "每天备份"),
             ("AGENT_BRIEF_TIME", "agent_brief_time", "岗位助手每天小结")]
FEISHU_DOMAINS = ("https://open.feishu.cn", "https://open.larksuite.com")


def hhmm_ok(v: str) -> bool:
    if v == "off":
        return True
    try:
        h, m = (int(x) for x in v.split(":"))
    except ValueError:
        return False
    return 0 <= h < 24 and 0 <= m < 60


def bad_ints() -> list[str]:
    """写了、但不是整数或超出范围的数字配置，每条写成「名字=值 怎么不对」。"""
    out = []
    for name, _, lo, hi in INT_VARS:
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        try:
            v = int(raw)
        except ValueError:
            out.append(f"{name}={raw} 不是整数（不要带单位）")
            continue
        if v < lo or (hi is not None and v > hi):
            out.append(f"{name}={raw} 要" + (f"在 {lo}–{hi} 之间" if hi is not None else f"不小于 {lo}"))
    return out


def bad_times() -> list[tuple[str, str, str]]:
    """认不出的时刻配置：（名字, 值, 管什么）。"""
    s = get_settings()
    return [(name, getattr(s, attr), what) for name, attr, what in TIME_VARS if not hhmm_ok(getattr(s, attr))]


def partial_models() -> list[tuple[str, list[str], list[str]]]:
    """备用模型、看图模型只配了一部分的：（名称, 三个变量名, 缺的变量名）。"""
    s = get_settings()
    out = []
    for label, prefix, vals in (("备用模型", "LLM_FALLBACK_", (s.llm_fallback_base_url, s.llm_fallback_api_key, s.llm_fallback_model)),
                                ("看图模型", "VISION_", (s.vision_base_url, s.vision_api_key, s.vision_model))):
        names = [f"{prefix}{k}" for k in ("BASE_URL", "API_KEY", "MODEL")]
        missing = [n for n, v in zip(names, vals) if not v]
        if 0 < len(missing) < 3:
            out.append((label, names, missing))
    return out


def bad_prices() -> list[str]:
    """写了但认不出的单价变量名。"""
    from . import usage

    s = get_settings()
    return [n for n, v in (("LLM_PRICE", s.llm_price), ("LLM_FALLBACK_PRICE", s.llm_fallback_price),
                           ("VISION_PRICE", s.vision_price)) if v and usage.parse_price(v) is None]


def database_problem() -> str:
    """DATABASE_URL 写法不对、或者用 PostgreSQL 却没装驱动时返回原因。"""
    url = get_settings().database_url
    if not url:
        return ""
    if url.startswith("sqlite:///"):
        return "" if len(url) > len("sqlite:///") else "DATABASE_URL=sqlite:/// 后面要写库文件路径（sqlite:///data/collie.db）"
    if not url.startswith(("postgresql://", "postgres://")):
        scheme = url.split("://")[0] if "://" in url else ""  # 只说开头：后面可能带着密码
        return ("DATABASE_URL 只认 sqlite:///文件路径 和 postgresql://用户:密码@主机:端口/库名，"
                + (f"现在是 {scheme}://…" if scheme and len(scheme) < 20 else "现在不是这两种开头"))
    from .db import url_problem

    if p := url_problem(url):
        return f"DATABASE_URL 的{p}"
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
    except ImportError:
        return "用 PostgreSQL 要装驱动：pip install -r requirements.txt（psycopg、psycopg-pool）"
    return ""


def unwritable(d: Path) -> str:
    """目录不能写（或者建不出来）时返回原因。"""
    probe = d
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.is_dir():
        return f"{probe} 不是目录"
    if not os.access(probe, os.W_OK | os.X_OK):
        return f"{probe} 不能写" + ("" if probe == d else f"，建不了 {d}")
    return ""


def datasources_problem() -> tuple[str, str]:
    """（错误, 提醒）：业务数据配置文件写坏了是错误；明确指定了却不存在是提醒。"""
    raw = os.environ.get("DATASOURCES_FILE", "").strip()
    path = Path(raw) if raw else ROOT / "data" / "datasources.json"
    if not path.exists():
        return "", (f"DATASOURCES_FILE={raw} 这个文件不存在，问业务数据和风险监控用不了" if raw else "")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return f"业务数据配置 {path} 读不了或不是合法 JSON：{e}", ""
    if not isinstance(data, dict):
        return f"业务数据配置 {path} 最外层要是一个对象（{{\"sources\": [...], \"watches\": [...]}}）", ""
    return "", ""


def wecom_problems() -> tuple[list[str], list[str]]:
    """企业微信的配置：长连接两个凭据、回调两个凭据、自建应用两个凭据各要配齐；回调模式要公网 HTTPS 地址。体检也用。"""
    s = get_settings()
    errors: list[str] = []
    warns: list[str] = []
    if bool(s.wecom_bot_id) != bool(s.wecom_bot_secret):
        errors.append("企业微信长连接只配了 WECOM_BOT_ID、WECOM_BOT_SECRET 中的一个：两个都配（智能机器人开 API 模式、"
                      "选「长连接」后拿到的 BotID 和 Secret），不用就两个都不设")
    if bool(s.wecom_token) != bool(s.wecom_aes_key):
        errors.append("企业微信回调只配了 WECOM_TOKEN、WECOM_ENCODING_AES_KEY 中的一个：两个都配，或者改用长连接")
    elif s.wecom_aes_key and len(s.wecom_aes_key.strip()) != 43:
        errors.append(f"WECOM_ENCODING_AES_KEY 应该是 43 位（企业微信后台随机生成的那串），现在是 {len(s.wecom_aes_key.strip())} 位")
    if bool(s.wecom_corp_id) != bool(s.wecom_app_secret):
        errors.append("企业微信自建应用只配了 WECOM_CORP_ID、WECOM_APP_SECRET 中的一个：两个都配（用来查群里的人叫什么），"
                      "不用就两个都不设")
    ws = bool(s.wecom_bot_id and s.wecom_bot_secret)
    callback = bool(s.wecom_token and s.wecom_aes_key)
    if ws and callback:
        warns.append("企业微信长连接和回调都配了：按长连接算，回调地址不生效（企业微信后台也只能选一种）")
    elif callback:
        warns.append("企业微信用的是回调模式：只能回复刚收到的消息，到期提醒、日报、早间私信发不到企业微信，建议改用长连接")
        if not s.public_base_url.startswith("https://"):
            warns.append("企业微信回调模式要公网 HTTPS 地址：设 PUBLIC_BASE_URL（https:// 开头），"
                         "企业微信后台的回调地址填 PUBLIC_BASE_URL/wecom/callback")
    if ws:
        try:
            import websockets  # noqa: F401
        except ImportError:
            errors.append("配了企业微信长连接但没装 websockets：pip install -r requirements.txt（Docker 部署重新构建镜像）")
    if callback:
        try:
            from Crypto.Cipher import AES  # noqa: F401
        except ImportError:
            errors.append("配了企业微信回调但没装 pycryptodome：pip install -r requirements.txt")
    if (ws or callback) and not (s.wecom_corp_id and s.wecom_app_secret):
        warns.append("企业微信没配自建应用（WECOM_CORP_ID、WECOM_APP_SECRET）：智能机器人收到的消息不带名字，"
                     "企业微信上的人会显示成「同事」，按名字派单、查人也找不到他们")
    return errors, warns


def creds_problems(sim: bool = False) -> tuple[list[str], list[str]]:
    """平台凭据和模型（可能是配置向导存在库里的）：连上库、换上库里存的配置以后再查。配置向导保存前也用它查填的值。"""
    s = get_settings()
    errors: list[str] = []
    warns: list[str] = []
    if not sim:
        for name, v in (("FEISHU_APP_ID", s.feishu_app_id), ("FEISHU_APP_SECRET", s.feishu_app_secret)):
            if not v:
                errors.append(f"{name} 没设：在飞书开放平台应用的「凭证与基础信息」里复制，用配置向导（/setup）填，"
                              "或者用环境变量注入（见 docs/SETUP.md）")
        if s.feishu_app_id and not s.feishu_app_id.startswith("cli_"):
            warns.append("FEISHU_APP_ID 不是 cli_ 开头，看看是不是复制成了别的字段")
        if s.feishu_domain.rstrip("/") not in FEISHU_DOMAINS:
            warns.append(f"FEISHU_DOMAIN={s.feishu_domain}：国内飞书用 {FEISHU_DOMAINS[0]}，海外 Lark 用 {FEISHU_DOMAINS[1]}")
        if not s.admin_open_ids:
            warns.append("ADMIN_OPEN_IDS 没设：没人能开通多维表、在看板里看全部群、收预算、备份失败和服务出故障的提醒。"
                         f"在群里 @{s.bot_name} 说「我的ID」查 open_id")
        elif any(not x.startswith("ou_") for x in s.admin_open_ids):
            warns.append("ADMIN_OPEN_IDS 里有不是 ou_ 开头的，不像 open_id（每个应用的 open_id 不一样，换了应用要重新查）")
        if not s.public_base_url:
            warns.append("PUBLIC_BASE_URL 没设：看板的飞书登录、手机工作台的飞书和企业微信免登用不了")
        elif not s.public_base_url.startswith(("http://", "https://")):
            warns.append(f"PUBLIC_BASE_URL={s.public_base_url} 不是 https:// 或 http:// 开头，看板登录的回调地址会拼错"
                         "（写成 https://collie.example.com）")
        if bool(s.dingtalk_client_id) != bool(s.dingtalk_client_secret):
            errors.append("钉钉只配了 DINGTALK_CLIENT_ID、DINGTALK_CLIENT_SECRET 中的一个：两个都配（钉钉开发者后台应用的"
                          "「凭证与基础信息」），不用钉钉就两个都不设")
        elif s.dingtalk_client_id:
            try:
                import dingtalk_stream  # noqa: F401
            except ImportError:
                errors.append("配了钉钉但没装 dingtalk-stream：pip install -r requirements.txt（Docker 部署重新构建镜像）")
        errors_, warns_ = wecom_problems()
        errors += errors_
        warns += warns_
        warns += connector_warnings()
    # 没模型也能启动：卡片按钮、提醒、会签审批代理、告警派单、看板照常能用，靠模型的入口先看 llm.enabled()
    if not s.llm_api_key:
        warns.append("没配模型（LLM_API_KEY）：群聊识别建单、@Collie 问答、整理妙记和经验这些靠模型的功能关掉，"
                     "卡片按钮、提醒、会签审批代理、告警派单、看板照常能用"
                     + ("" if sim else "。在配置向导（/setup）或环境变量里配上"))
    if s.llm_base_url and not s.llm_base_url.startswith(("http://", "https://")):
        warns.append(f"LLM_BASE_URL={s.llm_base_url} 不是 https:// 或 http:// 开头，调不通模型")
    return errors, warns


def check(sim: bool = False, creds: bool = True) -> tuple[list[str], list[str]]:
    """（错误, 提醒），每条写清哪项、怎么了、怎么改。sim=True 是本地演示：不查飞书相关的项。
    creds=False 不查平台凭据和模型（正式服务启动时先查这些本机的项，连上库、换上向导存的配置后再调 creds_problems）。"""
    from . import vault

    s = get_settings()
    errors: list[str] = []
    warns: list[str] = []

    if creds:
        errors, warns = creds_problems(sim)
    if not sim:
        if s.sim_mode:
            errors.append("SIM_MODE=1 只给本地演示用：开着时看板不走飞书登录，谁都能选人登录。正式环境把它从 .env 和环境变量里去掉")
        if s.alarm_token and len(s.alarm_token) < 16:
            warns.append("ALARM_TOKEN 太短，容易被猜到：换成 32 位以上的随机串")
    if p := vault.problem():
        errors.append(p)
    for label, names, missing in partial_models():
        errors.append(f"{label}只配了一部分，缺 {'、'.join(missing)}：{'、'.join(names)} 三个要一起配，不用就三个都不设")
    for name in bad_prices():
        errors.append(f"{name} 写法认不出：写成「输入,输出」或「输入,输出,缓存命中的输入」，单位是元 / 百万 token，比如 2,8,0.04")
    try:
        ZoneInfo(s.tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        errors.append(f"TZ_NAME={s.tz_name} 认不出：写成 Asia/Shanghai 这样的时区名")
    errors += bad_ints()
    for name, v, what in bad_times():
        errors.append(f"{name}={v} 认不出：写成 HH:MM（比如 08:30），不要{what}就写 off")
    if s.identity_match not in ("auto", "on", "off"):
        errors.append(f"IDENTITY_MATCH={s.identity_match} 认不出：写 auto（接了两个以上平台才按手机号邮箱归并）、on 或 off")
    from .logsetup import LEVELS
    if s.log_level not in LEVELS:
        errors.append(f"LOG_LEVEL={s.log_level} 认不出：写 {'、'.join(LEVELS)} 之一（平常用 INFO）")
    if s.log_file:
        log_path = Path(s.log_file)
        if p := unwritable(log_path.parent):
            errors.append(f"日志目录 {p}：LOG_FILE 换个能写的路径，或者不设（只写标准输出）")
        elif log_path.exists() and not os.access(log_path, os.W_OK):
            errors.append(f"日志文件 {log_path} 不能写：给运行用户写权限，或者换个 LOG_FILE")
    if s.session_secret and len(s.session_secret) < 16:
        errors.append("SESSION_SECRET 太短（至少 16 位），看板登录的 cookie 容易被伪造：换成 32 位以上的随机串")

    if p := database_problem():
        errors.append(p)
    elif s.database_url.startswith(("postgresql://", "postgres://")):
        pass
    elif p := unwritable(Path(s.db_path).parent):
        errors.append(f"数据库目录 {p}：换个能写的 DB_PATH，或者给运行用户写权限")
    elif Path(s.db_path).exists() and not os.access(s.db_path, os.W_OK):
        errors.append(f"数据库文件 {s.db_path} 不能写：给运行用户写权限")
    if s.backup_time != "off":
        from .backup import folder

        if p := unwritable(folder()):
            errors.append(f"备份目录 {p}：设 BACKUP_DIR 换个能写的目录，不备份就设 BACKUP_TIME=off")

    if not sim:
        err, warn = datasources_problem()
        errors += [err] if err else []
        warns += [warn] if warn else []
        from . import cluster

        errors += cluster.problems()  # 拆成多进程（--role）的写法：要 PostgreSQL
    return errors, warns


def connector_warnings() -> list[str]:
    """connector 选的平台要配了（平台凭据可能是配置向导存的，所以放在 creds_problems 里查）。"""
    from . import channels, cluster

    if cluster.problems() or cluster.ROLE != "connector" or not cluster.PLATFORMS:
        return []
    on = {ch.platform for ch in channels.enabled() if ch.platform == "feishu" or ch.connected() is not None}
    if set(cluster.PLATFORMS) & on:
        return []
    return [f"--platforms {','.join(cluster.PLATFORMS)}：这几个平台都没配（或者企业微信用的是回调，回调由 web "
            "进程收），这个 connector 进程什么都不连"]


def report(errors: list[str], warns: list[str]) -> str:
    """拼成启动失败时打印的一段话。"""
    lines = ["配置有问题，没有启动："] + [f"  · {e}" for e in errors]
    if warns:
        lines += ["另外这几项也看一下："] + [f"  · {w}" for w in warns]
    lines.append("改好后再启动。模型能不能调通、飞书权限够不够，用 python -m app.doctor 逐项查。")
    return "\n".join(lines)
