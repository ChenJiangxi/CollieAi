"""消息卡片（飞书卡片 JSON 1.0）。按钮的 value 统一是 {"a": 动作, "t": 工单号, "e": 记录号}，回调见 events.py。"""

import json

from . import db
from . import timeutil as tu
from .config import get_settings
from .channels.markup import card_at

STATUS = {
    "draft": ("待确认", "orange"),
    "open": ("处理中", "blue"),
    "resolved": ("待验收", "turquoise"),
    "closed": ("已结案", "green"),
    "dropped": ("不建单", "grey"),
}


def _md(text: str) -> dict:
    return {"tag": "div", "text": {"tag": "lark_md", "content": text}}


def _field(label: str, value: str) -> dict:
    return {"is_short": True, "text": {"tag": "lark_md", "content": f"**{label}**\n{value}"}}


def _button(text: str, value: dict, kind: str = "default") -> dict:
    return {"tag": "button", "text": {"tag": "plain_text", "content": text}, "type": kind, "value": value}


def _note(text: str) -> dict:
    return {"tag": "note", "elements": [{"tag": "plain_text", "content": text}]}


def _card(title: str, template: str, elements: list[dict]) -> dict:
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": title[:100]}, "template": template},
        "elements": elements,
    }


def _due_text(t: dict) -> str:
    if not t.get("due_at"):
        return "未定"
    text = tu.fmt(t["due_at"])
    if t["status"] in ("draft", "open") and t["due_at"] < tu.now():
        return f"<font color='red'>{text}（已超时）</font>"
    return text


def collaborators(t: dict) -> list[str]:
    """协办人（open_id 列表）。现任负责人不算在里面：协办人被改成负责人后不重复显示，撤销改派又会回到协办里。"""
    try:
        ids = json.loads(t.get("collaborators") or "[]")
    except ValueError:
        return []
    owner = t.get("assignee_open_id") or ""
    return [x for x in ids if isinstance(x, str) and x and x != owner]


def span(t: dict) -> int | None:
    """处理用时：从确认（没确认过的从建单）到处理完（直接结案的到结案），秒；还没处理完是 None。"""
    end = t.get("resolved_at") or t.get("closed_at")
    start = t.get("confirmed_at") or t.get("created_at")
    return end - start if end and start else None


def signoff_steps(t: dict) -> list[dict]:
    """本轮会签（见 signoff.py）：[{role, who, status pending|signed, by, at, comment}]；不用会签是空列表。"""
    return [s for s in db.json_list(t.get("signoff")) if isinstance(s, dict) and s.get("role")]


def signoff_pending(t: dict) -> list[str]:
    """还没签的角色；只有待验收（处理完）的单才算在会签中。"""
    if t.get("status") != "resolved":
        return []
    return [s["role"] for s in signoff_steps(t) if s.get("status") != "signed"]


def status_label(t: dict) -> str:
    """状态的中文名；处理完了在等会签的单叫「待会签」。"""
    return "待会签" if signoff_pending(t) else STATUS.get(t["status"], ("",))[0]


def _signoff_lines(t: dict) -> str:
    lines = []
    for s in signoff_steps(t):
        if s.get("status") == "signed":
            line = f"{s['role']}　✅ {card_at(s.get('by') or '')} · {tu.fmt(s.get('at'))}"
            if s.get("comment"):
                line += f"　<font color='grey'>{s['comment'][:60]}</font>"
        elif s.get("who"):
            proxy = s.get("proxy") or {}  # 开始会签时请假的人 -> 代理人
            line = f"{s['role']}　⏳ 待签：" + " ".join(card_at(x) + (f"（{card_at(proxy[x])} 代理）" if proxy.get(x) else "")
                                                     for x in s["who"])
        else:
            line = f"{s['role']}　⏳ 待签：本群没设{s['role']}，由群负责人代签"
        lines.append(line)
    return "\n".join(lines)


def _who(oid: str, proxy: dict) -> str:
    """负责人、协办人：请假的后面标「（@李明 代理）」。"""
    return card_at(oid) + (f"（{card_at(proxy[oid])} 代理）" if oid and proxy.get(oid) else "")


def ticket_card(t: dict, footer: str = "", in_war_room: bool = False, war_room_button: bool = False,
                proxy: dict | None = None) -> dict:
    """in_war_room：发在抢修群里的那份（按钮照常能点）；原群那份在拉了抢修群以后写一句「进展在抢修群同步」。
    war_room_button：放不放「拉抢修群」按钮，由调用方按 warroom.offer_button 判断（外部群、抢修群里的单不放）。
    proxy：负责人、协办人里请假的 -> 代理人（delegations.for_ticket），卡片上标「（李明代理）」。
    设备告警自动派的单（有 instructions）画成维修工单：设备、优先级、处理人、要求完成、故障、处置要求，底部写明来源。
    命中会签规则的单处理完后是「待会签」：列出每个角色的签字情况，每个没签的角色一个「签字」按钮，外加「不同意」。"""
    label, template = STATUS.get(t["status"], ("", "blue"))
    pending_sign = signoff_pending(t)
    if pending_sign:
        label, template = "待会签", "purple"
    tid = t["id"]
    repair = bool(t.get("instructions"))
    proxy = proxy or {}
    els: list[dict] = []
    if repair:
        els.append({"tag": "div", "fields": [
            _field("设备", t.get("equipment") or "—"),
            _field("优先级", t.get("priority") or "中"),
            _field("处理人", _who(t.get("assignee_open_id") or "", proxy)),
            _field("要求完成", _due_text(t)),
        ]})
    else:
        els.append({"tag": "div", "fields": [
            _field("负责人", _who(t.get("assignee_open_id") or "", proxy)),
            _field("截止", _due_text(t)),
            _field("级别", t.get("priority") or "中"),
            _field("提出", card_at(t.get("reporter_open_id") or "") if t.get("reporter_open_id") else "—"),
        ]})
    collab = collaborators(t)
    if collab:
        els.append(_md("**协办**　" + " ".join(_who(x, proxy) for x in collab)))
    followers = json.loads(t.get("followers") or "[]")
    if followers:
        els.append(_md("**跟学**　" + " ".join(card_at(x) for x in followers)))
    if repair:
        if t.get("detail"):
            els.append(_md(f"**故障**\n{t['detail'][:400]}"))
        els.append(_md(f"**处置要求**\n{t['instructions']}"))
        tags = "　".join(x for x in (t.get("part"), t.get("process")) if x)
    else:
        if t.get("detail"):
            els.append(_md(t["detail"][:600]))
        tags = "　".join(x for x in (t.get("equipment"), t.get("part"), t.get("process")) if x)
    if tags:
        els.append(_md(f"<font color='grey'>{tags}</font>"))
    if t.get("photos"):  # 手机工作台报问题时拍的照片：不往群里发图，给打开工作台这张单的链接
        base = get_settings().public_base_url.rstrip("/")
        where = f"[在手机工作台看]({base}/m?t={tid})" if base else "在手机工作台打开这张单看"
        els.append(_md(f"**照片** {t['photos']} 张，{where}"))
    notes = json.loads(t.get("notes") or "[]")
    if notes:
        lines = "\n".join(f"· {tu.fmt(n['at'])} {n['text']}" for n in notes[-3:])
        els.append(_md(f"**进展**\n{lines}"))
    if t.get("result") and t["status"] in ("resolved", "closed"):
        cause = f"\n原因：{t['cause']}" if t.get("cause") else ""
        els.append(_md(f"**处理结果**\n{t['result']}{cause}"))
    if t["status"] in ("resolved", "closed") and signoff_steps(t):
        els.append(_md(("**会签**（全部签完结案）\n" if pending_sign else "**会签**\n") + _signoff_lines(t)))
    if t.get("similar") and t["status"] in ("draft", "open"):
        els.append(_md(t["similar"]))  # 自带小标题：标准做法、以前类似的、相关规矩
    if t.get("suggested_assignee") and not t.get("assignee_open_id") and t["status"] in ("draft", "open"):
        oid, _, n = t["suggested_assignee"].partition("|")
        els.append(_md(f"**可能合适的人**\n{card_at(oid)}（处理过 {n} 次同类问题）"))

    actions: list[dict] = []
    if t["status"] == "draft":
        actions = [_button("确认建单", {"a": "confirm", "t": tid}, "primary"),
                   _button("不用建单", {"a": "drop", "t": tid})]
    elif t["status"] == "open":
        actions = [_button("处理完了", {"a": "resolve", "t": tid}, "primary"),
                   _button("延后 1 小时", {"a": "snooze1h", "t": tid}),
                   _button("延到明早 9 点", {"a": "snooze_morning", "t": tid})]
        if war_room_button and not t.get("war_room"):
            actions.append(_button("拉抢修群", {"a": "war_room", "t": tid}))
    elif pending_sign:
        actions = [_button(f"{r}签字", {"a": "sign", "t": tid, "r": r}, "primary") for r in pending_sign]
        actions.append(_button("不同意", {"a": "sign_no", "t": tid}, "danger"))
    elif t["status"] == "resolved":
        actions = [_button("验收通过", {"a": "accept", "t": tid}, "primary"),
                   _button("退回重做", {"a": "reject", "t": tid}, "danger")]
    if t.get("war_room") and t["status"] in ("open", "resolved"):
        els.append(_md("<font color='grey'>本群是这张单的抢修群：进展、处理完、验收直接在这里说</font>" if in_war_room
                       else "<font color='grey'>已拉抢修群，处理进展在抢修群里同步</font>"))
    if actions:
        els.append({"tag": "action", "actions": actions})

    if t["status"] == "draft":
        els.append(_note("负责人或时间不对，直接在群里说，比如「负责人改成 @某某」「截止改到明早 9 点」"))
    elif pending_sign:
        els.append(_note("按本群会签规则逐个签字，全部签完自动结案；有人点「不同意」就退回处理中，处理好再重新会签"))
    elif t["status"] == "resolved":
        els.append(_note("由提出人或本群验收人点验收；验收后处理过程存进经验库"))
    if footer:
        els.append(_note(footer))
    if repair:
        els.append(_note(f"{get_settings().bot_name} · 设备告警触发 · 自动派单"))
        return _card(f"{label} · 维修工单 #{tid} {t['title']}", template, els)
    return _card(f"{label} · #{tid} {t['title']}", template, els)


CHANGE_KINDS = {"assignee_open_id": "负责人变更", "due_at": "截止调整", "priority": "级别调整"}
OTHER_LABELS = {"title": "标题", "detail": "描述", "equipment": "设备", "part": "件号", "process": "工序",
                "category": "类别"}


def update_card(t: dict, before: dict, after: dict, quote: str, footer: str, event_id: int | None,
                undone_by: str = "", pulled: str = "", pulled_ok: bool = True, moved: str = "", held: str = "") -> dict:
    """工单更新：改了负责人、截止、级别以后发的分栏卡片，带撤销按钮。
    before / after 是这次改动前后的字段；quote 是更新依据（群里的原话）；undone_by 非空表示已撤销；
    pulled 是新负责人进群的情况（「李明 原来不在群里，已同步拉入本群」），pulled_ok=False 时（没拉进来）标红；
    moved 是改类别后跟进的岗位助手换了（「设备助手 → 物料助手」）；
    held 是撤销时截止改回转了延期审批的说明（截止还没改回）。"""
    kinds = [CHANGE_KINDS[k] for k in CHANGE_KINDS if k in after]
    kinds += [f"{OTHER_LABELS[k]}更新" for k in OTHER_LABELS if k in after]
    if "assignee_open_id" in after:
        old = before.get("assignee_open_id") or ""
        owner = f"{card_at(old) if old else '未定'} → {card_at(after['assignee_open_id'])}"
    else:
        owner = card_at(t.get("assignee_open_id") or "")
    if "due_at" in after:
        due = f"{tu.fmt(before.get('due_at'))} → **{tu.fmt(after['due_at'])}**"
    else:
        due = _due_text(t)
    fields = [_field("变更类型", "\n".join(kinds) or "—"), _field("负责人", owner), _field("完成节点", due)]
    if "priority" in after:
        fields.append(_field("级别", f"{before.get('priority') or '中'} → **{after['priority']}**"))
    else:
        fields.append(_field("级别", t.get("priority") or "中"))
    els: list[dict] = [{"tag": "div", "fields": fields}]
    if pulled:
        els.append(_md(f"<font color='{'grey' if pulled_ok else 'red'}'>{pulled}</font>"))
    others = []
    for k, label in OTHER_LABELS.items():
        if k not in after:
            continue
        if k == "detail":
            others.append("描述已更新")
        else:
            others.append(f"{label}：{before.get(k) or '空'} → {after[k] or '空'}")
    if moved:
        others.append(f"跟进的助手：{moved}")
    if others:
        els.append(_md("\n".join(others)))
    if quote:
        els.append(_md(f"**更新依据**\n<font color='grey'>「{quote[:200]}」</font>"))
    els.append({"tag": "hr"})
    if undone_by:
        els.append(_note(f"{undone_by} 撤销了这次改动，" + (f"其他已恢复原样；{held}" if held else "工单已恢复原样")))
    elif event_id:
        els.append({"tag": "action", "actions": [_button("撤销", {"a": "undo", "t": t["id"], "e": event_id})]})
    els.append(_note(footer))
    title = f"{'已撤销 · ' if undone_by else ''}工单更新 · #{t['id']} {t['title']}"
    return _card(title, "grey" if undone_by else "wathet", els)


APPROVAL_LOOK = {"pending": ("待审批", "orange"), "approved": ("已通过", "green"), "rejected": ("已驳回", "red"),
                 "cancelled": ("已撤回", "grey")}


def approval_card(a: dict, steps: list[dict], payload: dict, ticket_id: int, active: bool = True) -> dict:
    """审批卡（见 approvals.py）。a 是 approvals 的一行，steps 是各级 [{role, who, status, by, at, comment, since}]。
    active=False：这一级已经批过、下一级的卡发在下面了，这张只留记录，不放输入框和按钮。
    审批中且 active 时放一个表单：意见输入框 + 「同意」「驳回」「撤回」（表单提交，回调里 form_value 带意见）。"""
    label, template = APPROVAL_LOOK.get(a["status"], ("", "blue"))
    cur = next((i for i, s in enumerate(steps) if s.get("status") == "pending"), -1) if a["status"] == "pending" else -1
    if a["status"] == "pending" and not active:
        label, template = "已转下一级", "grey"
    aid = a["id"]
    els: list[dict] = [{"tag": "div", "fields": [
        _field("申请人", card_at(a.get("requester") or "") if a.get("requester") else "群里"),
        _field("类型", a["kind"]),
        _field("关联工单", f"#{ticket_id}" if ticket_id else "—"),
        _field("发起时间", tu.fmt(a.get("created_at"))),
    ]}]
    body = f"**{a['title']}**"
    if a.get("detail"):
        body += f"\n{a['detail'][:400]}"
    if payload.get("due_at") and payload.get("old_due"):
        body += f"\n截止：{tu.fmt(payload['old_due'])} → **{tu.fmt(payload['due_at'])}**"
    els.append(_md(body))
    lines = []
    for i, s in enumerate(steps):
        head = f"{i + 1}. {s['role']}　"
        by = card_at(s.get("by") or "") + (f"（{s['as']}）" if s.get("as") else "")  # 代理或代批
        if s.get("status") == "approved":
            line = head + f"✅ 同意 · {by} · {tu.fmt(s.get('at'))}"
        elif s.get("status") == "rejected":
            line = head + f"❌ 驳回 · {by} · {tu.fmt(s.get('at'))}"
        elif i == cur:
            proxy = s.get("proxy") or {}  # 代理人 -> [请假的审批人]
            line = head + "⏳ 待审批：" + (" ".join(card_at(x) + (f"（代 {'、'.join(card_at(o) for o in proxy[x])}）"
                                                               if proxy.get(x) else "") for x in s.get("who") or [])
                                         or "群主或主管代批")
        elif a["status"] == "pending":
            line = head + "<font color='grey'>等上一级</font>"
        else:
            line = head + "<font color='grey'>—</font>"
        if s.get("comment"):
            line += f"　<font color='grey'>{s['comment'][:80]}</font>"
        lines.append(line)
    els.append(_md("**审批流程**\n" + "\n".join(lines)))
    if a["status"] == "pending" and active and cur >= 0:
        def submit(text: str, act: str, kind: str) -> dict:
            b = _button(text, {"a": act, "p": aid, "s": cur}, kind)
            b.update(action_type="form_submit", name=f"{act}_{aid}_{cur}")
            return b
        els.append({"tag": "form", "name": f"approval_{aid}_{cur}", "elements": [
            {"tag": "input", "name": "comment", "max_length": 200, "width": "fill",
             "placeholder": {"tag": "plain_text", "content": "审批意见（选填）"}},
            submit("同意", "ap_ok", "primary"), submit("驳回", "ap_no", "danger"), submit("撤回", "ap_cancel", "default"),
        ]})
        els.append(_note(f"按本群审批链逐级审批（{' → '.join(s['role'] for s in steps)}），任一级驳回即结束；"
                         "撤回只限发起人或群负责人"))
    elif a["status"] == "pending":
        els.append(_note("这一级已批，最新的审批卡在下面"))
    return _card(f"{label} · 审批 A-{aid} {a['kind']}：{a['title']}", template, els)


CONSULT_LOOK = {"running": ("会商中", "purple"), "open": ("待拍板", "purple"), "decided": ("已定", "green"),
                "failed": ("没做成", "grey")}


def consult_card(c: dict, t: dict, opinions: list[tuple[str, dict]], summary: dict, head: str, deciders: str) -> dict:
    """会商卡片（见 consult.py）。c 是 consults 的一行；opinions 按发言顺序 [(助手名, {view, actions, risk, need}
    或 {error})]；summary 是 Collie 的汇总 {consensus, conflicts, options:[{title, plan, tradeoff}], next}；
    head 是第一行灰字（谁发起、谁参加）；deciders 是「@孙浩」这样的拍板人（待拍板时写在卡上）。
    待拍板：每个做法右边一个「定这个」，下面一个表单（输入框 + 「定了」）给自己写；已定：写结论，不放按钮。"""
    label, template = CONSULT_LOOK.get(c["status"], ("", "purple"))
    cid = c["id"]
    els: list[dict] = [_md(f"<font color='grey'>{head}</font>")]
    for name, o in opinions:
        els.append({"tag": "hr"})
        if o.get("error"):
            els.append(_md(f"**{name}**\n<font color='grey'>这次没给出意见（{o['error']}）</font>"))
            continue
        lines = [f"**{name}**", o.get("view") or "<font color='grey'>本岗位这边没看到要紧的</font>"]
        lines += [f"· {a}" for a in o.get("actions") or []]
        tail = "；".join(x for x in (f"风险：{o['risk']}" if o.get("risk") else "",
                                     f"还缺：{o['need']}" if o.get("need") else "") if x)
        if tail:
            lines.append(f"<font color='grey'>{tail}</font>")
        els.append(_md("\n".join(lines)))
    gist = [f"共识：{summary['consensus']}" if summary.get("consensus") else "",
            f"分歧：{summary['conflicts']}" if summary.get("conflicts") else "",
            f"不管选哪个，先做：{summary['next']}" if summary.get("next") else ""]
    if any(gist):
        els.append({"tag": "hr"})
        els.append(_md("**Collie 汇总**\n" + "\n".join(x for x in gist if x)))
    options = summary.get("options") or []
    picked = c.get("option") if c["status"] == "decided" else None
    for i, o in enumerate(options):
        mark = "✅ " if picked == i else ""
        body = f"{mark}**做法 {i + 1}：{o.get('title') or ''}**\n{o.get('plan') or ''}"
        if o.get("tradeoff"):
            body += f"\n<font color='grey'>代价：{o['tradeoff']}</font>"
        el = _md(body)
        if c["status"] == "open":
            el["extra"] = _button("定这个", {"a": "cs_pick", "c": cid, "o": i}, "primary" if i == 0 else "default")
        if i == 0:
            els.append({"tag": "hr"})
        els.append(el)
    if c["status"] == "open":
        b = _button("定了", {"a": "cs_pick", "c": cid, "o": -1}, "default")
        b.update(action_type="form_submit", name=f"cs_pick_{cid}")
        els.append({"tag": "form", "name": f"consult_{cid}", "elements": [
            {"tag": "input", "name": "conclusion", "max_length": 200, "width": "fill",
             "placeholder": {"tag": "plain_text", "content": "都不合适就写下定的做法" if options else "写下定的做法"}}, b]})
        if deciders:
            els.append(_md(f"<font color='grey'>请</font> {deciders} <font color='grey'>拍板（负责人或群负责人都能定）</font>"))
    elif c["status"] == "decided":
        els.append({"tag": "hr"})
        els.append(_md(f"**结论**　{c.get('conclusion') or ''}\n<font color='grey'>{card_at(c.get('decided_by') or '')} 定 · "
                       f"{tu.fmt(c.get('decided_at'))}</font>"))
    els.append(_note("Collie · 跨领域会商 · 结论由人定"))
    return _card(f"{label} · 会商 #{t['id']} {t['title']}", template, els)


def meeting_card(m: dict, items: list[dict], footer: str) -> dict:
    """会议待办汇总卡「{会议名} · 待办已提取」。m 是 meetings 的一行；items 每项：
    idx、kind（new 新建 / link 本群在处理的单）、ticket（工单行）、state（pending / done / skipped，已按工单现状算好）、
    at（会议里的时间点）、line（这一项下面的一句灰字，比如「已关联进行中工单 #5，验收结果自动回填」）。"""
    pending = [x for x in items if x["state"] == "pending"]
    links = sum(1 for x in items if x["kind"] == "link")
    head = (f"{tu.fmt(m['started_at'])} 开的会，" if m.get("started_at") else "") + f"整理出 {len(items)} 项" \
        + (f"，其中 {links} 项是本群在处理的单" if links else "")
    els: list[dict] = [_md(f"<font color='grey'>{head}</font>")]
    for i, x in enumerate(items, 1):
        t = x["ticket"]
        if x["state"] == "pending" and x["kind"] == "new":
            tag = "待确认"
        else:
            tag = status_label(t) if x["state"] != "skipped" else ("不关联" if x["kind"] == "link" else "不建")
        title = f"~~{t['title']}~~" if x["state"] == "skipped" else t["title"]
        src = f"会议 {x['at']}" if x.get("at") else "会议"
        lines = [f"**{i}. {title}**　<font color='grey'>#{t['id']} {tag}</font>",
                 f"责任人 {card_at(t.get('assignee_open_id') or '')}　·　节点 {_due_text(t)}　·　来源 {src}"]
        if x.get("line"):
            lines.append(f"<font color='grey'>{x['line']}</font>")
        el = _md("\n".join(lines))
        if x["state"] == "pending":
            el["extra"] = _button("不关联" if x["kind"] == "link" else "不用建",
                                  {"a": "mt_skip", "m": m["id"], "i": x["idx"]})
        els.append({"tag": "hr"})
        els.append(el)
    if pending:
        els.append({"tag": "hr"})
        els.append({"tag": "action", "actions": [_button("全部确认建单", {"a": "mt_ok", "m": m["id"]}, "primary")]})
        els.append(_note("责任人或节点不对，先在群里说（比如「#12 负责人改成 @某某」），再点全部确认"))
    els.append(_note(footer))
    name = m.get("title") or "会议"
    template = "indigo" if pending else "green" if any(x["state"] == "done" for x in items) else "grey"
    return _card(f"{name} · 待办已提取", template, els)


def plain_card(text: str, title: str = "", template: str = "blue") -> dict:
    if title:
        return _card(title, template, [_md(text)])
    return {"config": {"wide_screen_mode": True, "update_multi": True}, "elements": [_md(text)]}


def welcome_card(bot_name: str) -> dict:
    text = (
        "我会在群里帮大家盯事情：\n"
        "· 群里提到的问题、要做的事，我整理成待确认的工单，点「确认建单」后开始跟进\n"
        "· 谁接手、改到几点，大家照常在群里说，我会同步改单子\n"
        "· 到点前提醒负责人，超时提醒本群负责人\n"
        "· 处理完由提出人验收，处理办法存进经验库；下次遇到类似问题，先给出以前的做法\n"
        "· 每天固定时间发一份日报\n\n"
        f"有事直接 @{bot_name}，比如「@{bot_name} 我的待办」「@{bot_name} 左门内板开裂以前怎么处理的」。"
    )
    return _card(f"{bot_name} 已加入", "blue", [_md(text)])


def setup_welcome_card(bot_name: str, model: bool, read_all: bool, auto: bool) -> dict:
    """配置向导「试一下」发的欢迎卡片：平时的欢迎说明，加上怎么试和一个试按钮（a=setup_ping：看卡片回调通不通）。
    model：配没配模型（没配时不叫人说要办的事，只试收发）；read_all：机器人收不收得到没 @ 它的消息；auto：群里开没开自动识别。"""
    card = welcome_card(bot_name)
    example = "3 号线贴标机又卡纸了，今天下班前要修好"
    if not model:
        say = f"@{bot_name} 说句话，看我能不能回复（还没接上模型：识别建单、问答要等管理员配好模型）"
    elif read_all and auto:
        say = f"在群里说一件要办的事，比如「{example}」，群里安静十几秒后我会发一张待确认的卡片"
    else:
        say = f"@{bot_name} 说一件要办的事，比如「@{bot_name} {example}」，我会发一张待确认的卡片"
    card["elements"] += [{"tag": "hr"}, _md(f"**正在试收发（管理员在配置向导里发的）**\n1. 点下面的按钮\n2. {say}"),
                         {"tag": "action", "actions": [_button("点一下试试", {"a": "setup_ping"}, "primary")]}]
    return card


def _numbered(items: list[str]) -> str:
    return "\n".join(f"{i + 1}. {x}" for i, x in enumerate(items))


def standard_card(sd: dict) -> dict:
    """标准做法：草稿带批准按钮；批准后就是一份可查的做法。"""
    status = sd["status"]
    label = {"draft": "待批准", "approved": "标准做法", "rejected": "未采用", "superseded": "已被新版替换",
             "retired": "已停用"}.get(status, "标准做法")
    template = {"draft": "purple", "approved": "green"}.get(status, "grey")
    els = []
    if sd.get("applies"):
        els.append(_md(f"**适用**\n{sd['applies']}"))
    steps = json.loads(sd.get("steps") or "[]")
    if steps:
        els.append(_md(f"**步骤**\n{_numbered(steps)}"))
    checks = json.loads(sd.get("checks") or "[]")
    if checks:
        els.append(_md("**怎么确认处理好了**\n" + "\n".join(f"· {x}" for x in checks)))
    cautions = json.loads(sd.get("cautions") or "[]")
    if cautions:
        els.append(_md("**注意**\n" + "\n".join(f"· {x}" for x in cautions)))
    src = "、".join(f"E-{i}" for i in json.loads(sd.get("experience_ids") or "[]"))
    if sd.get("supersedes"):
        els.append(_md(f"<font color='grey'>修订 S-{sd['supersedes']}：{sd.get('reason') or ''}</font>"))
    from . import agents
    who = agents.name_of(sd.get("agent") or "")  # 知识署名：哪个岗位助手整理的
    src_line = "　".join(x for x in (f"来源经验：{src}" if src else "", f"{who}整理" if who else "") if x)
    if src_line:
        els.append(_md(f"<font color='grey'>{src_line}</font>"))
    if status == "draft":
        els.append({"tag": "action", "actions": [_button("批准", {"a": "std_ok", "s": sd["id"]}, "primary"),
                                                 _button("不采用", {"a": "std_no", "s": sd["id"]})]})
        els.append(_note("群主、群负责人或管理员可以批准。批准后，同类新问题优先推荐这份做法"))
    elif status == "approved":
        els.append(_note(f"已批准 · v{sd.get('version') or 1}"))
    elif status == "retired":
        els.append(_note("已停用，不再推荐" + (f"：{sd['retired_reason']}" if sd.get("retired_reason") else "")))
    return _card(f"{label} · S-{sd['id']} {sd['title']}", template, els)


def decision_card(d: dict, replaced: dict | None = None) -> dict:
    status = d["status"]
    label = {"active": "记下一条规矩", "revoked": "已撤销的规矩", "stopped": "已停用的规矩",
             "superseded": "已被替换的规矩"}.get(status, "规矩")
    els = [_md(d["content"])]
    if d.get("subject"):
        els.append(_md(f"**对象**　{d['subject_kind']}：{d['subject']}"))
    if d.get("reason"):
        els.append(_md(f"**为什么**\n{d['reason']}"))
    meta = (f"定的人：{card_at(d['decided_by'])}　" if d.get("decided_by") else "") + tu.fmt(d["created_at"])
    els.append(_md(f"<font color='grey'>{meta}</font>"))
    if replaced:
        els.append(_md(f"<font color='grey'>替换了 D-{replaced['id']}：{replaced['content']}</font>"))
    if d.get("superseded_by"):
        els.append(_md(f"<font color='grey'>已被 D-{d['superseded_by']} 替换</font>"))
    if status != "active" and d.get("end_reason"):
        els.append(_md(f"<font color='grey'>{'撤销' if status == 'revoked' else '停用'}原因：{d['end_reason']}</font>"))
    if status == "active":
        els.append({"tag": "action", "actions": [_button("记错了，撤销", {"a": "dec_undo", "d": d["id"]})]})
        els.append(_note("以后可以问我「这个群有哪些规矩」或「B2312 批次怎么规定的」"))
    return _card(f"{label} · D-{d['id']}", "indigo" if status == "active" else "grey", els)


def recurrence_card(label: str, value: str, hits: list[dict], standard: dict | None, source_tid: int) -> dict:
    lines = "\n".join(f"· #{h['id']} {h['title']}（{tu.local(h['created_at']).strftime('%m-%d')}，"
                      f"{status_label(h)}）" for h in hits[-6:])
    els = [_md(f"{label}「{value}」30 天内第 {len(hits)} 次出问题：\n{lines}")]
    if standard:
        els.append(_md(f"已有标准做法 S-{standard['id']}「{standard['title']}」，可以看看是不是没照着做，或者做法本身要改。"))
    else:
        els.append(_md("反复出问题，说明每次只处理了表面。建议安排一次根治：查根本原因，定长期措施。"))
    els.append({"tag": "action", "actions": [_button("建一张根治单", {"a": "rootfix", "t": source_tid}, "primary"),
                                             _button("知道了", {"a": "ack", "t": source_tid})]})
    return _card(f"反复出问题 · {value}", "red", els)


def linked_card(t: dict, origin_name: str, reason: str) -> dict:
    label = status_label(t)
    els = [{"tag": "div", "fields": [
        _field("负责人", card_at(t.get("assignee_open_id") or "")),
        _field("截止", _due_text(t)),
        _field("状态", label),
        _field("来自", origin_name or "其他群"),
    ]}]
    if reason:
        els.append(_md(f"**和本群的关系**\n{reason}"))
    if t.get("detail"):
        els.append(_md(f"<font color='grey'>{t['detail'][:200]}</font>"))
    if t["status"] in ("draft", "open", "resolved"):
        els.append({"tag": "action", "actions": [_button("和我们无关", {"a": "unlink", "t": t["id"]})]})
    els.append(_note("这张单在原群处理，进展会同步到这里；这里说的相关情况也会记到单子上"))
    return _card(f"同步 · #{t['id']} {t['title']}", "wathet" if t["status"] != "closed" else "green", els)


def war_room_summary_card(t: dict, owner: str, experience_id: int | None = None) -> dict:
    """抢修群的处理小结：结案（或撤单）后发在抢修群里。owner 是负责人的名字。"""
    closed = t["status"] == "closed"
    start = t.get("confirmed_at") or t["created_at"]
    end = t.get("resolved_at") or t.get("closed_at") or t.get("updated_at") or start
    fields = [_field("负责人", owner or "未定"), _field("用时", tu.duration(max(0, end - start)) if closed else "—"),
              _field("级别", t.get("priority") or "中"), _field("结果", "已结案" if closed else "已撤单")]
    els: list[dict] = [{"tag": "div", "fields": fields}]
    if t.get("detail"):
        els.append(_md(f"**现象**\n{t['detail'][:300]}"))
    if t.get("result"):
        els.append(_md(f"**处理**\n{t['result'][:300]}" + (f"\n原因：{t['cause'][:200]}" if t.get("cause") else "")))
    notes = json.loads(t.get("notes") or "[]")
    if notes:
        els.append(_md("**经过**\n" + "\n".join(f"· {tu.fmt(n['at'])} {n['text']}" for n in notes[-8:])))
    if experience_id:
        els.append(_md(f"<font color='grey'>处理过程已存进经验库 E-{experience_id}，以后遇到类似问题会先推荐这次的做法</font>"))
    els.append({"tag": "hr"})
    els.append(_note("这个群保留不解散，记录随时可以回来看；新的问题请回原群说"))
    return _card(f"处理小结 · #{t['id']} {t['title']}", "green" if closed else "grey", els)


def rule_review_card(d: dict, age: str, breaches: int) -> dict:
    els = [_md(f"**D-{d['id']}** {d['content']}")]
    if d.get("reason"):
        els.append(_md(f"<font color='grey'>为什么：{d['reason']}</font>"))
    extra = f"，被提醒过 {breaches} 次没照做" if breaches else ""
    els.append(_md(f"这条规矩定了 {age}{extra}。现在还在执行吗？"))
    els.append({"tag": "action", "actions": [_button("还在用", {"a": "dec_keep", "d": d["id"]}, "primary"),
                                             _button("停用", {"a": "dec_stop", "d": d["id"]})]})
    els.append(_note("定规矩的人、群负责人或管理员可以停用；停用后不再提醒、不再推荐"))
    return _card(f"规矩复查 · D-{d['id']}", "indigo", els)


def standard_review_card(sd: dict, used: int, worked: int) -> dict:
    els = [_md(f"**S-{sd['id']} {sd['title']}**（v{sd.get('version') or 1}）"),
           _md(f"最近用了 {used} 次，只有 {worked} 次管用。做法可能过时了，或者适用范围写宽了。")]
    els.append({"tag": "action", "actions": [_button("建一张修订单", {"a": "std_revise", "s": sd["id"]}, "primary"),
                                             _button("先不改", {"a": "std_keep", "s": sd["id"]})]})
    return _card(f"标准做法复查 · S-{sd['id']}", "orange", els)


def onboarding_card(name: str, chat_name: str, role: str, rules: list[str], standards: list[str],
                    contacts: list[str], open_count: int, roles: list[str] | None = None) -> dict:
    els = [_md(f"欢迎 {name} 加入「{chat_name}」。" + (f"这个群是：{role}" if role else ""))]
    if roles:
        els.append(_md("**本群的分工**\n" + "\n".join(f"· {x}" for x in roles)))
    if rules:
        els.append(_md("**这个群的规矩**\n" + "\n".join(f"· {x}" for x in rules)))
    if standards:
        els.append(_md("**常用的标准做法**\n" + "\n".join(f"· {x}" for x in standards)))
    if contacts:
        els.append(_md("**遇到问题找谁**\n" + "\n".join(f"· {x}" for x in contacts)))
    els.append(_md(f"<font color='grey'>现在有 {open_count} 张单在处理。有问题直接 @{get_settings().bot_name}，比如「540T 以前怎么处理的」。</font>"))
    return _card("新人入门", "turquoise", els)


def watch_card(title: str, summary: list[str], rows: list[dict], key: str) -> dict:
    els = []
    if summary:
        els.append(_md("\n".join(f"· {x}" for x in summary)))
    if rows:
        cols = list(rows[0].keys())[:5]
        lines = [" ｜ ".join(f"**{c}**" for c in cols)]
        for r in rows[:8]:
            lines.append(" ｜ ".join(str(r.get(c, "")) for c in cols))
        more = f"\n<font color='grey'>共 {len(rows)} 行，只列前 8 行</font>" if len(rows) > 8 else ""
        els.append(_md("\n".join(lines) + more))
    els.append({"tag": "action", "actions": [_button("建单跟进", {"a": "watch_ticket", "w": key}, "primary")]})
    els.append(_note("数据来自业务系统的只读查询；条件和频率在监控配置里改"))
    return _card(f"风险预警 · {title}", "red", els)
