"""本地演示模式：不连飞书、钉钉、企业微信，用网页模拟几个工作群（三个飞书群、一个钉钉群、一个企业微信群）。

  LLM_API_KEY=你的模型密钥 .venv/bin/python -m app.sim          # 打开 http://127.0.0.1:8791/sim，看板在 /admin
  .venv/bin/python -m app.sim --reset                        # 清空演示数据重来（不配模型也能启动）
  .venv/bin/python -m app.sim --database-url postgresql://用户@主机:端口/库名 [--reset]   # 演示跑在 PostgreSQL 上

看板选全局管理员（陈静）登录后点名字旁的「平台配置」，能对着模拟的平台走一遍配置向导 /setup（凭据那几步只能看）。

配了模型就照常调用（识别工单、整理经验要用）；没配也能启动，靠模型的功能关掉（页面左下角有提示），
卡片按钮、提醒、会签审批代理、告警派单、看板照常。数据存在 data/sim.db，和正式库分开。

--database-url：看演示在 PostgreSQL 上跑（和正式服务一样走任务队列、进程报到、租约）。要给演示专门建一个库：
只认空库、演示用过的库，或者用迁移工具从演示库（data/sim.db）迁过去的库；库里已经有正式数据（没有演示表）就不启动。
--reset 在 PostgreSQL 上是删掉 Collie 和演示的表再重建。.env 里的 DATABASE_URL 演示一概不用。
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _option(name: str) -> str:
    """命令行里 --name 值 / --name=值（配置要在导入别的模块之前定下来，所以不用 argparse 之后再设）。"""
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1].strip()
        if a.startswith(name + "="):
            return a[len(name) + 1:].strip()
    return ""


# 演示默认用自己的 SQLite 库；.env 或环境里配的正式库地址（DATABASE_URL）不能拿来写演示数据，只认命令行 --database-url。
# 设成空串，.env 也不会再填它。--database-url 只收 PostgreSQL：写 sqlite:///正式库 再加 --reset 会把正式库文件删掉
os.environ["DATABASE_URL"] = _option("--database-url")
if os.environ["DATABASE_URL"] and not os.environ["DATABASE_URL"].startswith(("postgresql://", "postgres://")):
    sys.exit("--database-url 只收 postgresql://用户@主机:端口/库名（演示用 SQLite 时不写，固定是 data/sim.db）")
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

from .. import (agents, cluster, db, events, fulltext, identity, jobs, llm, logsetup, ops, preflight,  # noqa: E402
               roles, worker)  # 环境变量要先于配置读取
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
    reset = "--reset" in sys.argv
    if db.is_pg():
        if problem := _pg_prepare(reset):
            sys.exit(problem)
        logging.info("演示数据库：PostgreSQL %s", db.where())
    elif reset:
        for suffix in ("", "-wal", "-shm"):
            Path(s.db_path + suffix).unlink(missing_ok=True)
    if reset:
        (ROOT / "data" / "sim_mes.db").unlink(missing_ok=True)
    await db.connect()
    await cluster.start()  # PostgreSQL：登记进程、报到（任务队列按它回收死进程的活）；SQLite 什么都不做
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
    # 演示是一个进程：SQLite 直接当主；PostgreSQL 上和正式服务一样抢租约（同一个库只该开一个演示）
    worker_task = asyncio.create_task(cluster.lead("worker", worker.loop), name="worker")
    # 三个平台的「收消息连接」也都在这个进程里（模拟的）：PostgreSQL 上和正式服务一样拿着各平台连接的租约，
    # 不然企业微信的消息会被当成连接在别的进程上，放进 outbox 等人转发，就一直发不出来
    conns = [asyncio.create_task(cluster.lead(f"conn:{p}", lambda: asyncio.Event().wait()), name=f"conn_{p}")
             for p in cluster.PLATFORM_NAMES] if cluster.shared() else []
    others = [asyncio.create_task(ops.loop(), name="ops")]  # 演示里不看平台连接，只看定时轮询卡没卡住
    if jobs.queued():  # PostgreSQL：识别、整理经验这些排进库里的任务队列，这个进程自己取来做
        others.append(asyncio.create_task(jobs.loop(), name="jobs"))
    logging.info("演示页面：http://%s:%s/sim", s.http_host, s.http_port)
    server = server_for(s.http_host, s.http_port)
    try:
        await server.serve()
    finally:
        await shutdown(worker_task, others)  # 和正式服务一样收尾
        await llm.close()
        for t in conns:  # 放掉连接的租约
            t.cancel()
        await asyncio.gather(*conns, return_exceptions=True)
        await cluster.stop()
        await db.close()


def _pg_prepare(reset: bool) -> str:
    """演示用 PostgreSQL 库：库里有 Collie 的表却没有演示表（正式库）就不碰，返回原因；--reset 删掉 Collie 和演示的表
    （下面 connect 时重建）。连不上也返回原因。"""
    import psycopg
    from psycopg import sql

    ours = db.tables() + list(backend.TABLES)
    try:
        con = psycopg.connect(get_settings().database_url, connect_timeout=5, autocommit=True)
    except psycopg.Error as e:
        return f"连不上演示用的 PostgreSQL（{db.where()}）：{e.__class__.__name__}。核对 --database-url，库要先建好"
    try:
        have = {r[0] for r in con.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")}
        if (have & set(db.tables())) and not (have & set(backend.TABLES)):
            return (f"{db.where()} 里已经有 Collie 的数据、却没有演示的表，像是正式库：演示不往里写。"
                    "给演示单独建一个空库（createdb collie_sim），或者用迁移工具从 data/sim.db 迁过去的库")
        if reset and have & set(ours):
            with con.transaction():
                con.execute("SELECT pg_advisory_xact_lock(%s)", (db.SETUP_LOCK,))
                con.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(
                    sql.SQL(", ").join(sql.Identifier(t) for t in ours if t in have)))
            logging.info("演示库已清空（删掉了 %s 张表，马上重建）", len(have & set(ours)))
    finally:
        con.close()
    return ""


def main() -> None:
    logsetup.setup()
    asyncio.run(amain())


if __name__ == "__main__":
    main()
