"""模型用量：每次调用记一行（用途、token、估算费用），看板按天、按用途汇总。

配了 LLM_DAILY_TOKEN_BUDGET 时，当天（本地日期）用量到了预算就暂停「没人叫它也会跑」的调用：
群聊自动识别、看图、风险监控的摘要（以及自动会商，consult.maybe_auto 自己查）。@ 问答、妙记整理、新单找以前类似的、结案整理经验、私信摘要照常。
第一次超出时私信全局管理员一次；第二天 0 点自动恢复，暂停期间的群消息不再补识别。
"""

import logging

from . import bg, db
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

KEEP_DAYS = 120

PURPOSES = {
    "extract": "群聊识别", "vision": "看图", "watch": "风险监控摘要", "ask": "@ 问答", "minutes": "妙记整理",
    "similar": "找以前类似的", "archive": "结案整理经验", "use": "判断以前做法用没用上",
    "standard": "起草标准做法", "sql": "查业务数据", "digest": "私信摘要", "handover": "交班摘要",
    "alarm": "解析设备告警", "dispatch": "写处置要求", "transfer": "转交摘要", "consult": "会商",
    "other": "其他",
}
# 超预算时暂停的：都是群里来了消息或者定时就会自己跑的
AUTO = {"extract", "vision", "watch", "alarm", "dispatch"}


def day_of(ts: int | None = None) -> str:
    return tu.local(ts).strftime("%Y-%m-%d")


def parse_price(text: str) -> tuple[float, float, float] | None:
    """「输入,输出[,缓存命中的输入]」，元 / 百万 token。写错了当没配。"""
    try:
        parts = [float(x) for x in text.replace("，", ",").split(",") if x.strip()]
    except ValueError:
        log.warning("单价写法不对（要写成「输入,输出」或「输入,输出,缓存命中」）：%s", text)
        return None
    if len(parts) < 2 or any(p < 0 for p in parts):
        return None
    return parts[0], parts[1], parts[2] if len(parts) > 2 else parts[0]


def _default_price(base: str, model: str) -> tuple[float, float, float] | None:
    # DeepSeek 官网价（2026-12-13 查，元 / 百万 token）：取工作日高峰时段的价，闲时半价，所以估出来偏高。
    # deepseek-chat、deepseek-reasoner 是旧名字，按 flash 计费
    if "deepseek" not in f"{base} {model}".lower():
        return None
    return (9.0, 27.0, 0.3) if "pro" in model.lower() else (2.0, 8.0, 0.04)


def price_of(provider: str) -> tuple[float, float, float] | None:
    s = get_settings()
    if provider == "fallback":
        return parse_price(s.llm_fallback_price) if s.llm_fallback_price else \
            _default_price(s.llm_fallback_base_url, s.llm_fallback_model)
    if provider == "vision":
        return parse_price(s.vision_price) if s.vision_price else None
    return parse_price(s.llm_price) if s.llm_price else _default_price(s.llm_base_url, s.llm_model)


def tokens_of(usage: dict | None) -> tuple[int, int, int]:
    """接口返回的 usage → (输入, 其中缓存命中的输入, 输出)。DeepSeek 写 prompt_cache_hit_tokens，OpenAI 写在 prompt_tokens_details 里。"""
    u = usage if isinstance(usage, dict) else {}

    def num(v) -> int:
        try:
            return max(int(v or 0), 0)
        except (TypeError, ValueError):
            return 0

    prompt, completion = num(u.get("prompt_tokens")), num(u.get("completion_tokens"))
    details = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    cached = num(u.get("prompt_cache_hit_tokens")) or num(details.get("cached_tokens"))
    return prompt, min(cached, prompt), completion


async def record(purpose: str, provider: str, model: str, usage: dict | None, ok: bool = True) -> None:
    """记一次调用。记账出错只写日志，不影响调用本身。"""
    try:
        prompt, cached, completion = tokens_of(usage)
        total = prompt + completion
        price = price_of(provider)
        cost = None
        if price and total:
            cost = ((prompt - cached) * price[0] + cached * price[2] + completion * price[1]) / 1_000_000
        elif total == 0:
            cost = 0.0
        day = day_of()
        await db.execute("INSERT INTO llm_usage(day, purpose, provider, model, prompt_tokens, cached_tokens, "
                         "completion_tokens, total_tokens, cost, ok, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (day, purpose or "other", provider, model, prompt, cached, completion, total, cost,
                          1 if ok else 0, tu.now()))
        budget = get_settings().llm_daily_token_budget
        if budget > 0 and total:
            used = await today_tokens()
            if used >= budget and await db.claim(f"llm_budget_notice:{day}"):
                bg.spawn(_notify(day, used, budget), "llm_budget_notice")
    except Exception:
        log.exception("记模型用量出错")


async def today_tokens() -> int:
    row = await db.fetchone("SELECT COALESCE(SUM(total_tokens), 0) AS n FROM llm_usage WHERE day=?", (day_of(),))
    return int((row or {}).get("n") or 0)


async def paused() -> bool:
    """今天的用量到了预算：自动识别这类调用先停。"""
    budget = get_settings().llm_daily_token_budget
    return budget > 0 and await today_tokens() >= budget


def fmt_tokens(n: int) -> str:
    if n >= 100_000_000:
        return f"{n / 100_000_000:.1f} 亿"
    if n >= 10_000:
        return f"{n / 10_000:.1f} 万"
    return str(n)


async def _notify(day: str, used: int, budget: int) -> None:
    from . import channels
    s = get_settings()
    text = (f"今天（{day[5:]}）模型已经用了 {fmt_tokens(used)} token，到了每天的预算 {fmt_tokens(budget)}。"
            f"群聊自动识别、看图和监控摘要先停到明天 0 点，这段时间群里的消息不会再补识别；"
            f"@{s.bot_name} 问答、确认建单、结案整理经验照常。"
            f"要放宽就改 LLM_DAILY_TOKEN_BUDGET 后重启服务。每天的用量在看板总览最下面的「模型用量」。")
    if not s.admin_open_ids:
        log.warning("模型用量超出每天预算（%s / %s），没配 ADMIN_OPEN_IDS，没有私信谁", used, budget)
        return
    for oid in s.admin_open_ids:
        try:
            await channels.send_text_to_user(oid, text)
        except channels.ChannelError as e:
            log.warning("私信 %s 预算提醒失败：%s", oid, e)


async def cleanup() -> None:
    await db.execute("DELETE FROM llm_usage WHERE day<?", (day_of(tu.now() - KEEP_DAYS * 86400),))
    await db.execute("DELETE FROM kv WHERE key LIKE 'llm_budget_notice:%' AND key<?",
                     ("llm_budget_notice:" + day_of(tu.now() - 7 * 86400),))


async def summary(days: int) -> dict:
    """看板用：今天、最近 days 天（含今天）的调用次数、token、估算费用，按用途和按天分开。"""
    s = get_settings()
    days = max(1, min(days, KEEP_DAYS))
    today = day_of()
    rows = await db.fetchall(
        "SELECT day, purpose, COUNT(*) AS calls, SUM(1-ok) AS failed, SUM(prompt_tokens) AS prompt, "
        "SUM(cached_tokens) AS cached, SUM(completion_tokens) AS completion, SUM(total_tokens) AS total, "
        "SUM(COALESCE(cost, 0)) AS cost, SUM(cost IS NULL) AS unpriced FROM llm_usage WHERE day>=? "
        "GROUP BY day, purpose", (day_of(tu.now() - (days - 1) * 86400),))
    keys = ("calls", "failed", "prompt", "cached", "completion", "total", "cost", "unpriced")

    def add(acc: dict, r: dict) -> None:
        for k in keys:
            acc[k] = acc.get(k, 0) + (r.get(k) or 0)

    period: dict = {}
    today_acc: dict = {}
    by_purpose: dict[str, dict] = {}
    by_day: dict[str, dict] = {}
    for r in rows:
        add(period, r)
        if r["day"] == today:
            add(today_acc, r)
        add(by_purpose.setdefault(r["purpose"], {}), r)
        add(by_day.setdefault(r["day"], {}), r)

    def out(acc: dict) -> dict:
        return {"calls": acc.get("calls", 0), "failed": acc.get("failed", 0), "prompt": acc.get("prompt", 0),
                "cached": acc.get("cached", 0), "completion": acc.get("completion", 0), "tokens": acc.get("total", 0),
                "cost": round(acc.get("cost", 0), 4), "unpriced": acc.get("unpriced", 0)}

    budget = s.llm_daily_token_budget
    return {
        "days": days, "budget": budget,
        "paused": budget > 0 and today_acc.get("total", 0) >= budget,
        "today": out(today_acc), "period": out(period),
        "by_purpose": sorted(({"purpose": p, "label": PURPOSES.get(p, p), "auto": p in AUTO, **out(a)}
                              for p, a in by_purpose.items()), key=lambda x: -x["tokens"]),
        "by_day": [{"day": d[5:], **out(a)} for d, a in sorted(by_day.items(), reverse=True)],
        "priced": {"primary": price_of("primary") is not None, "fallback": price_of("fallback") is not None,
                   "vision": price_of("vision") is not None},
    }
