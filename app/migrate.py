"""把 SQLite 库整个拷到 PostgreSQL，拷完逐张表核对行数。

先停服务（迁移期间旧库不能再写），再：
  .venv/bin/python -m app.migrate                              # 旧库是 DB_PATH，新库是 .env 里的 DATABASE_URL
  .venv/bin/python -m app.migrate --to postgresql://用户@主机:端口/库名   # 新库写在命令行（密码用 PGPASSWORD 或 ~/.pgpass 给，
                                                                  # 别写进命令行，会留在 shell 历史里）
  .venv/bin/python -m app.migrate --from data/collie.db --replace  # 新库里已经有数据（比如已经用它启动过服务）时先清空

做的事：
1. 新库上建表、补列、建索引（和服务启动时同一套语句）。整个迁移期间拿着建表的会话锁，这时启动的服务会等迁移做完再开始。
2. 新库的表里已经有数据就停下，加 --replace 才先清空。
3. 在 SQLite 的一个读事务里（同一时刻的快照）逐张表读，用 COPY 写进新库。列按名字对：旧库没有的列（旧版本的库）
   用默认值；旧库多出来的列（新版本代码才有的）就停下，先换新代码。SQLite 允许、PostgreSQL 不收的值按列改写并数出来：
   整数列里的空串、文字（改成空，不许空的改成 0）、小数（四舍五入），文字里的 \\x00（去掉），坏的 UTF-8 字节（换成 �）。
4. 核对每张表的行数和最大 id；复制期间旧库被别的连接改过（服务没停）也算失败。不一致、中途出错都整个撤回，
   新库回到迁移前的样子（建好的表留着）。
5. 自增 id 接着旧库往下编（SQLite 用过又删掉的号也不再用）。setval 不随事务撤回，所以放在核对之后。
   然后提交，对拷过的表 ANALYZE 一遍（这一步出错只提醒）。

旧库是演示库（data/sim.db）时演示自己的表 sim_* 也建上、一起拷，迁过去的库能用 python -m app.sim --database-url 接着演示。

不拷：旧版全文检索的 *_fts 表（新版用 search_grams，跟着拷；旧库还没升级过的，新库第一次启动时重建）、
SQLite 自己的表；kv 里的 backup（SQLite 备份文件的记录，换成 PostgreSQL 后服务当天就用 pg_dump 备份一次）。
"""

import argparse
import math
import sqlite3
import sys
import time
from pathlib import Path

from . import db
from .config import get_settings

INT_TYPES = {"bigint", "integer", "smallint"}
FLOAT_TYPES = {"double precision", "real", "numeric"}
SKIP_ROWS = {"kv": ("key <> ?", ("backup",))}  # 表 → (条件, 参数)：这些行不拷


class Stop(Exception):
    """迁不下去，原因写给运维看。"""


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _fixer(where: str, pgtype: str, nullable: bool, notes: dict):
    """按 PostgreSQL 的列类型改写 SQLite 读出来的值；改了的按（列, 怎么改的）计数。"""

    def note(why: str) -> None:
        notes[(where, why)] = notes.get((where, why), 0) + 1

    def text_of(v) -> str:
        return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)

    if pgtype in INT_TYPES:
        empty = None if nullable else 0

        def fix(v):
            if v is None or type(v) is int:
                return v
            if isinstance(v, float):
                f = v
            else:
                s = text_of(v).strip()
                try:
                    return int(s)
                except ValueError:
                    pass
                try:
                    f = float(s)
                except ValueError:
                    note(("空串" if not s else "不是数字") + ("改成空" if nullable else "改成 0"))
                    return empty
            if not math.isfinite(f):
                note("不是有限的数" + ("改成空" if nullable else "改成 0"))
                return empty
            if not f.is_integer():
                note("小数四舍五入成整数")
            return math.floor(f + 0.5)
        return fix

    if pgtype in FLOAT_TYPES:
        empty = None if nullable else 0.0

        def fix(v):
            if v is None or type(v) in (int, float):
                return v
            s = text_of(v).strip()
            try:
                return float(s)
            except ValueError:
                note(("空串" if not s else "不是数字") + ("改成空" if nullable else "改成 0"))
                return empty
        return fix

    def fix(v):  # 文字列
        if type(v) is str:
            if "\x00" in v:
                note("去掉了 \\x00")
                return v.replace("\x00", "")
            return v
        if v is None:
            return None
        if isinstance(v, bytes):
            note("二进制内容按 UTF-8 转成文字")
            return v.decode("utf-8", "replace").replace("\x00", "")
        return str(v)
    return fix


def _open_source(path: Path, notes: dict) -> sqlite3.Connection:
    if not path.is_file():
        raise Stop(f"旧库 {path} 不存在（用 --from 指定 SQLite 库文件）")

    def text(b: bytes) -> str:  # 别的工具写进去的坏 UTF-8：默认会让整个读取报错
        try:
            return b.decode("utf-8")
        except UnicodeDecodeError:
            key = ("（不分列）", "不是合法 UTF-8 的文字，坏字节换成 �")
            notes[key] = notes.get(key, 0) + 1
            return b.decode("utf-8", "replace")

    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30, isolation_level=None)
        con.text_factory = text
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as e:
        raise Stop(f"旧库 {path} 打不开：{e}") from None
    return con


def _source_tables(src: sqlite3.Connection) -> set[str]:
    return {r[0].lower() for r in src.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite~_%' ESCAPE '~'")}


def _demo_tables(have: set[str]) -> list[str]:
    """旧库是演示库时，演示自己的表（app/sim/backend.py）；不是返回空。"""
    from .sim.backend import TABLES

    return list(TABLES) if set(TABLES) <= have else []


def _demo_schema() -> str:
    from .sim.backend import SCHEMA

    return SCHEMA


def _target_columns(tgt) -> dict[str, list[tuple[str, str, bool]]]:
    """新库各表的列：[(列名, 类型, 能不能为空)]，按列的顺序。"""
    out: dict[str, list[tuple[str, str, bool]]] = {}
    for t, c, typ, nullable in tgt.execute(
            "SELECT table_name, column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() ORDER BY table_name, ordinal_position").fetchall():
        out.setdefault(t.lower(), []).append((c.lower(), typ, nullable == "YES"))
    return out


def _collation_note(tgt) -> str:
    row = tgt.execute("SELECT datcollate, datctype FROM pg_database WHERE datname = current_database()").fetchone()
    ok = {"c", "posix", "c.utf-8", "c.utf8", "ucs_basic"}
    if row and (row[0] or "").lower() in ok and (row[1] or "").lower() in ok:
        return ""
    return (f"新库的排序规则是 {row[0] if row else '?'}，不是 C：人名、群名的排序和英文大小写的处理会和 SQLite 不一样"
            "（不影响数据）。介意的话按 docs/SETUP.md「数据库」一节用 LC_COLLATE 'C' 重新建库再迁。")


def migrate(source: Path, url: str, replace: bool) -> int:
    import psycopg
    from psycopg import sql

    t0 = time.monotonic()
    notes: dict[tuple[str, str], int] = {}
    src = _open_source(source, notes)
    print(f"旧库：{source}（{source.stat().st_size / 1024 / 1024:.1f} MB）")
    try:
        tgt = psycopg.connect(url, connect_timeout=10, autocommit=True)
    except psycopg.ProgrammingError:  # 连接串解析不了：libpq 的原话会带上地址里的片段（可能是密码），不回显
        src.close()
        raise Stop("新库的地址写法不对：postgresql://用户:密码@主机:端口/库名，密码里的 @ : / % 等字符要按 URL 编码"
                   "（比如 % 写成 %25、@ 写成 %40），或者地址里不写密码、改用 PGPASSWORD") from None
    except psycopg.Error as e:
        src.close()
        raise Stop(f"连不上新库 {db.mask_url(url)}：{str(e).strip()}") from None
    try:
        ver = tgt.execute("SHOW server_version").fetchone()[0]
        print(f"新库：{db.mask_url(url)}（PostgreSQL {ver.split()[0]}）")
        enc = tgt.execute("SHOW server_encoding").fetchone()[0]
        if enc.upper() not in ("UTF8", "UTF-8"):
            raise Stop(f"新库的编码是 {enc}，存不了中文：按 docs/SETUP.md「数据库」一节用 ENCODING 'UTF8' 建库")
        if warn := _collation_note(tgt):
            print(f"提醒：{warn}")
        tgt.execute("SET statement_timeout = 0")  # 托管数据库常设语句超时，大表的 COPY 会被它掐掉

        # 1. 建表；锁拿到迁移结束，这期间启动的服务在建表那一步等着
        tgt.execute("SELECT pg_advisory_lock(%s)", (db.SETUP_LOCK,))
        for q in db.pg_setup_sql():
            tgt.execute(q, ())
        have = _source_tables(src)
        demo = _demo_tables(have)
        if demo:  # 旧库是演示库（data/sim.db）：演示的表也建上、一起拷，迁过去的库能用 app.sim --database-url 接着演示
            for q in db.pg_script_sql(_demo_schema()):
                tgt.execute(q, ())
        cols_of = _target_columns(tgt)

        # 2. 对表、对列
        ours = [t for t in db.tables() + demo if t in cols_of]
        if not any(t in have for t in ("tickets", "chats", "messages")):
            raise Stop(f"{source} 里没有工单、群、消息表，不像 Collie 的库")
        plan: list[tuple[str, list[tuple[str, str, bool]]]] = []
        newer: list[str] = []
        for t in ours:
            if t not in have:
                continue
            src_cols = {r[1].lower() for r in src.execute(f"PRAGMA table_info({_q(t)})")}
            tcols = [c for c in cols_of[t] if c[0] in src_cols]
            newer += [f"{t}.{c}" for c in sorted(src_cols - {c[0] for c in cols_of[t]})]
            plan.append((t, tcols))
        if newer:
            raise Stop("旧库里有这个版本的代码不认识的列（库是更新版本的代码写的？）：" + "、".join(newer[:20])
                       + "。先把代码换成和旧库一样或更新的版本再迁")
        older = [t for t in ours if t not in have]
        skipped = sorted(have - set(ours))

        busy = [t for t in ours if tgt.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(
            sql.Identifier(t))).fetchone()[0]]
        if busy and not replace:
            raise Stop("新库里已经有数据：" + "、".join(busy) + "。多半是已经用这个库启动过服务；"
                       "确认里面的数据都不要了，加 --replace 先清空再迁")

        # 3. 拷：SQLite 一个读事务（快照），PostgreSQL 一个事务（出错整个撤回）
        version = src.execute("PRAGMA data_version").fetchone()[0]
        src.execute("BEGIN")
        counts: dict[str, tuple[int, int | None]] = {}
        for t, _ in plan:
            cond, args = SKIP_ROWS.get(t, ("1=1", ()))
            agg = "COUNT(*), MAX(id)" if db.serial(t) else "COUNT(*), NULL"
            counts[t] = tuple(src.execute(f"SELECT {agg} FROM {_q(t)} WHERE {cond}", args).fetchone())
        seqs = ({r[0].lower(): r[1] or 0 for r in src.execute("SELECT name, seq FROM sqlite_sequence")}
                if "sqlite_sequence" in {r[0] for r in src.execute("SELECT name FROM sqlite_master")} else {})
        total = sum(n for n, _ in counts.values())
        print(f"要拷 {len(plan)} 张表、{total:,} 行" + ("（先清空新库）" if busy else ""))

        had_backup = "kv" in have and src.execute("SELECT 1 FROM kv WHERE key='backup'").fetchone() is not None
        with tgt.transaction():  # 连接是自动提交的，这里显式 BEGIN … COMMIT，出异常 ROLLBACK
            if busy:
                tgt.execute(sql.SQL("TRUNCATE {} RESTART IDENTITY").format(
                    sql.SQL(", ").join(sql.Identifier(t) for t in ours)))
            for t, tcols in plan:
                n_src = counts[t][0]
                if not n_src:
                    continue
                t1 = time.monotonic()
                fixes = [_fixer(f"{t}.{c}", typ, nullable, notes) for c, typ, nullable in tcols]
                cond, args = SKIP_ROWS.get(t, ("1=1", ()))
                rows = src.execute(f"SELECT {', '.join(_q(c) for c, _, _ in tcols)} FROM {_q(t)} WHERE {cond}", args)
                stmt = sql.SQL("COPY {} ({}) FROM STDIN").format(
                    sql.Identifier(t), sql.SQL(", ").join(sql.Identifier(c) for c, _, _ in tcols))
                with tgt.cursor() as cur, cur.copy(stmt) as cp:
                    for row in rows:
                        cp.write_row([f(v) for f, v in zip(fixes, row)])
                print(f"  {t:<20}{n_src:>11,} 行  {time.monotonic() - t1:6.1f} 秒", flush=True)

            # 4. 核对
            bad = []
            for t, _ in plan:
                agg = sql.SQL("COUNT(*), MAX(id)" if db.serial(t) else "COUNT(*), NULL")
                got = tuple(tgt.execute(sql.SQL("SELECT {} FROM {}").format(agg, sql.Identifier(t))).fetchone())
                if got != counts[t]:
                    bad.append(f"{t}：旧库 {counts[t][0]} 行" + (f"（最大 id {counts[t][1]}）" if db.serial(t) else "")
                               + f"，新库 {got[0]} 行" + (f"（最大 id {got[1]}）" if db.serial(t) else ""))
            src.execute("COMMIT")  # 结束读事务，才看得到别的连接这期间有没有改过
            if src.execute("PRAGMA data_version").fetchone()[0] != version:
                raise Stop("复制期间旧库被别的连接改过（服务没停？），新库已撤回。停掉服务再迁")
            if bad:
                raise Stop("行数对不上，新库已撤回：\n  " + "\n  ".join(bad))

            # 5. 自增 id 接着往下编。setval 不随事务撤回，所以放在核对通过之后（之后只剩提交）
            for t, _ in plan:
                if db.serial(t):
                    top = max(counts[t][1] or 0, seqs.get(t, 0))
                    tgt.execute("SELECT setval(pg_get_serial_sequence(%s, 'id'), %s, %s)", (t, max(top, 1), top > 0))
        # 已经提交了：ANALYZE 出错或被打断不能再说「撤回」
        try:
            tgt.execute(sql.SQL("ANALYZE {}").format(sql.SQL(", ").join(sql.Identifier(t) for t, _ in plan)))
        except (psycopg.Error, KeyboardInterrupt) as e:
            print(f"提醒：数据已经拷完提交了，只是 ANALYZE 没做完（{e.__class__.__name__}），"
                  "之后可以在新库上手动跑一次 ANALYZE，不跑也会由 PostgreSQL 自动补上")
    finally:
        if src.in_transaction:
            src.execute("ROLLBACK")
        src.close()
        tgt.close()  # 会话锁随连接释放

    print(f"\n拷完了：{len(plan)} 张表、{total:,} 行，每张表的行数和最大 id 都和旧库对上，用时 {time.monotonic() - t0:.1f} 秒")
    if notes:
        print("这些值 PostgreSQL 不收，改写了：")
        for (where, why), n in sorted(notes.items()):
            print(f"  {where}：{why} {n} 个")
    if older:
        print("旧库里没有、新库留空的表（旧版本还没有这些功能）：" + "、".join(older))
    fts = [t for t in skipped if "_fts" in t]
    sim = [t for t in skipped if t.startswith("sim_")]
    other = [t for t in skipped if t not in fts and t not in sim]
    if fts:
        print(f"没拷旧版全文检索的表（{len(fts)} 张 *_fts…）：新版不用；旧库还没用新版启动过的，新库第一次启动时会重建索引")
    if sim:
        print("没拷演示用的表：" + "、".join(sim))
    if other:
        print("没拷不是 Collie 建的表：" + "、".join(other) + "（要的话自己用 pg_dump 之类的工具搬）")
    if had_backup:
        print("kv 里的 backup（SQLite 备份的记录）没拷：服务换到新库后当天就会用 pg_dump 备份一次")
    print("\n下一步：\n"
          "  1. .env 里设 DATABASE_URL=新库的地址（已经设了就跳过；密码也可以不写进地址，用 PGPASSWORD 给）；\n"
          "  2. 启动服务，启动日志里写着用的是哪个库；\n"
          "  3. 跑 python -m app.doctor --no-llm 看「数据库」一节。\n"
          "旧库文件先留着，新库用几天没问题再处理。")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m app.migrate", description="把 SQLite 库整个拷到 PostgreSQL，拷完核对行数")
    p.add_argument("--to", default="", help="新库 postgresql://用户:密码@主机:端口/库名；不写就用 DATABASE_URL")
    p.add_argument("--from", dest="source", default="", help="旧的 SQLite 库文件；不写就用 DB_PATH（默认 data/collie.db）")
    p.add_argument("--replace", action="store_true", help="新库里已经有数据时先清空（那些数据就没了）")
    args = p.parse_args()

    s = get_settings()
    url = args.to.strip() or s.database_url
    if not url.startswith(("postgresql://", "postgres://")):
        sys.exit("新库要写 --to postgresql://用户:密码@主机:端口/库名，或者在 .env 里设 DATABASE_URL=postgresql://…"
                 + ("" if not args.to else "（--to 只认 postgresql:// 开头）"))
    if p := db.url_problem(url):
        sys.exit(f"新库地址的{p}")
    try:
        import psycopg  # noqa: F401
    except ImportError:
        sys.exit("用 PostgreSQL 要装驱动：pip install -r requirements.txt（psycopg、psycopg-pool）")
    try:
        code = migrate(Path(args.source or s.db_path), url, args.replace)
    except Stop as e:
        sys.exit(f"迁移没做：{e}")
    except (sqlite3.Error, psycopg.Error) as e:
        sys.exit(f"迁移失败，新库已撤回到迁移前的样子（建好的表留着）：{e.__class__.__name__}: {str(e).strip()}")
    except KeyboardInterrupt:
        sys.exit("中断了，新库已撤回到迁移前的样子（建好的表留着）")
    sys.exit(code)


if __name__ == "__main__":
    main()
