"""转交：工单换负责人时，把这张单到现在的情况（现象、已做、卡在哪、下一步）写成交接摘要，记进进展，@ 新负责人。

入口是 tickets.update：改了负责人、单子已经确认（处理中或待验收）、原来有负责人，就在后台跑 handover()。
群聊识别（「这单转给李明」）、@Collie（transfer_ticket 工具）、多维表里改负责人都会走到这里。
写摘要要调模型，放后台跑；模型失败就只说「现在由你负责」，不挡着转交本身。
摘要发出前单子又被改派或撤销了（撤销改派、又转给别人），这份摘要就不发，免得 @ 错人。
"""

import json
import logging
import re

from . import channels, db, llm, people, prompts
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

KEYS = (("symptom", "现象"), ("done", "已做"), ("stuck", "卡在哪"), ("next", "下一步"))
# 「具体做法材料未提及」这类半句：摘要是给人看的，不该提到「材料」
NO_INFO = re.compile(r"[，,；;]?[^，,；;。]*材料(?:里|中)?(?:未|没有?|并未)(?:提及|提到|写|说明|给出)[^，,；;。]*")
# 模型看不出来时会写的占位话，当成空的
EMPTY = {"材料里没提到", "材料中没提到", "没提到", "无", "暂无", "没有", "不清楚", "未提及", "-"}
NOTE_LIMIT = 400  # 交接摘要记进进展时的长度上限（普通进展 200 字）


def wants(t: dict, old: str, new: str) -> bool:
    """要不要写交接摘要：已确认的单、原来有负责人、换成了另一个人。第一次指定负责人不写（还没有可交接的）。"""
    return bool(old and new and old != new and t.get("status") in ("open", "resolved"))


async def _messages(t: dict) -> list[dict]:
    """和这张单有关的群消息：起因消息、回复在卡片下的、抢修群里的、群里提到「#单号」的，按时间排，最多 60 条。"""
    from .knowledge import _related_messages
    rows = {m["message_id"]: m for m in await _related_messages(t, 40)}
    if t.get("war_room"):  # 抢修群里说的都是这张单的事
        for m in await db.fetchall("SELECT * FROM (SELECT * FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT 30) m "
                                   "ORDER BY id", (t["war_room"],)):
            rows.setdefault(m["message_id"], m)
    for m in await db.fetchall("SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND created_at>=? AND text LIKE ? "
                               "ORDER BY id DESC LIMIT 10) m ORDER BY id", (t["chat_id"], t["created_at"], f"%#{t['id']}%")):
        rows.setdefault(m["message_id"], m)
    return sorted(rows.values(), key=lambda m: (m["created_at"], m["id"]))[-60:]


async def _material(t: dict, old: str, new: str) -> str:
    from .cards import STATUS
    from .tickets import collaborators_of
    chat = t["chat_id"]
    name = people.name_of
    lines = [
        f"工单 #{t['id']}：{t['title']}（{STATUS.get(t['status'], ('',))[0]}，级别 {t.get('priority') or '中'}，"
        f"类别 {t.get('category') or '未分'}）",
        f"描述：{t.get('detail') or '无'}",
        f"设备：{t.get('equipment') or '无'}；件号：{t.get('part') or '无'}；工序：{t.get('process') or '无'}",
        f"建单：{tu.fmt_model(t.get('created_at'))}；截止：{tu.fmt_model(t.get('due_at'))}",
        f"提出人：{await name(t.get('reporter_open_id') or '', chat) or '无'}；"
        f"原负责人：{await name(old, chat)}；新负责人：{await name(new, chat)}",
    ]
    collab = [await name(x, chat) for x in collaborators_of(t) if x != old]
    if collab:
        lines.append("协办：" + "、".join(collab))
    if t.get("instructions"):
        lines.append(f"处置要求：{t['instructions']}")
    if t.get("result"):
        lines.append(f"处理结果（待验收）：{t['result']}" + (f"；原因：{t['cause']}" if t.get("cause") else ""))
    notes = json.loads(t.get("notes") or "[]")
    lines.append("进展：")
    lines += [f"{tu.fmt_model(n['at'])} {n['text']}" for n in notes] or ["无"]
    if t.get("similar"):
        lines.append("以前类似的（卡片上给过的参考）：")
        lines.append(t["similar"].replace("**", ""))
    lines.append("相关群消息：")
    msgs = await _messages(t)
    for m in msgs:
        who = await name(m["sender_open_id"], m["chat_id"]) if m["sender_type"] == "user" else "机器人"
        lines.append(f"{tu.fmt_model(m['created_at'])} {who or '某人'}：{(m['text'] or '')[:300]}")
    if not msgs:
        lines.append("无")
    return "\n".join(lines)


async def summarize(t: dict, old: str, new: str) -> dict | None:
    """调模型写交接摘要，返回 {symptom, done, stuck, next}；失败返回 None。"""
    material = await _material(t, old, new)
    try:
        data = await llm.json_call(prompts.TRANSFER_SYSTEM, material, purpose="transfer")
    except llm.LLMError as e:
        log.warning("#%s 交接摘要没写成：%s", t["id"], e)
        return None
    out = {}
    for k, _ in KEYS:
        v = data.get(k)
        if isinstance(v, list):  # 模型有时给成数组
            v = "；".join(str(x) for x in v if x)
        v = _drop_unknown_refs(str(v or "").strip(), material)
        v = NO_INFO.sub("", v).strip("，,；; ").rstrip("。")[:120]
        out[k] = "" if v in EMPTY else v  # 「卡在哪：材料里没提到」读着像出错，看不出来就不写这一行
    return out if any(out.values()) else None


def _drop_unknown_refs(text: str, material: str) -> str:
    """去掉材料里没有的参考编号（模型会照抄提示词里的「可参考 S-2」）。"""
    return re.sub(r"[，,；;]?\s*[（(]?(?:可)?参考\s*((S|E|DOC)-\d+)[)）]?", lambda m: m.group(0) if m.group(1) in material else "",
                  text).strip("，,；; ")


def lines(summary: dict) -> list[str]:
    """「现象：……」这样一项一行，空的不要。"""
    return [f"{label}：{summary[k]}" for k, label in KEYS if summary.get(k)]


async def handover(tid: int, event_id: int, old: str, new: str, actor: str, proxy: str = "") -> None:
    """后台任务：写交接摘要，记进进展（事件 transfer），在工单卡片下 @ 新负责人。
    proxy：新负责人在请假时 tickets.update 写好的「（孙浩请假到 12-19，@李明 代理）」，跟在「现在由你负责」后面。"""
    from . import tickets
    t = await tickets.get(tid)
    if not t:
        return
    summary = await summarize(t, old, new)
    t = await tickets.get(tid)
    ev = await db.fetchone("SELECT undone FROM ticket_events WHERE id=?", (event_id,))
    if not t or t["assignee_open_id"] != new or t["status"] not in ("open", "resolved") or (ev and ev["undone"]):
        log.info("#%s 写摘要期间又改了负责人或撤销了，交接摘要不发", tid)
        return
    chat = t["chat_id"]
    old_name = await people.name_of(old, chat)
    head = (f"{channels.at(new)} #{tid}「{t['title']}」现在由你负责（原负责人 {old_name}）{proxy}，"
            f"截止 {tu.fmt(t.get('due_at'))}。")
    if not summary:
        await tickets.say(t, head)
        return
    new_name = await people.name_of(new, chat)
    await tickets.add_note(tid, f"交接（{old_name} → {new_name}）：" + "；".join(lines(summary)), "bot",
                           limit=NOTE_LIMIT, kind="transfer",
                           detail={"from": old, "to": new, "update": event_id, "by": actor, "summary": summary})
    t = await tickets.get(tid)
    await tickets.say(t, head + "交接摘要：\n" + "\n".join(f"· {x}" for x in lines(summary)) +
                      f"\n有不清楚的问 {old_name}，或者 @{get_settings().bot_name} 问这张单。")
