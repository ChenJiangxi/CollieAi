"""启动：python -m app.main [--role all|web|connector|worker] [--platforms feishu,dingtalk,wecom]

不写 --role（all）：一个进程全做，SQLite、PostgreSQL 都行。主线程跑一个事件循环：提醒轮询、HTTP 接口、所有业务处理；
飞书长连接在单独线程里收事件，转交过来。配了钉钉的，钉钉 Stream 长连接在另一个线程里收消息和卡片回调，同样转交过来
（app/channels/dingtalk.py）。配了企业微信的：长连接模式在主事件循环里起一个任务连企业微信；回调模式由 HTTP 服务的
/wecom/callback 收（app/channels/wecom.py）。

拆成几个进程（要 PostgreSQL，见 app/cluster.py、docs/SETUP.md「多进程」）：
- web：看板、告警接口、企业微信回调，可以开几个；
- connector：收消息的连接（--platforms 选连哪几个），每个平台同一时刻只有一个进程连着，别的备着；
- worker：定时轮询（只有当上主的那个跑）和任务队列里的识别、整理经验（几个 worker 一起做）。
connector、worker 也开 HTTP 端口，但只有 /healthz（Docker 的健康检查用）。

还没配平台（飞书凭据环境变量里没有、配置向导也没存）：进设置模式，web 进程只开配置向导 /setup 和 /healthz，
日志里打印设置码；向导保存后原地重启（os.execv，进程号不变），按新配置接上平台。见 app/setup。

退出（docker stop 发的 SIGTERM、Ctrl-C）：HTTP 先停（正在处理的请求做完），再停识别的等待和提醒轮询（这一轮跑完），
等手上的事（处理消息、按钮、整理经验……）做完，最多 SHUTDOWN_GRACE_SECONDS 秒，然后关连接和数据库。
收尾时再收到一次退出信号就不等了。
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
import time

import uvicorn

from . import (agents, bg, bitable, channels, cluster, config, db, events, extractor, feishu, fulltext, identity, jobs,
               llm, logsetup, net, ops, preflight, roles, setup, worker)
from .config import get_settings
from .webhook import app, health_app, setup_app, setup_health_app

log = logging.getLogger(__name__)
# on：在收尾；signals：收尾前收到过几次退出信号；deadline：收尾最晚到什么时候（time.monotonic），从第一次收到信号算
_draining: dict = {"on": False, "signals": 0, "deadline": 0.0}


def install_signals(server: uvicorn.Server) -> None:
    """uvicorn 收到 SIGTERM、SIGINT 时先停 HTTP，serve() 返回前再把收到的信号按原来的处理方式重发一遍：原来是系统默认处理的话
    进程当场被杀掉，后面的收尾（等手上的事做完、关数据库）一步都不执行。所以先装上自己的处理（uvicorn 停完会恢复成它）：
    第一次只是让服务停下来走收尾；HTTP 停的时候已经按了两次（uvicorn 会重发两遍），或者收尾期间再来一次，就不等了。"""
    def handler(sig, frame) -> None:
        if _draining["on"]:
            log.warning("收尾时又收到退出信号，不等了，直接退出")
            os._exit(128 + sig)
        _start_clock()
        _draining["signals"] += 1
        server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handler)


def _start_clock() -> None:
    """第一次收到退出信号：收尾的时限从这一刻算。"""
    if not _draining["deadline"]:
        _draining["deadline"] = time.monotonic() + get_settings().shutdown_grace_seconds


class _Server(uvicorn.Server):
    def handle_exit(self, sig, frame) -> None:  # uvicorn 运行期间信号先到这里：记下时刻，HTTP 停下来用的时间也算在时限里
        _start_clock()
        super().handle_exit(sig, frame)


def server_for(host: str, port: int, asgi=None) -> uvicorn.Server:
    grace = get_settings().shutdown_grace_seconds
    server = _Server(uvicorn.Config(asgi or app, host=host, port=port, log_level="warning",
                                    timeout_graceful_shutdown=max(1, grace)))
    install_signals(server)
    return server


async def shutdown(worker_task: asyncio.Task | None, others: list[asyncio.Task]) -> None:
    """收尾：停下识别的等待和提醒轮询，等手上的事做完，做不完的中断。演示模式（app/sim）也用。
    总共最多 SHUTDOWN_GRACE_SECONDS 秒，从收到退出信号算起（HTTP 停下来用掉的时间也算在里面），再加 3 秒让中断的事收尾；
    docker-compose 的 stop_grace_period 要比这长。"""
    _draining["on"] = True
    t0 = time.monotonic()
    if _draining["signals"] >= 2:  # Ctrl-C 按了两次：不等
        grace = 0.0
    elif _draining["deadline"]:
        grace = max(0.0, _draining["deadline"] - t0)
    else:  # 不是信号（飞书长连接断了）
        grace = float(get_settings().shutdown_grace_seconds)
    log.info("正在退出：等手上的事做完，最多 %.0f 秒", grace)
    waiting = extractor.stop_waiting()  # 不再排新的识别；还在等群里安静下来的取消，消息留着没识别的状态，下次启动补
    jobs.stop()  # 任务队列不再取新的活；手上的下面一起等，到时没做完的放回队列
    for t in others:
        t.cancel()
    await asyncio.gather(*others, return_exceptions=True)
    await worker.stop(worker_task, grace)
    left = await bg.drain(max(0.0, grace - (time.monotonic() - t0)), cancel=("extract_retry_",))
    if left:
        log.warning("退出时还有 %s 件事没做完，已中断：%s", len(left), "、".join(left[:10]))
    log.info("收尾完成，用时 %.1f 秒%s", time.monotonic() - t0,
             f"；{waiting} 个群的新消息还没识别，下次启动补上" if waiting else "")


def _feishu_failed(e: feishu.FeishuError) -> str:
    """启动时连飞书失败：说清是凭据不对、网络不通还是机器人没开。"""
    s = get_settings()
    if e.code == -1:
        return f"连不上飞书（{s.feishu_domain}）：{e.msg}。检查网络和代理；海外 Lark 要把 FEISHU_DOMAIN 设成 https://open.larksuite.com"
    if "tenant_access_token" in str(e):
        hint = feishu.TOKEN_HINTS.get(e.code, "")
        return (f"飞书应用凭据不对（{e.code} {e.msg}" + (f"，{hint}" if hint else "") + "）："
                "到飞书开放平台应用的「凭证与基础信息」重新复制 FEISHU_APP_ID 和 FEISHU_APP_SECRET，要用企业自建应用")
    return (f"拿不到机器人信息（{e.code} {e.msg}）：在应用后台「添加应用能力」里加上机器人，创建版本并发布后再启动。"
            "细项用 python -m app.doctor 查")


async def _startup_data() -> None:
    """升级旧数据、读进内存。几个进程同时启动时一个一个来（库里的锁），后来的看到已经升级过就很快。"""
    async with cluster.hold("startup", ttl=60):  # 拿着期间自动续；启动到一半被杀的，一分钟后别的进程能接着
        await roles.migrate()  # 旧群设置里的负责人、验收人迁成角色（只在第一次有事做）
        await fulltext.upgrade()  # 全文索引：升级到三字索引表后第一次启动从原文重建、删旧的 FTS5 表（只在第一次有事做）
        await agents.init()  # 岗位助手：补内置的、读进内存，旧工单第一次补归属
        await identity.init()  # 统一身份：群成员里没登记的账号登记上，账号和人的对应读进内存


async def _forever() -> None:
    await asyncio.Event().wait()


_NOT_SET = ("FEISHU_APP_ID 没设", "FEISHU_APP_SECRET 没设")


async def _setup_mode(problems: list[str], saved: str) -> None:
    """设置模式：还没配平台，或者配置向导存的配置不能用。web 进程只开配置向导和 /healthz，connector、worker 只开 /healthz；
    向导保存后（这个进程或拆开的另一个 web 进程）收尾、原地重启。"""
    s = get_settings()
    setup.STATE["setup"] = True
    setup.STATE["problems"] = [p for p in problems if not p.startswith(_NOT_SET)]
    for p in setup.STATE["problems"]:
        logging.warning("配置有问题：%s", p)
    web = cluster.runs("web")
    server = server_for(s.http_host, s.http_port, setup_app if web else setup_health_app)
    setup.on_restart(lambda: setattr(server, "should_exit", True))
    if web:
        await setup.announce("配置向导存的配置有问题，服务没接上平台" if setup.STATE["problems"] else "还没接上平台")
    else:
        logging.warning("还没接上平台：等 web 进程上的配置向导（/setup）保存配置，保存后这个进程自己重启")
    watcher = asyncio.get_running_loop().create_task(setup.watch_saved(saved), name="setup_watch")
    try:
        await server.serve()
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def _config_saved() -> None:
    """拆成几个进程时，别的进程在配置向导里保存了：这个进程也收尾、原地重启，按新配置连。"""
    setup.request_restart("配置向导里保存了新的配置")


async def amain(role: str = "", platforms: str = "") -> None:
    cluster.configure(role, platforms)
    errors, warns = preflight.check(creds=False)  # 平台凭据和模型可能存在库里（配置向导），连上库再查
    if errors:
        sys.exit(preflight.report(errors, warns))
    try:
        await db.connect()
    except Exception as e:
        sys.exit(f"打不开数据库 {db.where()}：{e.__class__.__name__}: {str(e)[:300]}。"
                 "用 PostgreSQL 时核对 DATABASE_URL 和库能不能连到，细项用 python -m app.doctor 查")
    logging.info("数据库：%s %s；这个进程：%s", "PostgreSQL" if db.is_pg() else "SQLite", db.where(),
                 {"all": "全做（一个进程）", "web": "web（看板和接口）", "connector": "connector（收消息的连接）",
                  "worker": "worker（定时轮询和任务队列）"}[cluster.ROLE]
                 + (f"，只连 {'、'.join(cluster.PLATFORMS)}" if cluster.PLATFORMS else ""))
    saved = await setup.saved_mark()  # 读配置之前记下：之后（别的进程）在向导里保存过，这个进程要重启
    if problem := await setup.load():  # 配置向导存在库里的凭据：解密后叠到配置上，环境变量优先
        await db.close()
        sys.exit(problem)
    s = get_settings()
    errors, more = preflight.creds_problems()
    warns += more
    for w in warns:
        logging.warning("配置提醒：%s", w)
    with config.trial({}):  # 只看环境变量也有的错：向导改不了环境变量，照旧列出来退出
        env_errors = [e for e in preflight.creds_problems()[0] if not e.startswith(_NOT_SET)]
    if env_errors:
        await db.close()
        sys.exit(preflight.report(env_errors, []))
    if not setup.platform_ready() or errors:
        # 还没配平台，或者向导存的配置有错：进设置模式在网页上改
        try:
            await _setup_mode(errors, saved)
        finally:
            await db.close()
        return
    cluster.on_change("config", _config_saved)
    await cluster.start()  # PostgreSQL：登记这个进程、开始报到；别的进程改了统一身份、岗位助手、配置，这边跟着重读或重启
    await _startup_data()
    try:
        bot = await feishu.bot_info()
    except feishu.FeishuError as e:
        text = _feishu_failed(e)
        # 飞书拒了配置向导存的凭据（拿 token 时说凭据不对）：进设置模式在网页上改，不退出（退出了守护进程一直重启也没用）。
        # 网络不通、被限流、飞书自己出错、机器人没启用这类照旧退出，由守护进程重启，修好后自己恢复
        wizard = (e.path == "tenant_access_token" and e.code != -1 and not 500 <= e.code < 600
                  and e.code not in net.RATE_LIMITED["feishu"]
                  and (setup.is_stored("FEISHU_APP_ID") or setup.is_stored("FEISHU_APP_SECRET")))
        if cluster.connects("feishu") and not wizard:
            await ops.startup_failed(text)  # 接了钉钉的，经钉钉私信管理员（6 小时内一次，守护进程会一直重启）
        for ch in channels.enabled():
            await ch.close()
        await feishu.close()
        try:
            if wizard:
                await _setup_mode([text], saved)
        finally:
            await cluster.stop()
            await db.close()
        if wizard:
            return
        sys.exit(text)
    logging.info("机器人：%s（%s）", bot.get("app_name"), bot.get("open_id"))
    events.BOT_OPEN_ID = bot.get("open_id", "")  # 认「@了机器人」：钉钉、企业微信转进来的消息也走 events，web 进程也要
    await agents.probe_apps()  # 配了自己飞书应用的岗位助手：查凭据、记下机器人名字；不行的先用主机器人发
    server = server_for(s.http_host, s.http_port, app if cluster.runs("web") else health_app)
    setup.on_restart(lambda: setattr(server, "should_exit", True))  # 配置向导保存后：停 HTTP、收尾、原地重启
    if await setup.saved_mark() != saved:  # 读完配置到这会儿之间别的进程保存过（之后的由 cluster 的 config 版本管）
        setup.request_restart("启动途中配置向导里保存了新的配置")
    if cluster.runs("web"):
        await setup.announce("还没有全局管理员，配置向导也还没走完")  # 有全局管理员、或者向导走完了就不打
    loop = asyncio.get_running_loop()
    dead = {"ws": False, "lost": ""}

    def on_ws_dead() -> None:
        dead["ws"] = True
        server.should_exit = True

    def lost(what: str):
        def handler() -> None:  # 收消息的连接的租约丢了、或那段代码自己停了：退出，交给守护进程重启（免得和接手的进程同时连着）
            dead["lost"] = what
            server.should_exit = True
        return handler

    async def feishu_conn() -> None:
        events.start_ws(loop, bot.get("open_id", ""), on_ws_dead)
        # 连接起来以后的两步只是记录、提醒：出错（库抖一下）只记日志，不能让 body 结束（结束了进程就要退出重启）
        try:
            await agents.publish_down()  # 拆成多进程时：岗位助手自己的应用哪些用不了，以这个进程看到的为准
            await ops.after_start()  # 飞书长连接一小时内断了好几次的，排一条私信给管理员
        except Exception:  # noqa: BLE001
            logging.exception("飞书长连接起来以后记录状态出错")
        await _forever()

    def other_conn(ch):
        async def body() -> None:  # 钉钉 Stream、企业微信长连接；连不上只记日志、自己重连，不挡飞书
            ch.start(loop)
            logging.info("%s：%s", ch.label, ch.status() or "收消息的连接已启动")
            if cluster.shared() and hasattr(ch, "relay"):  # 企业微信：别的进程要发的消息经这条连接发
                await ch.relay()
            await _forever()
        return body

    conn_tasks = []
    if cluster.connects("feishu"):
        conn_tasks.append(loop.create_task(cluster.lead("conn:feishu", feishu_conn, lost("飞书")), name="conn_feishu"))
    for ch in channels.enabled():
        if ch.platform != "feishu" and cluster.connects(ch.platform) and ch.connected() is not None:
            conn_tasks.append(loop.create_task(cluster.lead(f"conn:{ch.platform}", other_conn(ch), lost(ch.label)),
                                               name=f"conn_{ch.platform}"))
    if cluster.runs("connector") or cluster.runs("worker"):
        await extractor.resume()  # 重启前没来得及识别的群消息补排一次（看图做到一半停了的也放回去）
    worker_task = None
    others = []
    if cluster.runs("worker"):
        async def lead_body() -> None:  # worker 主：提醒轮询、拉回多维表的改动（网络慢时不挡提醒）
            # TaskGroup：一个出错停了，另一个也一起停（gather 不会停另一个，留下没人管的循环，换主后两份一起跑）
            async with asyncio.TaskGroup() as tg:
                tg.create_task(worker.loop())
                tg.create_task(bitable.loop())
        worker_task = loop.create_task(cluster.lead("worker", lead_body), name="worker")
        if jobs.queued():
            others.append(loop.create_task(jobs.loop(), name="jobs"))
    others.append(loop.create_task(ops.loop(), name="ops"))  # 连着出错、连接断开久了私信管理员
    try:
        await server.serve()
    finally:
        await shutdown(worker_task, others)
        if dead["ws"]:
            await ops.note_exit("飞书长连接断了")
        await llm.close()
        await feishu.close()
        for ch in channels.enabled():
            await ch.close()
        for t in conn_tasks:  # 连接都关了再放掉租约，免得接手的进程和这边同时连着
            t.cancel()
        await asyncio.gather(*conn_tasks, return_exceptions=True)
        await cluster.stop()
        await db.close()
    if dead["ws"]:
        sys.exit("飞书长连接断了，进程退出，交给守护进程（docker restart 等）重启")
    if dead["lost"]:
        sys.exit(f"{dead['lost']}收消息的连接停了，或者租约很久没续上、可能已被别的进程接手，进程退出，交给守护进程重启")


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m app.main", description="Collie 服务")
    ap.add_argument("--role", default="", help="all（默认，一个进程全做）、web、connector、worker；也可以用环境变量 COLLIE_ROLE")
    ap.add_argument("--platforms", default="",
                    help="connector 只连这几个平台，逗号隔开（feishu,dingtalk,wecom）；也可以用 COLLIE_PLATFORMS")
    args = ap.parse_args()
    logsetup.setup()
    asyncio.run(amain(args.role, args.platforms))
    if setup.restart_wanted() and not _draining["signals"]:  # 重启途中收到了退出信号（docker stop）：就退出，不重启
        _reexec()


def _reexec() -> None:
    """配置向导保存后：收尾已经做完，用启动时的同一条命令原地重启（进程号不变，Docker、systemd 看不出来）。
    打开的文件、监听的端口都是不继承的（Python 默认），新进程从头读配置、连库、接平台。环境变量用读 .env 之前的那份，
    .env 后来改过的照样重新读。"""
    logging.warning("按新的配置重启")
    for h in logging.getLogger().handlers:
        h.flush()
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(sys.executable, sys.orig_argv, config.BASE_ENV)


if __name__ == "__main__":
    main()
