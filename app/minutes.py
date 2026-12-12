"""会议妙记：群里有人发了妙记链接，就读妙记的总结、待办和逐字稿，把会上定下要跟进的事整理成待确认工单。

需要应用有妙记读取权限，并且这条妙记对应用可见（妙记所有者把它分享给应用，或企业开了相应的权限范围）。
"""

import logging
import re

from . import bg, db, feishu, llm, people, tickets
from . import timeutil as tu

log = logging.getLogger(__name__)

LINK = re.compile(r"https?://[\w.-]+\.(?:feishu\.cn|larksuite\.com)/minutes/([A-Za-z0-9]+)")
MAX_ITEMS = 8

SYSTEM = """你在整理一场会议（飞书妙记）里定下来、会后要跟进的事。只输出 JSON：{"items": [...]}
每一项的字段：
- title：15 字以内，写清对象和要做的事
- detail：一两句，要做什么、为什么、标准是什么
- assignee：会上明确由谁负责时填 P 编号，对不上群成员就留空
- due：会上说了时间才填，格式「YYYY-MM-DD HH:MM」，「明早」「下班前」按会议时间推算
- priority：高 / 中 / 低
- category：质量 / 设备 / 物料 / 安全 / 工艺 / 其他
- equipment、part、process：设备或产线、件号或零件名、工序或位置，没有就空字符串
只收会上明确定下、需要会后有人去做的事。讨论过但没定的、当场已经办完的，都不收。最多 8 项。不编造人名、时间和编号。"""


def find_tokens(text: str) -> list[str]:
    out: list[str] = []
    for tok in LINK.findall(text or ""):
        if tok not in out:
            out.append(tok)
    return out[:2]


async def handle(chat_id: str, message_id: str, text: str, sender: str = "") -> bool:
    """消息里有妙记链接就接手处理，返回 True。同一条妙记在同一个群只处理一次。"""
    tokens = find_tokens(text)
    for tok in tokens:
        new = await db.insert_ignore("INSERT OR IGNORE INTO minutes_seen(minute_token, chat_id, created_at) VALUES(?,?,?)",
                                     (tok, chat_id, tu.now()))
        if new:
            bg.spawn(process(chat_id, message_id, tok, sender), f"minutes_{tok}")
    return bool(tokens)


def _clip(text: str, head: int = 5000, tail: int = 10000) -> str:
    """逐字稿太长时留开头和结尾（结论和分工多在后面）。"""
    if len(text) <= head + tail:
        return text
    return text[:head] + "\n……（中间省略）……\n" + text[-tail:]


async def process(chat_id: str, message_id: str, token: str, sender: str = "") -> None:
    title, summary, transcript, created = "", "", "", 0
    todos: list[dict] = []
    errors: list[str] = []
    try:
        info = await feishu.minute_info(token)
        title = info.get("title") or ""
        created = int(int(info.get("create_time") or 0) / 1000)
    except feishu.FeishuError as e:
        errors.append(str(e))
    try:
        art = await feishu.minute_artifacts(token)
        summary = art.get("summary") or ""
        todos = [t for t in (art.get("minute_todos") or []) if not t.get("is_done")]
    except feishu.FeishuError as e:
        errors.append(str(e))
    try:
        transcript = await feishu.minute_transcript(token)
    except feishu.FeishuError as e:
        errors.append(str(e))
    if not (summary or todos or transcript):
        log.warning("读妙记 %s 失败：%s", token, "；".join(errors))
        await _reply(message_id, "这条妙记我打不开。需要妙记所有者把它分享给我，或者管理员给应用开通妙记读取权限。")
        return

    await people.ensure_chat(chat_id)
    members = await people.members(chat_id)
    members = members[:120]
    code_of = {m["open_id"]: f"P{i + 1}" for i, m in enumerate(members)}
    oid_of = {v: k for k, v in code_of.items()}
    todo_lines = "\n".join(f"· {t.get('content', '')}（妙记标的负责人：{'、'.join(t.get('assignees') or []) or '无'}）"
                           for t in todos) or "（无）"
    user = "\n".join([
        f"现在：{tu.now_for_model()}",
        f"会议：{title or '（无标题）'}，开始于 {tu.fmt_model(created) if created else '未知'}",
        "群成员：",
        *[f"{code_of[m['open_id']]} {m['name']}" for m in members],
        "",
        f"妙记总结：{summary or '（无）'}",
        f"妙记识别的待办：\n{todo_lines}",
        "",
        "逐字稿：",
        _clip(transcript) or "（无）",
    ])
    try:
        data = await llm.json_call(SYSTEM, user, purpose="minutes")
    except llm.LLMError as e:
        log.error("整理妙记 %s 出错：%s", token, e)
        await _reply(message_id, "妙记读到了，但整理待办时模型出错，稍后再发一次链接试试。")
        await db.execute("DELETE FROM minutes_seen WHERE minute_token=? AND chat_id=?", (token, chat_id))
        return
    items = [x for x in (data.get("items") or []) if isinstance(x, dict) and x.get("title")][:MAX_ITEMS]
    if not items:
        await _reply(message_id, f"看完了「{title or '这场会'}」，没找到会后需要跟进的事。")
        return
    await _reply(message_id, f"从「{title or '这场会'}」里整理出 {len(items)} 项待办，下面逐项点「确认建单」。")
    for x in items:
        await tickets.create(
            chat_id, title=str(x["title"]), detail=str(x.get("detail") or ""), priority=str(x.get("priority") or "中"),
            category=str(x.get("category") or ""), equipment=str(x.get("equipment") or ""),
            part=str(x.get("part") or ""), process=str(x.get("process") or ""),
            assignee=oid_of.get(str(x.get("assignee") or ""), ""), reporter=sender, due_at=tu.parse(x.get("due")),
            status="draft", source="meeting", source_message_ids=[message_id], reply_to=message_id)


async def _reply(message_id: str, text: str) -> None:
    try:
        await feishu.reply_text(message_id, text)
    except feishu.FeishuError as e:
        log.warning("回复妙记消息失败：%s", e)
