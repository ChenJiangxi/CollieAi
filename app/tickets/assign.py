"""工单上的人：把负责人拉进群（不在这个平台的私信转告）、协办人、请假代理、归属的岗位助手。"""

import json
import logging

from .. import agents, channels, db, delegations, identity, learning, people, reach, warroom
from .. import timeutil as tu
from ..config import get_settings
from .core import (ACTIVE, SYSTEM_ACTORS, say, actor_name, at_collaborators, collaborators_of, get, local, log_event,
                   refresh)

log = logging.getLogger(__package__)


async def bring_in(t: dict, open_id: str, what: str = "负责人", actor: str = "bot") -> tuple[str, bool]:
    """派给的人不在工单所在的群里（原群；拉了抢修群的，抢修群也算）就拉进来，拉不进来就私信告诉本人。
    what 是这个人在单上的身份：负责人或协办人。
    返回（写在卡片或通知里的一句话, 是不是都进群了）；本来都在群里返回 ("", True)。"""
    if not open_id or open_id in SYSTEM_ACTORS:
        return "", True
    _, here = await warroom.target(t)  # 卡片和通知发在哪个群，哪个群就叫「本群」
    chats = [t["chat_id"]] + ([t["war_room"]] if t.get("war_room") else [])
    results = []
    for c in chats:
        if reach.remote(c, open_id):  # 他在这个平台上没有账号：拉不了群，私信到他常用的平台（下面统一发）
            results.append({"chat_id": c, "name": await people.chat_name(c), "result": "remote", "why": ""})
            continue
        res, why = await people.pull_in(c, open_id)
        if res != "in":
            results.append({"chat_id": c, "name": await people.chat_name(c), "result": res, "why": why})
    if not results:
        return "", True

    def where(r: dict) -> str:
        return "本群" if r["chat_id"] == here else f"「{r['name'] or '原群'}」"

    who = await people.name_of(open_id, t["chat_id"])
    parts = []
    pulled = [where(r) for r in results if r["result"] == "pulled"]
    if pulled:
        parts.append(f"{who} 原来不在群里，已同步拉入{'和'.join(pulled)}")
    far = [r for r in results if r["result"] == "remote"]
    sent = ""
    if far:
        label = channels.label_of(far[0]["chat_id"])
        sent = await reach.send_ticket(t, open_id, what)
        parts.append(f"{who} 不在{label}上，工单已私信发到{sent}，群里 @ 的消息也会转告" if sent
                     else f"{who} 不在{label}上，私信也没发出去，请在{label}上找人跟或换人")
    stuck = [r for r in results if r["result"] not in ("pulled", "remote")]
    for r in stuck:
        head = f"已申请拉 {who} 进{where(r)}" if r["result"] == "pending" else f"{who} 不在{where(r)}，没能拉进来"
        parts.append(f"{head}（{r['why']}）")
    dm = await _dm_stuck(t, open_id, what, stuck) if stuck else False
    if stuck:
        parts.append("已私信通知本人" if dm else "私信也没发出去，请群主拉人进群")
    await log_event(t["id"], actor, "pull_in", {"open_id": open_id, "as": what, "chats": results, "dm": dm,
                                                **({"remote": sent or "failed"} if far else {})})
    return "；".join(parts), not stuck and (not far or bool(sent))


async def _dm_stuck(t: dict, open_id: str, what: str, stuck: list[dict]) -> bool:
    """拉不进群：私信告诉本人这张单交给他了、在哪个群、该找谁拉。"""
    groups = "、".join(f"「{r['name'] or '工单群'}」" for r in stuck)
    owner = ""
    row = await db.fetchone("SELECT owner_open_id FROM chats WHERE chat_id=?", (stuck[0]["chat_id"],))
    if row and row.get("owner_open_id"):
        owner = await people.name_of(row["owner_open_id"], stuck[0]["chat_id"])
    role = {"负责人": "负责", "代理人": "代理（原来的人请假）"}.get(what, "一起协办")
    text = (f"#{t['id']}「{t['title']}」现在由你{role}，截止 {tu.fmt(t.get('due_at'))}。" +
            (f"情况：{t['detail'][:120].rstrip('。.；; ')}。" if t.get("detail") else "") +
            f"这张单在群{groups}里跟进，我没能拉你进群（{stuck[0]['why']}），"
            f"请找{'群主 ' + owner if owner else '群主'}拉你进去。进群前想了解这张单，可以直接私聊问我。")
    try:
        await channels.send_text_to_user(open_id, text)
        return True
    except channels.ChannelError as e:
        log.warning("私信 %s 说明 #%s 失败：%s", open_id, t["id"], e)
        return False


def _collab_clause(t: dict) -> str:
    """「交给你了，@赵磊 协办」里的后半句；没有协办人是空串。"""
    ats = at_collaborators(t)
    return f"，{ats} 协办" if ats else ""


async def _proxy_clause(t: dict, ids: list[str], actor: str, what: str = "负责人") -> str:
    """派给的人里有请假的：「（孙浩请假到 12-19，@李明 代理）」，代理人不在群里会拉进来；都没请假是空串。"""
    parts = [x for x in [await delegations.on_assign(t, oid, what, actor) for oid in ids if oid] if x]
    return f"（{'；'.join(parts)}）" if parts else ""


async def _bring_team(t: dict, actor: str) -> str:
    """负责人和协办人不在群里的拉进来（拉不进私信），返回合在一起的说明，都在群里返回空串。"""
    parts = []
    if t.get("assignee_open_id"):
        text, _ = await bring_in(t, t["assignee_open_id"], actor=actor)
        if text:
            parts.append(text)
    for oid in collaborators_of(t):
        text, _ = await bring_in(t, oid, what="协办人", actor=actor)
        if text:
            parts.append(text)
    return "；".join(parts)


async def set_collaborators(tid: int, add: list[str] | None = None, remove: list[str] | None = None,
                            actor: str = "bot", quote: str = "", notify: bool = True) -> tuple[bool, str]:
    """加、去协办人。协办人能记进展、能点「处理完了」，到期提醒和负责人一起 @，责任仍在负责人。
    真人操作：负责人、提出人、现有协办人、群负责人能改别人；谁都能只加、去自己（「我来配合」「我不跟了」）。
    群聊自动识别（actor=bot）不查权限，加错了可以说一声或 @Collie 去掉。
    处理中的单加的人不在群里就拉进来；待确认的单等确认时再拉、再通知。返回（是否改了, 一句说明）。"""
    t = await get(tid)
    if not t or t["status"] not in ACTIVE:
        return False, "这张单已经结束，不能改协办人"
    owner = t.get("assignee_open_id") or ""
    current = collaborators_of(t)
    raw = json.loads(t.get("collaborators") or "[]")
    want_add = [local(t["chat_id"], x) for x in dict.fromkeys(add or []) if x and x not in SYSTEM_ACTORS]
    # 去掉的按人找：说的是他钉钉账号，单上记的是飞书账号，也算
    want_remove = [next((c for c in current if identity.same(c, x)), x) for x in dict.fromkeys(remove or []) if x]
    if actor not in SYSTEM_ACTORS and not all(identity.same(x, actor) for x in want_add + want_remove) \
            and not identity.among(actor, [owner, t.get("reporter_open_id") or "", *current]) \
            and not await people.is_manager(t["chat_id"], actor):
        return False, "负责人、提出人、协办人或群负责人才能改别人的协办；自己要一起处理直接说「我来配合」"
    skipped = []
    for x in want_add:
        if identity.same(x, owner):
            skipped.append(f"{await people.name_of(x, t['chat_id'])} 是负责人")
        elif identity.among(x, current):
            skipped.append(f"{await people.name_of(x, t['chat_id'])} 已经在协办")
    added = [x for x in want_add if not identity.same(x, owner) and not identity.among(x, current)]
    removed = [x for x in want_remove if x in current]
    if not added and not removed:
        return False, "；".join(skipped) or "协办人没有变化"
    new = [x for x in raw if x not in removed and x not in added] + added
    await db.execute("UPDATE tickets SET collaborators=?, updated_at=? WHERE id=?", (json.dumps(new), tu.now(), tid))
    t = await get(tid)
    detail: dict = {"add": added, "remove": removed, "quote": quote}
    pulls = []
    if t["status"] != "draft":  # 待确认的单等确认时再拉
        for oid in added:
            text, _ = await bring_in(t, oid, what="协办人", actor=actor)
            if text:
                pulls.append(text)
    if pulls:
        detail["pulled"] = "；".join(pulls)
    await log_event(tid, actor, "collab", detail)
    await refresh(t)
    if notify and added and t["status"] != "draft":
        lead = f"负责人 {await people.name_of(owner, t['chat_id'])}，" if owner else "还没定负责人，"
        proxy = await _proxy_clause(t, added, actor, "协办人")  # 加的协办人在请假：同时 @ 代理人
        await say(t, " ".join(channels.at(x) for x in added) + f" #{tid}「{t['title']}」请你一起协办（{lead}"
                      f"截止 {tu.fmt(t.get('due_at'))}）{proxy}。有进展直接在群里说，处理完也可以点「处理完了」。" +
                   (f"{'；'.join(pulls)}。" if pulls else ""))
    out = []
    if added:
        out.append("已加协办人 " + "、".join([await people.name_of(x, t["chat_id"]) for x in added]))
    if removed:
        out.append("已去掉协办人 " + "、".join([await people.name_of(x, t["chat_id"]) for x in removed]))
    if pulls:
        out += pulls
    if skipped:
        out += skipped
    return True, "；".join(out)


async def _domain_tip(t: dict, key: str) -> str:
    """接手的助手整理过的、同设备或同件号的在用标准做法，提一句。没有返回空串。"""
    from ..expertise import same
    if not (t.get("equipment") or t.get("part")):
        return ""
    q = " ".join(str(t.get(k) or "") for k in ("title", "equipment", "part"))
    for x in await learning.search_standards(q, await people.knowledge_chats(t["chat_id"]), 5):
        if x.get("agent") == key and ((t.get("equipment") and same(t["equipment"], x["equipment"]))
                                      or (t.get("part") and same(t["part"], x["part"]))):
            return f"我这边整理过标准做法 S-{x['id']}「{x['title']}」，可以先照着看。"
    return ""


async def _agent_takeover(t: dict, old: str, reason: str, manual: bool = False) -> None:
    """这张单换了跟进的助手：新助手在单下说一句接手（交回 Collie 时由 Collie 说）。
    reason：类别改了是「类别改成了「质量」」，点名交过来的是「陈静」（谁交的）。"""
    new = t.get("agent") or ""
    bot = get_settings().bot_name
    before = agents.name_of(old) or bot
    head = f"#{t['id']}「{t['title']}」"
    if new:
        lead = f"{reason}交给我跟进" if manual else f"{reason}，接下来由我跟进"
        text = f"{head}{lead}（之前是{before}）。{await _domain_tip(t, new)}"
    else:
        lead = f"{reason}让 {bot} 自己跟" if manual else f"{reason}，不归哪个岗位助手，之后由 {bot} 跟进"
        text = f"{head}{lead}（之前是{before}）。"
    await say(t, text)
    if new:  # 助手每天小结里说「接手了 #12」；第 24 项统计也读它
        from .. import patrol
        title = t["title"] if len(t["title"]) <= 12 else t["title"][:11] + "…"
        await patrol.record(new, t["chat_id"], "handoff", f"#{t['id']}", t["id"], f"#{t['id']}「{title}」")


async def set_agent(tid: int, key: str, actor: str) -> tuple[bool, str]:
    """点名这张单由哪个岗位助手跟（「#12 交给设备助手跟」）；key 为空交回 Collie 自己跟。
    之后再改类别，仍按新类别重算归属。"""
    t = await get(tid)
    if not t or t["status"] not in ACTIVE:
        return False, "这张单已经结束了"
    if key and not ((a := agents.get(key)) and a["enabled"]):
        return False, "没有这个在用的岗位助手"
    old = t.get("agent") or ""
    name = agents.name_of(key) or get_settings().bot_name
    if key == old:
        return True, f"#{tid} 本来就是{name}在跟"
    await db.execute("UPDATE tickets SET agent=?, updated_at=? WHERE id=?", (key, tu.now(), tid))
    await log_event(tid, actor, "agent", {"from": old, "to": key, "why": "ask"})
    t = await get(tid)
    await refresh(t)
    if t["status"] != "draft":
        await _agent_takeover(t, old, await actor_name(actor, t["chat_id"]), manual=True)
    return True, f"#{tid} 改由{name}跟进"
