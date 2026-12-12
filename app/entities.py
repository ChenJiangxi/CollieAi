"""对象档案：设备、件号、客户、项目、供应商，各有一个标准名和若干别名。

工单、经验、规矩里的设备和件号写进库之前先换成标准名，这样「540T」「540T 压力机」「冲压 B 线 540T」
会算成同一台，复发统计、谁懂什么、看板才准。

- 认得的写法（标准名或别名，去掉空格和符号后相同；或者文字里包含一个不少于 3 个字的别名）换成标准名
- 不认得的设备、件号自动建档，以后群负责人可以说「540T 就是冲压 B 线 540T」把两个合并
"""

import json
import logging

from . import db
from . import timeutil as tu
from .expertise import norm

log = logging.getLogger(__name__)

KINDS = ("设备", "件号", "客户", "项目", "供应商")
FIELD_KIND = {"equipment": "设备", "part": "件号"}


async def all_of(kind: str) -> list[dict]:
    return await db.fetchall("SELECT * FROM entities WHERE kind=? ORDER BY name", (kind,))


def _names(e: dict) -> list[str]:
    return [e["name"], *json.loads(e.get("aliases") or "[]")]


async def resolve(kind: str, text: str) -> dict | None:
    key = norm(text)
    if not key:
        return None
    rows = await all_of(kind)
    for e in rows:
        if any(norm(n) == key for n in _names(e)):
            return e
    best, best_len = None, 0  # 文字里包含某个别名（取最长的那个）
    for e in rows:
        for n in _names(e):
            nn = norm(n)
            if len(nn) >= 3 and nn in key and len(nn) > best_len:
                best, best_len = e, len(nn)
    if best:
        return best
    if len(key) >= 2:  # 简称：「西南」只被一个档案的名字或别名包含，就是它
        hits = [e for e in rows if any(key in norm(n) for n in _names(e))]
        if len(hits) == 1:
            return hits[0]
    return None


async def canonical(kind: str, text: str, create: bool = True) -> str:
    """换成标准名；不认得就建档（create=True）并原样返回。"""
    text = (text or "").strip()
    if not text:
        return ""
    e = await resolve(kind, text)
    if e:
        return e["name"]
    if create:
        await db.execute("INSERT OR IGNORE INTO entities(kind, name, created_at) VALUES(?,?,?)", (kind, text, tu.now()))
    return text


async def canonical_fields(d: dict) -> dict:
    """把 dict 里的 equipment、part 换成标准名（原地改并返回）。"""
    for field, kind in FIELD_KIND.items():
        if d.get(field):
            d[field] = await canonical(kind, d[field])
    return d


async def merge(kind: str, keep: str, other: str) -> tuple[bool, str]:
    """把 other 并进 keep：other 和它的别名都变成 keep 的别名，历史记录里的写法统一改成 keep。"""
    a = await resolve(kind, keep) or None
    if not a:
        await db.execute("INSERT OR IGNORE INTO entities(kind, name, created_at) VALUES(?,?,?)", (kind, keep.strip(), tu.now()))
        a = await db.fetchone("SELECT * FROM entities WHERE kind=? AND name=?", (kind, keep.strip()))
    b = await resolve(kind, other)
    if b and b["id"] == a["id"]:
        return False, f"「{other}」已经是「{a['name']}」的别名了"
    names = set(_names(a)) | {other.strip()}
    if b:
        names |= set(_names(b))
        await db.execute("DELETE FROM entities WHERE id=?", (b["id"],))
    names.discard(a["name"])
    await db.execute("UPDATE entities SET aliases=? WHERE id=?", (json.dumps(sorted(names), ensure_ascii=False), a["id"]))
    field = {"设备": "equipment", "件号": "part"}.get(kind)
    if field:  # 历史记录统一写法
        for table in ("tickets", "experiences", "standards", "decisions"):
            for n in names:
                await db.execute(f"UPDATE {table} SET {field}=? WHERE {field}=?", (a["name"], n))
    return True, f"以后「{'」「'.join(sorted(names))}」都算「{a['name']}」"


async def profile(kind: str, text: str, chat_ids: list[str] | None) -> dict | None:
    """一个设备或件号的档案：历次问题、处理人、标准做法、相关规矩。"""
    from . import expertise

    e = await resolve(kind, text)
    name = e["name"] if e else text.strip()
    field = {"设备": "equipment", "件号": "part"}.get(kind)
    if not field:  # 客户、项目、供应商：看约定，以及标题、描述里提到它的单
        scope, sp = "", []
        if chat_ids is not None:
            if not chat_ids:
                return None
            scope = f" AND chat_id IN ({','.join('?' * len(chat_ids))})"
            sp = list(chat_ids)
        names = _names(e) if e else [name]
        decs = await db.fetchall(f"SELECT id, content, reason, status FROM decisions WHERE subject_kind=? AND subject=?{scope}",
                                 [kind, name, *sp])
        like = " OR ".join("(title || detail) LIKE ?" for _ in names)
        rows = await db.fetchall(f"SELECT id, title, status, created_at FROM tickets WHERE ({like}) AND status!='dropped'"
                                 f"{scope} ORDER BY id DESC LIMIT 10", [*(f"%{n}%" for n in names), *sp])
        return {"名称": name, "类型": kind, "别名": names[1:],
                "约定": [f"D-{d['id']} {d['content']}" + (f"（为什么：{d['reason']}）" if d["reason"] else "")
                         + ("" if d["status"] == "active" else "（已停用）") for d in decs],
                "提到它的单": [{"单号": t["id"], "标题": t["title"], "日期": tu.fmt_model(t["created_at"])[:10],
                                "状态": t["status"]} for t in rows]}
    scope, sp = "", []
    if chat_ids is not None:
        if not chat_ids:
            return None
        scope = f" AND chat_id IN ({','.join('?' * len(chat_ids))})"
        sp = list(chat_ids)
    rows = await db.fetchall(f"SELECT * FROM tickets WHERE {field}=? AND status!='dropped'{scope} ORDER BY created_at DESC LIMIT 30",
                             [name, *sp])
    stds = await db.fetchall(f"SELECT id, title, version FROM standards WHERE {field}=? AND status='approved'{scope}",
                             [name, *sp])
    decs = await db.fetchall(f"SELECT id, content FROM decisions WHERE {field}=? AND status='active'{scope}", [name, *sp])
    experts = await expertise.experts_for(**{field: name}, chat_ids=chat_ids)
    from . import people
    return {
        "名称": name, "类型": kind, "别名": _names(e)[1:] if e else [],
        "问题次数": len(rows), "近 30 天": sum(1 for t in rows if t["created_at"] > tu.now() - 30 * 86400),
        "历次问题": [{"单号": t["id"], "标题": t["title"], "日期": tu.fmt_model(t["created_at"])[:10],
                      "状态": t["status"], "处理": t["result"][:60]} for t in rows[:10]],
        "处理过的人": [{"人": await people.name_of(p["open_id"]), "次数": p["count"]} for p in experts[:5]],
        "标准做法": [f"S-{s['id']} {s['title']}（v{s['version']}）" for s in stds],
        "相关规矩": [f"D-{d['id']} {d['content']}" for d in decs],
    }
