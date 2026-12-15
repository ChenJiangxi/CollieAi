"""日志设置：python -m app.main 和演示共用。

打码：平台 SDK 和 httpx 会把带凭据的地址写进 INFO 日志：httpx 每个请求的完整地址（企业微信取 token 的 corpsecret、
钉钉旧接口和企业微信自建应用的 access_token 都在查询参数里），飞书长连接地址里的 access_key 和 ticket，
钉钉 Stream 的连接 ticket。httpx 降到 WARNING，其余一律打码。

请求号和工单号：每条日志的记录器名字后面带「[m-3fa2c1 #17]」——这件事从哪来（m 群消息或私聊、c 卡片按钮、
e 其他平台事件、h 网页和接口请求、w 定时轮询、x 群聊识别、b 多维表同步、o 运维检查）和正在处理哪张单。后台任务（bg.spawn）
沿用发起它的那件事的号，所以一条消息引出的建单、发卡片、整理经验都能按同一个号搜出来（群聊识别一批另开 x 号）。用法：

    with logsetup.scope("c", ticket=tid):   # 进入一件事：已经在一件事里（外层开过号）就沿用，没有就开一个 c-…
    with logsetup.scope(req=logsetup.new_id("w")):   # 一定另开一个号（每轮定时轮询、每批识别）
    logsetup.ticket(tid)                    # 这件事做到一半才知道是哪张单（比如刚建出来）
退出 scope 时请求号和工单号都恢复成进去之前的样子。

轮转：LOG_FILE 设了就同时写进这个文件，按大小轮转；不设只写标准输出。
"""

import logging
import re
import secrets
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler
from pathlib import Path

FORMAT = "%(asctime)s %(levelname)s %(name)s%(ctx)s: %(message)s"
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

REQUEST: ContextVar[str] = ContextVar("collie_request", default="")
TICKET: ContextVar[int] = ContextVar("collie_ticket", default=0)

# 「名字=值」「'名字': '值'」两种写法都认
_SECRET = re.compile(
    r"(?i)((?:access_token|accesstoken|corpsecret|appsecret|app_secret|clientsecret|client_secret|access_key|ticket)"
    r"['\"]?\s*[=:]\s*['\"]?)([^&\s'\",}]+)")
_REQ_ID = re.compile(r"[A-Za-z0-9_.:-]{1,40}")


def redact(text: str) -> str:
    return _SECRET.sub(r"\1***", text)


def new_id(kind: str) -> str:
    return f"{kind}-{secrets.token_hex(3)}"


def clean_id(raw: str) -> str:
    """外面带进来的请求号（反向代理加的 X-Request-ID）：只收字母数字和少数符号，太长、带别的字符的不用。"""
    raw = (raw or "").strip()
    return raw if _REQ_ID.fullmatch(raw) else ""


@contextmanager
def scope(kind: str = "", ticket: int | None = None, req: str = ""):
    """进入一件事。req 给了就用这个号；只给 kind 时，外层已经有号就沿用（比如钉钉适配层开了号再交给 events.on_message），
    没有才开一个新的。开了新号的，工单号从空开始；ticket 给了就记上。退出时两个都恢复。"""
    cur = REQUEST.get()
    fresh = bool(req) or (bool(kind) and not cur)
    rid = req or (new_id(kind) if fresh else cur)
    tid = int(ticket) if ticket else (0 if fresh else TICKET.get())
    t1, t2 = REQUEST.set(rid), TICKET.set(tid)
    try:
        yield rid
    finally:
        TICKET.reset(t2)
        REQUEST.reset(t1)


def ticket(tid: int | None) -> None:
    """这件事接下来是关于哪张单的（不恢复：随这件事结束，或者由外层 scope 恢复）。"""
    if tid:
        TICKET.set(int(tid))


def current() -> str:
    """现在的请求号（没有是空串）：回给网页的 X-Request-ID 用。"""
    return REQUEST.get()


class Redact(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # 格式化不了的交给处理器照常报错
            return True
        red = redact(msg)
        if red != msg:
            record.msg, record.args = red, None
        return True


class Context(logging.Filter):
    """给每条记录补上 ctx（「 [m-3fa2c1 #17]」，都没有是空串）。挂在处理器上：别的线程（飞书、钉钉 SDK 的长连接）
    打的日志没有请求号，也要有这个字段，不然格式化报错。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "ctx"):
            req, tid = REQUEST.get(), TICKET.get()
            parts = [x for x in (req, f"#{tid}" if tid else "") if x]
            record.ctx = f" [{' '.join(parts)}]" if parts else ""
        return True


def setup(level: int | None = None) -> None:
    from .config import get_settings

    s = get_settings()
    if level is None:
        level = getattr(logging, s.log_level, logging.INFO) if s.log_level in LEVELS else logging.INFO
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    problem = ""
    if s.log_file:
        try:
            Path(s.log_file).parent.mkdir(parents=True, exist_ok=True)
            handlers.append(RotatingFileHandler(s.log_file, maxBytes=max(1, s.log_max_mb) * 1024 * 1024,
                                                backupCount=max(0, s.log_backups), encoding="utf-8"))
        except OSError as e:  # 启动校验会报这一项并退出；这里先只写标准输出，免得在报错之前就崩掉
            problem = f"日志文件 {s.log_file} 打不开：{e}"
    logging.basicConfig(level=level, format=FORMAT, handlers=handlers)
    red, ctx = Redact(), Context()
    for h in logging.getLogger().handlers:
        h.addFilter(red)
        h.addFilter(ctx)
    # 飞书 SDK 的 Lark 记录器自带一个输出到 stdout 的处理器，过滤器挂在记录器上，两边都生效
    logging.getLogger("Lark").addFilter(red)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if problem:
        print(problem, file=sys.stderr)
