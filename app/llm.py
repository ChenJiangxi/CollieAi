"""OpenAI 兼容的 /chat/completions（DeepSeek、通义、Kimi 等）。不走流式：群里回复一次发完。

同一个服务连不上、限流、5xx 先按 net.request 的规则重试几次（等回应超时不重试，一次就可能等一分多钟）；
还不行而且配了 LLM_FALLBACK_* 时，换备用再发一次。都失败报给 ops（连着出错久了私信全局管理员）。
每次调用按用途（purpose，见 usage.PURPOSES）记进 llm_usage，看板上看用量和估算费用。

没配模型（enabled() 为假，只有演示模式允许这样启动）时 chat 直接抛 LLMError(NO_MODEL)，不发请求、不记用量：
识别、问答、整理妙记这些入口先看 enabled() 关掉或回一句；其余调用处按模型出错的退路走（没有摘要、按原文存等）。
"""

import json
import logging
import re

import httpx

from . import net, ops, usage
from .config import get_settings

log = logging.getLogger(__name__)

_clients: dict[str, httpx.AsyncClient] = {}
REQUEST_FAULTS = {400, 404, 413, 422}


class LLMError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


NO_MODEL = "没配模型"
NO_MODEL_REPLY = "还没接上模型，我暂时回答不了问题，也不能按说的话改单；卡片上的按钮照常能点。请管理员配好模型后再试。"


def enabled() -> bool:
    """配了模型密钥（LLM_API_KEY，用 DeepSeek 时也可以是 DEEPSEEK_API_KEY）。"""
    return bool(get_settings().llm_api_key)


def _providers() -> list[tuple[str, str, str, str]]:
    s = get_settings()
    out = [("primary", s.llm_base_url, s.llm_api_key, s.llm_model)]
    if s.llm_fallback_base_url and s.llm_fallback_api_key and s.llm_fallback_model:
        out.append(("fallback", s.llm_fallback_base_url, s.llm_fallback_api_key, s.llm_fallback_model))
    return out


def _client(name: str, base: str, key: str) -> httpx.AsyncClient:
    c = _clients.get(name)
    if c is None:
        c = net.client(read=get_settings().llm_timeout, base_url=base.rstrip("/"),
                       headers={"Authorization": f"Bearer {key}"})
        _clients[name] = c
    return c


async def close() -> None:
    for c in list(_clients.values()):
        await c.aclose()
    _clients.clear()


async def chat(messages: list[dict], tools: list[dict] | None = None, json_mode: bool = False,
               temperature: float = 0.2, purpose: str = "other") -> dict:
    """返回 assistant 消息：{"content": str, "tool_calls": [...]}。"""
    if not enabled():
        raise LLMError(NO_MODEL)
    from . import privacy
    if privacy.llm_input_enabled():  # 发给模型服务前把号码和敏感词打码
        messages = [{**m, "content": privacy.mask(m["content"])} if isinstance(m.get("content"), str) else m
                    for m in messages]
    providers = _providers()
    last: Exception | None = None
    for i, (name, base, key, model) in enumerate(providers):
        body: dict = {"model": model, "messages": messages, "temperature": temperature}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            r = await net.request(_client(name, base, key), "POST", "/chat/completions", retry=True, retry_timeout=False,
                                  json=body)
            if r.status_code != 200:
                raise LLMError(f"模型接口 HTTP {r.status_code}: {r.text[:300]}", r.status_code)
            data = r.json()
            await usage.record(purpose, name, model, data.get("usage"))
            ops.ok("llm")
            msg = (data.get("choices") or [{}])[0].get("message") or {}
            return {"content": msg.get("content") or "", "tool_calls": msg.get("tool_calls") or []}
        except (LLMError, httpx.HTTPError, ValueError) as e:
            last = e
            await usage.record(purpose, name, model, None, ok=False)
            status = getattr(e, "status", None)
            if status in REQUEST_FAULTS or i == len(providers) - 1:
                break
            log.warning("模型服务 %s 出错（%s），换备用", name, str(e)[:120])
    status = getattr(last, "status", None)
    if status not in REQUEST_FAULTS:  # 请求本身有问题（太长、格式不对）不算服务出故障
        ops.failed("llm", f"{last.__class__.__name__}: {last}" if not isinstance(last, LLMError) else str(last))
    raise LLMError(str(last)[:500], status)


def parse_json(text: str) -> dict:
    """容忍模型在 JSON 外面包了 ```json。"""
    text = (text or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        v = json.loads(m.group(0))
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


async def json_call(system: str, user: str, purpose: str = "other") -> dict:
    res = await chat([{"role": "system", "content": system}, {"role": "user", "content": user}], json_mode=True,
                     purpose=purpose)
    return parse_json(res["content"])


VISION_PROMPT = ("这是企业工作群里有人发的一张图。用一两句话客观描述和工作有关的内容：拍的是什么设备、零件或单据，"
                 "能看到什么异常（裂纹、变形、漏油、报警灯、读数超限等），以及画面里能看清的编号、读数和文字。"
                 "看不清的不要猜。只输出描述本身。")


def vision_enabled() -> bool:
    s = get_settings()
    return bool(s.vision_base_url and s.vision_api_key and s.vision_model)


async def describe_image(data: bytes, mime: str = "image/jpeg") -> str:
    """用看图模型描述一张图；没配置或出错返回空字符串。"""
    import base64

    if not vision_enabled() or not data:
        return ""
    s = get_settings()
    url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
    body = {"model": s.vision_model, "temperature": 0.1, "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": url}}, {"type": "text", "text": VISION_PROMPT}]}]}
    try:
        r = await net.request(_client("vision", s.vision_base_url, s.vision_api_key), "POST", "/chat/completions",
                              retry=True, retry_timeout=False, json=body)
        if r.status_code != 200:
            log.warning("看图模型 HTTP %s：%s", r.status_code, r.text[:200])
            await usage.record("vision", "vision", s.vision_model, None, ok=False)
            if r.status_code not in REQUEST_FAULTS:
                ops.failed("vision", f"HTTP {r.status_code}: {r.text[:120]}")
            return ""
        res = r.json()
        await usage.record("vision", "vision", s.vision_model, res.get("usage"))
        ops.ok("vision")
        msg = (res.get("choices") or [{}])[0].get("message") or {}
        return (msg.get("content") or "").strip().replace("\n", " ")[:300]
    except (httpx.HTTPError, ValueError) as e:
        log.warning("看图失败：%s", e)
        ops.failed("vision", f"{e.__class__.__name__}: {e}")
        return ""
