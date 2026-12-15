"""会签：按群设置 signoff_rules，命中的单处理完后不走普通验收，由规则里的每个角色各签一次字，全部签完才结案；
任一人「不同意」就退回处理中，这一轮的签字作废，处理好再点「处理完了」重新会签。

群设置 signoff_rules：[{"category": "质量", "priority": "高", "roles": ["质量", "班长"]}]
- category、priority 不写表示不限；priority 也可以写成列表 ["高", "中"]；
- roles 是角色名（roles.py，本群没设就用全厂的），另外「提出人」表示这张单的提出人；
- 一张单命中几条规则，要签的角色合在一起（按出现顺序去重）。
tickets.signoff 存本轮会签：[{"role", "who"（开始会签时谁担任这个角色，卡片上显示）, "status" pending|signed,
"by", "at", "comment"}]，空串表示不用会签。能不能签按签字时的角色现查：后来换了质量的人，新的人能签。
某个角色本群和全厂都没人担任时，由群负责人（有管理权限的人）代签。
留痕：开始会签记 ticket_events kind=signoff，签字、不同意记 kind=sign（detail.ok 为 true / false）。
代理（delegations.py）：签字的人请假时，@ 改找代理人，代理人在代理期内能替他签；步骤里的 proxy 记开始会签时谁在代理（卡片显示用）。"""

import json
import logging
import re

from . import cards, db, delegations, feishu, identity, people, roles
from . import timeutil as tu

log = logging.getLogger(__name__)

REPORTER = "提出人"  # 规则里写「提出人」：这张单的提出人签
PRIORITIES = ("高", "中", "低")
MAX_RULES = 20
MAX_ROLES = 6
CATEGORY_LEN = 12

steps_of = cards.signoff_steps
pending = cards.signoff_pending  # 还没签的角色（单子在待验收时才有）


def clean_rules(value) -> tuple[list[dict] | None, str]:
    """校验、规范会签规则（@Collie 和看板共用）。返回（规则, 错误说明），不合格时规则是 None。"""
    if value in (None, ""):
        return [], ""
    if not isinstance(value, list):
        return None, "会签规则要写成列表"
    if len(value) > MAX_RULES:
        return None, f"会签规则最多 {MAX_RULES} 条"
    out: list[dict] = []
    for i, r in enumerate(value, 1):
        if not isinstance(r, dict):
            return None, f"第 {i} 条会签规则格式不对"
        cat = re.sub(r"\s+", "", str(r.get("category") or "")).strip("「」\"'")
        if len(cat) > CATEGORY_LEN:
            return None, f"第 {i} 条会签规则的类别太长"
        pri = r.get("priority") or []
        pri = [pri] if isinstance(pri, str) else list(pri) if isinstance(pri, list) else []
        pri = [p for p in dict.fromkeys(str(x).strip() for x in pri) if p and p != "不限"]
        if any(p not in PRIORITIES for p in pri):
            return None, f"第 {i} 条会签规则的级别只能是 高、中、低"
        names = r.get("roles") or []
        if isinstance(names, str):
            names = re.split(r"[、，,\s]+", names)
        rs = [x for x in dict.fromkeys(roles.clean(n) for n in names if isinstance(n, str)) if x]
        if not rs:
            return None, f"第 {i} 条会签规则没写要哪些角色签字"
        if len(rs) > MAX_ROLES:
            return None, f"第 {i} 条会签规则的角色最多 {MAX_ROLES} 个"
        rule: dict = {}
        if cat:
            rule["category"] = cat
        if pri and len(pri) < len(PRIORITIES):
            rule["priority"] = pri[0] if len(pri) == 1 else [p for p in PRIORITIES if p in pri]
        rule["roles"] = rs
        if rule not in out:
            out.append(rule)
    return out, ""


def rules_of(chat: dict | None) -> list[dict]:
    rules, _ = clean_rules(people.settings_of(chat).get("signoff_rules"))
    return rules or []


def describe_rule(r: dict) -> str:
    """「质量类、高优先级：质量、班长签字」。"""
    pri = r.get("priority")
    pri = "、".join(pri) if isinstance(pri, list) else pri or ""
    scope = "、".join(x for x in (f"{r['category']}类" if r.get("category") else "", f"{pri}优先级" if pri else "") if x)
    return f"{scope or '所有单'}：{'、'.join(r['roles'])}签字"


def _hits(rule: dict, t: dict) -> bool:
    if rule.get("category") and rule["category"] != (t.get("category") or ""):
        return False
    pri = rule.get("priority")
    if pri and (t.get("priority") or "中") not in ([pri] if isinstance(pri, str) else pri):
        return False
    return True


async def _scopes(t: dict) -> list[dict]:
    """按哪些类别、级别对会签规则：现在的，加上确认以后被没有管理权限的人改掉的旧值——
    免得先把级别改低（或换个类别）再点处理完躲掉会签。群负责人、管理员（及其代理人）、多维表改的算数，是正常更正；
    待确认时改的不算（单子还在定）。群聊识别改的按说这话的人算（事件 detail.by）。"""
    out = [t]
    since = t.get("confirmed_at") or 0
    for ev in await db.fetchall("SELECT actor, detail, created_at FROM ticket_events "
                                "WHERE ticket_id=? AND kind='update' AND undone=0 ORDER BY id", (t["id"],)):
        if ev["created_at"] < since:
            continue
        try:
            d = json.loads(ev["detail"] or "{}")
        except ValueError:
            continue
        old = {k: v for k, v in (d.get("before") or {}).items() if k in ("category", "priority")}
        if not old:
            continue
        who = str(d.get("by") or ev["actor"] or "")
        if who == "bitable" or await people.is_manager(t["chat_id"], who) or \
                any([await people.is_manager(t["chat_id"], p) for p in await delegations.principals(who, t["chat_id"])]):
            continue
        out.append({**t, **old})
    return out


async def roles_for(t: dict) -> list[str]:
    """这张单处理完要哪些角色签字；不用会签是空列表。"""
    chat = await db.fetchone("SELECT settings FROM chats WHERE chat_id=?", (t["chat_id"],))
    rules = rules_of(chat)
    out: list[str] = []
    for s in await _scopes(t) if rules else []:
        for r in rules:
            if _hits(r, s):
                out += [x for x in r["roles"] if x not in out]
    return out


async def who_for(t: dict, role: str) -> list[str]:
    """现在担任这个角色、能签这一项的人（本群没设就是全厂的；「提出人」是这张单的提出人）。"""
    if role == REPORTER:
        return [t["reporter_open_id"]] if t.get("reporter_open_id") else []
    return await roles.holders(t["chat_id"], role)


async def _can_sign(t: dict, actor: str, role: str) -> bool:
    if not actor or actor in ("bot", "bitable"):
        return False
    who = await who_for(t, role)
    if identity.among(actor, who):  # 按人比：他在别的平台的账号担任这个角色也算
        return True
    if who:  # 担任这个角色的人请假了：代理人替他签
        return await delegations.acts_for(actor, who, t["chat_id"])
    if await people.is_manager(t["chat_id"], actor):  # 没人担任这个角色：群负责人代签（群负责人请假，他的代理人也行）
        return True
    return any([await people.is_manager(t["chat_id"], p) for p in await delegations.principals(actor, t["chat_id"])])


async def _rounds(tid: int) -> int:
    row = await db.fetchone("SELECT COUNT(*) AS n FROM ticket_events WHERE ticket_id=? AND kind='signoff'", (tid,))
    return (row or {}).get("n") or 0


async def _ats(t: dict, ids: list[str]) -> str:
    """@ 要签字的人；请假的改 @ 代理人（「@李明（代 王强）」）。"""
    return await delegations.mentions(ids, t["chat_id"])


async def start(t: dict, actor: str) -> bool:
    """单子刚标成处理完（tickets.resolve 里调用）：命中会签规则就开始会签，通知要签字的人，返回 True；
    不用会签返回 False，调用方照普通验收走。"""
    from . import tickets

    names = await roles_for(t)
    if not names:
        return False
    steps = []
    for r in names:
        who = await who_for(t, r)
        step = {"role": r, "who": who, "status": "pending", "by": "", "at": 0, "comment": ""}
        proxy = await delegations.cover(who, t["chat_id"])
        if proxy:
            step["proxy"] = proxy  # 开始会签时谁在请假、谁代理（卡片上标）
        steps.append(step)
    await db.execute("UPDATE tickets SET signoff=?, updated_at=? WHERE id=?",
                     (json.dumps(steps, ensure_ascii=False), tu.now(), t["id"]))
    await tickets.log_event(t["id"], actor, "signoff",
                            {"roles": names, "who": {s["role"]: s["who"] for s in steps}, "round": await _rounds(t["id"]) + 1})
    t = await tickets.get(t["id"])
    await tickets.refresh(t)
    lines = []
    for s in steps:
        lines.append(f"{s['role']} {await _ats(t, s['who'])}" if s["who"] else f"{s['role']}（本群没设，请群负责人代签）")
    ask_result = "" if t.get("result") else "\n处理人顺手在这条下面说一句怎么处理的、原因是什么，我记进经验库。"
    await tickets._say(t, f"#{t['id']}「{t['title']}」说已处理完" + (f"：{t['result']}" if t.get("result") else "") +
                       f"。按本群会签规则，要 {'、'.join(names)} 都签字才结案：{'；'.join(lines)}。"
                       "请在单子上点「签字」，有问题点「不同意」并在群里说明原因。" + ask_result)
    return True


async def sign(tid: int, actor: str, role: str = "", comment: str = "") -> tuple[bool, str]:
    """签字。没指定角色时，签掉这个人能签的所有待签角色（同一个人担任两个角色，一次签完）。
    最后一个签完就结案。"""
    from . import tickets

    t = await tickets.get(tid)
    if not t or not pending(t):
        return False, "这张单不在待会签"
    steps = steps_of(t)
    mine = [s for s in steps if s.get("status") != "signed" and (not role or s["role"] == role)
            and await _can_sign(t, actor, s["role"])]
    if not mine:
        if role and any(s["role"] == role and s.get("status") == "signed" for s in steps):
            return False, f"{role}已经签过了"
        left = "、".join(pending(t))
        return False, f"这张单等 {left} 签字，你不是{'这个角色' if role else '其中的角色'}"
    now = tu.now()
    for s in mine:
        s.update(status="signed", by=actor, at=now, comment=comment[:200])
    done_roles = [s["role"] for s in mine]
    n = await db.update("UPDATE tickets SET signoff=?, updated_at=? WHERE id=? AND status='resolved' AND signoff=?",
                        (json.dumps(steps, ensure_ascii=False), now, tid, t["signoff"]))
    if not n:  # 两个人同时点：以先到的为准，后到的再点一次
        return False, "单子刚被别人改过，请再点一次"
    await tickets.log_event(tid, actor, "sign", {"roles": done_roles, "ok": True, "comment": comment[:200]})
    name = await people.name_of(actor, t["chat_id"])
    t = await tickets.get(tid)
    left = [s for s in steps if s.get("status") != "signed"]
    if not left:
        summary = "、".join([f"{s['role']} {await people.name_of(s['by'], t['chat_id'])}" for s in steps])
        await tickets._close(t, actor)
        await tickets._say(t, f"#{tid}「{t['title']}」会签完成（{summary}），已结案。")
        return True, f"已签字（{'、'.join(done_roles)}），会签完成，已结案"
    await tickets.refresh(t)
    waiting = []
    for s in left:
        who = await who_for(t, s["role"])
        waiting.append(f"{s['role']} {await _ats(t, who)}" if who else f"{s['role']}（请群负责人代签）")
    await tickets._say(t, f"{name} 已签字（{'、'.join(done_roles)}）" + (f"：{comment[:60]}" if comment else "") +
                       f"。#{tid} 还差 {'；'.join(waiting)}。")
    return True, f"已签字（{'、'.join(done_roles)}），还差 {'、'.join(s['role'] for s in left)}"


async def refuse(tid: int, actor: str, reason: str = "") -> tuple[bool, str]:
    """不同意：会签里的任何一个角色（签过的也算）都能点。单子退回处理中，这一轮签字作废。"""
    from . import tickets

    t = await tickets.get(tid)
    if not t or not pending(t):
        return False, "这张单不在待会签"
    steps = steps_of(t)
    mine = [s["role"] for s in steps if await _can_sign(t, actor, s["role"])]
    if not mine:
        return False, f"只有会签的人（{'、'.join(s['role'] for s in steps)}）能点不同意；有意见在群里说，或者找他们"
    n = await db.update("UPDATE tickets SET status='open', resolved_at=NULL, remind_state=0, signoff='', updated_at=? "
                        "WHERE id=? AND status='resolved' AND signoff=?", (tu.now(), tid, t["signoff"]))
    if not n:
        return False, "单子刚被别人改过，请再点一次"
    await tickets.log_event(tid, actor, "sign", {"roles": mine, "ok": False, "comment": reason[:200],
                                                "signed": [s["role"] for s in steps if s.get("status") == "signed"]})
    name = await people.name_of(actor, t["chat_id"])
    await tickets.add_note(tid, f"{name}（{'、'.join(mine)}）会签不同意" + (f"：{reason}" if reason else ""), actor)
    t = await tickets.get(tid)
    who = await _ats(t, [x for x in [t.get("assignee_open_id") or ""] + tickets.collaborators_of(t) if x])
    await tickets._say(t, (f"{who} " if who else "") + f"#{tid}「{t['title']}」会签没通过：{name}（{'、'.join(mine)}）不同意" +
                       (f"：{reason}" if reason else "，原因请在群里补一句") +
                       "。已退回处理中，处理好再点「处理完了」，会重新会签。")
    return True, "已退回处理中"


async def waiting_on(t: dict, route_proxy: bool = True) -> dict[str, list[str]]:
    """待会签的单在等谁：open_id -> [角色]。没人担任的角色算在群负责人头上（早间私信、提醒用）。
    请假的人算到代理人头上；route_proxy=False 时不换（交接时列「等他会签的」用）。"""
    out: dict[str, list[str]] = {}
    for role in pending(t):
        who = await who_for(t, role) or await roles.holders(t["chat_id"], "负责人")
        if not who:
            chat = await db.fetchone("SELECT owner_open_id FROM chats WHERE chat_id=?", (t["chat_id"],))
            who = [chat["owner_open_id"]] if chat and chat.get("owner_open_id") else []
        if route_proxy:
            who = await delegations.route(who, t["chat_id"])
        for oid in who:
            out.setdefault(oid, []).append(role)
    return out


async def remind_text(t: dict) -> str:
    """处理完很久还没签完：提醒没签的人的一句话。"""
    waiting = []
    for role in pending(t):
        who = await who_for(t, role)
        waiting.append(f"{role} {await _ats(t, who)}" if who else f"{role}（本群没设，请群负责人代签）")
    return (f"#{t['id']}「{t['title']}」处理完 {tu.duration(tu.now() - (t['resolved_at'] or tu.now()))}了，"
            f"会签还差 {'；'.join(waiting)}。没问题就在单子上点「签字」，有问题点「不同意」。")


def model_hint(t: dict) -> str:
    """给识别和问答看的状态补充：「待会签：还差 质量、班长」。"""
    left = pending(t)
    return f"待会签：还差 {'、'.join(left)}" if left else ""
