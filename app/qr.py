"""二维码：设备档案的地址画成 SVG（segno，纯 Python，不依赖别的库）。

贴在设备上的二维码里是 {对外地址}/m?e=设备编号：用编号不用名字，地址短、二维码格子少，
21 格不干胶上不到 3 厘米见方也好扫；设备档案合并后旧编号照样能打开（entities.by_id 跟到合并后的那条）。
对外地址用 PUBLIC_BASE_URL；没设时用这次请求的地址（看板打印页会提醒：手机得能打开这个地址）。
"""

import io

import segno
from fastapi import Request

from .config import get_settings


def base_url(request: Request) -> str:
    return (get_settings().public_base_url or str(request.base_url)).rstrip("/")


def equipment_url(base: str, eid: int) -> str:
    return f"{base}/m?e={int(eid)}"


def svg(text: str, title: str = "", inline: bool = True) -> str:
    """inline：嵌进网页的（没有 xmlns，按 viewBox 缩放，大小由 CSS 定）；否则是单独的 SVG 文件（给 <img> 用）。
    纠错级别 M：贴在设备上沾了油污、划了几道也能扫。"""
    qr = segno.make_qr(text, error="m")
    if inline:
        return qr.svg_inline(scale=1, border=2, omitsize=True, title=title or None)
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=8, border=2, xmldecl=False, title=title or None)
    return buf.getvalue().decode("utf-8")
