"""新人入门：有人进群时发一张入门卡片——这个群是做什么的、在用的规矩、常用的标准做法、遇到问题找谁。
也可以 @Collie「我是新来的」随时再看。"""

import logging
from collections import defaultdict

from . import cards, channels, db, decisions, people, roles

log = logging.getLogger(__name__)


async def card_for(chat_id: str, name: str) -> dict:
    chat = await people.ensure_chat(chat_id)
    s = people.settings_of(chat)
    rules = [f"D-{d['id']} {d['content']}" for d in (await decisions.active_in_chat(chat_id, 5))]
    scope = await people.knowledge_chats(chat_id)
    stds = await db.fetchall(f"SELECT id, title FROM standards WHERE status='approved' AND chat_id IN "
                             f"({','.join('?' * len(scope))}) ORDER BY CASE WHEN chat_id=? THEN 0 ELSE 1 END, "
                             "approved_at DESC LIMIT 4", [*scope, chat_id])  # 本群自己的排前面
    # 本群近 180 天谁处理哪类问题最多
    rows = await db.fetchall("SELECT assignee_open_id, equipment, part, category FROM tickets WHERE chat_id=? AND "
                             "status='closed' AND assignee_open_id!='' ORDER BY closed_at DESC LIMIT 300", (chat_id,))
    by_person: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        key = r["equipment"] or r["part"] or r["category"]
        if key:
            by_person[r["assignee_open_id"]][key] += 1
    contacts = []
    for oid, areas in sorted(by_person.items(), key=lambda x: -sum(x[1].values()))[:4]:
        top = "、".join(a for a, _ in sorted(areas.items(), key=lambda x: -x[1])[:3])
        contacts.append(f"{await people.name_of(oid, chat_id)}：{top}")
    open_count = await db.fetchone("SELECT COUNT(*) AS n FROM tickets WHERE chat_id=? AND status='open'", (chat_id,))
    return cards.onboarding_card(name, (chat or {}).get("name") or "本群", s.get("role") or "", rules,
                                 [f"S-{x['id']} {x['title']}" for x in stds], contacts, (open_count or {}).get("n", 0),
                                 await roles.describe(chat_id))


async def welcome(chat_id: str, users: list[dict]) -> None:
    """users：[{open_id, name}]，飞书「用户进群」事件里来的。"""
    if not users:
        return
    await people.ensure_chat(chat_id, force=True)
    names = "、".join(u.get("name") or "新同事" for u in users[:5])
    try:
        await channels.send_card(chat_id, await card_for(chat_id, names))
    except channels.ChannelError as e:
        log.warning("发入门卡片失败：%s", e)
