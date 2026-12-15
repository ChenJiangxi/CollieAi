"""数据库备份：每天 BACKUP_TIME（默认 03:30）在线备份一份到 BACKUP_DIR（默认数据库所在目录下的 backup/），只留最新一份。

用 SQLite 的备份接口，从另开的一个连接整库复制：库是 WAL 模式，复制期间群里的消息、按钮照常写入，
备份拿到的是开始那一刻的完整快照。先写成 .tmp，跑一遍 quick_check 没问题再改名，然后删掉旧备份；
任何一步失败，旧备份都不动。失败一小时后再试，当天试满 3 次还不行就私信全局管理员。
服务在那个时间没开着，当天开起来后补备份。

  .venv/bin/python -m app.backup                         # 马上备份一份（升级、迁移前用；服务在跑也可以）
  docker compose exec collie python -m app.backup        # Docker 部署时

恢复：停掉服务，把备份文件复制成 DB_PATH（比如 data/collie.db），删掉旁边的 collie.db-wal、collie.db-shm，再启动。
只留一份，要留历史就定时把备份目录复制到别的机器上。

用 PostgreSQL（DATABASE_URL=postgresql://…）时调本机的 pg_dump 导出成「库名-年月日-时分.dump」（自定义格式，
版本不能比服务器旧），连接参数经环境变量传给它，密码不出现在命令行里。没装 pg_dump 时备份算失败、照常提醒；
托管数据库自带备份的，设 BACKUP_TIME=off。
恢复：停掉服务，pg_restore --clean --if-exists -d 库地址 备份文件，再启动。
"""

import asyncio
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from . import db
from . import timeutil as tu
from .config import get_settings

log = logging.getLogger(__name__)

TRIES = 3           # 一天最多试几次
RETRY_AFTER = 3600  # 失败后多久再试


def folder() -> Path:
    s = get_settings()
    return Path(s.backup_dir) if s.backup_dir else Path(s.db_path).parent / "backup"


def _pg_params() -> dict:
    from psycopg.conninfo import conninfo_to_dict
    return conninfo_to_dict(get_settings().database_url)


def _name() -> tuple[str, str]:
    """（备份文件名的前缀, 扩展名）：SQLite 是库文件名和 .db，PostgreSQL 是库名和 .dump。"""
    if db.is_pg():
        return re.sub(r"[^\w.-]", "_", str(_pg_params().get("dbname") or "collie")), "dump"
    return Path(get_settings().db_path).stem, "db"


def existing() -> list[Path]:
    """已有的备份文件（库名-年月日-时分.db 或 .dump），新的在前。只认这个格式，备份目录和数据目录是同一个也不会删错文件。"""
    stem, ext = _name()
    pattern = re.compile(rf"{re.escape(stem)}-\d{{8}}-\d{{4}}\.{ext}")
    try:
        files = [p for p in folder().iterdir() if pattern.fullmatch(p.name) and p.is_file()]
    except OSError:
        return []
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def backup_now() -> tuple[Path, int]:
    """同步执行一次备份，返回（备份文件, 字节数）。失败抛异常，旧备份不动。"""
    if db.is_pg():
        return _pg_dump()
    s = get_settings()
    src_path = Path(s.db_path)
    if not src_path.exists():
        raise FileNotFoundError(f"没有数据库文件 {src_path}（核对 DB_PATH）")
    d = folder()
    d.mkdir(parents=True, exist_ok=True)
    wal = Path(f"{src_path}-wal")
    need = src_path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)
    free = shutil.disk_usage(d).free
    if free < need * 1.2 + 50 * 1024 * 1024:
        raise OSError(f"{d} 所在磁盘只剩 {free / 1024 / 1024:.0f} MB，数据库有 {need / 1024 / 1024:.0f} MB，放不下备份")

    dest = d / f"{src_path.stem}-{tu.local().strftime('%Y%m%d-%H%M')}.db"
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.unlink(missing_ok=True)
    os.close(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600))  # 备份里是全部数据，只给运行用户读
    try:
        src = sqlite3.connect(str(src_path), timeout=30)
        try:
            out = sqlite3.connect(str(tmp))
            try:
                src.backup(out)  # 一步复制完：整个过程拿着同一个读快照，不会被中途的写入打断
                check = out.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                out.close()
        finally:
            src.close()
        if check != "ok":
            raise RuntimeError(f"备份文件自检没通过：{check}")
        os.replace(tmp, dest)
    except BaseException:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{tmp}{suffix}").unlink(missing_ok=True)
        raise
    for old in existing():
        if old != dest:
            old.unlink(missing_ok=True)
    return dest, dest.stat().st_size


# libpq 连接参数 → pg_dump 认的环境变量
_PG_ENV = {"host": "PGHOST", "hostaddr": "PGHOSTADDR", "port": "PGPORT", "dbname": "PGDATABASE", "user": "PGUSER",
           "password": "PGPASSWORD", "sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT", "sslcert": "PGSSLCERT",
           "sslkey": "PGSSLKEY", "connect_timeout": "PGCONNECT_TIMEOUT", "options": "PGOPTIONS",
           "application_name": "PGAPPNAME", "target_session_attrs": "PGTARGETSESSIONATTRS"}


def _pg_dump() -> tuple[Path, int]:
    exe = shutil.which("pg_dump")
    if not exe:
        raise FileNotFoundError("用 PostgreSQL 时备份要用 pg_dump，本机没装（装 postgresql-client；托管数据库自带备份的设 BACKUP_TIME=off）")
    env = dict(os.environ)
    for k, v in _pg_params().items():
        if k in _PG_ENV and v:
            env[_PG_ENV[k]] = str(v)
    d = folder()
    d.mkdir(parents=True, exist_ok=True)
    stem, ext = _name()
    dest = d / f"{stem}-{tu.local().strftime('%Y%m%d-%H%M')}.{ext}"
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.unlink(missing_ok=True)
    os.close(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600))
    try:
        p = subprocess.run([exe, "--format=custom", "--no-owner", f"--file={tmp}"], env=env, capture_output=True,
                           text=True, timeout=3600)
        if p.returncode != 0:
            raise RuntimeError(f"pg_dump 失败：{(p.stderr or p.stdout).strip()[-300:]}")
        if tmp.stat().st_size == 0:
            raise RuntimeError("pg_dump 导出的文件是空的")
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    for old in existing():
        if old != dest:
            old.unlink(missing_ok=True)
    return dest, dest.stat().st_size


async def run() -> tuple[Path, int]:
    """在线程里备份，不挡住主循环。"""
    t0 = time.monotonic()
    path, size = await asyncio.to_thread(backup_now)
    log.info("数据库已备份到 %s（%.1f MB，用时 %.1f 秒）", path, size / 1024 / 1024, time.monotonic() - t0)
    return path, size


async def due() -> None:
    """worker 每轮调用：过了 BACKUP_TIME、今天还没备份成功就备份一次。"""
    s = get_settings()
    if s.backup_time == "off":
        return
    try:
        at = tu.today_at(s.backup_time)
    except ValueError:
        return
    now = tu.now()
    if now < at:
        return
    today = tu.day_start()
    st = await db.kv_get("backup", {}) or {}
    if st.get("day") == today and (st.get("ok") or st.get("tries", 0) >= TRIES or now < st.get("next", 0)):
        return
    tries = st.get("tries", 0) + 1 if st.get("day") == today else 1
    # 先记下这次尝试：备份里的这条记录是 ok=False，用备份恢复后会再备份一次，无妨
    await db.kv_set("backup", {"day": today, "tries": tries, "next": now + RETRY_AFTER, "ok": False})
    try:
        path, size = await run()
    except Exception as e:
        log.exception("数据库备份失败（今天第 %s 次）", tries)
        await db.kv_set("backup", {"day": today, "tries": tries, "next": now + RETRY_AFTER, "ok": False,
                                   "error": f"{e.__class__.__name__}: {e}"[:300]})
        if tries >= TRIES:
            await _notify(f"{e.__class__.__name__}: {e}"[:300])
        return
    await db.kv_set("backup", {"day": today, "tries": tries, "ok": True, "at": now, "path": str(path), "size": size})


async def _notify(err: str) -> None:
    from . import ops
    s = get_settings()
    files = existing()
    last = (f"现在能用的最近一份是 {files[0].name}（{tu.fmt(int(files[0].stat().st_mtime))}）" if files
            else "现在一份备份都没有")
    text = (f"数据库今天备份了 {TRIES} 次都没成功：{err}。{last}。"
            f"看一下 {folder()} 所在磁盘的空间和写权限，处理好之后可以运行 python -m app.backup 手动备份一份；"
            f"不处理的话明天 {s.backup_time} 会再试。")
    await ops.tell_admins(text)


def main() -> None:
    try:
        path, size = backup_now()
    except Exception as e:
        sys.exit(f"备份失败：{e.__class__.__name__}: {e}")
    print(f"已备份到 {path}（{size / 1024 / 1024:.1f} MB），旧备份已删掉")


if __name__ == "__main__":
    main()
