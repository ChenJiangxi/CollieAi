"""对象档案：设备、件号、客户、项目、供应商，各有一个标准名和若干别名。

工单、经验、规矩里的设备和件号写进库之前先换成标准名，这样「540T」「540T 压力机」「冲压 B 线 540T」
会算成同一台，复发统计、谁懂什么、看板才准。

- 认得的写法（标准名或别名，去掉空格和符号后相同；或者文字里包含一个不少于 3 个字的别名，
  别名两头不能紧挨着字母数字，免得件号 B23125 被认成 B2312）换成标准名
- 整条线、整个车间（名字以「线」「车间」「工段」结尾的设备档案）不靠包含来认：「冲压 B 线 拆垛机」是 B 线上的一台设备，
  不能算成「冲压 B 线」，否则线上各台设备的告警、复发、谁懂什么都会混成一台
- 不认得的设备、件号自动建档，以后群负责人可以说「540T 就是冲压 B 线 540T」把两个合并
"""

import json
import re

from . import bg, db, fulltext
from . import timeutil as tu
from .expertise import norm


KINDS = ("设备", "件号", "客户", "项目", "供应商")
FIELD_KIND = {"equipment": "设备", "part": "件号"}


async def all_of(kind: str) -> list[dict]:
    return await db.fetchall("SELECT * FROM entities WHERE kind=? ORDER BY name", (kind,))


async def by_id(eid: int) -> dict | None:
    """按编号找档案。设备上贴的二维码印的是编号：合并时被并掉的那条记下了并到哪（kv entity_moved:编号），跟过去。"""
    for _ in range(10):  # 合并过几次的一路跟下去；记录坏了成环也不会一直转
        e = await db.fetchone("SELECT * FROM entities WHERE id=?", (eid,))
        if e:
            return e
        to = await db.kv_get(f"entity_moved:{eid}")
        if not isinstance(to, int):
            return None
        eid = to
    return None


SHORT_NAME_KINDS = ("客户", "项目", "供应商")  # 只有这几类允许用简称；设备、件号的简称容易认错
AREA = re.compile(r"(线|车间|工段)$")  # 整条线、整个车间：文字比它多出一截时，说的是这条线上的某台设备


def _names(e: dict) -> list[str]:
    return [e["name"], *json.loads(e.get("aliases") or "[]")]


def _contains(key: str, nn: str) -> bool:
    """key 里有没有 nn 这一段，而且接缝处不会把一个编号拆开（b2312 不算 b23125 的一部分）。"""
    for m in re.finditer(re.escape(nn), key):
        before = key[m.start() - 1] if m.start() else ""
        after = key[m.end()] if m.end() < len(key) else ""
        if (before.isascii() and before.isalnum() and nn[0].isascii() and nn[0].isalnum()) or \
                (after.isascii() and after.isalnum() and nn[-1].isascii() and nn[-1].isalnum()):
            continue
        return True
    return False


async def exact(kind: str, text: str) -> dict | None:
    """只认标准名或别名完全相同（去掉空格和符号后），不做包含和简称匹配。"""
    key = norm(text)
    if not key:
        return None
    return next((e for e in await all_of(kind) if any(norm(n) == key for n in _names(e))), None)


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
            if len(nn) >= 3 and len(nn) > best_len and _contains(key, nn):
                if kind == "设备" and AREA.search(nn) and len(key) - len(nn) >= 2:
                    continue  # 「冲压 B 线 拆垛机」不是整条「冲压 B 线」
                best, best_len = e, len(nn)
    if best:
        return best
    if kind in SHORT_NAME_KINDS and len(key) >= 2:  # 简称：「西南」只被一个档案的名字或别名包含，就是它
        hits = [e for e in rows if any(key in norm(n) for n in _names(e))]
        if len(hits) == 1:
            return hits[0]
    return None


async def canonical(kind: str, text: str) -> str:
    """换成标准名；不认得就建档并原样返回。"""
    text = (text or "").strip()
    if not text:
        return ""
    e = await resolve(kind, text)
    if e:
        return e["name"]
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
    if kind not in KINDS or not norm(keep) or not norm(other):
        return False, "要写清标准名和另一种写法"
    # 合并会删档、改历史记录，两边都只认完全相同的写法：模糊匹配可能把不相干的档案删掉
    a = await exact(kind, keep)
    if not a:
        await db.execute("INSERT OR IGNORE INTO entities(kind, name, created_at) VALUES(?,?,?)", (kind, keep.strip(), tu.now()))
        a = await db.fetchone("SELECT * FROM entities WHERE kind=? AND name=?", (kind, keep.strip()))
    b = await exact(kind, other)
    if b and b["id"] == a["id"]:
        return False, f"「{other}」已经是「{a['name']}」的别名了"
    names = set(_names(a)) | {other.strip()}
    if b:
        names |= set(_names(b))
        await db.execute("DELETE FROM entities WHERE id=?", (b["id"],))
        await db.kv_set(f"entity_moved:{b['id']}", a["id"])  # 贴出去的二维码标签印着旧编号，扫了要打开合并后的这条
    names.discard(a["name"])
    await db.execute("UPDATE entities SET aliases=? WHERE id=?", (json.dumps(sorted(names), ensure_ascii=False), a["id"]))
    field = {"设备": "equipment", "件号": "part"}.get(kind)
    touched: dict[str, list[int]] = {}  # 全文索引里要重记的：写法改了的经验、标准做法、规矩
    if field:  # 历史记录统一写法
        marks = ",".join("?" * len(names))
        for k, table in (("e", "experiences"), ("s", "standards"), ("d", "decisions")):
            touched[k] = [r["id"] for r in await db.fetchall(f"SELECT id FROM {table} WHERE {field} IN ({marks})",
                                                             sorted(names))]
        for table in ("tickets", "experiences", "standards", "decisions"):
            for n in names:
                await db.execute(f"UPDATE {table} SET {field}=? WHERE {field}=?", (a["name"], n))
    else:  # 客户、项目、供应商：约定挂在对象名上，也要统一，不然档案里查不到被并进来的那家的约定
        # 索引里约定带着对象的别名（问「西南那边」也能找到），别名变了，原来挂在标准名上的也要重记
        both = [*sorted(names), a["name"]]
        touched["d"] = [r["id"] for r in await db.fetchall(
            f"SELECT id FROM decisions WHERE subject_kind=? AND subject IN ({','.join('?' * len(both))})", [kind, *both])]
        for n in names:
            await db.execute("UPDATE decisions SET subject=? WHERE subject_kind=? AND subject=?", (a["name"], kind, n))
    if any(touched.values()):
        bg.spawn(_reindex(touched), "fulltext_reindex")
    return True, f"以后「{'」「'.join(sorted(names))}」都算「{a['name']}」"


async def _reindex(touched: dict[str, list[int]]) -> None:
    for kind, ids in touched.items():
        await fulltext.reindex(kind, ids)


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
