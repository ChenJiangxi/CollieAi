"""收到过哪些事件：配置向导「权限和事件」一步据此自动打勾。

飞书后台订阅了哪些事件、钉钉机器人选没选 Stream 模式，都没有接口能查；服务真收到过一次，就说明这一项配好了。
记在 kv：seen:平台:事件 = 最近一次收到的时刻（秒）。每个进程每类事件最多一小时写一次库，不给收消息添负担。

事件名（what）：
  group_msg   群里没 @ 机器人的消息（飞书要「获取群组中所有消息」权限和 im.message.receive_v1 事件）
  at_msg      群里 @ 机器人的消息
  p2p         单聊消息
  bot_msg     其他机器人发进群的消息（设备告警）
  card        卡片按钮回调
  bot_added   机器人被拉进群（飞书 im.chat.member.bot.added_v1）
  user_added  有人进群（飞书 im.chat.member.user.added_v1）
  minutes     妙记生成（飞书 minutes.minute.generated_v1）
"""

import logging
import time

from . import bg, db

log = logging.getLogger(__name__)

EVERY = 3600
_last: dict[str, float] = {}


def mark(platform: str, what: str) -> None:
    """记一下收到了（在主事件循环里调；写库放到后台，不挡处理消息）。"""
    if not platform or not what:
        return
    key = f"seen:{platform}:{what}"
    now = time.time()
    if now - _last.get(key, 0) < EVERY:
        return
    _last[key] = now
    bg.spawn(_write(key, int(now)), "seen")


async def _write(key: str, at: int) -> None:
    try:
        await db.kv_set(key, at)
    except Exception:  # noqa: BLE001  只是给向导打勾用的记录，写不进去不影响业务
        log.debug("记事件 %s 失败", key, exc_info=True)


async def when(platform: str, what: str) -> int:
    """最近一次收到这类事件的时刻（秒），没收到过是 0。"""
    v = await db.kv_get(f"seen:{platform}:{what}", 0)
    return int(v) if isinstance(v, (int, float)) else 0
