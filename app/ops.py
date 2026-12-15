"""出了持续的故障私信全局管理员（ADMIN_OPEN_IDS）：模型服务、飞书/钉钉/企业微信的接口、钉钉和企业微信收消息的连接、
定时轮询、飞书长连接反复断。

- 调外部接口的地方报结果：failed(kind, 原因) / ok(kind)，kind 见 LABELS。
  模型：llm.chat 所有模型服务都失败记一次（请求本身有问题的 400 类不算），成功一次就算恢复；
  平台接口：连不上、超时、5xx、拿不到 token 记失败，拿到平台的回答（哪怕是没权限、不在群里这类业务错误）算恢复。
  岗位助手自己的飞书应用不算（agents.app_down 另有处理）。
- 收消息的连接和定时轮询由 loop() 每分钟看一次（演示模式不看连接，和 /healthz 一样）。
- 同一类连着失败（中间没有一次成功）至少 3 次、从第一次算起超过 ALERT_AFTER_MINUTES 分钟（默认 10），私信全局管理员；
  一直没好的每 6 小时再说一次；好了再说一句恢复了。私信只在 loop() 里发，出错处只记数：发私信本身失败不会再引出私信，
  一阵报错也只发一条。
- 私信发到管理员常用的平台；发不出去换他在别的平台的账号；出问题的正是某个平台时先不走那个平台。都发不出去只记日志。
- 飞书长连接断了进程会退出、由守护进程重启（main.py）：退出前 note_exit 记下，重启后一小时内断了 3 次以上私信一次；
  启动时连不上飞书（startup_failed）试着经钉钉私信一次，6 小时内不重复（守护进程会一直重启）。
- 连着失败的计数在内存里，每个进程各记各的，重启后重新计。拆成多进程（PostgreSQL）时，同一类故障几个进程可能都看到：
  谁先到点谁私信（kv 里 ops_alert:类别 记「上次私信的时刻|哪个进程」，按旧值改，改到的那个发；记录的进程已经不在报到了
  也算没说过），别的进程记下「已经有人说了」，不再重复说；恢复了由先看到的那个进程说一句（删到记录的才说）。收消息的连接只由拿着它的进程看；
  定时轮询由 worker 主看自己的，其他进程看库里 worker 主记的心跳（没有 worker 在跑也能发现）。
"""

import asyncio
import logging
import time
from dataclasses import dataclass

from . import logsetup
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

INTERVAL = 60
MIN_FAILURES = 3
REPEAT = 6 * 3600
WS_DROPS = 3  # 飞书长连接一小时内断几次算反复断

LABELS = {"llm": "模型服务", "vision": "看图模型", "feishu": "飞书接口", "dingtalk": "钉钉接口", "wecom": "企业微信自建应用接口",
          "dingtalk_conn": "钉钉收消息的连接", "wecom_conn": "企业微信收消息的连接", "worker": "定时轮询"}
IMPACT = {
    "llm": "群聊识别、@{bot} 问答、整理经验先停着，没识别的群消息留着，恢复后自动补识别。"
           "看一下模型服务的余额、密钥和网络，也可以配上备用模型（LLM_FALLBACK_*）",
    "vision": "群里的图片先不看，只记「[图片]」。看一下看图模型（VISION_*）的余额、密钥和网络",
    "feishu": "飞书群里的卡片、提醒、私信可能发不出去。看一下服务器到飞书的网络、应用有没有被停用、App Secret 有没有重置过",
    "dingtalk": "钉钉群里的卡片、提醒可能发不出去。看一下服务器到钉钉的网络、应用有没有被停用、Client Secret 有没有重置过",
    "wecom": "企业微信上的人名查不到、按名字派单找不到人。看一下 WECOM_CORP_ID、WECOM_APP_SECRET 和应用的可见范围",
    "dingtalk_conn": "这段时间钉钉群里 @{bot} 的话和卡片按钮都收不到。连接会自己重连；一直连不上就看一下网络，"
                     "钉钉应用的机器人是不是选了 Stream 模式",
    "worker": "到期提醒、超时上报、日报、备份可能都没在跑。看日志里最近的「定时轮询」记录，重启服务能恢复",
    "wecom_conn": "这段时间企业微信群里的消息收不到，提醒也发不出去。连接会自己重连；被顶掉的话看看是不是别处也在跑 Collie",
}
# 出问题时先不经这个平台私信（经它发多半也发不出去）
AVOID = {"feishu": "feishu", "dingtalk": "dingtalk", "wecom_conn": "wecom"}


@dataclass
class Streak:
    first: int  # 第一次失败（tu.now()）
    last: int
    count: int = 0
    reason: str = ""
    alerted: int = 0  # 上次私信的时刻，0 表示还没私信过
    elsewhere: bool = False  # 拆成多进程时：别的进程已经私信过这一类，这个进程不重复说


_streaks: dict[str, Streak] = {}
_recovered: list[tuple[str, Streak, int]] = []  # 私信过、后来好了的，等 loop() 发「恢复了」
_notes: list[str] = []  # 别处排进来、等 loop() 发的提醒（飞书长连接反复断）


def failed(kind: str, reason: str = "", since: int | None = None) -> None:
    """记一次失败。since：故障其实从什么时候开始（定时轮询卡住时是最后一次跑完的时刻）。"""
    now = tu.now()
    st = _streaks.get(kind)
    if st is None:
        st = _streaks[kind] = Streak(first=min(since or now, now), last=now)
    st.count += 1
    st.last = now
    st.reason = logsetup.redact(" ".join(str(reason).split()))[:160]


def ok(kind: str) -> None:
    st = _streaks.pop(kind, None)
    if st and st.alerted:  # 这边说过、或者知道别的进程说过：「恢复了」由清掉记录的那个进程说（_clear_alert）
        _recovered.append((kind, st, tu.now()))
        log.info("%s恢复了（从 %s 起出错 %s 次）", LABELS.get(kind, kind), tu.fmt(st.first), st.count)


def failing() -> dict[str, dict]:
    """现在连着失败的（/healthz 显示用）：{kind: {since, count}}。/healthz 不用登录，不给出错原文（原文在日志和私信里）。"""
    return {k: {"since": tu.fmt_model(st.first), "count": st.count} for k, st in _streaks.items()}


async def loop() -> None:
    while True:
        await asyncio.sleep(INTERVAL)
        try:
            with logsetup.scope(req=logsetup.new_id("o")):
                await check()
        except Exception:
            log.exception("运维检查出错")


async def check() -> None:
    await _watch()
    s = get_settings()
    if s.alert_after_minutes <= 0:
        _recovered.clear()
        _notes.clear()
        return
    now = tu.now()
    for kind, st in list(_streaks.items()):
        if _streaks.get(kind) is not st:  # 前面发私信的工夫里这一类已经好了（比如经飞书私信成功，飞书接口就算通了）
            continue
        if st.count < MIN_FAILURES or now - st.first < s.alert_after_minutes * 60:
            continue
        if st.alerted and now - st.alerted < REPEAT:
            continue
        again = bool(st.alerted)
        first = await _first_to_alert(kind, now)
        if _streaks.get(kind) is not st:  # 等库的工夫里好了：不说了（抢到了就把记录清掉）
            if first:
                await _clear_alert(kind)
            continue
        st.alerted = now
        st.elsewhere = not first
        if not first:  # 别的进程刚说过：这边不重复（6 小时后再看要不要说「还没好」）
            continue
        log.warning("%s从 %s 起连着出错 %s 次，私信全局管理员", LABELS.get(kind, kind), tu.fmt(st.first), st.count)
        await tell_admins(_down_text(kind, st, again), avoid=AVOID.get(kind, ""))
    while _recovered:
        kind, st, at = _recovered.pop(0)
        if not await _clear_alert(kind):  # 记录已经被别的进程清了（它说过恢复了）：不再说
            continue
        await tell_admins(f"【{s.bot_name} 运维】{LABELS.get(kind, kind)}恢复了（{tu.fmt(at)}），"
                          f"前后出错 {tu.duration(at - st.first)}。")
    while _notes:
        await tell_admins(_notes.pop(0))


def _down_text(kind: str, st: Streak, again: bool) -> str:
    s = get_settings()
    label = LABELS.get(kind, kind)
    impact = IMPACT.get(kind, "").format(bot=s.bot_name)
    head = f"【{s.bot_name} 运维】" + ("还没好：" if again else "")
    if kind.endswith("_conn") or kind == "worker":
        what = f"{label}从 {tu.fmt(st.first)} 起一直不正常（{st.reason or '原因不明'}）"
    else:
        what = f"{label}从 {tu.fmt(st.first)} 起连着出错 {st.count} 次（最近一次：{st.reason or '原因不明'}）"
    return f"{head}{what}。{impact}。逐项检查可以在服务器上运行 python -m app.doctor。"


async def _watch() -> None:
    """收消息的连接、定时轮询现在好不好：每分钟记一次。"""
    from . import channels, cluster, worker
    from .webhook import WORKER_STALL

    s = get_settings()
    if not s.sim_mode:  # 演示模式不连平台
        for ch in channels.enabled():
            if not cluster.holds_conn(ch.platform):  # 连接在别的进程上（或这个进程备着）：由拿着它的进程看
                continue
            up = ch.connected()
            if up is None:
                continue
            kind = f"{ch.platform}_conn"
            if up:
                ok(kind)
            else:
                failed(kind, ch.status() or "没连上")
    if cluster.shared():
        try:
            idle = await worker.last_beat()
        except Exception:  # noqa: BLE001  库连不上：这一分钟不判断
            return
        if idle is None:  # 库里还没有 worker 记过心跳：从这个进程启动算，久了说明根本没有 worker 进程在跑
            idle = time.time() - cluster.STARTED
            why = f"{int(idle // 60)} 分钟了还没有 worker 进程跑过一轮（检查 worker 进程有没有起来）"
        else:
            why = f"{int(idle // 60)} 分钟没跑完一轮"
    elif worker.HEARTBEAT:
        idle = time.monotonic() - worker.HEARTBEAT
        why = f"{int(idle // 60)} 分钟没跑完一轮"
    else:
        return
    if idle > WORKER_STALL:
        failed("worker", why, since=tu.now() - int(idle))
    else:
        ok("worker")


async def _first_to_alert(kind: str, now: int) -> bool:
    """PostgreSQL 上（可能几个进程）：这一类故障 REPEAT 内没有还在跑的进程私信过，就记上「现在|这个进程」、返回 True
    （按读到的旧值改，同时来的只有一个改得到）。记录是已经不在报到的进程留下的（说完就重启了，没机会说恢复、清记录）
    也算没说过。SQLite（只有一个进程）直接返回 True。"""
    from . import cluster, db

    if not cluster.shared():
        return True
    key = f"ops_alert:{kind}"
    mine = f"{now}|{cluster.NAME}"
    if await db.insert_ignore("INSERT OR IGNORE INTO kv(key, value) VALUES(?, ?)", (key, mine)):
        return True
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (key,))
    if not row:
        return False
    at, _, who = str(row["value"]).partition("|")
    try:
        last = int(at)
    except ValueError:
        last = 0
    if now - last < REPEAT and who and await db.fetchone("SELECT 1 FROM procs WHERE name=? AND seen_at>?",
                                                         (who, time.time() - cluster.ALIVE)):
        return False
    return bool(await db.update("UPDATE kv SET value=? WHERE key=? AND value=?", (mine, key, row["value"])))


async def _clear_alert(kind: str) -> bool:
    """看到恢复了：清掉私信记录（以后再出问题马上能说），清到了的才说「恢复了」——几个进程都看到恢复时只说一次。
    SQLite 直接返回 True。"""
    from . import cluster, db

    if not cluster.shared():
        return True
    return bool(await db.update("DELETE FROM kv WHERE key=?", (f"ops_alert:{kind}",)))


async def tell_admins(text: str, avoid: str = "") -> int:
    """私信每个全局管理员，返回发到了几个人。avoid：先不走这个平台（出问题的正是它），别的都发不出去时也不用它。"""
    from . import channels, identity

    s = get_settings()
    if not s.admin_open_ids:
        log.warning("没配 ADMIN_OPEN_IDS，这条提醒没有私信谁：%s", text)
        return 0
    sent = 0
    done: set[int] = set()
    for oid in s.admin_open_ids:
        pid = identity.person_id(oid)
        if pid and pid in done:  # 同一个人的几个账号都写进了 ADMIN_OPEN_IDS
            continue
        first = await identity.preferred(oid)
        order = [first] + [a for a in identity.aliases(oid) if a != first]
        order = [a for a in order if a and channels.reachable(a) and channels.platform_of(a) != avoid]
        for to in order:
            try:
                await channels.send_text_to_user(to, text)
            except channels.ChannelError as e:
                log.warning("私信管理员 %s 失败：%s", to, e)
                continue
            sent += 1
            if pid:
                done.add(pid)
            break
        else:
            log.warning("管理员 %s 没有能私信到的账号，这条提醒只记在日志里：%s", oid, text)
    return sent


# ---------- 飞书长连接断了、进程重启 ----------

async def note_exit(reason: str) -> None:
    """进程因为飞书长连接断了要退出：记下时刻（数据库关掉之前调）。"""
    from . import db

    now = tu.now()
    drops = [x for x in await db.kv_get("ops_ws_drops", []) or [] if isinstance(x, int) and x > now - 3600]
    await db.kv_set("ops_ws_drops", drops + [now])
    log.info("记下这次退出：%s", reason)


async def after_start() -> None:
    """启动成功、连上飞书以后调：一小时内飞书长连接断了 WS_DROPS 次以上，排一条私信（loop() 发）。"""
    from . import db

    now = tu.now()
    drops = [x for x in await db.kv_get("ops_ws_drops", []) or [] if isinstance(x, int) and x > now - 3600]
    if len(drops) < WS_DROPS or get_settings().alert_after_minutes <= 0:
        return
    if not await _cooldown("ops_ws_alert"):  # 6 小时内只说一次
        return
    s = get_settings()
    _notes.append(f"【{s.bot_name} 运维】飞书长连接一小时内断了 {len(drops)} 次（最近一次 {tu.fmt(drops[-1])}），"
                  f"每次进程都自动重启了，但断开到重连之间群里的消息可能没收到。看一下服务器的网络是否稳定、"
                  f"有没有别处用同一个应用起了长连接。")


async def startup_failed(text: str) -> None:
    """启动时连不上飞书（进程马上要退出）：试着经别的平台私信管理员，6 小时内只试一次，最多等 20 秒。"""
    s = get_settings()
    if s.alert_after_minutes <= 0:
        return
    try:
        if not await _cooldown("ops_start_alert"):
            return
        await asyncio.wait_for(tell_admins(f"【{s.bot_name} 运维】启动失败，飞书群暂时用不了：{text}", avoid="feishu"), 20)
    except Exception:  # noqa: BLE001  马上要退出了，发不出去只记日志
        log.exception("启动失败的提醒没发出去")


async def _cooldown(key: str) -> bool:
    """6 小时内没做过：记下现在，返回 True。"""
    from . import db

    now = tu.now()
    if now - int(await db.kv_get(key, 0) or 0) < REPEAT:
        return False
    await db.kv_set(key, now)
    return True
