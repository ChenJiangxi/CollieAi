"""本地演示模式：不连飞书、钉钉、企业微信，用网页模拟几个工作群（三个飞书群、一个钉钉群、一个企业微信群）。

  LLM_API_KEY=你的模型密钥 .venv/bin/python -m app.sim          # 打开 http://127.0.0.1:8791/sim，看板在 /admin
  .venv/bin/python -m app.sim --reset                        # 清空演示数据重来（不配模型也能启动）

配了模型就照常调用（识别工单、整理经验要用）；没配也能启动，靠模型的功能关掉（页面左下角有提示），
卡片按钮、提醒、会签审批代理、告警派单、看板照常。数据存在 data/sim.db，和正式库分开。
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# 演示只用自己的 SQLite 库：.env 或环境里配的正式库地址（DATABASE_URL）不能拿来写演示数据。设成空串，.env 也不会再填它
os.environ["DATABASE_URL"] = ""
os.environ.setdefault("DB_PATH", str(ROOT / "data" / "sim.db"))
os.environ.setdefault("HTTP_PORT", "8791")
os.environ.setdefault("EXTRACT_QUIET_SECONDS", "4")  # 演示时不用等 20 秒
os.environ.setdefault("EXTRACT_MAX_WAIT_SECONDS", "15")
os.environ.setdefault("SIM_MODE", "1")  # 管理者看板不走飞书登录，选人登录
os.environ.setdefault("ADMIN_OPEN_IDS", "ou_sim_chen")  # 演示里陈静（生产计划）是全局管理员
os.environ.setdefault("DATASOURCES_FILE", str(ROOT / "data" / "sim_datasources.json"))  # 模拟 MES 的只读查询
os.environ.setdefault("BACKUP_TIME", "off")  # 演示数据不备份
os.environ.setdefault("CALENDAR_SYNC", "1")  # 会议待办写日程：演示里显示成「私信（演示）」里的飞书日历邀请
# 五个内置岗位助手在演示里各有「自己的飞书应用」（假的，backend 接住），群里以各自的机器人发言、各有头像；
# SIM_AGENT_BOTS=0 时不配，看主机器人替它们说话（卡片标题加「质量助手 · 」）的样子
if os.environ.get("SIM_AGENT_BOTS", "1") != "0":
    for _key in ("plan", "quality", "equipment", "material", "safety"):
        os.environ.setdefault(f"AGENT_{_key.upper()}_APP_ID", f"sim_app_{_key}")
        os.environ.setdefault(f"AGENT_{_key.upper()}_APP_SECRET", "sim")

from .. import agents, cluster, db, events, fulltext, identity, llm, logsetup, ops, preflight, roles, worker  # noqa: E402  环境变量要先于配置读取
from ..config import get_settings  # noqa: E402
from ..webhook import app  # noqa: E402
from . import backend, platforms, seed, web  # noqa: E402


async def amain() -> None:
    from ..main import server_for, shutdown

    s = get_settings()
    errors, warns = preflight.check(sim=True)
    if errors:
        sys.exit(preflight.report(errors, warns))
    for w in warns:
        logging.warning("配置提醒：%s", w)
    if "--reset" in sys.argv:
        for suffix in ("", "-wal", "-shm"):
            Path(s.db_path + suffix).unlink(missing_ok=True)
        (ROOT / "data" / "sim_mes.db").unlink(missing_ok=True)
    await db.connect()
    await roles.migrate()
    await fulltext.upgrade()  # 清空重来时库是空的，只记下版本；旧的演示库第一次升级时重建
    await backend.init()
    backend.install()
    platforms.install()  # 演示里的钉钉群、企业微信群：正式的渠道代码，平台接口换成演示表
    events.BOT_OPEN_ID = backend.BOT_OPEN_ID
    events.MAIN_LOOP = asyncio.get_running_loop()
    seed.prepare_files()
    await seed.run()
    await agents.init()  # 种子写完再补归属：种子里的单直接写库，没走 tickets.create
    await identity.init()  # 种子里的群成员登记成账号
    await agents.probe_apps()  # 记下各助手机器人的名字：群里 @质量助手 时认得出
    app.include_router(web.router)
    worker_task = asyncio.create_task(cluster.lead("worker", worker.loop), name="worker")  # 演示是一个进程：直接当主
    ops_task = asyncio.create_task(ops.loop(), name="ops")  # 演示里不看平台连接，只看定时轮询卡没卡住
    logging.info("演示页面：http://%s:%s/sim", s.http_host, s.http_port)
    server = server_for(s.http_host, s.http_port)
    try:
        await server.serve()
    finally:
        await shutdown(worker_task, [ops_task])  # 和正式服务一样收尾
        await llm.close()
        await db.close()


def main() -> None:
    logsetup.setup()
    asyncio.run(amain())


if __name__ == "__main__":
    main()
