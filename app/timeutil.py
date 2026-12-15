"""时间：库里一律存 Unix 秒；给人看和给模型看都用本地时区的「YYYY-MM-DD HH:MM」。"""

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .config import get_settings

WEEKDAYS = "一二三四五六日"
_offset = 0.0  # 只有本地演示模式会用：「快进时间」


def tz() -> ZoneInfo:
    return ZoneInfo(get_settings().tz_name)


def shift(seconds: float) -> None:
    global _offset
    _offset += seconds


def _time() -> float:
    return time.time() + _offset


def now() -> int:
    return int(_time())


def local(ts: int | float | None = None) -> datetime:
    return datetime.fromtimestamp(ts if ts is not None else _time(), tz())


def fmt(ts: int | None, with_date: bool = True) -> str:
    if not ts:
        return "未定"
    d = local(ts)
    if not with_date:
        return d.strftime("%H:%M")
    today = local().date()
    if d.date() == today:
        return "今天 " + d.strftime("%H:%M")
    if d.date() == today + timedelta(days=1):
        return "明天 " + d.strftime("%H:%M")
    if d.date() == today - timedelta(days=1):
        return "昨天 " + d.strftime("%H:%M")
    return d.strftime("%m-%d %H:%M")


def fmt_model(ts: int | None) -> str:
    """给模型看的绝对时间。"""
    if not ts:
        return "无"
    return local(ts).strftime("%Y-%m-%d %H:%M")


def now_for_model() -> str:
    d = local()
    return d.strftime("%Y-%m-%d %H:%M") + f"（星期{WEEKDAYS[d.weekday()]}）"


def parse(text: str | None) -> int | None:
    """解析模型给的「YYYY-MM-DD HH:MM」；解析不了返回 None。"""
    if not text or not isinstance(text, str):
        return None
    text = text.strip()
    for f in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            d = datetime.strptime(text, f).replace(tzinfo=tz())
            if f == "%Y-%m-%d":
                d = d.replace(hour=18)  # 只给了日期：当天 18:00
            return int(d.timestamp())
        except ValueError:
            continue
    return None


def duration(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    m = seconds // 60
    if m < 1:
        return "不到 1 分钟"
    if m < 60:
        return f"{m} 分钟"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h} 小时 {m} 分" if m else f"{h} 小时"
    d, h = divmod(h, 24)
    return f"{d} 天 {h} 小时" if h else f"{d} 天"


def today_at(hhmm: str) -> int:
    h, m = (int(x) for x in hhmm.split(":"))
    return int(local().replace(hour=h, minute=m, second=0, microsecond=0).timestamp())


def window(hhmm: str, at_now: int | None = None) -> int | None:
    """定时发的东西（日报、周报、小结、早间私信）：现在落在今天 hhmm 之后一小时内，返回那个时刻；
    还没到、错过一小时以上（不补发）、「off」、空或写错，返回 None。"""
    if not hhmm or hhmm == "off":
        return None
    try:
        at = today_at(hhmm)
    except ValueError:
        return None
    n = now() if at_now is None else at_now
    return at if at <= n < at + 3600 else None


def next_morning(hour: int = 9) -> int:
    """「明早 9 点」：凌晨（还没到 9 点）点的是今天早上 9 点，不是隔一天（夜班凌晨一点点了会延 32 小时、还要走延期审批）。"""
    now = local()
    d = now if now.hour < hour else now + timedelta(days=1)
    return int(d.replace(hour=hour, minute=0, second=0, microsecond=0).timestamp())


def day_start(ts: int | None = None) -> int:
    return int(local(ts).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
