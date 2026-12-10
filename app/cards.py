"""消息卡片（飞书卡片 JSON 1.0）。按钮的 value 统一是 {"a": 动作, "t": 工单号, "e": 记录号}，回调见 events.py。"""

import json

from . import timeutil as tu
from .feishu import card_at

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


def ticket_card(t: dict, footer: str = "") -> dict:
    label, template = STATUS.get(t["status"], ("", "blue"))
    tid = t["id"]
    els: list[dict] = []
    els.append({"tag": "div", "fields": [
        _field("负责人", card_at(t.get("assignee_open_id") or "")),
        _field("截止", _due_text(t)),
        _field("级别", t.get("priority") or "中"),
        _field("提出", card_at(t.get("reporter_open_id") or "") if t.get("reporter_open_id") else "—"),
    ]})
    if t.get("detail"):
        els.append(_md(t["detail"][:600]))
    tags = "　".join(x for x in (t.get("equipment"), t.get("part"), t.get("process")) if x)
    if tags:
        els.append(_md(f"<font color='grey'>{tags}</font>"))
    notes = json.loads(t.get("notes") or "[]")
    if notes:
        lines = "\n".join(f"· {tu.fmt(n['at'])} {n['text']}" for n in notes[-3:])
        els.append(_md(f"**进展**\n{lines}"))
    if t.get("result") and t["status"] in ("resolved", "closed"):
        cause = f"\n原因：{t['cause']}" if t.get("cause") else ""
        els.append(_md(f"**处理结果**\n{t['result']}{cause}"))
    if t.get("similar") and t["status"] in ("draft", "open"):
        els.append(_md(f"**以前类似的**\n{t['similar']}"))

    actions: list[dict] = []
    if t["status"] == "draft":
        actions = [_button("确认建单", {"a": "confirm", "t": tid}, "primary"),
                   _button("不用建单", {"a": "drop", "t": tid})]
    elif t["status"] == "open":
        actions = [_button("处理完了", {"a": "resolve", "t": tid}, "primary"),
                   _button("延后 1 小时", {"a": "snooze1h", "t": tid}),
                   _button("延到明早 9 点", {"a": "snooze_morning", "t": tid})]
    elif t["status"] == "resolved":
        actions = [_button("验收通过", {"a": "accept", "t": tid}, "primary"),
                   _button("退回重做", {"a": "reject", "t": tid}, "danger")]
    if actions:
        els.append({"tag": "action", "actions": actions})

    if t["status"] == "draft":
        els.append(_note("负责人或时间不对，直接在群里说，比如「负责人改成 @某某」「截止改到明早 9 点」"))
    elif t["status"] == "resolved":
        els.append(_note("由提出人或本群验收人点验收；验收后处理过程存进经验库"))
    if footer:
        els.append(_note(footer))
    return _card(f"{label} · #{tid} {t['title']}", template, els)


def notice_card(text: str, ticket_id: int, event_id: int | None) -> dict:
    """自动改了负责人、截止时间之后发的说明，带撤销按钮。"""
    els = [_md(text)]
    if event_id:
        els.append({"tag": "action", "actions": [_button("撤销", {"a": "undo", "t": ticket_id, "e": event_id})]})
    return {"config": {"wide_screen_mode": True, "update_multi": True}, "elements": els}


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
