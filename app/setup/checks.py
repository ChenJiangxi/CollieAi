"""配置向导的「一键测通」：用填的值跑一遍体检（app/doctor 各节的 check_*），结果按节返回给网页。

体检在子进程里跑（python -m app.setup check，填的值从标准输入传，不进命令行和环境变量）：飞书 token 缓存、
接口客户端都是进程里的全局状态，试填别的应用、别的地址不能污染正在跑的服务；子进程用完就退。
企业微信长连接：填的和服务正在用的一样时看服务报的状态（同一个机器人只能有一个长连接，另连会把服务顶掉），
不一样（或者服务在设置模式里没连）才在子进程里临时订阅一下。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys

from .. import logsetup
from ..config import ROOT, get_settings

log = logging.getLogger(__name__)
TIMEOUT = 240  # 模型主备各调两次，每次最多 60 秒
_lock = asyncio.Lock()
WECOM_LIVE = ("WECOM_BOT_ID", "WECOM_BOT_SECRET", "WECOM_TOKEN", "WECOM_ENCODING_AES_KEY")


class CheckError(Exception):
    pass


def wecom_live(values: dict[str, str], running: bool) -> bool:
    """填的企业微信接收配置和服务正在用的一样（服务也不在设置模式里）。values 是保存后库里会有的配置，环境变量优先。"""
    if not running:
        return False
    from ..config import trial

    s = get_settings()
    now = (s.wecom_bot_id, s.wecom_bot_secret, s.wecom_token, s.wecom_aes_key)
    with trial(values):
        t = get_settings()
        return now == (t.wecom_bot_id, t.wecom_bot_secret, t.wecom_token, t.wecom_aes_key)


async def run(values: dict[str, str], groups: list[str], live_wecom: bool) -> list[dict]:
    """在子进程里查这几节（feishu、dingtalk、wecom、llm），返回 [{title, items}]。同一个进程里一次只跑一个。"""
    payload = json.dumps({"values": values, "groups": groups, "live_wecom": live_wecom}, ensure_ascii=False).encode()
    async with _lock:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.setup", "check", cwd=str(ROOT),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(payload), timeout=TIMEOUT)
        except asyncio.TimeoutError:
            await _kill(proc)
            raise CheckError(f"测了 {TIMEOUT} 秒还没测完，多半是网络不通：检查这台机器能不能访问平台和模型的地址") from None
        except BaseException:  # 请求被取消（服务重启、退出）：子进程别留下（原地重启后没人收它，还可能占着企业微信长连接）
            await _kill(proc)
            raise
    if proc.returncode != 0:
        log.warning("配置向导测通的子进程出错（退出码 %s）：%s", proc.returncode,
                    logsetup.redact(err.decode(errors="replace")[-800:]))
        raise CheckError("测的时候程序出错了，详情见服务日志")
    try:
        return json.loads(out.decode().strip().splitlines()[-1])["sections"]
    except (ValueError, IndexError, KeyError) as e:
        raise CheckError("测的结果读不出来，详情见服务日志") from e


async def _kill(proc) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await asyncio.shield(proc.wait())


async def _child(req: dict) -> list[dict]:
    from .. import feishu
    from ..doctor import Report
    from ..doctor.ding_check import check_dingtalk
    from ..doctor.feishu_check import check_feishu
    from ..doctor.llm_check import check_llm
    from ..doctor.wecom_check import check_wecom

    groups = req.get("groups") or []
    r = Report(echo=False)
    try:
        if "feishu" in groups:
            await check_feishu(r)
        if "dingtalk" in groups:
            await check_dingtalk(r)
        if "wecom" in groups:
            await check_wecom(r, trial=not req.get("live_wecom"))
        if "llm" in groups:
            await check_llm(r)
    finally:
        await feishu.close()
    return r.sections()


def child_main() -> None:
    """python -m app.setup check：从标准输入读 {values, groups, live_wecom}，结果 JSON 写到标准输出最后一行。"""
    from .. import config

    req = json.loads(sys.stdin.read() or "{}")
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(logsetup.Redact())
    config.use_stored({k: v for k, v in (req.get("values") or {}).items() if isinstance(v, str)})
    real, sys.stdout = sys.stdout, sys.stderr  # 体检途中谁往标准输出打了东西，都别混进结果
    try:
        sections = asyncio.run(_child(req))
    finally:
        sys.stdout = real
    real.write(json.dumps({"sections": sections}, ensure_ascii=False) + "\n")
    real.flush()
