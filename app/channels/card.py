"""卡片的中间结构：一张卡片用 Card 描述，各平台各自渲染。

飞书渲染成卡片 JSON 1.0（to_feishu）；钉钉、企业微信各自渲染（channels/dingtalk.py、wecom.py）；
平台不支持的按钮、输入框退化成文字指令「回复 1 确认建单」（to_text）。

cards.py 现在仍直接生成飞书卡片 JSON（这样飞书发出去的卡片和以前一个字节都不差），
用到的只有下面这些元素，from_feishu 能原样转成 Card，to_feishu 再转回去内容不变：
  header（标题 + 颜色）、div（lark_md 文字，可带一个 extra 按钮；或 fields 分栏）、hr、note、
  action（一排按钮，value 是回调数据）、form（输入框 + 提交按钮）。
新写的卡片可以直接用 Card 拼。文字里的 @ 和颜色是飞书写法，见 markup.py。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import markup


@dataclass
class Button:
    text: str
    value: dict                 # 回调数据：{"a": 动作, "t": 工单号, ...}，见 events.on_card_action
    style: str = "default"      # default / primary / danger
    submit: str = ""            # 表单提交按钮：飞书按钮的 name；空串是普通按钮


@dataclass
class Input:
    name: str                   # 回调里 _form 的键：comment、conclusion
    placeholder: str = ""
    max_length: int = 200


@dataclass
class Markdown:
    text: str
    button: Button | None = None    # 右边一个按钮（会商卡的「定这个」）


@dataclass
class Fields:
    items: list[tuple[str, str]]    # [(标题, 内容)]，两列排


@dataclass
class Divider:
    pass


@dataclass
class Note:
    text: str                       # 灰色小字，纯文字


@dataclass
class Actions:
    buttons: list[Button]


@dataclass
class Form:
    name: str
    inputs: list[Input]
    buttons: list[Button]


Block = Markdown | Fields | Divider | Note | Actions | Form


@dataclass
class Card:
    title: str = ""
    color: str = "blue"             # 飞书模板颜色：blue、wathet、turquoise、green、orange、red、purple、grey……
    blocks: list = field(default_factory=list)
    wide: bool = True
    shared: bool = True             # 所有人看到同一张（飞书 update_multi）

    def buttons(self) -> list[Button]:
        """卡片上所有按钮（按出现顺序，表单里的也算），退化成文字时按这个顺序编号。"""
        out: list[Button] = []
        for b in self.blocks:
            if isinstance(b, Markdown) and b.button:
                out.append(b.button)
            elif isinstance(b, (Actions, Form)):
                out.extend(b.buttons)
        return out

    def inputs(self) -> list[Input]:
        return [i for b in self.blocks if isinstance(b, Form) for i in b.inputs]


def of(card) -> Card:
    """飞书卡片 JSON 或 Card，统一成 Card。"""
    return card if isinstance(card, Card) else from_feishu(card or {})


# ---------- 飞书卡片 JSON 1.0 ----------

_FIELD = re.compile(r"^\*\*(.+?)\*\*\n(.*)$", re.S)


def _plain(node) -> str:
    return str((node or {}).get("content") or "") if isinstance(node, dict) else str(node or "")


def _button_from(el: dict) -> Button:
    v = el.get("value")
    return Button(_plain(el.get("text")), v if isinstance(v, dict) else {}, el.get("type") or "default",
                  el.get("name") or "" if el.get("action_type") == "form_submit" else "")


def from_feishu(d: dict) -> Card:
    head = d.get("header") or {}
    c = Card(title=_plain(head.get("title")), color=head.get("template") or "blue",
             wide=bool((d.get("config") or {}).get("wide_screen_mode", True)),
             shared=bool((d.get("config") or {}).get("update_multi", True)))
    for el in d.get("elements") or []:
        tag = el.get("tag")
        if tag == "div" and el.get("fields"):
            items = []
            for f in el["fields"]:
                text = _plain(f.get("text"))
                m = _FIELD.match(text)
                items.append((m.group(1), m.group(2)) if m else ("", text))
            c.blocks.append(Fields(items))
        elif tag == "div":
            extra = el.get("extra")
            c.blocks.append(Markdown(_plain(el.get("text")),
                                     _button_from(extra) if isinstance(extra, dict) and extra.get("tag") == "button" else None))
        elif tag == "markdown":
            c.blocks.append(Markdown(str(el.get("content") or "")))
        elif tag == "hr":
            c.blocks.append(Divider())
        elif tag == "note":
            c.blocks.append(Note(" ".join(_plain(x) for x in el.get("elements") or [])))
        elif tag == "action":
            c.blocks.append(Actions([_button_from(b) for b in el.get("actions") or [] if b.get("tag") == "button"]))
        elif tag == "form":
            inputs, buttons = [], []
            for x in el.get("elements") or []:
                if x.get("tag") == "input":
                    inputs.append(Input(x.get("name") or "", _plain(x.get("placeholder")), int(x.get("max_length") or 200)))
                elif x.get("tag") == "button":
                    buttons.append(_button_from(x))
            c.blocks.append(Form(el.get("name") or "", inputs, buttons))
    return c


def _button_json(b: Button) -> dict:
    d = {"tag": "button", "text": {"tag": "plain_text", "content": b.text}, "type": b.style, "value": b.value}
    if b.submit:
        d.update(action_type="form_submit", name=b.submit)
    return d


def to_feishu(c: Card) -> dict:
    els: list[dict] = []
    for b in c.blocks:
        if isinstance(b, Markdown):
            el = {"tag": "div", "text": {"tag": "lark_md", "content": b.text}}
            if b.button:
                el["extra"] = _button_json(b.button)
            els.append(el)
        elif isinstance(b, Fields):
            els.append({"tag": "div", "fields": [
                {"is_short": True, "text": {"tag": "lark_md", "content": f"**{k}**\n{v}" if k else v}} for k, v in b.items]})
        elif isinstance(b, Divider):
            els.append({"tag": "hr"})
        elif isinstance(b, Note):
            els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": b.text}]})
        elif isinstance(b, Actions):
            els.append({"tag": "action", "actions": [_button_json(x) for x in b.buttons]})
        elif isinstance(b, Form):
            els.append({"tag": "form", "name": b.name, "elements": [
                *({"tag": "input", "name": i.name, "max_length": i.max_length, "width": "fill",
                   "placeholder": {"tag": "plain_text", "content": i.placeholder}} for i in b.inputs),
                *(_button_json(x) for x in b.buttons)]})
    card = {"config": {"wide_screen_mode": c.wide, "update_multi": c.shared}, "elements": els}
    if c.title:
        card["header"] = {"title": {"tag": "plain_text", "content": c.title[:100]}, "template": c.color}
    return {k: card[k] for k in ("config", "header", "elements") if k in card}


# ---------- 退化成文字（不支持卡片按钮的平台） ----------

def to_text(c: Card, md=markup.plain, numbered: bool = True) -> tuple[str, list[Button]]:
    """卡片写成一段文字，按钮写成「回复 1 确认建单」。返回（文字, 编号对应的按钮，第 1 个是 buttons[0]）。
    md(text) 把飞书写法的文字换成目标平台的写法（默认纯文字）。
    带输入框的按钮写成「回复 1 加一句意见」：用户回「1 同意，注意二次确认」时，「1」后面的话就是输入框的内容。
    回复和按钮的对应由渠道记下来（第 28、29 项），收到「1」时按对应的按钮回调 events.on_card_action。"""
    lines: list[str] = []
    if c.title:
        lines.append(f"【{c.title}】")
    for b in c.blocks:
        if isinstance(b, Markdown):
            if b.text.strip():
                lines.append(md(b.text))
        elif isinstance(b, Fields):
            lines.append("\n".join(f"{md(k)}：{md(v).replace(chr(10), '；')}" if k else md(v) for k, v in b.items))
        elif isinstance(b, Divider):
            lines.append("—")
        elif isinstance(b, Note):
            lines.append(md(b.text))
    buttons = c.buttons() if numbered else []
    if buttons:
        has_input = bool(c.inputs())
        opts = []
        for i, x in enumerate(buttons, 1):
            tail = "（后面可以接一句意见）" if has_input and x.submit else ""
            opts.append(f"回复 {i} {x.text}{tail}")
        lines.append("\n".join(opts))
    return "\n".join(x for x in lines if x), buttons


_REPLY = re.compile(r"^\s*(?:回复\s*)?(\d{1,2})(?:[\s,，.。:：、]+(.*))?$", re.S)


def parse_reply(text: str) -> tuple[int, str] | None:
    """「1」「回复 2」「1 同意，注意二次确认」-> (编号, 后面的话)；不是这种格式返回 None。"""
    m = _REPLY.match(text or "")
    if not m:
        return None
    return int(m.group(1)), (m.group(2) or "").strip()
