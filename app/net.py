"""调外部接口统一的超时和重试：飞书、钉钉、企业微信的接口和模型服务都用这里建 httpx 客户端、发请求。

超时：连接 10 秒；等回应 HTTP_TIMEOUT 秒（默认 20），模型服务按 LLM_TIMEOUT。
重试：最多 HTTP_RETRIES 次（默认 2），间隔约 0.5、1.5、4.5 秒（带一点随机，免得一批请求同时重试）：
- 请求没发出去（连不上、连接超时、连接池等满了）、被限流（HTTP 429）：一律重试，对方没处理过；
- 发出去了但没拿到结果（等回应超时、连接中途断了）、对方 5xx：只重试做两遍也没关系的请求——
  GET，或者调用方传 retry=True（飞书发消息带了去重的 uuid、更新卡片、换 token）。发消息超时可能其实已经发出去了，
  不带去重编号重发会在群里发两条，所以其余的请求不重试，交给调用方原来的出错处理。
- 对方给了 Retry-After 的照它等，最多 10 秒。
平台在 JSON 里报的限流错误码（HTTP 200）由各平台的调用函数看 RATE_LIMITED 再按 backoff() 等一下重发。
"""

import asyncio
import logging
import random

import httpx

from .config import get_settings

log = logging.getLogger(__name__)

TRANSIENT_STATUS = {500, 502, 503, 504}
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
NO_ANSWER = (httpx.ReadTimeout, httpx.WriteTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)
# 各平台在返回的 JSON 里报的限流错误码（请求被拒绝、没有执行，重发是安全的）。
# 飞书取自飞书 SDK（lark_oapi/channel/errors.py 的 _RATE_LIMIT_CODES）；企业微信 45009 接口调用超过限制、
# 45033 接口并发调用超过限制，钉钉旧接口 90018，按各自开放平台的全局错误码文档写的，都没在真实平台上触发过
RATE_LIMITED = {"feishu": {99991402, 11020, 11021}, "wecom": {45009, 45033}, "dingtalk": {90018}}


def timeout(read: float | None = None) -> httpx.Timeout:
    return httpx.Timeout(read or get_settings().http_timeout, connect=10.0)


def client(read: float | None = None, **kw) -> httpx.AsyncClient:
    """统一超时的客户端。kw 原样交给 httpx（base_url、headers 等）。"""
    return httpx.AsyncClient(timeout=timeout(read), **kw)


def backoff(attempt: int, resp: httpx.Response | None = None) -> float:
    """第 attempt 次重试前等几秒（从 0 起）。"""
    ra = resp.headers.get("retry-after") if resp is not None else None
    if ra:
        try:
            return max(0.0, min(10.0, float(ra)))
        except ValueError:
            pass
    return 0.5 * 3 ** attempt * (0.8 + 0.4 * random.random())


async def request(c: httpx.AsyncClient, method: str, url: str, *, retry: bool | None = None,
                  retry_timeout: bool | None = None, **kw) -> httpx.Response:
    """发一个请求，按上面的规则重试。retry：发出去以后再发一遍也没关系（不传时 GET、HEAD 算）；
    retry_timeout：等回应超时也重试（不传同 retry；模型服务传 False，一次就可能等一分多钟，超时直接换备用）。
    最后一次还失败：网络错误照常抛 httpx 的异常，HTTP 错误返回那个回应，调用方原来怎么处理还怎么处理。"""
    safe = method.upper() in ("GET", "HEAD") if retry is None else retry
    slow_ok = safe if retry_timeout is None else retry_timeout
    n = max(0, get_settings().http_retries)
    for attempt in range(n + 1):
        last = attempt >= n
        try:
            r = await c.request(method, url, **kw)
        except NOT_SENT as e:
            if last:
                raise
            why = e.__class__.__name__
        except httpx.TimeoutException as e:  # ReadTimeout、WriteTimeout
            if last or not slow_ok:
                raise
            why = e.__class__.__name__
        except NO_ANSWER as e:
            if last or not safe:
                raise
            why = e.__class__.__name__
        else:
            if last or not (r.status_code == 429 or (safe and r.status_code in TRANSIENT_STATUS)):
                return r
            why = f"HTTP {r.status_code}"
            wait = backoff(attempt, r)
            await r.aclose()
            log.info("%s %s %s，%.1f 秒后重试", method, _short(c, url), why, wait)
            await asyncio.sleep(wait)
            continue
        wait = backoff(attempt)
        log.info("%s %s %s，%.1f 秒后重试", method, _short(c, url), why, wait)
        await asyncio.sleep(wait)
    raise AssertionError("走不到这里")


def _short(c: httpx.AsyncClient, url: str) -> str:
    """日志里只写主机和路径，不写查询参数（企业微信、钉钉旧接口的 access_token 在查询参数里）。"""
    try:
        u = c.build_request("GET", url).url
        return f"{u.host}{u.path}"
    except Exception:  # noqa: BLE001
        return str(url).split("?")[0]
