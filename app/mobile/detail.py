"""手机工作台 · 一张单的详情、标准做法逐条勾、照片。

GET  /m/api/tickets/{tid}          详情：基本信息、他现在能办的事、照片、标准做法（步骤能勾）、相关经验和规矩、
                                   群里的原话、处理记录（时间线）
POST /m/api/tickets/{tid}/steps    {standard, idx, done}：勾上或取消标准做法的某一步（处理中的单）
GET  /m/api/photos/{pid}           照片（报问题时拍的，见 report.py）

谁看得到和待办里一样（todo._access）：FULL 看全部、能办；DECIDE（只因为等他验收、会签才看得到）看得到详情，
只能验收、退回、签字、不同意，不能勾步骤，也不给群里的原话（处理记录里改单依据的原话也去掉，只留理由）。
DECIDE 也包括等他审批这张单的人（审批前要看清楚）。按钮还是走 todo 的 /act 接口，权限在那边再查一遍。
处理记录和看板工单详情是同一套说法（admin.pages._describe）。

参考都不调模型，范围和卡片上的参考一样（这张单所在群能看哪些群的知识，people.knowledge_chats）：
- 标准做法：这张单上已经勾过步骤的、建单时卡片上推荐过的（tickets.similar_ids，没配模型时是空的）、
  同设备或同件号在用的（expertise.same 比写法，不用全文检索：按设备名检索容易找到别的设备上的），最多 STANDARDS 份；
- 相关经验：卡片上推荐过的、同设备或同件号的、再用全文检索按标题、设备、件号、描述补，去掉这张单自己整理成的
  和已经并进上面标准做法里的，最多 EXPERIENCES 条；
- 相关规矩：decisions.related（同设备、同件号、提到约定对象）。
勾步骤记一条 step 事件（处理记录里能看到谁按哪份标准做法做完了哪一步），不改群里的卡片。
"""

import base64
import json
import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from .. import agents, cards, db, decisions, entities, identity, knowledge, people, signoff, tickets
from .. import timeutil as tu
from ..admin.pages import SOURCES, _describe, _names
from ..config import get_settings
from ..expertise import same
from . import current, todo

log = logging.getLogger(__name__)
router = APIRouter(prefix="/m")

STANDARDS = 2  # 详情里最多列几份标准做法
EXPERIENCES = 3  # 相关经验最多几条
EVENTS = 200  # 处理记录最多列最近多少条
MESSAGES = 10  # 群里的原话最多几条


async def _actions(uid: str, t: dict, level: str) -> tuple[list[str], dict]:
    """他现在对这张单能点哪些按钮，和待办、我提的里同一套（服务端在 /act 里照样再查）。"""
    st = t["status"]
    if st == "resolved":
        if signoff.pending(t):
            roles = await todo._sign_roles(uid, t)
            return (["sign", "sign_no"], {"roles": roles}) if roles else ([], {"roles_left": signoff.pending(t)})
        # 提出人自己随时能验收（请假时待办里算到代理人那里）；别人按 acceptors 和代理算
        if identity.same(t.get("reporter_open_id") or "", uid) or await todo._acceptor(uid, t):
            return ["accept", "reject"], {}
        return [], {}
    if level != todo.FULL:
        return [], {}
    if st == "draft":
        return ["confirm", "drop"], {}
    if st == "open":
        acts = ["resolve", "note", "snooze", "transfer"]
        # 已建的单只有提出人、负责人、群负责人能撤（tickets.drop 里一样查）
        if identity.among(uid, [t.get("reporter_open_id") or "", t.get("assignee_open_id") or ""]) or \
                await people.is_manager(t["chat_id"], identity.local_id(uid, t["chat_id"])):
            acts.append("drop")
        return acts, {"mine": identity.same(t.get("assignee_open_id") or "", uid)}
    return [], {}


def _ids(v) -> list[int]:
    return [int(x) for x in v or [] if str(x).isdigit()]


async def _standards(t: dict, scope: list[str] | None = None) -> list[dict]:
    """详情里列的标准做法（整行）：勾过步骤的、卡片推荐过的、同设备或同件号在用的，最多 STANDARDS 份。
    停用了的只在这张单上勾过时还列着（能看到当时按什么做的、能取消勾）。勾步骤的接口也按它认哪几份能勾。"""
    tid = t["id"]
    if scope is None:
        scope = await people.knowledge_chats(t["chat_id"])
    ticked = [r["standard_id"] for r in await db.fetchall(
        "SELECT DISTINCT standard_id FROM ticket_steps WHERE ticket_id=? ORDER BY standard_id", (tid,))]
    ids = [*ticked, *_ids(db.json_dict(t.get("similar_ids")).get("s"))]
    if (t.get("equipment") or t.get("part")) and scope:  # 在用的标准做法不多（几百份），取出来按 same() 比写法
        for r in await db.fetchall(
                f"SELECT id, equipment, part FROM standards WHERE status='approved' AND chat_id IN ({todo._marks(scope)}) "
                "ORDER BY approved_at IS NULL, approved_at DESC, id DESC", scope):
            if (t.get("equipment") and same(t["equipment"], r["equipment"])) or \
                    (t.get("part") and same(t["part"], r["part"])):
                ids.append(r["id"])
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    got = {r["id"]: r for r in await db.fetchall(f"SELECT * FROM standards WHERE id IN ({todo._marks(ids)})", ids)}
    return [got[i] for i in ids if i in got and (got[i]["status"] == "approved" or i in ticked)][:STANDARDS]


async def _experiences(t: dict, scope: list[str], skip: set[int]) -> list[dict]:
    """相关经验：卡片推荐过的 → 同设备或同件号的 → 全文检索补；不要这张单自己的、标了过时的、skip 里的。"""
    rows: list[dict] = []
    card = _ids(db.json_dict(t.get("similar_ids")).get("e"))
    if card:
        got = {r["id"]: r for r in await db.fetchall(f"SELECT * FROM experiences WHERE id IN ({todo._marks(card)})", card)}
        rows += [got[i] for i in card if i in got]
    if scope:
        for col in ("equipment", "part"):  # 列名来自这个固定的元组
            if t.get(col):
                rows += await db.fetchall(
                    f"SELECT * FROM experiences WHERE {col}=? AND outdated_at=0 AND chat_id IN ({todo._marks(scope)}) "
                    "ORDER BY id DESC LIMIT 3", [t[col], *scope])
    q = " ".join(str(t.get(k) or "") for k in ("title", "equipment", "part", "process", "detail"))
    rows += await knowledge.search(q, 6, scope)
    out: dict[int, dict] = {}
    for e in rows:
        if e["id"] in out or e["id"] in skip or e.get("ticket_id") == t["id"] or e.get("outdated_at"):
            continue
        out[e["id"]] = e
    return list(out.values())[:EXPERIENCES]


@router.get("/api/tickets/{tid}")
async def detail(tid: int, request: Request) -> dict:
    user = await current(request)
    uid = user["uid"]
    t = await tickets.get(tid)
    level = await todo._access(uid, t) if t else ""
    if not level:
        raise HTTPException(404, "没有这张单，或者它不在你所在的群里")
    chat = t["chat_id"]
    chats = await todo._chat_names()
    acts, extra = await _actions(uid, t, level)
    item = await todo._ticket(t, chats, acts, **extra)
    bot = get_settings().bot_name

    async def who(x: str) -> str:
        return await people.name_of(x, chat) if x else ""

    info = [  # 空的不列
        ("提出", await who(t.get("reporter_open_id") or "")),
        ("协办", "、".join([await who(x) for x in tickets.collaborators_of(t)])),
        ("设备", t.get("equipment") or ""), ("件号", t.get("part") or ""), ("工序", t.get("process") or ""),
        ("类别", t.get("category") or ""), ("跟进", agents.name_of(t.get("agent") or "")),
        ("来源", SOURCES.get(t.get("source") or "", "")), ("建单", tu.fmt(t["created_at"])),
    ]

    scope = await people.knowledge_chats(chat)
    stds = await _standards(t, scope)
    ticks: dict[tuple[int, int], dict] = {}
    if stds:
        sids = [s["id"] for s in stds]
        for r in await db.fetchall(f"SELECT * FROM ticket_steps WHERE ticket_id=? AND standard_id IN ({todo._marks(sids)})",
                                   [tid, *sids]):
            ticks[(r["standard_id"], r["idx"])] = r
    can_tick = level == todo.FULL and t["status"] == "open"
    standards = []
    for s in stds:
        steps = []
        for i, text in enumerate(db.json_list(s.get("steps"))):
            tk = ticks.get((s["id"], i))
            steps.append({"text": str(text), "done": bool(tk), "by": await who(tk["done_by"]) if tk else "",
                          "at": tu.fmt(tk["done_at"]) if tk else ""})
        standards.append({"id": s["id"], "code": f"S-{s['id']}", "title": s["title"], "version": s.get("version") or 1,
                          "applies": s.get("applies") or "", "retired": s["status"] != "approved", "steps": steps,
                          "checks": [str(x) for x in db.json_list(s.get("checks"))],
                          "cautions": [str(x) for x in db.json_list(s.get("cautions"))],
                          "tick": can_tick and s["status"] == "approved"})

    merged = {i for s in stds for i in _ids(db.json_list(s.get("experience_ids")))}  # 已经并进上面标准做法里的
    experiences = [{"code": f"E-{e['id']}", "title": e["title"], "symptom": e.get("symptom") or "",
                    "cause": e.get("cause") or "", "action": e.get("action") or "", "equipment": e.get("equipment") or "",
                    "took": tu.duration(e.get("duration_seconds")), "ticket": f"#{e['ticket_id']}" if e.get("ticket_id") else "",
                    "date": tu.local(e["created_at"]).strftime("%Y-%m-%d")}
                   for e in await _experiences(t, scope, merged)]
    own = await db.fetchone("SELECT id, title FROM experiences WHERE ticket_id=? ORDER BY id DESC LIMIT 1", (tid,))
    rules = [{"code": f"D-{d['id']}", "text": d["content"], "why": d.get("reason") or ""}
             for d in await decisions.related(t, scope)]

    messages = []
    ids = db.json_list(t.get("source_message_ids"))[:MESSAGES]
    if ids and level == todo.FULL:  # 群里的原话只给能看这个群的人
        for m in await db.fetchall(f"SELECT sender_open_id, text, created_at FROM messages WHERE message_id IN "
                                   f"({todo._marks(ids)}) ORDER BY id", ids):
            messages.append({"who": await who(m["sender_open_id"] or "") or bot, "at": tu.fmt(m["created_at"]),
                             "text": (m["text"] or "")[:500]})

    names = await _names()
    events = []
    for e in reversed(await db.fetchall("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id DESC LIMIT ?",
                                        (tid, EVENTS))):
        if level != todo.FULL:  # 改单、加协办的依据优先写群里的原话：不在群里的人只看理由
            d = db.json_dict(e.get("detail"))
            if d.pop("quote", None) is not None:
                e = {**e, "detail": json.dumps(d, ensure_ascii=False)}
        events.append({"at": tu.fmt(e["created_at"]), "kind": e["kind"], "undone": bool(e["undone"]),
                       "who": bot if e["actor"] == "bot" else await tickets.actor_name(e["actor"], chat),
                       "text": await _describe(e, names, chats)})

    photos = [f"/m/api/photos/{p['id']}" for p in
              await db.fetchall("SELECT id FROM ticket_photos WHERE ticket_id=? ORDER BY id", (tid,))]
    return {"now": tu.local().strftime("%Y-%m-%dT%H:%M"),
            "ticket": {**item, "detail": t.get("detail") or "", "instructions": t.get("instructions") or "",
                       "cause": t.get("cause") or "", "info": [[k, v] for k, v in info if v],
                       "equipment_id": (await entities.exact("设备", t.get("equipment") or "") or {}).get("id")},
            "photos": photos, "standards": standards, "experiences": experiences, "rules": rules,
            "own": {"code": f"E-{own['id']}", "title": own["title"]} if own else None,
            "messages": messages, "events": events}


class StepAct(BaseModel):
    standard: int
    idx: int  # 第几步，从 0 数
    done: bool = True


@router.post("/api/tickets/{tid}/steps")
async def tick(tid: int, body: StepAct, request: Request) -> dict:
    user = await current(request)
    t = await todo._visible(user["uid"], tid)  # 能办这张单的人（FULL）才能勾
    if t["status"] != "open":
        return {"ok": False, "msg": f"这张单现在是「{cards.status_label(t)}」，步骤不用再勾了"}
    # 认这份标准做法：这张单上勾过它，或者它在这个群能看的范围里（不按详情里列的前几份核对：
    # 建单后找参考跑完，列出来的那几份可能换了，页面上还是旧的）
    s = await db.fetchone("SELECT * FROM standards WHERE id=?", (body.standard,))
    if s and not await db.fetchone("SELECT 1 FROM ticket_steps WHERE ticket_id=? AND standard_id=?", (tid, s["id"])) and \
            not (s["status"] == "approved" and s["chat_id"] in await people.knowledge_chats(t["chat_id"])):
        s = None
    steps = db.json_list(s.get("steps")) if s else []
    if not s or not 0 <= body.idx < len(steps):
        raise HTTPException(404, "这张单上没有这一步")
    if body.done and s["status"] != "approved":
        return {"ok": False, "msg": "这份标准做法已经停用了"}
    actor = identity.local_id(user["uid"], t["chat_id"])
    if body.done:
        changed = await db.insert_ignore(
            "INSERT OR IGNORE INTO ticket_steps(ticket_id, standard_id, idx, done_by, done_at) VALUES(?,?,?,?,?)",
            (tid, s["id"], body.idx, actor, tu.now()))
    else:
        changed = await db.update("DELETE FROM ticket_steps WHERE ticket_id=? AND standard_id=? AND idx=?",
                                  (tid, s["id"], body.idx))
    if changed:  # 两个人同时勾同一步：只记一次
        await tickets.log_event(tid, actor, "step", {"standard": s["id"], "version": s.get("version") or 1,
                                                     "idx": body.idx, "text": str(steps[body.idx])[:80], "done": body.done})
    return {"ok": True, "msg": "已勾上" if body.done else "已取消"}


@router.get("/api/photos/{pid}")
async def photo(pid: int, request: Request) -> Response:
    user = await current(request)
    p = await db.fetchone("SELECT ticket_id, mime, data FROM ticket_photos WHERE id=?", (pid,))
    t = await tickets.get(p["ticket_id"]) if p else None
    if not t or not await todo._access(user["uid"], t):
        raise HTTPException(404, "没有这张照片")
    # 缓存时间短：几个人共用一台手机时，会话过期、退了群以后浏览器里不再留着照片
    return Response(base64.b64decode(p["data"]), media_type=p["mime"],
                    headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})
