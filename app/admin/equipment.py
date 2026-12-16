"""看板的设备页：设备档案列表，勾选后批量打印二维码标签。标签贴在设备上，员工用飞书、钉钉、企业微信扫一扫，
就打开手机工作台里这台设备的档案（mobile/equipment.py）：以前的问题、谁修过、标准做法，顺手报问题。

GET /admin/equipment                        页面
GET /admin/api/equipment?q=&chat=           设备列表：名字、别名、问题次数、近 30 天、正在处理、最近一次
GET /admin/equipment/labels?ids=1,2&skip=0  打印页：按 A4 21 格不干胶（每格 63.5×38.1 毫米，常见型号 L7160）排，
                                            在浏览器里直接打印；skip 是跳过前几格（用过一部分的标签纸接着用）

范围和其他页一样：全局管理员看全部设备档案；群主、群负责人只看自己管的群的单、经验、标准做法、规矩里出现过的设备，
范围外的编号不打。二维码里的地址见 app/qr.py：没设 PUBLIC_BASE_URL 时用看板现在的地址，打印页上会提醒。
"""

import html

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import db, entities, qr
from .. import timeutil as tu
from ..config import get_settings
from ..expertise import norm
from .api import _chats, _in
from .auth import COOKIE, current, verify
from .pages import _me, _page

router = APIRouter(prefix="/admin")

LIST = 300     # 列表最多列几台（多了就搜名字缩小范围）
PER_SHEET = 21  # 一张 A4 不干胶几格（3 列 7 行）
LABELS = 10 * PER_SHEET  # 一次最多打几张


@router.get("/equipment", response_class=HTMLResponse)
async def equipment_page(request: Request):
    return await _page(request, "equipment.html")


def _names(e: dict) -> list[str]:
    return [e["name"], *(str(x) for x in db.json_list(e.get("aliases")))]


async def _devices(user: dict, chat: str = "") -> tuple[list[dict], dict[int, dict], list[dict]]:
    """（他能看的设备档案（按名字排）, 设备编号 -> 单子统计, 他管的群）。"""
    chats = await _chats(user)
    if chat and chat not in {c["chat_id"] for c in chats}:
        raise HTTPException(404, "没有这个群，或者你不管这个群")
    ids = [chat] if chat else (None if user["chats"] is None else [c["chat_id"] for c in chats])
    where, args = ("", []) if ids is None else (f" AND chat_id IN ({_in(ids)})", list(ids))

    rows = await entities.all_of("设备")
    by_key: dict[str, dict] = {}
    for e in rows:
        for n in _names(e):
            by_key.setdefault(norm(n), e)

    stats: dict[int, dict] = {}
    # 单子上的写法可能是别名、没统一过的写法：按去掉空格符号后的写法归到档案上
    for r in await db.fetchall(
            "SELECT equipment, COUNT(*) AS n, SUM(CASE WHEN created_at>? THEN 1 ELSE 0 END) AS recent, "
            "SUM(CASE WHEN status IN ('open','resolved') THEN 1 ELSE 0 END) AS active, MAX(created_at) AS latest "
            f"FROM tickets WHERE equipment!='' AND status IN ('open','resolved','closed'){where} GROUP BY equipment",
            [tu.now() - 30 * 86400, *args]):
        e = by_key.get(norm(r["equipment"]))
        if not e:
            continue
        s = stats.setdefault(e["id"], {"n": 0, "recent": 0, "active": 0, "latest": 0})
        s["n"] += int(r["n"] or 0)
        s["recent"] += int(r["recent"] or 0)
        s["active"] += int(r["active"] or 0)
        s["latest"] = max(s["latest"], int(r["latest"] or 0))
    if ids is None:
        return rows, stats, chats
    seen = set(stats)
    for table in ("experiences", "standards", "decisions"):  # 表名来自这个固定的元组
        for r in await db.fetchall(f"SELECT DISTINCT equipment FROM {table} WHERE equipment!=''{where}", args):
            if e := by_key.get(norm(r["equipment"])):
                seen.add(e["id"])
    return [e for e in rows if e["id"] in seen], stats, chats


@router.get("/api/equipment")
async def equipment_list(q: str = "", chat: str = "", user: dict = Depends(current)) -> dict:
    rows, stats, chats = await _devices(user, chat)
    key = norm(q.strip()[:60])
    if key:
        rows = [e for e in rows if any(key in norm(n) for n in _names(e))]
    items = []
    for e in rows[:LIST]:
        s = stats.get(e["id"]) or {}
        items.append({"id": e["id"], "name": e["name"], "aliases": _names(e)[1:], "n": s.get("n", 0),
                      "recent": s.get("recent", 0), "active": s.get("active", 0),
                      "latest": tu.local(s["latest"]).strftime("%Y-%m-%d") if s.get("latest") else ""})
    return {"user": _me(user), "chats": [{"chat_id": c["chat_id"], "name": c["name"], "external": bool(c.get("external"))}
                                         for c in chats],
            "items": items, "total": len(rows), "limit": LIST, "max_labels": LABELS}


@router.get("/equipment/labels", response_class=HTMLResponse)
async def labels(request: Request, ids: str = "", skip: int = 0):
    if not verify(request.cookies.get(COOKIE)):
        return RedirectResponse("/admin/login", status_code=302)
    user = await current(request)
    want = list(dict.fromkeys(int(x) for x in ids.split(",") if x.strip().isdigit()))[:LABELS]
    rows, _, _ = await _devices(user)
    visible = {e["id"] for e in rows}
    picked = []
    for i in want:
        e = await entities.by_id(i)  # 列表打开以后档案被合并了：跟到合并后的那条
        if e and e["id"] in visible and e not in picked:
            picked.append(e)
    if not picked:
        raise HTTPException(404, "没有可以打印的设备")
    skip = max(0, min(skip, PER_SHEET - 1))
    base = qr.base_url(request)
    return HTMLResponse(_labels_html(picked, skip, base, bool(get_settings().public_base_url)),
                        headers={"Cache-Control": "no-store"})


def _labels_html(rows: list[dict], skip: int, base: str, configured: bool) -> str:
    esc = html.escape
    cells = ['<div class="label blank"></div>'] * skip
    for e in rows:
        names = _names(e)
        aka = f'<span class="aka">也叫 {esc("、".join(names[1:3]))}</span>' if len(names) > 1 else ""
        cells.append(f'<div class="label">{qr.svg(qr.equipment_url(base, e["id"]), title=e["name"])}'
                     f'<div class="txt"><b>{esc(e["name"])}</b>{aka}<span class="foot">扫码看档案、报问题</span></div></div>')
    sheets = [cells[i:i + PER_SHEET] for i in range(0, len(cells), PER_SHEET)]
    pages = "".join(f'<section class="sheet" aria-label="第 {n} 页">{"".join(c)}</section>' for n, c in enumerate(sheets, 1))
    options = "".join(f'<option value="{i}"{" selected" if i == skip else ""}>第 {i + 1} 格</option>' for i in range(PER_SHEET))
    warn = "" if configured else (
        f'<p class="warn">没设 PUBLIC_BASE_URL：二维码里是现在这个地址 {esc(base)}，手机要能打开它才扫得开。'
        "正式贴到设备上之前，先在配置里设好对外地址再打印。</p>")
    bot = esc(get_settings().bot_name)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>设备二维码标签 · {bot}</title>
<link rel="stylesheet" href="/admin/assets/base.css">
<style>
  @page {{ size: A4; margin: 0; }}
  body {{ background: #e9eaec; }}
  .tools {{ position: sticky; top: 0; z-index: 5; background: var(--panel); border-bottom: 1px solid var(--line); }}
  .tools .row {{ max-width: 840px; margin: 0 auto; padding: 10px 24px; display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; }}
  .tools .row > b {{ font-size: 15px; }}
  .tools .grow {{ flex: 1; }}
  .tools .tip {{ font-size: 12px; color: var(--ink-3); width: 100%; margin: 0; }}
  .tools .warn {{ font-size: 13px; color: #a35a00; background: #fff1e0; border-radius: 6px; padding: 6px 10px; width: 100%; margin: 0; }}
  .tools a {{ font-size: 13px; color: var(--ink-2); }}
  .btn.big {{ padding: 6px 18px; font-size: 14px; }}
  /* A4 21 格（L7160）：上边 15.15mm、左右 7.21mm，格子 63.5×38.1mm，列间距 2.54mm，行间没有间距 */
  .sheet {{ width: 210mm; height: 297mm; margin: 16px auto; padding: 15.15mm 7.21mm 0; background: #fff; border: 0; border-radius: 0;
    display: grid; grid-template-columns: repeat(3, 63.5mm); grid-template-rows: repeat(7, 38.1mm); column-gap: 2.54mm;
    box-shadow: 0 1px 4px rgba(0, 0, 0, .15); overflow: hidden; }}
  .label {{ display: flex; align-items: center; gap: 2.5mm; padding: 2.5mm 3mm; overflow: hidden; outline: .2mm dashed #d0d3d6; outline-offset: -.1mm; }}
  .label svg {{ width: 30mm; height: 30mm; flex: none; }}
  .label .txt {{ min-width: 0; height: 30mm; display: flex; flex-direction: column; gap: 1mm; }}
  .label b {{ font-size: 10.5pt; line-height: 1.25; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; }}
  .label .aka {{ font-size: 7pt; line-height: 1.3; color: #555; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }}
  .label .foot {{ margin-top: auto; font-size: 6.5pt; color: #555; }}
  .label.blank {{ background: repeating-linear-gradient(45deg, #fafafa, #fafafa 6px, #f0f1f2 6px, #f0f1f2 12px); }}
  @media print {{
    body {{ background: #fff; }}
    .tools {{ display: none; }}
    .sheet {{ margin: 0; box-shadow: none; break-after: page; }}
    .sheet:last-child {{ break-after: auto; }}
    .label {{ outline: 0; }}
    .label.blank {{ background: none; }}
  }}
</style>
</head>
<body>
<div class="tools">
  <div class="row">
    <b>设备二维码标签</b>
    <span>{len(rows)} 张 · {len(sheets)} 页</span>
    <label>从 <select id="skip" aria-label="从第几格开始">{options}</select> 开始</label>
    <span class="grow"></span>
    <a href="/admin/equipment">返回设备</a>
    <button class="btn primary big" type="button" id="print">打印</button>
    <p class="tip">按 A4 21 格不干胶排（每格 63.5×38.1 毫米，常见型号 L7160）。打印时缩放选「实际大小」或 100%，边距选「无」。用过一部分的标签纸，从下一个空格开始。</p>
    {warn}
  </div>
</div>
{pages}
<script>
document.getElementById("print").addEventListener("click", () => window.print());
document.getElementById("skip").addEventListener("change", e => {{
  const p = new URLSearchParams(location.search);
  p.set("skip", e.target.value);
  location.search = p.toString();
}});
</script>
</body>
</html>"""
