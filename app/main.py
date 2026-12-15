"""启动：python -m app.main

主线程跑一个事件循环：提醒轮询、HTTP 接口、所有业务处理；飞书长连接在单独线程里收事件，转交过来。
配了钉钉的，钉钉 Stream 长连接在另一个线程里收消息和卡片回调，同样转交过来（app/channels/dingtalk.py）。
配了企业微信的：长连接模式在主事件循环里起一个任务连企业微信；回调模式由 HTTP 服务的 /wecom/callback 收（app/channels/wecom.py）。
"""

import asyncio
import logging
import sys

import uvicorn

from . import agents, bitable, channels, db, events, feishu, identity, llm, preflight, roles, worker
from .config import get_settings
from .webhook import app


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
    await db.connect()
    await roles.migrate()  # 旧群设置里的负责人、验收人迁成角色（只在第一次有事做）
    await agents.init()  # 岗位助手：补内置的、读进内存，旧工单第一次补归属
    await identity.init()  # 统一身份：群成员里没登记的账号登记上，账号和人的对应读进内存
    try:
        bot = await feishu.bot_info()
    except feishu.FeishuError as e:
        await feishu.close()
        await db.close()
        sys.exit(_feishu_failed(e))
    logging.info("机器人：%s（%s）", bot.get("app_name"), bot.get("open_id"))
    await agents.probe_apps()  # 配了自己飞书应用的岗位助手：查凭据、记下机器人名字；不行的先用主机器人发
    server = uvicorn.Server(uvicorn.Config(app, host=s.http_host, port=s.http_port, log_level="warning"))
    dead = {"ws": False}

    def on_ws_dead() -> None:
        dead["ws"] = True
        server.should_exit = True

    events.start_ws(asyncio.get_running_loop(), bot.get("open_id", ""), on_ws_dead)
    for ch in channels.enabled():  # 其他平台收消息的连接（钉钉 Stream、企业微信长连接）；连不上只记日志、自己重连，不挡飞书
        if ch.platform != "feishu":
            ch.start(asyncio.get_running_loop())
            logging.info("%s：%s", ch.label, ch.status() or "收消息的连接已启动")
    worker_task = asyncio.create_task(worker.loop(), name="worker")
    bitable_task = asyncio.create_task(bitable.loop(), name="bitable")  # 拉回多维表的改动，网络慢时不挡提醒
    try:
        await server.serve()
    finally:
        worker_task.cancel()
        bitable_task.cancel()
        await llm.close()
        await feishu.close()
        for ch in channels.enabled():
            await ch.close()
        await db.close()
    if dead["ws"]:
        sys.exit("飞书长连接断了，进程退出，交给守护进程（docker restart 等）重启")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(amain())


if __name__ == "__main__":
    main()
