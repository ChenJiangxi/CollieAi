"""手机工作台 · 知识速查：搜标准做法、经验、规矩、文档。

GET /m/api/knowledge?q=   有词：四类各用全文检索找，和 @Collie 查经验、查规矩同一套（learning.search_standards、
                          knowledge.search、decisions.search、docs.search）；没词：列最近批准的标准做法和在用的规矩
范围和私聊问 Collie 一样（Ctx.knowledge_chats）：他在的群能看哪些群的知识，全局管理员不限。不调模型，
标了过时的经验、停用的标准做法和规矩不出现。
"""

from fastapi import APIRouter, Request

from .. import agents, db, decisions, docs, knowledge, learning
from .. import timeutil as tu
from ..config import get_settings
from . import current, todo

router = APIRouter(prefix="/m")

BROWSE = 20  # 没输入时列几条


def _day(ts: int | None) -> str:
    return tu.local(ts).strftime("%Y-%m-%d") if ts else ""


@router.get("/api/knowledge")
async def search(request: Request, q: str = "") -> dict:
    user = await current(request)
    kc = await (await todo._ctx(user["uid"])).knowledge_chats()
    q = todo._clean(q, 60)
    out = {"q": q, "standards": [], "experiences": [], "rules": [], "docs": []}
    if kc is not None and not kc:
        return out
    if q:
        stds = await learning.search_standards(q, kc, 5)
        exps = await knowledge.search(q, 10, kc)
        rules = await decisions.search(q, kc, 8)
        paras = await docs.search(q, kc, 5)
    else:
        scope, sp = ("", []) if kc is None else (f" AND chat_id IN ({todo._marks(kc)})", list(kc))
        stds = await db.fetchall(f"SELECT * FROM standards WHERE status='approved'{scope} "
                                 f"ORDER BY approved_at IS NULL, approved_at DESC, id DESC LIMIT {BROWSE}", sp)
        rules = await db.fetchall(f"SELECT * FROM decisions WHERE status='active'{scope} ORDER BY id DESC LIMIT {BROWSE}", sp)
        exps, paras = [], []
    return {"q": q, **await present(stds, exps, rules, paras)}


async def present(stds: list[dict], exps: list[dict], rules: list[dict], paras: list[dict]) -> dict:
    """查出来的标准做法、经验、规矩、文档段落整理成页面要的样子（设备档案页 equipment.py 也用）。"""
    out: dict = {}
    chats = await todo._chat_names()
    bot = get_settings().bot_name
    s_stats = await learning.use_stats("standard", [s["id"] for s in stds])
    e_stats = await learning.use_stats("experience", [e["id"] for e in exps])

    def by(x: dict) -> str:  # 谁整理的（岗位助手，没有就是 Collie）
        return agents.name_of(x.get("agent") or "") or bot

    out["standards"] = [{"code": f"S-{s['id']}", "title": s["title"], "version": s.get("version") or 1,
                         "applies": s.get("applies") or "", "steps": [str(x) for x in db.json_list(s.get("steps"))],
                         "checks": [str(x) for x in db.json_list(s.get("checks"))],
                         "cautions": [str(x) for x in db.json_list(s.get("cautions"))],
                         "chat": chats.get(s["chat_id"]) or "", "by": by(s), "used": s_stats.get(s["id"], {}).get("used", 0),
                         "date": _day(s.get("approved_at"))} for s in stds]
    out["experiences"] = [{"code": f"E-{e['id']}", "title": e["title"], "symptom": e.get("symptom") or "",
                           "cause": e.get("cause") or "", "action": e.get("action") or "",
                           "equipment": e.get("equipment") or "", "part": e.get("part") or "",
                           "took": tu.duration(e.get("duration_seconds")),
                           "ticket": f"#{e['ticket_id']}" if e.get("ticket_id") else "",
                           "chat": chats.get(e.get("chat_id") or "") or "", "by": by(e),
                           "used": e_stats.get(e["id"], {}).get("used", 0), "date": _day(e["created_at"])} for e in exps]
    out["rules"] = [{"code": f"D-{d['id']}", "text": d["content"], "why": d.get("reason") or "",
                     "about": f"{d['subject_kind']}：{d['subject']}" if d.get("subject") else "",
                     "chat": chats.get(d["chat_id"]) or "", "date": _day(d["created_at"])} for d in rules]
    out["docs"] = [{"title": d.get("title") or "", "text": (d.get("text") or "")[:400],
                    "url": d["url"] if str(d.get("url") or "").startswith("https://") else "",  # 只给 https 链接
                    "chat": chats.get(d.get("chat_id") or "") or ""} for d in paras]
    return out
