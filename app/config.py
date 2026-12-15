"""配置：从环境变量和项目根目录的 .env 读。密钥用 `secret exec` 注入环境变量，不写进 .env。

配置向导（/setup，app/setup/）填的平台凭据、模型密钥加密存在库里（表 config_values），启动连上库以后解密，
用 use_stored() 叠在下面：同一项环境变量（含 .env）里设了的，以环境变量为准，向导里改不了。
"""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
# 读 .env 之前的环境变量：配置向导保存后原地重启（main._reexec）用它启动新进程，.env 后来改过、删过的项照样重新读
BASE_ENV = dict(os.environ)
load_dotenv(ROOT / ".env")

_STORED: dict[str, str] = {}  # 向导存在库里的（已解密），变量名 -> 值
# 配置向导校验、试填的值时临时换一套（只在这个协程里生效，不动正在跑的服务）
_TRIAL: ContextVar[dict[str, str] | None] = ContextVar("collie_trial_config", default=None)


def _env(*names: str, default: str = "") -> str:
    for n in names:
        v = os.environ.get(n)
        if v and v.strip():
            return v.strip()
    stored = _TRIAL.get()
    if stored is None:
        stored = _STORED
    for n in names:
        if stored.get(n):
            return stored[n]
    return default


def _db_path() -> str:
    """SQLite 库文件：DATABASE_URL=sqlite:///相对路径 或 sqlite:////绝对路径，没设就看 DB_PATH。"""
    url = _env("DATABASE_URL")
    if url.startswith("sqlite:///") and len(url) > len("sqlite:///"):
        return url[len("sqlite:///"):]
    return _env("DB_PATH", default=str(ROOT / "data" / "collie.db"))


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, default=str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    feishu_app_id: str = field(default_factory=lambda: _env("FEISHU_APP_ID"))
    feishu_app_secret: str = field(default_factory=lambda: _env("FEISHU_APP_SECRET"))
    feishu_domain: str = field(default_factory=lambda: _env("FEISHU_DOMAIN", default="https://open.feishu.cn"))
    bot_name: str = field(default_factory=lambda: _env("BOT_NAME", default="Collie"))

    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL", "DEEPSEEK_BASE_URL", default="https://api.deepseek.com"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY", "DEEPSEEK_API_KEY"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", default="deepseek-chat"))
    llm_fallback_base_url: str = field(default_factory=lambda: _env("LLM_FALLBACK_BASE_URL"))
    llm_fallback_api_key: str = field(default_factory=lambda: _env("LLM_FALLBACK_API_KEY"))
    llm_fallback_model: str = field(default_factory=lambda: _env("LLM_FALLBACK_MODEL"))
    llm_timeout: int = field(default_factory=lambda: _int("LLM_TIMEOUT", 90))
    # 每天最多用多少 token（本地日期，0 点重算）；超了暂停群聊自动识别、看图和监控摘要，@ 问答照常。0 表示不限
    llm_daily_token_budget: int = field(default_factory=lambda: _int("LLM_DAILY_TOKEN_BUDGET", 0))
    # 单价（元 / 百万 token），写成「输入,输出」或「输入,输出,缓存命中的输入」，用来在看板上估算费用；
    # 主模型是 DeepSeek 的 flash 档时不填也有默认值，其他模型不填就只记 token、不算钱
    llm_price: str = field(default_factory=lambda: _env("LLM_PRICE"))
    llm_fallback_price: str = field(default_factory=lambda: _env("LLM_FALLBACK_PRICE"))

    # 看图模型（OpenAI 兼容、支持 image_url，比如通义千问 VL、GLM-4V、豆包视觉）。不配就不看图，只记「[图片]」
    vision_base_url: str = field(default_factory=lambda: _env("VISION_BASE_URL"))
    vision_api_key: str = field(default_factory=lambda: _env("VISION_API_KEY"))
    vision_model: str = field(default_factory=lambda: _env("VISION_MODEL"))
    vision_price: str = field(default_factory=lambda: _env("VISION_PRICE"))

    tz_name: str = field(default_factory=lambda: _env("TZ_NAME", default="Asia/Shanghai"))
    # 数据库：DATABASE_URL 不设或 sqlite:///… 用 SQLite（只能跑一个进程）；postgresql://用户:密码@主机:端口/库名 用 PostgreSQL
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL"))
    db_path: str = field(default_factory=_db_path)
    db_pool_size: int = field(default_factory=lambda: _int("DB_POOL_SIZE", 10))  # PostgreSQL 每个进程最多开几个连接
    # 多进程（PostgreSQL）时每个 worker 进程同时做几件排队的活（群聊识别、整理经验……，大多在等模型回话）
    job_concurrency: int = field(default_factory=lambda: _int("JOB_CONCURRENCY", 4))

    # 群里有新消息后，安静多少秒再整理一次；一直有人说话时最多等多久
    extract_quiet_seconds: int = field(default_factory=lambda: _int("EXTRACT_QUIET_SECONDS", 20))
    extract_max_wait_seconds: int = field(default_factory=lambda: _int("EXTRACT_MAX_WAIT_SECONDS", 90))
    remind_before_minutes: int = field(default_factory=lambda: _int("REMIND_BEFORE_MINUTES", 30))
    escalate_after_minutes: int = field(default_factory=lambda: _int("ESCALATE_AFTER_MINUTES", 60))
    daily_report_time: str = field(default_factory=lambda: _env("DAILY_REPORT_TIME", default="18:00"))
    # 岗位助手每天给负责的群说一句小结的时间；群设置 agent_brief 可以单独改；off 不发
    agent_brief_time: str = field(default_factory=lambda: _env("AGENT_BRIEF_TIME", default="17:30"))
    # 每人的早间待办私信时间；off 不发
    personal_digest_time: str = field(default_factory=lambda: _env("PERSONAL_DIGEST_TIME", default="08:30"))
    # 待确认的草稿多少小时没人确认就自动收起
    draft_ttl_hours: int = field(default_factory=lambda: _int("DRAFT_TTL_HOURS", 12))
    # 工单截止往后推超过多少小时要走「延期」审批（本群审批链里有延期时）；0 表示不用审批
    approval_snooze_hours: int = field(default_factory=lambda: _int("APPROVAL_SNOOZE_HOURS", 24))
    # 周报：每周一这个时间发上周的统计；off 不发
    weekly_report_time: str = field(default_factory=lambda: _env("WEEKLY_REPORT_TIME", default="09:00"))
    # 群消息原文保留天数（工单和经验不受影响）；0 表示一直留
    message_retention_days: int = field(default_factory=lambda: _int("MESSAGE_RETENTION_DAYS", 90))
    # 每天几点在线备份数据库（只留最新一份）；off 不备份。备份目录不填就是数据库所在目录下的 backup/
    backup_time: str = field(default_factory=lambda: _env("BACKUP_TIME", default="03:30"))
    backup_dir: str = field(default_factory=lambda: _env("BACKUP_DIR"))

    # 能改群设置、开通多维表的人（open_id，逗号分隔）；为空时群主也算
    admin_open_ids: tuple[str, ...] = field(
        default_factory=lambda: tuple(x.strip() for x in _env("ADMIN_OPEN_IDS").split(",") if x.strip()))

    # 多维表：每隔几分钟拉回一次人工改动（工单的状态、负责人、截止时间）并补推没推上去的；0 不拉也不补推
    bitable_pull_minutes: int = field(default_factory=lambda: _int("BITABLE_PULL_MINUTES", 5))
    # 会议待办：「全部确认建单」后按截止时间写进责任人的飞书日程（1 开，要开通日历权限）
    calendar_sync: bool = field(default_factory=lambda: _env("CALENDAR_SYNC") == "1")

    # 统一身份（identity.py）：读群成员时去平台通讯录读手机号、邮箱（只存哈希），同号的几个平台账号自动归为一个人。
    # auto 接了两个以上平台才读；on 一直读（飞书要开通讯录手机号、邮箱权限）；off 不读，只靠绑定码和看板手动合并
    identity_match: str = field(default_factory=lambda: _env("IDENTITY_MATCH", default="auto").lower())

    # 钉钉（可选）：企业内部应用的 Client ID（原 AppKey）、Client Secret（原 AppSecret），和飞书的一样用 secret exec 或
    # 宿主环境变量传入。机器人编码（robotCode）不填就是 Client ID。卡片模板不填用钉钉 SDK 里的通用卡片模板（标题、正文、
    # 一排回传按钮）；off 不发卡片，全部发文字，按钮写成「回复 1 确认建单」。见 app/channels/dingtalk.py、docs/SETUP.md「钉钉」
    dingtalk_client_id: str = field(default_factory=lambda: _env("DINGTALK_CLIENT_ID", "DINGTALK_APP_KEY"))
    dingtalk_client_secret: str = field(default_factory=lambda: _env("DINGTALK_CLIENT_SECRET", "DINGTALK_APP_SECRET"))
    dingtalk_robot_code: str = field(default_factory=lambda: _env("DINGTALK_ROBOT_CODE"))
    dingtalk_card_template: str = field(default_factory=lambda: _env("DINGTALK_CARD_TEMPLATE_ID"))

    # 企业微信（可选）：企业微信的「智能机器人」（API 模式），接收方式二选一（企业微信后台也只能选一种）：
    # 长连接（推荐）：BotID 和长连接专用 Secret，不需要公网地址，能主动发提醒、日报；
    # 回调：Token 和 EncodingAESKey，回调地址是 PUBLIC_BASE_URL/wecom/callback，要公网 HTTPS，只能回复刚收到的消息、
    #       不能主动发提醒。两种都配了按长连接算。见 app/channels/wecom.py、docs/SETUP.md「企业微信」
    wecom_bot_id: str = field(default_factory=lambda: _env("WECOM_BOT_ID"))
    wecom_bot_secret: str = field(default_factory=lambda: _env("WECOM_BOT_SECRET"))
    wecom_token: str = field(default_factory=lambda: _env("WECOM_TOKEN"))
    wecom_aes_key: str = field(default_factory=lambda: _env("WECOM_ENCODING_AES_KEY"))
    # 长连接地址：私有部署的企业微信在管理端查自己的地址，其他不用填
    wecom_ws_url: str = field(default_factory=lambda: _env("WECOM_WS_URL", default="wss://openws.work.weixin.qq.com"))
    # 自建应用（可选）：智能机器人收到的消息不带名字，配了自建应用的企业 ID 和 Secret 才能查到群里的人叫什么
    # （密文 userid 也靠它换成明文再查）；应用的可见范围要包含这些人
    wecom_corp_id: str = field(default_factory=lambda: _env("WECOM_CORP_ID"))
    wecom_app_secret: str = field(default_factory=lambda: _env("WECOM_APP_SECRET"))

    alarm_token: str = field(default_factory=lambda: _env("ALARM_TOKEN"))
    # 管理者看板：对外访问地址（飞书登录回调用，比如 https://collie.example.com），会话签名密钥（不填就由 App Secret 派生）
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL"))
    session_secret: str = field(default_factory=lambda: _env("SESSION_SECRET"))
    sim_mode: bool = field(default_factory=lambda: _env("SIM_MODE") == "1")
    http_host: str = field(default_factory=lambda: _env("HTTP_HOST", default="127.0.0.1"))
    http_port: int = field(default_factory=lambda: _int("HTTP_PORT", 8790))

    # 运维（见 docs/SETUP.md「运维」）：日志级别；LOG_FILE 设了就同时写进这个文件，按大小轮转（每份 LOG_MAX_MB，
    # 旧的留 LOG_BACKUPS 份）。不设只写标准输出（Docker 部署由 docker-compose.yml 的 logging 轮转）
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", default="INFO").upper())
    log_file: str = field(default_factory=lambda: _env("LOG_FILE"))
    log_max_mb: int = field(default_factory=lambda: _int("LOG_MAX_MB", 20))
    log_backups: int = field(default_factory=lambda: _int("LOG_BACKUPS", 5))
    # 调飞书、钉钉、企业微信接口：等回应最多多少秒、出错最多重试几次（app/net.py；模型服务的超时看 LLM_TIMEOUT）
    http_timeout: int = field(default_factory=lambda: _int("HTTP_TIMEOUT", 20))
    http_retries: int = field(default_factory=lambda: _int("HTTP_RETRIES", 2))
    # 退出（docker stop、Ctrl-C）时最多等几秒，让正在处理的消息、按钮和这一轮提醒做完
    shutdown_grace_seconds: int = field(default_factory=lambda: _int("SHUTDOWN_GRACE_SECONDS", 20))
    # 模型服务、平台接口连着出错，或者收消息的连接断开，持续多少分钟就私信全局管理员（app/ops.py）；0 不私信
    alert_after_minutes: int = field(default_factory=lambda: _int("ALERT_AFTER_MINUTES", 10))


@lru_cache
def _cached() -> Settings:
    return Settings()


def get_settings() -> Settings:
    if _TRIAL.get() is not None:
        return Settings()
    return _cached()


def use_stored(values: dict[str, str]) -> None:
    """换上库里存的配置（向导填的，已解密）。启动时连上库以后调一次；之后的改动要重启进程才生效。"""
    _STORED.clear()
    _STORED.update({k: v for k, v in values.items() if v})
    _cached.cache_clear()


def stored() -> dict[str, str]:
    return dict(_STORED)


@contextmanager
def trial(values: dict[str, str]):
    """在这段代码里，库里存的配置临时换成 values（环境变量照样优先）：向导保存前用启动校验的函数查一遍填的值。"""
    token = _TRIAL.set({k: v for k, v in values.items() if v})
    try:
        yield
    finally:
        _TRIAL.reset(token)
