"""手机工作台 · 设备档案：扫设备上贴的二维码直接打开，在现场就能看这台设备以前出过什么问题、谁修过、怎么修，顺手报问题。

GET /m/api/equipment/{eid}   名字和别名、问题次数、正在处理的单、以前的问题、处理过的人、标准做法、经验、规矩、这一页的二维码

二维码里是 /m?e=编号（见 app/qr.py），页面启动时换成 #/e/编号（和群里卡片上的 /m?t= 一样：登录跳转带不回 #）。
看板「设备」页能批量打印同样的二维码标签（admin/equipment.py）。
范围和别处一样：单子按私聊 Collie 的范围（他在的群的单，加上派给他、他协办、他提的单），标准做法、经验、规矩按知识范围；
只在外部群（有企业外的人）里的人，这台设备在他看得到的单上出现过才打开——编号是连着的，不能让人挨个翻全厂的设备档案。
不调模型。
"""

from fastapi import APIRouter, HTTPException, Request

from .. import db, entities, expertise, identity, people, qr
from .. import timeutil as tu
from ..assistant.context import Ctx
from ..expertise import norm
from . import current, kb, todo

router = APIRouter(prefix="/m")

OPEN = 20     # 正在处理的单最多列几张
HISTORY = 10  # 以前的问题列几张
KNOW = 10     # 标准做法、经验、规矩各最多列几条
EXPERTS = 5   # 处理过的人列几个


async def _variants(names: list[str]) -> list[str]:
    """工单上这台设备的各种写法（旧单上可能还是别名、没统一过的写法）：按去掉空格符号后的写法对。"""
    keys = {norm(n) for n in names} - {""}
    rows = await db.fetchall("SELECT DISTINCT equipment AS v FROM tickets WHERE equipment!=''")
    return [r["v"] for r in rows if norm(r["v"]) in keys]


async def _internal(uid: str, ctx: Ctx) -> bool:
    """全局管理员，或者至少在一个内部群（不是外部群）里。"""
    if ctx.visible is None:
        return True
    ids = identity.aliases(uid)
    return bool(await db.fetchone(
        f"SELECT 1 FROM members m JOIN chats c ON c.chat_id=m.chat_id WHERE m.open_id IN ({todo._marks(ids)}) "
        "AND m.left_at=0 AND c.external=0 LIMIT 1", ids))


@router.get("/api/equipment/{eid}")
async def profile(request: Request, eid: int) -> dict:
    user = await current(request)
    uid = user["uid"]
    e = await entities.by_id(eid)
    if not e or e["kind"] != "设备":
        raise HTTPException(404, "设备档案里没有这台设备")
    names = [e["name"], *(str(x) for x in db.json_list(e.get("aliases")))]
    ctx = await todo._ctx(uid)
    chats = await todo._chat_names()

    count = recent = 0
    active: list[dict] = []
    done: list[dict] = []
    last_chat = ""
    if variants := await _variants(names):
        scope, sp = ctx.scope_sql(own=True)
        base = f"FROM tickets WHERE equipment IN ({todo._marks(variants)}){scope}"
        args = [*variants, *sp]
        c = await db.fetchone(f"SELECT COUNT(*) AS n, SUM(CASE WHEN created_at>? THEN 1 ELSE 0 END) AS recent {base} "
                              "AND status IN ('open','resolved','closed')", [tu.now() - 30 * 86400, *args]) or {}
        count, recent = int(c.get("n") or 0), int(c.get("recent") or 0)
        active = await db.fetchall(f"SELECT * {base} AND status IN ('open','resolved') ORDER BY created_at DESC LIMIT {OPEN}",
                                   args)
        done = await db.fetchall(f"SELECT * {base} AND status='closed' ORDER BY closed_at DESC LIMIT {HISTORY}", args)
        last = await db.fetchone(f"SELECT chat_id {base} AND status!='dropped' ORDER BY created_at DESC LIMIT 1", args)
        last_chat = (last or {}).get("chat_id") or ""
    if not count and not active and not await _internal(uid, ctx):
        raise HTTPException(404, "设备档案里没有这台设备")

    experts = []
    for p in (await expertise.experts_for(equipment=e["name"], chat_ids=ctx.visible))[:EXPERTS]:
        experts.append({"name": await people.name_of(p["open_id"]), "count": p["count"]})

    kc = await ctx.knowledge_chats()
    stds: list[dict] = []
    exps: list[dict] = []
    rules: list[dict] = []
    if kc is None or kc:
        ks, kp = ("", []) if kc is None else (f" AND chat_id IN ({todo._marks(kc)})", list(kc))
        on = f"equipment IN ({todo._marks(names)}){ks}"
        args = [*names, *kp]
        stds = await db.fetchall(f"SELECT * FROM standards WHERE status='approved' AND {on} "
                                 f"ORDER BY approved_at IS NULL, approved_at DESC, id DESC LIMIT {KNOW}", args)
        exps = await db.fetchall(f"SELECT * FROM experiences WHERE outdated_at=0 AND {on} ORDER BY id DESC LIMIT {KNOW}", args)
        rules = await db.fetchall(f"SELECT * FROM decisions WHERE status='active' AND {on} ORDER BY id DESC LIMIT {KNOW}", args)
    k = await kb.present(stds, exps, rules, [])

    url = qr.equipment_url(qr.base_url(request), e["id"])
    return {"id": e["id"], "name": e["name"], "aliases": names[1:], "note": e.get("note") or "",
            "count": count, "recent": recent,
            "open": [await todo._ticket(t, chats, []) for t in active],
            "history": [{"id": t["id"], "code": f"#{t['id']}", "title": t["title"], "chat": chats.get(t["chat_id"]) or "",
                         "date": tu.local(t.get("closed_at") or t["created_at"]).strftime("%Y-%m-%d"),
                         "assignee": await people.name_of(t["assignee_open_id"], t["chat_id"]) if t.get("assignee_open_id") else "",
                         "result": (t.get("result") or "")[:80]} for t in done],
            "experts": experts, "standards": k["standards"], "experiences": k["experiences"], "rules": k["rules"],
            "chat": last_chat, "url": url, "qr": qr.svg(url, title=e["name"])}
