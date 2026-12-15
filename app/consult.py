"""会商：跨领域的单由主责助手发起，相关的岗位助手各给一段本领域分析，Collie 汇总成会商卡片，结论由人定。

触发：
- 自动：工单进入处理中（建单即派、确认建单），或者处理中改了级别、类别以后，按群设置 consult 判断：
  off 不自动；high（默认）只对高优先级的单；all 不论级别。主责之外至少还有一个助手和这张单明显相关
  （agents.ranking 得分 ≥ STRONG_SCORE：类别、设备、件号对上，或者命中两个关键字；或者它管的风险监控正查出
  这张单的件号、设备，比如库存不够——见 watch_hits）才会商。每张单自动只会商一次；外部群、超了模型预算时不自动会商。
- 手动：@Collie「#12 会商一下」「让质量和设备一起看看 #12」（assistant 的 consult_ticket），可以点名助手；
  没点名就拉上和这张单沾边的助手（得分 ≥ agents.MIN_SCORE），只有一个助手沾边时请人说再拉谁。

过程（后台跑，consults 表记全过程）：
1. 自动会商时主责助手先在工单卡片下面说一句，@ 负责人：意见出来后请他拍板；
2. 每个参加的助手带着自己的岗位说明读同一份材料（工单、进展、相关群消息、同设备同件号的历次问题、以前的经验、
   标准做法、相关规矩、本群其他没结束的单），各给一段：判断、建议马上做的事、风险、还缺什么。几个助手并行调模型；
3. Collie 汇总：共识、分歧、两三个可选的做法、不管选哪个都要马上做的一步；
4. Collie 在工单卡片下面（拉了抢修群就在抢修群）发会商卡片。
负责人、群负责人（和他们请假时的代理人）在卡片上选一个做法、写下定的做法，或者 @Collie「#12 就按方案 2」，
结论记进工单进展（事件 consult），卡片改成「已定」，@ 负责人和协办人。
某个助手出错不挡着别人；汇总出错就只列各方意见、结论靠人写；全部出错记 failed，在群里说一声。
"""

import asyncio
import json
import logging
import re

from . import (agents, bg, cards, channels, db, decisions, delegations, entities, identity, knowledge, learning, llm,
               people, prompts, usage, warroom)
from . import timeutil as tu
from .config import get_settings
from .expertise import norm

log = logging.getLogger(__name__)

MODES = ("off", "high", "all")
STRONG_SCORE = 4   # 自动会商：主责之外的助手至少这么多分（类别、设备、件号对上，或者命中两个关键字）
MAX_AGENTS = 4     # 一次会商最多几个助手（含主责）
MAX_OPTIONS = 3
TEXT_LEN = 80
STALE = 10 * 60    # 「各助手在写」超过这么久还没出来（进程重启过），允许重新会商
CONCLUSION_LEN = 200

_busy: set[int] = set()  # 正在发起或进行会商的单：同一张单同时只跑一轮


def mode_of(chat: dict | None) -> str:
    m = people.settings_of(chat).get("consult") or "high"
    return m if m in MODES else "high"


def _ranked(t: dict) -> list[tuple[int, dict]]:
    return agents.ranking(t.get("category") or "", t.get("title") or "", t.get("detail") or "",
                          t.get("equipment") or "", t.get("part") or "", t.get("process") or "")


def _lead(t: dict, ranked: list[tuple[int, dict]]) -> dict | None:
    """主责：这张单归的助手（在用的话）；没有归属就是最相关的那个。"""
    a = agents.get(t.get("agent") or "")
    if a and a["enabled"]:
        return a
    return ranked[0][1] if ranked else None


def find_agent(word: str) -> dict | None:
    """「质量」「质量助手」「设备那边」→ 在用的助手。"""
    w = re.sub(r"(那边|这边|方面|的人)$", "", (word or "").strip())
    if not w:
        return None
    for a in agents.enabled():
        if a["name"] == w or w in a["name"] or a["name"] in w or (a.get("role") and a["role"] in w):
            return a
    return None


def participants(t: dict, named: list[str] | None = None, watched: list[str] | None = None) -> tuple[list[str], list[str]]:
    """手动会商拉哪些助手（key，主责在前），以及点名了但认不出或已停用的名字。
    点了名就是主责加点名的；没点名（或者点完还不够两个）再拉上风险监控正查出这张单的助手（watched，见 watch_agents）
    和其他沾边的。"""
    ranked = _ranked(t)
    lead = _lead(t, ranked)
    keys = [lead["key"]] if lead else []
    unknown = []
    for w in named or []:
        a = find_agent(str(w))
        if a:
            keys.append(a["key"])
        elif str(w).strip():
            unknown.append(str(w).strip())
    keys = list(dict.fromkeys(keys))
    if len(keys) < 2:
        keys = list(dict.fromkeys(keys + list(watched or []) + [a["key"] for _, a in ranked]))
    return keys[:MAX_AGENTS], unknown


async def watch_hits(t: dict, scope: list[str] | None = None) -> list[dict]:
    """风险监控最近一次查出来、现在还在的行里，提到这张单件号或设备的：[{agent, name, at, rows}]。
    会商材料里写上（开裂隔离了一批件，物料助手看得到这个件号的库存还能撑几天），管这个监控的助手也拉进会商。
    最近一次没查出东西的（风险已经没了）、设备告警类的（直接派单，见 alarms.from_watch）不算；整条线、整个车间太宽不比。"""
    from . import datasources

    words = [norm(t.get("part"))]
    eq = (t.get("equipment") or "").strip()
    if eq and not entities.AREA.search(eq):
        words.append(norm(eq))
    words = [w for w in words if len(w) >= 3]  # 「S5」这种两个字的太短，容易在别的行里碰上
    if not words:
        return []
    scope = scope if scope is not None else await people.knowledge_chats(t["chat_id"])
    out = []
    for w in datasources.config().get("watches") or []:
        name = w.get("name")
        if not name or w.get("alarm") or w.get("chat") not in scope:
            continue
        st = await db.fetchone("SELECT last_hash FROM watch_state WHERE name=?", (name,))
        if not st or not st.get("last_hash"):
            continue
        saved = await db.kv_get(f"watch_rows:{name}") or {}
        rows = [r for r in saved.get("rows") or [] if isinstance(r, dict)
                and any(x in norm(" ".join(str(v) for v in r.values())) for x in words)]
        if rows:
            out.append({"agent": agents.watch_owner(w), "name": name, "at": saved.get("at") or 0, "rows": rows[:5]})
    return out


async def watch_agents(t: dict) -> list[str]:
    """风险监控正查出这张单件号、设备的那些监控归哪些在用的助手（key）。"""
    return list(dict.fromkeys(h["agent"] for h in await watch_hits(t) if h["agent"]
                              and (a := agents.get(h["agent"])) and a["enabled"]))


async def wants(t: dict) -> list[str]:
    """自动会商要拉哪些助手（主责在前）；不该自动会商返回空列表。"""
    if t.get("status") != "open":
        return []
    chat = await people.ensure_chat(t["chat_id"])
    if not chat or chat.get("external"):  # 外部群：各助手的分析里有内部的事，不自动发
        return []
    mode = mode_of(chat)
    if mode == "off" or (mode == "high" and t.get("priority") != "高"):
        return []
    ranked = _ranked(t)
    lead = _lead(t, ranked)
    if not lead:
        return []
    others = [k for k in await watch_agents(t) if k != lead["key"]]  # 有监控数据的排前面：它手里有实数
    others += [a["key"] for s, a in ranked if s >= STRONG_SCORE and a["key"] != lead["key"]]
    others = list(dict.fromkeys(others))
    if not others:
        return []
    if await db.fetchone("SELECT 1 FROM consults WHERE ticket_id=? LIMIT 1", (t["id"],)):
        return []
    return [lead["key"], *others][:MAX_AGENTS]


async def maybe_auto(tid: int) -> None:
    """工单进入处理中、处理中改了级别或类别以后调：按群设置判断要不要自动会商。"""
    from . import tickets

    t = await tickets.get(tid)
    if not t:
        return
    keys = await wants(t)
    if not keys:
        return
    if await usage.paused():
        log.info("#%s 跨领域，但今天模型用量到了预算，不自动会商", tid)
        return
    ok, msg, _ = await start(t, keys, "bot", "auto")
    if not ok:
        log.info("#%s 没有自动会商：%s", tid, msg)


async def start(t: dict, keys: list[str], actor: str, trigger: str, focus: str = "") -> tuple[bool, str, int]:
    """建一轮会商记录，后台跑。返回（成没成, 说明, 会商号）。"""
    from . import tickets

    tid = t["id"]
    if tid in _busy:
        return False, "这张单正在会商，意见出来会发在工单卡片下面", 0
    _busy.add(tid)  # 先占上再查库：同时来的另一次（确认建单和升级同时触发）在这里就挡住
    try:
        if trigger == "auto" and await db.fetchone("SELECT 1 FROM consults WHERE ticket_id=? LIMIT 1", (tid,)):
            _busy.discard(tid)
            return False, "这张单已经会商过", 0
        if await db.fetchone("SELECT 1 FROM consults WHERE ticket_id=? AND status='running' AND created_at>?",
                             (tid, tu.now() - STALE)):
            _busy.discard(tid)
            return False, "这张单正在会商，意见出来会发在工单卡片下面", 0
        cid = await db.execute(
            "INSERT INTO consults(ticket_id, chat_id, lead, agents, trigger, requested_by, focus, created_at) "
            "VALUES(?,?,?,?,?,?,?,?)", (tid, t["chat_id"], keys[0], json.dumps(keys), trigger,
                                        "" if actor == "bot" else actor, focus[:200], tu.now()))
        await tickets.log_event(tid, actor, "consult", {"consult": cid, "action": "start", "lead": keys[0], "agents": keys,
                                                         "trigger": trigger, **({"focus": focus[:200]} if focus else {})})
    except Exception:
        _busy.discard(tid)
        raise
    bg.spawn(_run(cid), f"consult_{tid}")
    names = [agents.name_of(k) for k in keys]
    return True, f"{names[0]}主责，{'、'.join(names[1:])}参加", cid


async def get(cid: int) -> dict | None:
    return await db.fetchone("SELECT * FROM consults WHERE id=?", (cid,)) if cid else None


def _load(c: dict, col: str) -> dict:
    try:
        v = json.loads(c.get(col) or "{}")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def keys_of(c: dict) -> list[str]:
    try:
        return [k for k in json.loads(c.get("agents") or "[]") if isinstance(k, str)]
    except ValueError:
        return []


def _names(keys: list[str]) -> list[str]:
    return [agents.name_of(k) or k for k in keys]


async def _post(t: dict, speaker: str, text: str = "", card: dict | None = None) -> str:
    """在工单卡片下面（拉了抢修群就在抢修群）说一句或发一张卡，speaker 是谁说（空串是 Collie）。返回消息号。"""
    mid, chat_id = await warroom.target(t)
    with channels.speaking_as(speaker):
        if card is not None:
            return await (channels.reply_card(mid, card) if mid else channels.send_card(chat_id, card))
        return await (channels.reply_text(mid, text) if mid else channels.send_text(chat_id, text))


async def deciders(t: dict) -> list[str]:
    """谁来拍板：负责人；还没定负责人就是群负责人（没设就是群主）。"""
    if t.get("assignee_open_id"):
        return [t["assignee_open_id"]]
    return await people.escalation_targets(t["chat_id"], route=False)


async def can_decide(t: dict, actor: str) -> bool:
    """负责人、群负责人（群主、主管、厂长、全局管理员），以及他们请假时的代理人。还没定负责人时提出人也能定。"""
    owners = [t.get("assignee_open_id") or t.get("reporter_open_id") or ""]
    for who in [actor, *await delegations.principals(actor, t["chat_id"])]:
        if identity.among(who, owners) or await people.is_manager(t["chat_id"], who):  # 按人比：别的平台的账号也算
            return True
    return False


# ---------- 材料 ----------

def _status(s: str) -> str:
    return cards.STATUS.get(s, (s,))[0]


async def material(t: dict, focus: str = "") -> str:
    """各助手读的同一份材料。"""
    from .tickets import collaborators_of
    from .transfer import _messages

    chat = t["chat_id"]
    name = people.name_of
    owner = await name(t["assignee_open_id"], chat) if t.get("assignee_open_id") else "未定"
    lines = [
        f"工单 #{t['id']}：{t['title']}（{cards.status_label(t)}，级别 {t.get('priority') or '中'}，"
        f"类别 {t.get('category') or '未分'}）",
        f"描述：{t.get('detail') or '无'}",
        f"设备：{t.get('equipment') or '无'}；件号：{t.get('part') or '无'}；工序：{t.get('process') or '无'}",
        f"建单：{tu.fmt_model(t.get('created_at'))}；截止：{tu.fmt_model(t.get('due_at'))}",
        f"负责人：{owner}；提出人：{await name(t.get('reporter_open_id') or '', chat) or '无'}",
    ]
    collab = [await name(x, chat) for x in collaborators_of(t)]
    if collab:
        lines.append("协办：" + "、".join(collab))
    if t.get("instructions"):
        lines.append(f"处置要求：{t['instructions']}")
    if t.get("result"):
        lines.append(f"处理结果：{t['result']}" + (f"；原因：{t['cause']}" if t.get("cause") else ""))
    if focus:
        lines.append(f"这次要重点商量的：{focus}")
    notes = json.loads(t.get("notes") or "[]")
    if notes:
        lines.append("进展：")
        lines += [f"{tu.fmt_model(n['at'])} {n['text']}" for n in notes[-10:]]
    msgs = (await _messages(t))[-30:]
    if msgs:
        lines.append("相关群消息：")
        for m in msgs:
            who = await name(m["sender_open_id"], m["chat_id"]) if m["sender_type"] == "user" else "机器人"
            lines.append(f"{tu.fmt_model(m['created_at'])} {who or '某人'}：{(m['text'] or '')[:200]}")

    scope = await people.knowledge_chats(chat)
    for kind, value in (("设备", t.get("equipment") or ""), ("件号", t.get("part") or "")):
        if not value or (kind == "设备" and entities.AREA.search(value.strip())):  # 整条线、整个车间太宽
            continue
        prof = await entities.profile(kind, value, scope)
        past = [x for x in (prof or {}).get("历次问题") or [] if x["单号"] != t["id"]]
        if not past:
            continue
        lines.append(f"{kind}「{prof['名称']}」以前的问题（共 {prof['问题次数']} 次，近 30 天 {prof['近 30 天']} 次）：")
        lines += [f"#{x['单号']} {x['日期']} {x['标题']}（{_status(x['状态'])}）" + (f"处理：{x['处理']}" if x["处理"] else "")
                  for x in past[:6]]
        if prof.get("处理过的人"):
            lines.append("处理过的人：" + "、".join(f"{p['人']} {p['次数']} 次" for p in prof["处理过的人"]))

    hits = await watch_hits(t, scope)
    if hits:
        lines.append("风险监控最近查到的（和这张单的件号、设备有关，数字照写）：")
        for h in hits:
            owner = f"{agents.name_of(h['agent'])}管，" if h["agent"] else ""
            lines.append(f"「{h['name']}」（{owner}{tu.fmt_model(h['at'])} 查）：")
            lines += ["；".join(f"{k} {v}" for k, v in r.items())[:200] for r in h["rows"]]

    q = " ".join(str(t.get(k) or "") for k in ("title", "equipment", "part", "process", "detail"))
    stds = await learning.search_standards(q, scope, 2)
    exps = [e for e in await knowledge.search(q, 4, scope) if e.get("ticket_id") != t["id"]]
    rules = await decisions.related(t, scope)
    if stds or exps or rules:
        lines.append("可参考的（编号照写）：")
        lines += [f"S-{x['id']} 标准做法《{x['title']}》：适用 {(x.get('applies') or '')[:60]}；步骤 "
                  f"{'；'.join(json.loads(x.get('steps') or '[]'))[:160]}" for x in stds]
        lines += [f"E-{e['id']} 经验《{e['title']}》：现象 {(e.get('symptom') or '')[:60]}；"
                  f"原因 {(e.get('cause') or '')[:50] or '没写'}；处理 {(e.get('action') or '')[:100]}" for e in exps]
        lines += ["规矩 " + await decisions.line(d) for d in rules]

    others = await db.fetchall("SELECT * FROM tickets WHERE chat_id=? AND status IN ('open','resolved') AND id!=? "
                               "ORDER BY due_at IS NULL, due_at LIMIT 8", (chat, t["id"]))
    if others:
        lines.append("本群其他没结束的单：")
        for x in others:
            who = await name(x["assignee_open_id"], chat) if x.get("assignee_open_id") else "未定"
            lines.append(f"#{x['id']} {x['title']}（{cards.status_label(x)}，{x.get('priority') or '中'}，"
                         f"截止 {tu.fmt_model(x.get('due_at'))}，负责人 {who}）")
    return "\n".join(lines)


def _clip(v, source: str, n: int = TEXT_LEN) -> str:
    """模型给的一句话：数组拼起来，去掉材料里没有的参考编号和 Markdown 符号，太长截断。"""
    from .transfer import _drop_unknown_refs

    if isinstance(v, list):
        v = "；".join(str(x) for x in v if x)
    v = _drop_unknown_refs(str(v or "").replace("**", "").strip(), source)
    v = re.sub(r"\s+", " ", v).strip("，,；;。 ")
    return v if len(v) <= n else v[:n - 1] + "…"


async def _opinion(a: dict, team: str, lead: str, source: str) -> dict:
    system = prompts.CONSULT_AGENT_SYSTEM.format(name=a["name"], role=a.get("role") or "—", persona=a.get("persona") or "",
                                                 team=team, lead="你" if lead == a["name"] else lead)
    try:
        data = await llm.json_call(system, source, purpose="consult")
    except llm.LLMError as e:
        log.warning("会商：%s 没给出意见：%s", a["name"], e)
        return {"error": "模型出错"}
    if not data:
        return {"error": "模型没按格式回"}
    actions = data.get("actions") if isinstance(data.get("actions"), list) else [data.get("actions")]
    return {"view": _clip(data.get("view"), source, 120),
            "actions": [x for x in (_clip(y, source) for y in actions or [] if y) if x][:3],
            "risk": _clip(data.get("risk"), source), "need": _clip(data.get("need"), source)}


async def _summarize(t: dict, said: list[tuple[str, dict]], focus: str, source: str) -> dict:
    lines = [f"工单 #{t['id']}：{t['title']}（{cards.status_label(t)}，级别 {t.get('priority') or '中'}，"
             f"类别 {t.get('category') or '未分'}）", f"描述：{t.get('detail') or '无'}"]
    if focus:
        lines.append(f"这次要重点商量的：{focus}")
    for name, o in said:
        lines.append(f"【{name}】判断：{o.get('view') or '无'}")
        lines.append("建议：" + ("；".join(o.get("actions") or []) or "无"))
        if o.get("risk"):
            lines.append(f"风险：{o['risk']}")
        if o.get("need"):
            lines.append(f"还缺：{o['need']}")
    text = "\n".join(lines)
    try:
        data = await llm.json_call(prompts.CONSULT_SUMMARY_SYSTEM, text, purpose="consult")
    except llm.LLMError as e:
        log.warning("#%s 会商汇总没写成：%s", t["id"], e)
        return {}
    refs = source + text
    options = []
    for o in (data.get("options") if isinstance(data.get("options"), list) else [])[:MAX_OPTIONS]:
        if not isinstance(o, dict):
            continue
        title, plan = _clip(o.get("title"), refs, 16), _clip(o.get("plan"), refs, 100)
        if title or plan:
            options.append({"title": title or f"做法 {len(options) + 1}", "plan": plan,
                            "tradeoff": _clip(o.get("tradeoff"), refs)})
    return {"consensus": _clip(data.get("consensus"), refs, 120), "conflicts": _clip(data.get("conflicts"), refs, 120),
            "options": options, "next": _clip(data.get("next"), refs)}


# ---------- 跑一轮 ----------

async def _run(cid: int) -> None:
    from . import patrol, tickets

    c = await get(cid)
    try:
        t = await tickets.get(c["ticket_id"]) if c else None
        if not c or not t:
            return
        keys = [k for k in keys_of(c) if agents.get(k)]
        lead = c["lead"] if c["lead"] in keys else (keys[0] if keys else "")
        names = _names(keys)
        lead_name = agents.name_of(lead)
        if c["trigger"] == "auto":  # 主责助手先说一句：请了谁、等会儿谁拍板
            ids = await deciders(t)
            who = await delegations.mentions(ids, t["chat_id"])
            fields = "、".join(dict.fromkeys((agents.get(k) or {}).get("role") or agents.name_of(k) for k in keys))
            ask = ("请你拍板" if len(ids) == 1 else "请你们拍板") if who else "由负责人拍板"
            try:
                await _post(t, lead, f"{who + ' ' if who else ''}#{t['id']}「{t['title']}」牵涉{fields}，我请"
                                     f"{'、'.join(n for n in names if n != lead_name)}一起会商，意见出来后发在这里，{ask}。")
            except channels.ChannelError as e:
                log.warning("#%s 会商开场白没发出去：%s", t["id"], e)

        source = await material(t, c.get("focus") or "")
        team = "、".join(names)
        results = await asyncio.gather(*[_opinion(agents.get(k), team, lead_name, source) for k in keys])
        opinions = dict(zip(keys, results))
        said = [(agents.name_of(k), o) for k, o in opinions.items() if not o.get("error")]
        t = await tickets.get(t["id"])  # 各助手写的时候单子可能变了
        if not said or not t or t["status"] in ("closed", "dropped"):
            why = "单子已经结束" if t and t["status"] in ("closed", "dropped") else "各助手都没给出意见（模型出错）"
            await db.execute("UPDATE consults SET status='failed', opinions=? WHERE id=?",
                             (json.dumps(opinions, ensure_ascii=False), cid))
            if t:
                await tickets.log_event(t["id"], "bot", "consult", {"consult": cid, "action": "failed", "why": why})
            if t and not said:
                await _post(t, "", f"#{t['id']} 这次会商没做成（{why}），稍后 @{get_settings().bot_name}「#{t['id']} 会商」再试。")
            return
        summary = await _summarize(t, said, c.get("focus") or "", source) if len(said) > 1 or c["trigger"] == "ask" else {}
        await db.execute("UPDATE consults SET status='open', opinions=?, summary=? WHERE id=?",
                         (json.dumps(opinions, ensure_ascii=False), json.dumps(summary, ensure_ascii=False), cid))
        c = await get(cid)
        try:
            mid = await _post(t, "", card=await card_for(c, t))
            await db.execute("UPDATE consults SET card_message_id=? WHERE id=?", (mid or "", cid))
        except channels.ChannelError as e:  # 卡片没发出去：结论还能 @Collie「#12 就按做法 2」定，看板上也看得到各方意见
            log.warning("#%s 会商卡片没发出去：%s", t["id"], e)
        await tickets.log_event(t["id"], "bot", "consult", {
            "consult": cid, "action": "done", "agents": [k for k, o in opinions.items() if not o.get("error")],
            "consensus": summary.get("consensus") or "", "options": [o["title"] for o in summary.get("options") or []]})
        await patrol.record(lead, t["chat_id"], "consult", str(cid), t["id"], f"#{t['id']}「{t['title'][:20]}」")
        if c["trigger"] == "ask":  # 别人要求的会商：结果出来 @ 拍板的人（自己要求的不用再 @）
            ids = [x for x in await deciders(t) if x != c.get("requested_by")]
            if ids and not await delegations.acts_for(c.get("requested_by") or "", ids, t["chat_id"]):
                await _post(t, "", f"{await delegations.mentions(ids, t['chat_id'])} #{t['id']} 的会商意见出来了，"
                                   f"请在卡片上定一个做法，或者直接写下定的做法。")
    except Exception:
        log.exception("会商 %s 出错", cid)
        await db.execute("UPDATE consults SET status='failed' WHERE id=? AND status='running'", (cid,))
    finally:
        if c:
            _busy.discard(c["ticket_id"])


async def card_for(c: dict, t: dict) -> dict:
    keys = keys_of(c)
    opinions = _load(c, "opinions")
    said = [(agents.name_of(k) or k, opinions.get(k) or {"error": "没有意见"}) for k in keys if k in opinions]
    others = [n for n in _names(keys) if n != agents.name_of(c["lead"])]
    head = f"{agents.name_of(c['lead']) or 'Collie'}发起，{'、'.join(others)}参加"
    if c["trigger"] == "ask" and c.get("requested_by"):
        head += f" · {await people.name_of(c['requested_by'], t['chat_id'])}要求"
    if c.get("focus"):
        head += f"\n商量：{c['focus']}"
    who = ""
    if c["status"] == "open":
        ids = await deciders(t)
        cover = await delegations.cover(ids, t["chat_id"])
        parts = []  # 不能写成带 await 的生成器表达式交给 join：那是异步生成器，join 会报错
        for x in ids:
            parts.append(channels.card_at(cover.get(x) or x)
                         + (f"（代 {await people.name_of(x, t['chat_id'])}）" if cover.get(x) else ""))
        who = " ".join(parts)
    return cards.consult_card(c, t, said, _load(c, "summary"), head, who)


# ---------- 定结论 ----------

async def latest_open(tid: int) -> dict | None:
    return await db.fetchone("SELECT * FROM consults WHERE ticket_id=? AND status='open' ORDER BY id DESC LIMIT 1", (tid,))


async def decide(cid: int, actor: str, option: int = -1, text: str = "") -> tuple[bool, str]:
    """定会商结论：option 选第几个做法（从 0 起），-1 表示用 text 自己写的。"""
    from . import tickets

    c = await get(cid)
    if not c:
        return False, "找不到这次会商"
    if c["status"] == "decided":
        return False, f"已经定了：{c['conclusion']}"
    if c["status"] != "open":
        return False, "会商意见还没出来" if c["status"] == "running" else "这次会商没做成，可以重新发起"
    t = await tickets.get(c["ticket_id"])
    if not t or t["status"] in ("closed", "dropped"):
        return False, "这张单已经结束了"
    if not await can_decide(t, actor):
        return False, "负责人或群负责人才能定会商结论"
    options = _load(c, "summary").get("options") or []
    if option >= 0:
        if option >= len(options):
            return False, f"卡片上只有 {len(options)} 个做法" if options else "这次会商没有列出做法，请直接写下定的做法"
        o = options[option]
        conclusion = f"做法 {option + 1}「{o['title']}」" + (f"：{o['plan']}" if o.get("plan") else "")
    else:
        conclusion = re.sub(r"\s+", " ", text or "").strip()[:CONCLUSION_LEN]
        if not conclusion:
            return False, "先在输入框里写下定的做法，或者选一个做法"
        option = -1
    n = await db.update("UPDATE consults SET status='decided', conclusion=?, option=?, decided_by=?, decided_at=? "
                        "WHERE id=? AND status='open'", (conclusion, option, actor, tu.now(), cid))
    if not n:
        return False, "刚刚已经有人定了"
    who = await tickets.actor_name(actor, t["chat_id"])
    await tickets.add_note(t["id"], f"会商结论（{who}定）：{conclusion}", actor, limit=300, kind="consult",
                           detail={"consult": cid, "action": "decide", "option": option, "conclusion": conclusion})
    c = await get(cid)
    t = await tickets.get(t["id"])
    if c.get("card_message_id"):
        try:
            with channels.speaking_as(""):
                await channels.patch_card(c["card_message_id"], await card_for(c, t))
        except channels.ChannelError as e:
            log.warning("更新会商卡片 %s 失败：%s", cid, e)
    ids = [x for x in [t.get("assignee_open_id") or "", *tickets.collaborators_of(t)] if x and x != actor]
    ids = [x for x in ids if not await delegations.acts_for(actor, [x], t["chat_id"])]
    if ids:
        try:
            await _post(t, "", f"{await delegations.mentions(ids, t['chat_id'])} #{t['id']} 会商结论定了（{who}）："
                               f"{conclusion}。按这个推进，有变化在群里说。")
        except channels.ChannelError as e:
            log.warning("#%s 通知会商结论失败：%s", t["id"], e)
    return True, f"已定：{conclusion}"


# ---------- 看板、问答 ----------

async def for_ticket(tid: int) -> list[dict]:
    """看板工单详情的「会商」：每轮谁参加、各助手意见、汇总、结论。"""
    out = []
    for c in await db.fetchall("SELECT * FROM consults WHERE ticket_id=? ORDER BY id", (tid,)):
        opinions = _load(c, "opinions")
        summary = _load(c, "summary")
        out.append({
            "id": c["id"], "at": tu.fmt(c["created_at"]), "lead": agents.name_of(c["lead"]) or "Collie",
            "agents": _names(keys_of(c)), "trigger": "自动" if c["trigger"] == "auto" else "有人要求",
            "requested_by": await people.name_of(c["requested_by"], c["chat_id"]) if c.get("requested_by") else "",
            "focus": c.get("focus") or "", "status": cards.CONSULT_LOOK.get(c["status"], (c["status"],))[0],
            "opinions": [{"agent": agents.name_of(k) or k, **({"error": o["error"]} if o.get("error") else
                                                              {"view": o.get("view") or "", "actions": o.get("actions") or [],
                                                               "risk": o.get("risk") or "", "need": o.get("need") or ""})}
                         for k, o in opinions.items()],
            "consensus": summary.get("consensus") or "", "conflicts": summary.get("conflicts") or "",
            "options": summary.get("options") or [], "next": summary.get("next") or "",
            "conclusion": c.get("conclusion") or "",
            "decided_by": await people.name_of(c["decided_by"], c["chat_id"]) if c.get("decided_by") else "",
            "decided_at": tu.fmt(c.get("decided_at")) if c.get("decided_at") else "",
        })
    return out


async def brief(tid: int) -> dict | None:
    """问答工具看的最近一轮会商。"""
    c = await db.fetchone("SELECT * FROM consults WHERE ticket_id=? ORDER BY id DESC LIMIT 1", (tid,))
    if not c:
        return None
    summary = _load(c, "summary")
    out = {"状态": cards.CONSULT_LOOK.get(c["status"], (c["status"],))[0], "参加": _names(keys_of(c)),
           "主责": agents.name_of(c["lead"])}
    if summary.get("consensus"):
        out["共识"] = summary["consensus"]
    if summary.get("options"):
        out["做法"] = [f"{i + 1}. {o['title']}：{o.get('plan') or ''}" for i, o in enumerate(summary["options"])]
    if c["status"] == "decided":
        out["结论"] = c["conclusion"]
    return out
