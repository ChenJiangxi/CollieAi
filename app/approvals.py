"""审批：报废、停线、放行、采购、延期这类要按角色逐级点头的事。

群设置 approval_chains：{"报废": ["质量", "主管"], "停线": ["班长", "主管"], "延期": ["负责人"], "放行": ["质量"],
"采购": ["主管", "厂长"]}（群里没改过就用这份默认，见 people.DEFAULT_SETTINGS）。
- 每一级是一个角色，按 roles.holders 找人（本群没设就用全厂的）；「提出人」指关联工单的提出人。
  某一级的角色本群和全厂都没人担任时，由有管理权限的人（群主、负责人、主管、厂长、管理员）代批。
- 没配的类型按「其他」那条链走，「其他」也没配就由群角色「负责人」批（没人担任时同上，群主或主管代批）。
- 发起人自己就能批的那一级直接算通过（意见写「发起人本人」），不用自己批自己。

三种来路：群聊识别的 request_approval（「申请报废这 20 件」）、@Collie（request_approval 工具）、
工单截止往后推超过 APPROVAL_SNOOZE_HOURS 小时（群里说、@Collie 改、卡片上点延后都算，本群审批链里有「延期」时）：
这种先不改截止，审批通过后才改，驳回就保持原截止。

逐级：当前这一级发一张审批卡（输入框写一句意见，「同意」「驳回」），文字 @ 这一级的人；同意了进下一级，
下一级的卡回在上一张下面，上一张改成「已转下一级」。全部通过：关联工单记一笔（延期就改截止），@ 发起人；
任一级驳回就结束，@ 发起人说明谁驳回、意见。发起人或群负责人可以撤回。
表 approvals：steps 是有序列表 [{"role", "who"（轮到这一级时担任的人，卡片显示用）, "status" pending|approved|rejected,
"by", "at", "comment", "since"（轮到这一级的时刻）, "reminded"}]；status pending|approved|rejected|cancelled；
payload 存延期的新旧截止。关联工单的每一步记 ticket_events kind=approval。
代理（delegations.py）：某一级的审批人请假时，@ 改找代理人（steps 里 proxy 记 代理人 -> [请假的人]，卡片标「代 某某」），
代理人在代理期内能替他批；代理人自己发起的审批不能替别人批，这时还是找请假的本人。
"""

import json
import logging
import re

from . import cards, channels, db, delegations, identity, people, roles
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

DEFAULT_CHAINS = {"报废": ["质量", "主管"], "停线": ["班长", "主管"], "延期": ["负责人"], "放行": ["质量"],
                  "采购": ["主管", "厂长"]}
OTHER = "其他"
FALLBACK = ["负责人"]
EXTEND = "延期"
REPORTER = "提出人"
MAX_KINDS = 12
MAX_STEPS = 5
KIND_LEN = 8
REMIND_AFTER = 4 * 3600  # 一级审批放了多久没人批，提醒一次
STATUS = {"pending": "审批中", "approved": "已通过", "rejected": "已驳回", "cancelled": "已撤回"}


def code(aid: int) -> str:
    return f"A-{aid}"


def clean_chains(value) -> tuple[dict | None, str]:
    """校验、规范审批链（@Collie 和看板共用）。返回（审批链, 错误说明），不合格时审批链是 None。
    {类型: [角色, ...]}；某个类型给空列表表示去掉这个类型。"""
    if value in (None, ""):
        return {}, ""
    if not isinstance(value, dict):
        return None, "审批链要写成「类型: [角色, …]」"
    out: dict[str, list[str]] = {}
    for k, v in value.items():
        kind = normalize_kind(str(k))
        if not kind or len(kind) > KIND_LEN:
            return None, f"审批类型「{k}」要 1–{KIND_LEN} 个字"
        if isinstance(v, str):
            v = re.split(r"[、，,\s→>]+", v)
        if not isinstance(v, list):
            return None, f"「{kind}」的审批角色要写成列表"
        rs = [x for x in dict.fromkeys(roles.clean(n) for n in v if isinstance(n, str)) if x]
        if not rs:
            continue
        if len(rs) > MAX_STEPS:
            return None, f"「{kind}」最多 {MAX_STEPS} 级"
        out[kind] = rs
    if len(out) > MAX_KINDS:
        return None, f"审批类型最多 {MAX_KINDS} 个"
    return out, ""


def normalize_kind(kind: str) -> str:
    """「申请报废」→「报废」，「延后」「推迟」→「延期」。"""
    k = re.sub(r"\s+", "", str(kind or "")).strip("「」\"'")
    k = re.sub(r"^(申请|要求|请求)", "", k)
    k = re.sub(r"(申请|审批)$", "", k)
    if k in ("延后", "推迟", "延迟", "改期", "延长"):
        return EXTEND
    return k


def chains_of(chat: dict | None) -> dict[str, list[str]]:
    chains, _ = clean_chains(people.settings_of(chat).get("approval_chains"))
    return chains if chains is not None else dict(DEFAULT_CHAINS)


async def _chat(chat_id: str) -> dict | None:
    return await db.fetchone("SELECT * FROM chats WHERE chat_id=?", (chat_id,))


async def chain_for(chat_id: str, kind: str) -> tuple[str, list[str]]:
    """（实际用的类型名, 各级角色）。类型名对不上时，包含配置里某个类型名的也算（「报废冲压件」→「报废」）。"""
    chains = chains_of(await _chat(chat_id))
    kind = normalize_kind(kind) or OTHER
    if kind in chains:
        return kind, chains[kind]
    for k in sorted(chains, key=len, reverse=True):
        if k != OTHER and k in kind:
            return k, chains[k]
    return kind, chains.get(OTHER) or list(FALLBACK)


def describe_chains(chains: dict[str, list[str]]) -> list[str]:
    """[「报废：质量 → 主管」, …]"""
    return [f"{k}：{' → '.join(v)}" for k, v in chains.items()]


def steps_of(a: dict) -> list[dict]:
    try:
        steps = json.loads(a.get("steps") or "[]")
    except ValueError:
        return []
    return [s for s in steps if isinstance(s, dict) and s.get("role")] if isinstance(steps, list) else []


def current(a: dict) -> tuple[int, dict | None]:
    """（第几级, 这一级）；不在审批中返回 (-1, None)。"""
    if a.get("status") != "pending":
        return -1, None
    for i, s in enumerate(steps_of(a)):
        if s.get("status") == "pending":
            return i, s
    return -1, None


def payload_of(a: dict) -> dict:
    try:
        p = json.loads(a.get("payload") or "{}")
    except ValueError:
        return {}
    return p if isinstance(p, dict) else {}


async def get(aid: int) -> dict | None:
    return await db.fetchone("SELECT * FROM approvals WHERE id=?", (aid,))


async def _ticket(a: dict) -> dict | None:
    if not a.get("ticket_id"):
        return None
    from . import tickets
    return await tickets.get(a["ticket_id"])


async def who_for(chat_id: str, role: str, t: dict | None = None) -> list[str]:
    """现在担任这个角色、能批这一级的人（本群没设就是全厂的；「提出人」是关联工单的提出人）。"""
    if role == REPORTER:
        return [t["reporter_open_id"]] if t and t.get("reporter_open_id") else []
    return await roles.holders(chat_id, role)


async def can_approve(a: dict, actor: str, role: str, t: dict | None = None) -> bool:
    """担任这一级角色的人；没人担任时群主、负责人、主管代批。请假的人由代理人替批，但发起人不能借代理批自己的申请。"""
    if not actor or actor in ("bot", "bitable"):
        return False
    who = await who_for(a["chat_id"], role, t)
    if identity.among(actor, who):  # 按人比：他在别的平台的账号担任这一级也算
        return True
    by_proxy = not identity.same(actor, a.get("requester") or "")
    if who:
        return by_proxy and await delegations.acts_for(actor, who, a["chat_id"])
    if await people.is_manager(a["chat_id"], actor):  # 没人担任这一级：群主、负责人、主管代批
        return True
    return by_proxy and any([await people.is_manager(a["chat_id"], p)
                             for p in await delegations.principals(actor, a["chat_id"])])


async def basis(a: dict, actor: str, role: str, t: dict | None = None) -> str:
    """actor 凭什么批这一级（can_approve 通过以后调）：本人担任返回空串；
    「代 何振华」（代理请假的审批人）；「本群没设厂长，群主代批」这类（没人担任，由管理者代批）。"""
    who = await who_for(a["chat_id"], role, t)
    if identity.among(actor, who):
        return ""
    chat = a["chat_id"]
    if who:
        names = [await people.name_of(p, chat) for p in who if await delegations.acts_for(actor, [p], chat)]
        return f"代 {'、'.join(names)}" if names else ""
    if await people.is_manager(chat, actor):
        return f"本群没设{role}，{await _manager_title(chat, actor)}代批"
    names = [await people.name_of(p, chat) for p in await delegations.principals(actor, chat)
             if await people.is_manager(chat, p)]
    return f"本群没设{role}，代 {'、'.join(names)} 批" if names else ""


async def _manager_title(chat_id: str, actor: str) -> str:
    """代批的人以什么身份批：负责人、主管、厂长、群主或管理员。"""
    for r in roles.MANAGER_ROLES:
        if await roles.has(chat_id, actor, r):
            return r
    chat = await people.ensure_chat(chat_id)
    if chat and identity.same(chat.get("owner_open_id") or "", actor):
        return "群主"
    return "管理员"


def _by(s: dict) -> str:
    """步骤里的「（代 何振华）」，本人批的为空。"""
    return f"（{s['as']}）" if s.get("as") else ""


async def _raw_targets(a: dict, role: str, t: dict | None = None) -> list[str]:
    """这一级该找的人（不看请假）：担任这个角色的人；没人担任就找群负责人，再没有找群主（和超时上报同一套）。"""
    return await who_for(a["chat_id"], role, t) or await people.escalation_targets(a["chat_id"], route=False)


async def notify_targets(a: dict, role: str, t: dict | None = None) -> tuple[list[str], dict[str, list[str]]]:
    """轮到这一级时 @ 谁：（要 @ 的人, 代理人 -> [请假的人]）。请假的换成代理人，代理人是发起人时还是找本人。"""
    raw = await _raw_targets(a, role, t)
    skip = {a["requester"]} if a.get("requester") else set()
    targets = await delegations.route(raw, a["chat_id"], exclude=skip)
    proxy: dict[str, list[str]] = {}
    for x, d in (await delegations.cover(raw, a["chat_id"])).items():
        if d in targets and not identity.among(d, skip):
            proxy.setdefault(d, []).append(x)
    return targets, proxy


async def _mention(a: dict, ids: list[str]) -> str:
    """@ 审批人；请假的改 @ 代理人（「@李明（代 何振华）」），代理人是发起人时还是 @ 本人。"""
    return await delegations.mentions(ids, a["chat_id"], exclude={a["requester"]} if a.get("requester") else ())


async def _log(a: dict, actor: str, action: str, extra: dict | None = None) -> None:
    if not a.get("ticket_id"):
        return
    from . import tickets
    await tickets.log_event(a["ticket_id"], actor or "bot", "approval",
                            {"approval": a["id"], "kind": a["kind"], "title": a["title"], "action": action, **(extra or {})})


async def _where(a: dict, t: dict | None) -> tuple[str, str]:
    """第一张审批卡发在哪：（回复哪条消息, 群）。关联工单的跟着工单走（拉了抢修群就在抢修群），否则回在起因消息下面。"""
    if t:
        from . import warroom
        mid, chat_id = await warroom.target(t)
        if a.get("post_chat") and a["post_chat"] != chat_id:  # 在别的群（比如同步过去的群）里申请的，就发在那个群
            return a.get("message_id") or "", a["post_chat"]
        return mid, chat_id
    return a.get("message_id") or "", a.get("post_chat") or a["chat_id"]


def card(a: dict, active: bool = True) -> dict:
    t_id = a.get("ticket_id") or 0
    return cards.approval_card(a, steps_of(a), payload_of(a), t_id, active)


async def refresh(a: dict) -> None:
    if a.get("card_message_id"):
        try:
            await channels.patch_card(a["card_message_id"], card(a))
        except channels.ChannelError as e:
            log.warning("更新审批卡 %s 失败：%s", code(a["id"]), e)


async def request(chat_id: str, kind: str, title: str, requester: str, *, detail: str = "", ticket_id: int | None = None,
                  source: str = "ask", message_id: str = "", post_chat: str = "", payload: dict | None = None
                  ) -> tuple[dict | None, str]:
    """发起审批。chat_id 决定用哪个群的审批链和角色（关联工单的用工单所在群）；post_chat 是在哪个群申请的。
    返回（审批, 一句说明）。同一件事已经在审批中就返回那一条。"""
    title = re.sub(r"\s+", " ", str(title or "")).strip()[:80]
    if not title:
        return None, "没说要审批什么"
    t = None
    if ticket_id:
        from . import tickets
        t = await tickets.get(ticket_id)
        if not t:
            return None, f"没有 #{ticket_id} 这张单"
        chat_id = t["chat_id"]
    kind, chain = await chain_for(chat_id, kind)
    same = await db.fetchone("SELECT * FROM approvals WHERE chat_id=? AND kind=? AND title=? AND status='pending' "
                             "AND COALESCE(ticket_id, 0)=?", (chat_id, kind, title, ticket_id or 0))
    if same:
        return same, f"{code(same['id'])} 已经在审批中"
    now = tu.now()
    steps = [{"role": r, "who": [], "status": "pending", "by": "", "at": 0, "comment": "", "since": 0} for r in chain]
    aid = await db.execute(
        "INSERT INTO approvals(chat_id, ticket_id, kind, title, detail, requester, steps, status, payload, source,"
        " message_id, post_chat, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (chat_id, ticket_id or None, kind, title, str(detail or "")[:500], requester or "",
         json.dumps(steps, ensure_ascii=False), "pending", json.dumps(payload or {}, ensure_ascii=False), source,
         message_id or "", post_chat or "", now))
    a = await get(aid)
    await _log(a, requester, "request", {"chain": chain, "payload": payload or {}})
    if t:
        from . import tickets
        who = await people.name_of(requester, chat_id) if requester else "群里"
        await tickets.add_note(t["id"], f"{who} 发起审批 {code(aid)}（{kind}）：{title}", requester or "bot")
    await advance(aid, first=True)
    a = await get(aid)
    i, s = current(a)
    if a["status"] == "approved":
        return a, f"已发起 {code(aid)}，各级都是你本人能批的，直接通过"
    return a, f"已发起 {code(aid)}（{kind}：{' → '.join(chain)}），现在等 {s['role'] if s else ''} 审批"


async def advance(aid: int, first: bool = False) -> None:
    """推到下一级：发起人自己能批的级直接通过；全部通过就收尾，否则给当前这一级发审批卡、@ 人。"""
    a = await get(aid)
    if not a or a["status"] != "pending":
        return
    t = await _ticket(a)
    steps = steps_of(a)
    now = tu.now()
    auto = []
    for s in steps:
        if s.get("status") != "pending":
            continue
        if a.get("requester") and await can_approve(a, a["requester"], s["role"], t):
            s.update(status="approved", by=a["requester"], at=now, comment="发起人本人")
            auto.append(s["role"])
            continue
        s["who"], s["proxy"] = await notify_targets(a, s["role"], t)
        s["since"] = now
        break
    await db.execute("UPDATE approvals SET steps=? WHERE id=?", (json.dumps(steps, ensure_ascii=False), aid))
    a = await get(aid)
    if auto:
        await _log(a, a["requester"], "auto", {"roles": auto})
    i, s = current(a)
    if s is None:  # 全部通过
        await _finish(a, True)
        return
    old_card = a.get("card_message_id") or ""
    if old_card:  # 上一级的卡改成「已转下一级」
        try:
            await channels.patch_card(old_card, card(a, active=False))
        except channels.ChannelError as e:
            log.warning("更新审批卡 %s 失败：%s", code(aid), e)
    mid, chat_id = (old_card, a.get("post_chat") or a["chat_id"]) if old_card else await _where(a, t)
    new_card = ""
    try:
        new_card = await (channels.reply_card(mid, card(a)) if mid else channels.send_card(chat_id, card(a)))
    except channels.ChannelError as e:
        log.warning("发审批卡 %s 失败：%s", code(aid), e)
    if new_card:
        await db.execute("UPDATE approvals SET card_message_id=? WHERE id=?", (new_card, aid))
    raw = await _raw_targets(a, s["role"], t)
    direct = await who_for(a["chat_id"], s["role"], t)
    ats = await _mention(a, raw)
    who = ats if direct else (f"本群没设{s['role']}，请 {ats} 代批" if raw else f"本群没设{s['role']}，请群主或主管代批")
    req = await people.name_of(a["requester"], a["chat_id"]) if a.get("requester") else "群里"
    head = f"{req} 申请{a['kind']}：{a['title']}" if first else f"{code(aid)}「{a['title']}」上一级已同意"
    step_no = f"（第 {i + 1}/{len(steps_of(a))} 级）" if len(steps_of(a)) > 1 else ""
    text = f"{head}。{code(aid)} 现在等 {s['role']} 审批{step_no}：{who}。在审批卡上写一句意见，点「同意」或「驳回」。"
    if auto and first:
        text += f"（{'、'.join(auto)}这一级是发起人本人，已直接通过）"
    try:
        if new_card:
            await channels.reply_text(new_card, text)
        else:
            await channels.send_text(chat_id, text)
    except channels.ChannelError as e:
        log.warning("审批 %s 通知失败：%s", code(aid), e)


async def decide(aid: int, actor: str, ok: bool, comment: str = "", step: int | None = None) -> tuple[bool, str]:
    """当前这一级同意或驳回。step 是卡片上按钮对应的级（旧卡片上点的按钮不算数）。"""
    a = await get(aid)
    if not a:
        return False, "没有这条审批"
    if a["status"] != "pending":
        return False, f"{code(aid)} {STATUS.get(a['status'], '已结束')}"
    i, s = current(a)
    if s is None:
        return False, f"{code(aid)} 已经批完了"
    if step is not None and step != i:
        return False, "这一级已经批过了，请看最新的审批卡"
    t = await _ticket(a)
    if not await can_approve(a, actor, s["role"], t):
        names = s.get("who") or []
        who = "、".join([await people.name_of(x, a["chat_id"]) for x in names]) or "群主或主管"
        return False, f"{code(aid)} 现在等 {s['role']}（{who}）审批，你不是这一级的审批人"
    comment = re.sub(r"\s+", " ", str(comment or "")).strip()[:200]
    why = await basis(a, actor, s["role"], t)
    steps = steps_of(a)
    steps[i].update(status="approved" if ok else "rejected", by=actor, at=tu.now(), comment=comment)
    if why:
        steps[i]["as"] = why
    status = "pending" if ok else "rejected"
    n = await db.update("UPDATE approvals SET steps=?, status=?, decided_at=CASE WHEN ?='pending' THEN NULL ELSE ? END "
                        "WHERE id=? AND status='pending' AND steps=?",
                        (json.dumps(steps, ensure_ascii=False), status, status, tu.now(), aid, a["steps"]))
    if not n:  # 两个人同时点：以先到的为准
        return False, "审批刚被别人处理过，请看最新的审批卡"
    a = await get(aid)
    await _log(a, actor, "step", {"role": s["role"], "ok": ok, "comment": comment, "step": i + 1,
                                  **({"as": why} if why else {})})
    note = f"（{s['role']}，{why}）" if why else ""  # 回给点按钮的人和问答模型：说清是代谁批的，别让模型猜权限
    if not ok:
        await _finish(a, False)
        return True, f"已驳回 {code(aid)}{note}"
    await advance(aid)
    a = await get(aid)
    if a["status"] == "approved":
        return True, f"已同意{note}，{code(aid)} 全部通过"
    _, nxt = current(a)
    return True, f"已同意{note}，{code(aid)} 转 {nxt['role'] if nxt else '下一级'} 审批"


async def _finish(a: dict, ok: bool) -> None:
    """全部通过或被驳回：改卡片、留痕、@ 发起人；通过的延期去改截止，其他的在工单上记一笔。"""
    from . import tickets

    now = tu.now()
    if ok and not await db.update("UPDATE approvals SET status='approved', decided_at=? WHERE id=? AND status='pending'",
                                  (now, a["id"])):
        return  # 最后一级同意的同时被撤回了：以撤回为准，不改截止
    a = await get(a["id"])
    await refresh(a)
    t = await _ticket(a)
    steps = steps_of(a)
    chat_id = a["chat_id"]
    # 发起人请假时 @ 他的代理人（「@周伟（代 孙浩）」），和提醒一样
    req = await delegations.mentions([a["requester"]], chat_id) if a.get("requester") else ""
    if ok:
        signed = "；".join([f"{s['role']} {await people.name_of(s['by'], chat_id)}{_by(s)}"
                           for s in steps if s.get("by")])
        await _log(a, "bot", "approved", {"by": signed})
        text = f"{req} {code(a['id'])}「{a['title']}」审批通过：{signed}。".strip()
        if a["kind"] == EXTEND and t:
            text += await _apply_extension(a, t)
        elif t:
            await tickets.add_note(t["id"], f"{code(a['id'])} {a['kind']}审批通过：{a['title']}。审批人：{signed}")
    else:
        bad = next((s for s in steps if s.get("status") == "rejected"), {})
        name = await people.name_of(bad.get("by") or "", chat_id)
        why = f"：{bad['comment']}" if bad.get("comment") else "，没写意见"
        await _log(a, bad.get("by") or "bot", "rejected", {"role": bad.get("role"), "comment": bad.get("comment") or ""})
        role = "，".join(x for x in (bad.get("role", ""), bad.get("as", "")) if x)
        text = f"{req} {code(a['id'])}「{a['title']}」被 {name}（{role}）驳回{why}。".strip()
        if a["kind"] == EXTEND and t:
            text += f"截止还是 {tu.fmt(t.get('due_at'))}。"
        if t:
            await tickets.add_note(t["id"], f"{code(a['id'])} {a['kind']}被 {name} 驳回" +
                                   (f"：{bad['comment']}" if bad.get("comment") else ""), bad.get("by") or "bot")
    try:
        if a.get("card_message_id"):
            await channels.reply_text(a["card_message_id"], text)
        else:
            await channels.send_text(a.get("post_chat") or chat_id, text)
    except channels.ChannelError as e:
        log.warning("审批 %s 结果通知失败：%s", code(a["id"]), e)


async def _apply_extension(a: dict, t: dict) -> str:
    """延期审批通过：把截止改成申请的时间。返回补在通知后面的一句。"""
    from . import tickets

    p = payload_of(a)
    due = int(p.get("due_at") or 0)
    if not due:
        return ""
    if t["status"] not in ("open", "resolved"):  # 待验收的单也改：退回以后按批下来的截止算
        return f"#{t['id']} 已经是「{cards.status_label(t)}」，不用再改截止。"
    old_due = int(p.get("old_due") or 0)
    if old_due and t.get("due_at") != old_due:  # 审批期间截止已经被别人直接改过：以后来的为准，不拿旧申请覆盖
        return f"#{t['id']} 的截止在审批期间已经改成 {tu.fmt(t.get('due_at'))}，没按这次审批再改。"
    eid = await tickets.update(t["id"], {"due_at": due}, a.get("requester") or "bot",
                               reason=f"延期审批 {code(a['id'])} 通过", quote=p.get("quote") or "", gate=False)
    return f"#{t['id']} 截止已改到 {tu.fmt(due)}。" if eid else ""


async def cancel(aid: int, actor: str, reason: str = "") -> tuple[bool, str]:
    """撤回：发起人或群负责人（有管理权限的人）；actor 是 bot 时是系统撤（比如又申请了新的延期）。"""
    a = await get(aid)
    if not a:
        return False, "没有这条审批"
    if a["status"] != "pending":
        return False, f"{code(aid)} {STATUS.get(a['status'], '已结束')}，不能撤回"
    if actor != "bot" and not identity.same(actor, a.get("requester") or "") \
            and not await people.is_manager(a["chat_id"], actor):
        return False, "只有发起人或群负责人能撤回"
    n = await db.update("UPDATE approvals SET status='cancelled', decided_at=? WHERE id=? AND status='pending'",
                        (tu.now(), aid))
    if not n:
        return False, "审批刚被别人处理过"
    a = await get(aid)
    await _log(a, actor, "cancelled", {"reason": reason})
    await refresh(a)
    if actor != "bot":
        name = await people.name_of(actor, a["chat_id"])
        try:
            if a.get("card_message_id"):
                await channels.reply_text(a["card_message_id"], f"{name} 撤回了 {code(aid)}「{a['title']}」" +
                                        (f"：{reason}" if reason else "") + "。")
        except channels.ChannelError as e:
            log.warning("审批 %s 撤回通知失败：%s", code(aid), e)
    return True, f"已撤回 {code(aid)}"


# ---------- 延期：截止往后推太多要审批 ----------

async def gate_due(t: dict, new_due: int, actor: str, requester: str = "", reason: str = "", quote: str = "",
                   message_id: str = "", post_chat: str = "") -> str:
    """改截止之前调用：往后推超过 APPROVAL_SNOOZE_HOURS 小时、本群审批链里有「延期」时，不直接改，发起延期审批。
    返回一句说明（已转审批）；不用审批返回空串，调用方照常改。
    从「原截止」和「现在」里取晚的那个算往后推了多久：已经超时的单延到明早不算大幅延期。"""
    hours = get_settings().approval_snooze_hours
    if hours <= 0 or actor == "bitable" or t.get("status") not in ("open", "resolved") or not t.get("due_at") \
            or not new_due:  # 待验收的单也管：不然先点处理完、改截止、再退回，就绕过了审批
        return ""
    base = max(t["due_at"], tu.now())
    if new_due - base <= hours * 3600:
        return ""
    chains = chains_of(await _chat(t["chat_id"]))
    if EXTEND not in chains:
        return ""
    requester = requester or (actor if actor not in ("bot", "bitable") else "")
    probe = {"chat_id": t["chat_id"], "requester": requester}  # 发起人借代理批自己的延期不算
    if requester and all([await can_approve(probe, requester, r, t) for r in chains[EXTEND]]):
        return ""  # 发起人自己就是延期的审批人：直接改
    for old in await db.fetchall("SELECT * FROM approvals WHERE ticket_id=? AND kind=? AND status='pending'",
                                 (t["id"], EXTEND)):
        if int(payload_of(old).get("due_at") or 0) == new_due:
            return f"延到 {tu.fmt(new_due)} 已经在审批（{code(old['id'])}）"
        await cancel(old["id"], "bot", "又申请了新的截止时间")
    title = f"#{t['id']}「{t['title']}」截止延到 {tu.fmt(new_due)}"
    detail = f"原截止 {tu.fmt(t['due_at'])}，往后推 {tu.duration(new_due - t['due_at'])}" + \
        (f"。依据：{quote or reason}" if quote or reason else "")
    a, msg = await request(t["chat_id"], EXTEND, title, requester, detail=detail, ticket_id=t["id"], source="extend",
                           message_id=message_id, post_chat=post_chat,
                           payload={"due_at": new_due, "old_due": t["due_at"], "quote": quote or reason})
    if not a:
        return ""
    if a["status"] == "approved":
        return ""  # 不会走到这里（上面已经判断过），保险起见照常改
    return f"截止往后推超过 {hours} 小时要审批，已发起 {code(a['id'])}，批准后才改截止（现在还是 {tu.fmt(t['due_at'])}）"


async def drop_for_ticket(t: dict, why: str) -> None:
    """工单结案或撤单：还在等的延期审批撤掉（没有截止可改了，免得审批人一直被提醒、早间私信一直列着）。
    报废、采购这类关联的业务审批不动，单子结了它们照样要批。"""
    for a in await db.fetchall("SELECT * FROM approvals WHERE ticket_id=? AND kind=? AND status='pending'",
                               (t["id"], EXTEND)):
        await cancel(a["id"], "bot", why)


# ---------- 提醒、私信、看板、模型上下文用 ----------

async def remind_due() -> None:
    """worker 每轮调用：一级审批放了 4 小时没人批，@ 这一级的人提醒一次。"""
    for a in await db.fetchall("SELECT * FROM approvals WHERE status='pending'"):
        i, s = current(a)
        if s is None or s.get("reminded") or not s.get("since") or tu.now() - s["since"] < REMIND_AFTER:
            continue
        steps = steps_of(a)
        steps[i]["reminded"] = True
        n = await db.update("UPDATE approvals SET steps=? WHERE id=? AND steps=?",
                            (json.dumps(steps, ensure_ascii=False), a["id"], a["steps"]))
        if not n:
            continue
        who = await _mention(a, s.get("who") or []) or "群主或主管"  # 这一级开始后才请假的，也改找代理人
        text = (f"{who} {code(a['id'])}「{a['title']}」等 {s['role']} 审批 {tu.duration(tu.now() - s['since'])}了，"
                f"请在审批卡上点「同意」或「驳回」。")
        try:
            if a.get("card_message_id"):
                await channels.reply_text(a["card_message_id"], text)
            else:
                await channels.send_text(a.get("post_chat") or a["chat_id"], text)
        except channels.ChannelError as e:
            log.warning("审批 %s 提醒失败：%s", code(a["id"]), e)


async def waiting_on() -> dict[str, list[tuple[dict, str]]]:
    """所有审批中的单在等谁：open_id -> [(审批, 角色)]（早间私信、「等我批的」用）。
    这一级开始后才请假的人，算到代理人头上（代理人是发起人时还算本人）。"""
    out: dict[str, list[tuple[dict, str]]] = {}
    for a in await db.fetchall("SELECT * FROM approvals WHERE status='pending' ORDER BY id"):
        _, s = current(a)
        if s is None:
            continue
        skip = {a["requester"]} if a.get("requester") else set()
        for oid in await delegations.route(s.get("who") or [], a["chat_id"], exclude=skip):
            out.setdefault(oid, []).append((a, s["role"]))
    return out


async def pending_in_chat(chat_id: str, limit: int = 10) -> list[dict]:
    return await db.fetchall("SELECT * FROM approvals WHERE (chat_id=? OR post_chat=?) AND status='pending' "
                             "ORDER BY id DESC LIMIT ?", (chat_id, chat_id, limit))


def model_line(a: dict) -> str:
    """给识别和问答看的一行：「A-3 报废：冲压件 20 件｜等 主管｜关联 #12」。"""
    _, s = current(a)
    wait = f"｜等 {s['role']}" if s else f"｜{STATUS.get(a['status'], '')}"
    return f"{code(a['id'])} {a['kind']}：{a['title']}{wait}" + (f"｜关联 #{a['ticket_id']}" if a.get("ticket_id") else "")


async def brief(a: dict) -> dict:
    """@Collie 工具返回用。"""
    chat_id = a["chat_id"]
    steps = []
    for s in steps_of(a):
        st = {"pending": "待审批" if s.get("since") else "未到", "approved": "同意", "rejected": "驳回"}.get(s.get("status"), "")
        line = f"{s['role']}：{st}"
        if s.get("by"):
            line += (f"（{await people.name_of(s['by'], chat_id)}" + (f"，{s['as']}" if s.get("as") else "") +
                     (f"：{s['comment']}" if s.get("comment") else "") + "）")
        elif s.get("since") and s.get("who"):
            line += "（" + "、".join([await people.name_of(x, chat_id) for x in s["who"]]) + "）"
        steps.append(line)
    return {"id": code(a["id"]), "类型": a["kind"], "事项": a["title"], "说明": a.get("detail") or "",
            "状态": STATUS.get(a["status"], a["status"]),
            "发起人": await people.name_of(a["requester"], chat_id) if a.get("requester") else "",
            "关联工单": f"#{a['ticket_id']}" if a.get("ticket_id") else "", "各级": steps,
            "发起时间": tu.fmt_model(a["created_at"])}


def parse_id(value) -> int:
    """「A-3」「A3」「3」→ 3；认不出返回 0。"""
    m = re.search(r"\d+", str(value or ""))
    return int(m.group()) if m else 0
