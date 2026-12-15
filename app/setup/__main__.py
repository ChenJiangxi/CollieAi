"""配置向导的命令行：

  python -m app.setup code     # 现发一个设置码（旧的作废），打开 /setup 输入它进向导；忘了码、会话过期时用
  python -m app.setup reopen   # 向导已经走完、全局管理员又都登录不了（离职了）时：重新打开向导，现发一个设置码
  python -m app.setup clear    # 清掉配置向导存在库里的全部配置（主密钥丢了、解不开时用），之后用向导重新填
  python -m app.setup check    # 向导内部用：从标准输入读要测的配置，在子进程里跑体检

Docker 部署：docker compose exec collie python -m app.setup code
"""

import argparse
import asyncio
import sys

from .. import db, vault


async def _code() -> int:
    from . import done, issue_code, read_stored, setup_url

    try:
        await read_stored()  # 库里已经存了凭据时，先确认主密钥对得上（不然会新生成一个主密钥，旧凭据就解不开了）
        code = await issue_code(reuse=False)
        finished = await done()
    except vault.VaultError as e:
        print(f"发不了设置码：{e}", file=sys.stderr)
        return 1
    finally:
        await db.close()
    print(f"设置码：{code}\n打开 {setup_url()} 输入它（24 小时内有效，用一次就作废）")
    if finished:
        print("注意：向导已经走完，设置码只在服务回到设置模式（平台凭据坏了）时管用；平时全局管理员用看板登录进。"
              "全局管理员都登录不了时，用 python -m app.setup reopen 重新打开向导")
    return 0


async def _reopen() -> int:
    from . import DONE_KEY, issue_code, read_stored, setup_url

    try:
        await read_stored()
        await db.execute("DELETE FROM kv WHERE key=?", (DONE_KEY,))
        code = await issue_code(reuse=False)
    except vault.VaultError as e:
        print(f"打不开：{e}", file=sys.stderr)
        return 1
    finally:
        await db.close()
    print(f"向导重新打开了。设置码：{code}\n打开 {setup_url()} 输入它（24 小时内有效，用一次就作废）；"
          "在「全局管理员」里换好人，再到最后一步点「完成」")
    return 0


async def _clear(yes: bool) -> int:
    from . import clear_all

    try:
        n = (await db.fetchone("SELECT COUNT(*) AS n FROM config_values") or {}).get("n") or 0
        if not n:
            print("库里没有配置向导存的配置")
            return 0
        if not yes:
            ans = input(f"要清掉配置向导存在库里的 {n} 项配置（平台凭据、模型密钥等），清掉后要用向导重新填。确定就输入 yes：")
            if ans.strip().lower() != "yes":
                print("没清")
                return 1
        print(f"清掉了 {await clear_all()} 项。重启服务后进设置模式（没在环境变量里配平台的话），用新的设置码进向导重新填")
        return 0
    finally:
        await db.close()


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m app.setup", description="Collie 配置向导")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("code", help="现发一个设置码")
    sub.add_parser("reopen", help="向导走完以后重新打开（全局管理员都登录不了时）")
    c = sub.add_parser("clear", help="清掉配置向导存在库里的全部配置")
    c.add_argument("--yes", action="store_true", help="不问，直接清")
    sub.add_parser("check", help="（向导内部用）跑体检")
    args = ap.parse_args()
    if args.cmd == "check":
        from .checks import child_main
        child_main()
        return
    if args.cmd == "code":
        sys.exit(asyncio.run(_code()))
    if args.cmd == "reopen":
        sys.exit(asyncio.run(_reopen()))
    sys.exit(asyncio.run(_clear(args.yes)))


if __name__ == "__main__":
    main()
