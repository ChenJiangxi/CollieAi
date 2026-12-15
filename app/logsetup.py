"""日志设置：python -m app.main 和演示共用。

平台 SDK 和 httpx 会把带凭据的地址写进 INFO 日志：httpx 每个请求的完整地址（企业微信取 token 的 corpsecret、
钉钉旧接口和企业微信自建应用的 access_token 都在查询参数里），飞书长连接地址里的 access_key 和 ticket，
钉钉 Stream 的连接 ticket。httpx 降到 WARNING，其余一律打码。
"""

import logging
import re

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# 「名字=值」「'名字': '值'」两种写法都认
_SECRET = re.compile(
    r"(?i)((?:access_token|accesstoken|corpsecret|appsecret|app_secret|clientsecret|client_secret|access_key|ticket)"
    r"['\"]?\s*[=:]\s*['\"]?)([^&\s'\",}]+)")


def redact(text: str) -> str:
    return _SECRET.sub(r"\1***", text)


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


def setup(level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format=FORMAT)
    f = Redact()
    for h in logging.getLogger().handlers:
        h.addFilter(f)
    # 飞书 SDK 的 Lark 记录器自带一个输出到 stdout 的处理器，过滤器挂在记录器上，两边都生效
    logging.getLogger("Lark").addFilter(f)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
