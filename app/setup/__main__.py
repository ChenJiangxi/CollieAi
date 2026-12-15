"""配置向导的命令行：

  python -m app.setup code     # 现发一个设置码（旧的作废），打开 /setup 输入它进向导；忘了码、会话过期时用
  python -m app.setup clear    # 清掉配置向导存在库里的全部配置（主密钥丢了、解不开时用），之后用向导重新填
  python -m app.setup check    # 向导内部用：从标准输入读要测的配置，在子进程里跑体检

Docker 部署：docker compose exec collie python -m app.setup code
"""

import argparse
import asyncio
import sys

from .. import db, vault


async def _code() -> int:
    from . import issue_code, read_stored, setup_url

    try:
        await read_stored()  # 库里已经存了凭据时，先确认主密钥对得上（不然会新生成一个主密钥，旧凭据就解不开了）
        code = await issue_code(reuse=False)
    except vault.VaultError as e:
        print(f"发不了设置码：{e}", file=sys.stderr)
        return 1
    finally:
        await db.close()
    print(f"设置码：{code}\n打开 {setup_url()} 输入它（24 小时内有效，用一次就作废；向导走完以后只有全局管理员能用看板登录进）")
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
    sys.exit(asyncio.run(_clear(args.yes)))


if __name__ == "__main__":
    main()
