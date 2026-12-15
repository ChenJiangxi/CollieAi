"""任务队列：要调模型、又不用当场回话的活（群聊识别、整理经验、找以前类似的、会商、妙记、起草标准做法、交接摘要）。

PostgreSQL（可以拆多进程）时排进 jobs 表，由 worker 进程取出来做：收消息的进程不被模型拖住，进程中途退出了活也不丢
（退出时被中断的放回去；进程死了，过一会儿别的 worker 接着做）。几个 worker 一起取（SELECT … FOR UPDATE SKIP LOCKED），
同一 (种类, 键) 同一时刻只有一个在做：群聊识别按群排队，同一个群不会同时识别两批。
SQLite（只有一个进程）时不进表，在本进程里直接起后台任务（bg.spawn），和拆进程以前一样。

用法：jobs.later("archive", tid, tid) —— 种类、键（同种类同键的排着时再排一次会合并）、处理函数的参数（要能存成 JSON）。
处理函数在 KINDS 里按种类登记。群聊识别按群防抖用 submit(…, delay=, max_wait=)（extractor.schedule）。
处理函数抛 Retry 表示过一会儿再试（间隔按连着失败的次数加长）；抛别的异常只记日志、不重试（和后台任务出错一样）。
"""

import asyncio
import importlib
import json
import logging
import time

from . import bg, cluster, db, logsetup
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

KINDS = {  # 种类 -> 处理函数（模块:函数名）
    "extract": "app.extractor:run_job",          # 群聊识别，键是群
    "archive": "app.tickets.flow:_archive",      # 结案后整理经验，键是单号
    "similar": "app.tickets.core:_add_similar",  # 新单找以前类似的
    "consult": "app.consult:_run",               # 会商，键是会商号
    "minutes": "app.minutes:process",            # 妙记整理待办
    "uses": "app.learning:record_uses",          # 结案时判断用过的经验管不管用
    "standard": "app.learning:consider",         # 该不该起草标准做法
    "transfer": "app.transfer:handover",         # 转交时的交接摘要
}
POLL = 1.0          # 多久看一次有没有到点的活
RECLAIM = 30        # 多久查一次死了的进程手上的活


class Retry(Exception):
    """过一会儿再试：第 n 次连着失败等 min(base·2^(n-1), cap) 秒。"""

    def __init__(self, base: float = 60, cap: float = 1800) -> None:
        super().__init__("retry")
        self.base, self.cap = base, cap


def queued() -> bool:
    """排进库里的任务队列（PostgreSQL）；否则本进程直接跑。"""
    return cluster.shared()


def _resolve(kind: str):
    mod, _, name = KINDS[kind].partition(":")
    return getattr(importlib.import_module(mod), name)


def later(kind: str, key, *args, name: str = "", **kwargs) -> None:
    """排一件活。SQLite：本进程起后台任务（name 是任务名，默认「种类_键」）；PostgreSQL：写进队列（写库本身也在后台做，
    调用方不用 await，和以前的 bg.spawn 一样）。"""
    if kind not in KINDS:
        raise KeyError(kind)
    if not queued():
        bg.spawn(_resolve(kind)(*args, **kwargs), name or f"{kind}_{key}")
        return
    bg.spawn(submit(kind, key, args, kwargs), f"queue_{kind}_{key}")


async def submit(kind: str, key, args: tuple | list = (), kwargs: dict | None = None,
                 delay: float = 0, max_wait: float | None = None) -> None:
    """写进队列。max_wait 不给：同种类同键已经排着（或正在做）就不再排。给了是防抖（群聊识别）：
    排着的推迟到 now+delay，但不晚于第一次排上后 max_wait 秒；正在做的，做完再按这次的时间重新等。"""
    key = str(key)
    now = time.time()
    payload = json.dumps({"args": list(args), "kwargs": kwargs or {}, "rid": logsetup.current(),
                          "ticket": logsetup.TICKET.get()}, ensure_ascii=False, default=str)
    run_at = now + max(0.0, delay)
    for _ in range(5):
        if await db.insert_ignore("INSERT OR IGNORE INTO jobs(kind, key, payload, state, run_at, first_at, created_at) "
                                  "VALUES(?,?,?,'wait',?,?,?)", (kind, key, payload, run_at, now, tu.now())):
            return
        if max_wait is None:
            return
        cap = max(0.0, max_wait)
        # 排着的：往后推，但不晚于第一次排上后 max_wait 秒
        if await db.update("UPDATE jobs SET payload=?, run_at=CASE WHEN ? < first_at + ? THEN ? ELSE first_at + ? END "
                           "WHERE kind=? AND key=? AND state='wait'", (payload, run_at, cap, run_at, cap, kind, key)):
            return
        # 正在做的：记下做完要再来一次（SET 里读到的 again、next_first_at 都是改之前的值）
        if await db.update("UPDATE jobs SET again=1, "
                           "next_first_at=CASE WHEN again=1 THEN next_first_at ELSE ? END, "
                           "next_run_at=CASE WHEN again=1 AND next_first_at + ? < ? THEN next_first_at + ? ELSE ? END "
                           "WHERE kind=? AND key=? AND state='run'", (now, cap, run_at, cap, run_at, kind, key)):
            return
        # 这一行刚好被做完删掉了：再插一次
    log.warning("任务 %s %s 排了几次都没排上", kind, key)


# ---------- worker：取出来做 ----------

_stopping = False
_running: set[asyncio.Task] = set()
_wake = asyncio.Event()


def stop() -> None:
    """退出时：不再取新的活（手上的由 bg.drain 等它们做完，到时没做完的放回队列）。"""
    global _stopping
    _stopping = True
    _wake.set()


async def loop() -> None:
    """worker 进程：一直取到点的活来做，同时做的不超过 JOB_CONCURRENCY 件。"""
    limit = max(1, get_settings().job_concurrency)
    last_reclaim = 0.0
    while not _stopping:
        try:
            if time.monotonic() - last_reclaim > RECLAIM:
                last_reclaim = time.monotonic()
                await _reclaim()
            free = limit - len(_running)
            if free > 0:
                for row in await _claim(free):
                    t = bg.spawn(_run(row), f"job_{row['kind']}_{row['key']}")
                    _running.add(t)
                    t.add_done_callback(_finished)
        except Exception:  # noqa: BLE001  库暂时连不上：下一轮再取
            log.warning("取任务出错", exc_info=True)
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), POLL)
        except asyncio.TimeoutError:
            pass


def _finished(t: asyncio.Task) -> None:
    _running.discard(t)
    _wake.set()  # 空出位置了，马上看看有没有下一件


async def _claim(n: int) -> list[dict]:
    return await db.fetchall(
        "UPDATE jobs SET state='run', owner=?, started_at=? WHERE (kind, key) IN ("
        "SELECT kind, key FROM jobs WHERE state='wait' AND run_at<=? ORDER BY run_at LIMIT ? FOR UPDATE SKIP LOCKED) "
        "RETURNING kind, key, payload, fails", (cluster.NAME, time.time(), time.time(), n))


async def _reclaim() -> None:
    """不在报到的进程（崩了、被 kill -9）手上的活放回去，马上可以再取。"""
    n = await db.update("UPDATE jobs SET state='wait', owner='', run_at=? WHERE state='run' AND owner<>? "
                        "AND owner NOT IN (SELECT name FROM procs WHERE seen_at>?)",
                        (time.time(), cluster.NAME, time.time() - cluster.ALIVE))
    if n:
        log.warning("%s 件任务的进程没了，放回队列重做", n)


async def _run(row: dict) -> None:
    kind, key = row["kind"], row["key"]
    try:
        p = json.loads(row["payload"] or "{}")
    except ValueError:
        p = {}
    try:
        fn = _resolve(kind)
    except (KeyError, ImportError, AttributeError):
        log.error("不认识的任务种类 %s（新版本加的？旧版本的 worker 先不做），放回去", kind)
        await _requeue(kind, key, 300)
        return
    try:
        with logsetup.scope(req=logsetup.clean_id(p.get("rid") or "") or logsetup.new_id("j"),
                            ticket=p.get("ticket") or None):
            await fn(*(p.get("args") or []), **(p.get("kwargs") or {}))
    except Retry as r:
        fails = int(row.get("fails") or 0) + 1
        wait = min(r.base * 2 ** (fails - 1), r.cap)
        log.info("任务 %s %s 过 %.0f 秒再试（连着第 %s 次）", kind, key, wait, fails)
        await _requeue(kind, key, wait, fails)
    except asyncio.CancelledError:  # 退出时没做完：放回去，别的 worker（或下次启动）接着做
        await _requeue(kind, key, 0)
        raise
    except Exception:  # noqa: BLE001
        log.exception("任务 %s %s 出错", kind, key)
        await _done(kind, key)
    else:
        await _done(kind, key)


async def _requeue(kind: str, key: str, wait: float, fails: int | None = None) -> None:
    """放回去 wait 秒后再做。防抖从这一刻重新算（first_at 也改）：不然重试期间群里来一条新消息，
    「第一次排上后最多等 max_wait」早已过了，会立刻识别。"""
    at = time.time() + wait
    await db.execute("UPDATE jobs SET state='wait', owner='', again=0, run_at=?, first_at=?, fails=COALESCE(?, fails) "
                     "WHERE kind=? AND key=? AND owner=?", (at, at, fails, kind, key, cluster.NAME))


async def _done(kind: str, key: str) -> None:
    """做完了：做的时候又排进来过就按那次的时间重新等，否则删掉。两步之间有人再排进来，再看一遍。"""
    for _ in range(5):
        if await db.update("UPDATE jobs SET state='wait', owner='', again=0, fails=0, run_at=next_run_at, "
                           "first_at=next_first_at WHERE kind=? AND key=? AND owner=? AND state='run' AND again=1",
                           (kind, key, cluster.NAME)):
            return
        if await db.update("DELETE FROM jobs WHERE kind=? AND key=? AND owner=? AND state='run' AND again=0",
                           (kind, key, cluster.NAME)):
            return
        if not await db.fetchone("SELECT 1 FROM jobs WHERE kind=? AND key=? AND owner=? AND state='run'",
                                 (kind, key, cluster.NAME)):
            return  # 已经不是自己的了（被当成死进程的活放回去了）

