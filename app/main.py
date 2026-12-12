"""启动：python -m app.main

主线程跑一个事件循环：提醒轮询、HTTP 接口、所有业务处理；飞书长连接在单独线程里收事件，转交过来。
"""

import asyncio
import logging
import sys

import uvicorn

from . import bitable, db, events, feishu, llm, worker
from .config import get_settings
from .webhook import app


async def amain() -> None:
    s = get_settings()
    missing = [n for n, v in (("FEISHU_APP_ID", s.feishu_app_id), ("FEISHU_APP_SECRET", s.feishu_app_secret),
                              ("LLM_API_KEY", s.llm_api_key)) if not v]
    if missing:
        sys.exit(f"缺少配置：{', '.join(missing)}（见 README）")
    await db.connect()
    bot = await feishu.bot_info()
    logging.info("机器人：%s（%s）", bot.get("app_name"), bot.get("open_id"))
    server = uvicorn.Server(uvicorn.Config(app, host=s.http_host, port=s.http_port, log_level="warning"))
    dead = {"ws": False}

    def on_ws_dead() -> None:
        dead["ws"] = True
        server.should_exit = True

    events.start_ws(asyncio.get_running_loop(), bot.get("open_id", ""), on_ws_dead)
    worker_task = asyncio.create_task(worker.loop(), name="worker")
    bitable_task = asyncio.create_task(bitable.loop(), name="bitable")  # 拉回多维表的改动，网络慢时不挡提醒
    try:
        await server.serve()
    finally:
        worker_task.cancel()
        bitable_task.cancel()
        await llm.close()
        await feishu.close()
        await db.close()
    if dead["ws"]:
        sys.exit("飞书长连接断了，进程退出，交给守护进程（docker restart 等）重启")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(amain())


if __name__ == "__main__":
    main()
