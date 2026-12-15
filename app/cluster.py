"""多进程：进程分工、选主、跨进程的锁、内存缓存跟着别的进程的改动重读。

python -m app.main --role 分工（不写是 all，一个进程全做，SQLite 只能这样）：
- web：看板、告警接口、企业微信回调、演示接口，可以开几个（前面放反向代理）；
- connector：各平台收消息的连接（飞书长连接、钉钉 Stream、企业微信长连接），--platforms 只连其中几个；
  收到的消息、按钮就在这个进程里处理，要调模型的识别、整理经验排进任务队列（jobs.py）；
- worker：定时轮询（提醒、日报、备份、巡检……）和任务队列。可以开几个：任务队列大家一起取，定时轮询只有当上主的那个跑。

几个进程共用一个 PostgreSQL 库，协调都靠库里的三张表：
- procs：每个进程每 15 秒报一次到（任务队列据此把死了的进程手上的活放回去）；
- leases（租约）：名字 → 谁拿着、到什么时候。worker 主（"worker"）、每个平台收消息的连接（"conn:feishu"）同一时刻只有
  一个进程拿着，拿着的每 1/3 个租期续一次，进程死了过一个租期别的进程接手；跨进程的锁（告警按群、会商按单、多维表、
  拉人按群）也是租约，用完放掉，拿着期间自动续；
- kv 里的 cache_ver:名字：统一身份、岗位助手这类读进内存的数据，改了的进程记一下，各进程每 3 秒看一眼，变了就重读。
SQLite（只能一个进程）时这些都不碰库：锁是进程内的 asyncio.Lock，选主直接当选，缓存不用重读。
"""

import asyncio
import logging
import os
import secrets
import socket
import time
from contextlib import asynccontextmanager
from typing import Awaitable, Callable

from . import db

log = logging.getLogger(__name__)

ROLES = ("all", "web", "connector", "worker")
PLATFORM_NAMES = ("feishu", "dingtalk", "wecom")
ROLE = "all"
PLATFORMS: tuple[str, ...] = ()  # connector 只连这几个平台；空 = 配了的都连
NAME = f"{socket.gethostname()[:40]}:{os.getpid()}:{secrets.token_hex(3)}"  # 这个进程在 procs、leases 里的名字
STARTED = time.time()

BEAT = 15            # 报到间隔（秒）
ALIVE = 60           # 多久没报到算这个进程没了
LEADER_TTL = 60      # worker 主、收消息连接的租期
STANDBY_POLL = 10    # 没当上的隔多久再试
REFRESH = 3          # 多久看一眼缓存版本

_held: set[str] = set()                    # 这个进程现在拿着的长期租约（worker、conn:平台）
_local: dict[str, list] = {}               # 锁先在进程内排队（[asyncio.Lock, 用的人数]），再去库里抢
_reloaders: dict[str, Callable[[], Awaitable[None]]] = {}
_seen: dict[str, str] = {}


def configure(role: str = "", platforms: str = "") -> None:
    """main 启动时调：命令行参数优先，没写看环境变量 COLLIE_ROLE、COLLIE_PLATFORMS。"""
    global ROLE, PLATFORMS
    ROLE = (role or os.environ.get("COLLIE_ROLE") or "all").strip().lower()
    raw = platforms or os.environ.get("COLLIE_PLATFORMS") or ""
    PLATFORMS = tuple(p for p in (x.strip().lower() for x in raw.split(",")) if p)


def problems() -> list[str]:
    """分工的写法不对、SQLite 却要拆进程：启动前报错（preflight 调）。"""
    out = []
    if ROLE not in ROLES:
        out.append(f"--role（COLLIE_ROLE）={ROLE} 认不出：写 all（一个进程全做）、web、connector 或 worker")
    if bad := [p for p in PLATFORMS if p not in PLATFORM_NAMES]:
        out.append(f"--platforms（COLLIE_PLATFORMS）里的 {'、'.join(bad)} 认不出：写 feishu、dingtalk、wecom，逗号隔开")
    if PLATFORMS and ROLE not in ("all", "connector"):
        out.append("--platforms 只给 connector 用（选这个进程连哪几个平台）")
    if ROLE != "all" and not db.is_pg():
        out.append(f"--role {ROLE}：拆成几个进程要用 PostgreSQL（设 DATABASE_URL=postgresql://…），"
                   "SQLite 只能一个进程（不写 --role）")
    return out


def split() -> bool:
    """拆成了几个进程（这个进程只做其中一部分）。"""
    return ROLE != "all"


def shared() -> bool:
    """库可能被几个进程同时用：PostgreSQL。SQLite 只能一个进程，锁、选主都在进程内。"""
    return db.is_pg()


def runs(part: str) -> bool:
    """这个进程做不做 web / connector / worker。"""
    return ROLE in ("all", part)


def connects(platform: str) -> bool:
    """这个进程该连这个平台（拿到租约才真连）。"""
    return runs("connector") and (not PLATFORMS or platform in PLATFORMS)


def holds(name: str) -> bool:
    """这个进程现在拿着这个长期租约：worker（定时轮询的主）、conn:feishu 等（这个平台收消息的连接）。"""
    return name in _held


def holds_conn(platform: str) -> bool:
    return holds(f"conn:{platform}")


# ---------- 报到 ----------

async def start() -> None:
    """启动时：PostgreSQL 上登记这个进程、开始报到和看缓存版本。SQLite 什么都不做。"""
    if not shared():
        return
    await _beat()
    await _versions()  # 先记下现在的版本（各模块启动时读的就是这之后的数据），之后变了才重读
    asyncio.get_running_loop().create_task(_beat_loop(), name="cluster_beat")
    asyncio.get_running_loop().create_task(_refresh_loop(), name="cluster_refresh")


async def stop() -> None:
    """退出时：去掉登记（拿着的租约由各自放掉）。"""
    if not shared():
        return
    try:
        await db.execute("DELETE FROM procs WHERE name=?", (NAME,))
    except Exception:  # noqa: BLE001  退出时库可能已经连不上
        log.warning("退出时去掉进程登记失败", exc_info=True)


async def _beat() -> None:
    import json

    now = time.time()
    await db.execute("INSERT INTO procs(name, role, host, pid, holds, started_at, seen_at) VALUES(?,?,?,?,?,?,?) "
                     "ON CONFLICT(name) DO UPDATE SET holds=excluded.holds, seen_at=excluded.seen_at",
                     (NAME, ROLE + (f":{','.join(PLATFORMS)}" if PLATFORMS else ""), socket.gethostname()[:60],
                      os.getpid(), json.dumps(sorted(_held)), STARTED, now))


async def _beat_loop() -> None:
    n = 0
    while True:
        await asyncio.sleep(BEAT)
        try:
            await _beat()
            n += 1
            if n % 240 == 0:  # 大约每小时：一天没报到的登记删掉（进程被 kill -9、机器断电时没来得及删）
                await db.execute("DELETE FROM procs WHERE seen_at<?", (time.time() - 86400,))
        except Exception:  # noqa: BLE001  库暂时连不上：下次再报
            log.warning("进程报到失败", exc_info=True)


async def alive() -> list[dict]:
    """还在报到的进程（体检、看板用）。"""
    if not shared():
        return []
    return await db.fetchall("SELECT * FROM procs WHERE seen_at>? ORDER BY role, started_at", (time.time() - ALIVE,))


# ---------- 租约 ----------

async def acquire(name: str, ttl: float, owner: str = "") -> bool:
    """拿到（或续上）租约返回 True：没人拿着、已经过期、本来就是自己的。"""
    owner = owner or NAME
    now = time.time()
    if await db.insert_ignore("INSERT OR IGNORE INTO leases(name, owner, expires_at, since) VALUES(?,?,?,?)",
                              (name, owner, now + ttl, now)):
        return True
    return bool(await db.update(
        "UPDATE leases SET since=CASE WHEN owner=? THEN since ELSE ? END, owner=?, expires_at=? "
        "WHERE name=? AND (owner=? OR expires_at<?)", (owner, now, owner, now + ttl, name, owner, now)))


async def release(name: str, owner: str = "") -> None:
    await db.execute("DELETE FROM leases WHERE name=? AND owner=?", (name, owner or NAME))


async def _keep(name: str, ttl: float, owner: str) -> None:
    """拿着锁期间每 1/3 个租期续一次（锁住的事可能要调模型，比租期长）。"""
    while True:
        await asyncio.sleep(ttl / 3)
        try:
            if not await acquire(name, ttl, owner):
                log.error("锁 %s 被别的进程拿走了（这边续晚了），这件事可能和别处同时在做", name)
                return
        except Exception:  # noqa: BLE001  库暂时连不上：下次再续
            log.warning("续锁 %s 失败", name, exc_info=True)


@asynccontextmanager
async def hold(name: str, ttl: float = 60.0):
    """跨进程的锁（等到拿到为止）。SQLite 时就是进程内的 asyncio.Lock；PostgreSQL 时先在进程内排队，再去库里抢租约，
    拿着期间自动续，用完放掉。拿着它的进程死了，过 ttl 秒别人能拿。进程内的锁按名字记着用的人数，没人用了就删掉
    （名字里带群号、单号，不删会越攒越多）。"""
    entry = _local.setdefault(name, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            if not shared():
                yield
                return
            owner = f"{NAME}:{secrets.token_hex(3)}"
            wait = 0.05
            while not await acquire(name, ttl, owner):
                await asyncio.sleep(wait)
                wait = min(wait * 2, 1.0)
            keeper = asyncio.get_running_loop().create_task(_keep(name, ttl, owner), name=f"lock_{name}")
            try:
                yield
            finally:
                keeper.cancel()
                try:
                    await release(name, owner)
                except Exception:  # noqa: BLE001  放不掉也会在 ttl 后过期
                    log.warning("放锁 %s 失败（%s 秒后自动过期）", name, ttl, exc_info=True)
    finally:
        entry[1] -= 1
        if entry[1] <= 0 and _local.get(name) is entry:
            del _local[name]


async def lead(name: str, body: Callable[[], Awaitable[None]], on_lost: Callable[[], None] | None = None,
               ttl: float = LEADER_TTL) -> None:
    """拿到 name 这个租约就跑 body()，拿不到隔 STANDBY_POLL 秒再试（备着）。一直跑到被取消。
    拿着期间每 ttl/3 秒续一次。续不上（被别人拿走，或者从上次续上算快到期了还没续上）就算丢了。
    给了 on_lost（收消息的连接）：丢了、或者 body 自己结束了（出错或返回）都调它，让进程退出、交给守护进程重启——
    连接是 body 里起的线程或任务，停不干净，不能放掉租约让别的进程再连一条；没给 on_lost（worker）就停下 body、
    回去备着。SQLite（只有一个进程）时直接跑 body。"""
    if not shared():
        _held.add(name)
        try:
            await body()
        except Exception:  # noqa: BLE001
            log.exception("%s出错停了", _label(name))
        finally:
            _held.discard(name)
        if on_lost is not None:  # 收消息的连接自己停了（没被取消）：同样让进程退出重启
            on_lost()
        return
    announced = False
    while True:
        t0 = time.monotonic()
        try:
            got = await asyncio.wait_for(acquire(name, ttl), ttl / 3)
        except Exception:  # noqa: BLE001  库暂时连不上、超时
            log.warning("抢 %s 失败", name, exc_info=True)
            got = False
        if not got:
            if not announced:
                log.info("%s 在别的进程上，这个进程先备着", _label(name))
                announced = True
            await asyncio.sleep(STANDBY_POLL)
            continue
        announced = False
        _held.add(name)
        log.info("这个进程接手了%s", _label(name))
        task = asyncio.get_running_loop().create_task(body(), name=f"lead_{name}")
        last_ok = t0  # 库里的到期时间按发出续约的时刻算，这边也按它算，留出余量
        lost = ended = False
        try:
            while not task.done():
                left = last_ok + ttl * 0.8 - time.monotonic()  # 离「快到期」还有多久
                await asyncio.wait({task}, timeout=max(0.0, min(ttl / 3, left)))
                if task.done():
                    break
                left = last_ok + ttl * 0.8 - time.monotonic()
                if left <= 0:
                    lost = True  # 快到期了还没续上：按丢了算，免得和接手的人同时做
                else:
                    t = time.monotonic()
                    try:
                        if await asyncio.wait_for(acquire(name, ttl), left):  # 库卡住时别一直等，到点按丢了算
                            last_ok = t
                            continue
                        lost = True  # 别人拿走了（这边很久没续上）
                    except Exception:  # noqa: BLE001  这次没续上（库连不上、超时）：下一圈看还剩多久
                        log.warning("续 %s 失败", name, exc_info=True)
                if lost:
                    log.error("%s的租约丢了（续不上），停下", _label(name))
                    break
            ended = task.done()  # body 自己结束了（不是被取消、也不是丢了租约）
            if task.done() and not task.cancelled() and task.exception():
                log.error("%s出错停了", _label(name), exc_info=task.exception())
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            _held.discard(name)
            # 放掉租约：被取消（进程正常退出，连接已经关了）、worker 停下回去备着；收消息的连接丢了或自己停了不放
            if not lost and not (ended and on_lost is not None):
                try:
                    await release(name)
                except Exception:  # noqa: BLE001  放不掉也会过期
                    log.warning("放掉 %s 失败", name, exc_info=True)
        if on_lost is not None:  # 收消息的连接：丢了或 body 停了，进程退出（租约不放，到期后别的进程接手）
            on_lost()
            return
        await asyncio.sleep(STANDBY_POLL)


def _label(name: str) -> str:
    if name == "worker":
        return "定时轮询"
    if name.startswith("conn:"):
        return {"feishu": "飞书", "dingtalk": "钉钉", "wecom": "企业微信"}.get(name[5:], name[5:]) + "收消息的连接"
    return name


# ---------- 内存缓存跟着别的进程的改动重读 ----------

def on_change(name: str, reload: Callable[[], Awaitable[None]]) -> None:
    """登记：别的进程改了 name（changed(name)），这个进程调 reload() 重读。"""
    _reloaders[name] = reload


async def changed(name: str) -> None:
    """这个进程改了库里 name 对应的数据（同时已经改了自己的内存）：记一下，别的进程看到后重读。SQLite 不用。"""
    if not shared():
        return
    stamp = f"{NAME}:{time.time_ns()}"  # 自己改的也照样重读一次：两个进程前后脚改时，后写的那个也能看到前一个的改动
    try:
        await db.kv_set(f"cache_ver:{name}", stamp)
    except Exception:  # noqa: BLE001  记不上：别的进程要等下次改动或重启才看得到
        log.warning("记 %s 的改动失败", name, exc_info=True)


async def _versions() -> dict[str, str]:
    """登记过的各项现在的版本；第一次调（启动时）直接记下。"""
    if not _reloaders:
        return {}
    keys = [f"cache_ver:{n}" for n in _reloaders]
    rows = await db.fetchall(f"SELECT key, value FROM kv WHERE key IN ({','.join('?' * len(keys))})", keys)
    now = {r["key"][len("cache_ver:"):]: r["value"] for r in rows}
    for n in _reloaders:
        _seen.setdefault(n, now.get(n, ""))
    return now


async def _refresh_loop() -> None:
    while True:
        await asyncio.sleep(REFRESH)
        try:
            now = await _versions()
        except Exception:  # noqa: BLE001
            log.warning("看缓存版本失败", exc_info=True)
            continue
        for name, value in now.items():
            if _seen.get(name) == value:
                continue
            _seen[name] = value
            try:
                await _reloaders[name]()
                log.debug("别的进程改了 %s，已重读", name)
            except Exception:  # noqa: BLE001
                log.exception("重读 %s 出错", name)
