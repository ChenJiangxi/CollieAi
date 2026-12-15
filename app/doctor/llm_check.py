"""体检 · 模型接口：主模型、备用模型、看图模型各调一次。"""

import struct
import time
import zlib

import httpx

from ..config import get_settings
from ..llm import parse_json
from .report import FAIL, OK, Report, SKIP, WARN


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
