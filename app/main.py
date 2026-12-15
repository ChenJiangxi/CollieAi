"""启动：python -m app.main

主线程跑一个事件循环：提醒轮询、HTTP 接口、所有业务处理；飞书长连接在单独线程里收事件，转交过来。
配了钉钉的，钉钉 Stream 长连接在另一个线程里收消息和卡片回调，同样转交过来（app/channels/dingtalk.py）。
配了企业微信的：长连接模式在主事件循环里起一个任务连企业微信；回调模式由 HTTP 服务的 /wecom/callback 收（app/channels/wecom.py）。

退出（docker stop 发的 SIGTERM、Ctrl-C）：HTTP 先停（正在处理的请求做完），再停识别的等待和提醒轮询（这一轮跑完），
等手上的事（处理消息、按钮、整理经验……）做完，最多 SHUTDOWN_GRACE_SECONDS 秒，然后关连接和数据库。
收尾时再收到一次退出信号就不等了。
"""

import asyncio
import logging
import os
import signal
import sys
import time

import uvicorn

from . import (agents, bg, bitable, channels, db, events, extractor, feishu, fulltext, identity, llm, logsetup, ops,
               preflight, roles, worker)
from .config import get_settings
from .webhook import app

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


def server_for(host: str, port: int) -> uvicorn.Server:
    grace = get_settings().shutdown_grace_seconds
    server = _Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                    timeout_graceful_shutdown=max(1, grace)))
    install_signals(server)
    return server


async def shutdown(worker_task: asyncio.Task, others: list[asyncio.Task]) -> None:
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


async def amain() -> None:
    s = get_settings()
    errors, warns = preflight.check()
    if errors:
        sys.exit(preflight.report(errors, warns))
    for w in warns:
        logging.warning("配置提醒：%s", w)
    try:
        await db.connect()
    except Exception as e:
        sys.exit(f"打不开数据库 {db.where()}：{e.__class__.__name__}: {str(e)[:300]}。"
                 "用 PostgreSQL 时核对 DATABASE_URL 和库能不能连到，细项用 python -m app.doctor 查")
    logging.info("数据库：%s %s", "PostgreSQL" if db.is_pg() else "SQLite", db.where())
    await roles.migrate()  # 旧群设置里的负责人、验收人迁成角色（只在第一次有事做）
    await fulltext.upgrade()  # 全文索引：升级到三字索引表后第一次启动从原文重建、删旧的 FTS5 表（只在第一次有事做）
    await agents.init()  # 岗位助手：补内置的、读进内存，旧工单第一次补归属
    await identity.init()  # 统一身份：群成员里没登记的账号登记上，账号和人的对应读进内存
    try:
        bot = await feishu.bot_info()
    except feishu.FeishuError as e:
        text = _feishu_failed(e)
        await ops.startup_failed(text)  # 接了钉钉的，经钉钉私信管理员（6 小时内一次，守护进程会一直重启）
        for ch in channels.enabled():
            await ch.close()
        await feishu.close()
        await db.close()
        sys.exit(text)
    logging.info("机器人：%s（%s）", bot.get("app_name"), bot.get("open_id"))
    await agents.probe_apps()  # 配了自己飞书应用的岗位助手：查凭据、记下机器人名字；不行的先用主机器人发
    server = server_for(s.http_host, s.http_port)
    dead = {"ws": False}

    def on_ws_dead() -> None:
        dead["ws"] = True
        server.should_exit = True

    events.start_ws(asyncio.get_running_loop(), bot.get("open_id", ""), on_ws_dead)
    for ch in channels.enabled():  # 其他平台收消息的连接（钉钉 Stream、企业微信长连接）；连不上只记日志、自己重连，不挡飞书
        if ch.platform != "feishu":
            ch.start(asyncio.get_running_loop())
            logging.info("%s：%s", ch.label, ch.status() or "收消息的连接已启动")
    await extractor.resume()  # 重启前没来得及识别的群消息补排一次
    await ops.after_start()  # 飞书长连接一小时内断了好几次的，排一条私信给管理员
    worker_task = asyncio.create_task(worker.loop(), name="worker")
    bitable_task = asyncio.create_task(bitable.loop(), name="bitable")  # 拉回多维表的改动，网络慢时不挡提醒
    ops_task = asyncio.create_task(ops.loop(), name="ops")  # 连着出错、连接断开久了私信管理员
    try:
        await server.serve()
    finally:
        await shutdown(worker_task, [bitable_task, ops_task])
        if dead["ws"]:
            await ops.note_exit("飞书长连接断了")
        await llm.close()
        await feishu.close()
        for ch in channels.enabled():
            await ch.close()
        await db.close()
    if dead["ws"]:
        sys.exit("飞书长连接断了，进程退出，交给守护进程（docker restart 等）重启")


def main() -> None:
    logsetup.setup()
    asyncio.run(amain())


if __name__ == "__main__":
    main()
