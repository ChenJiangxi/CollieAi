"""后台小任务：保留引用免得被回收，出错记日志。"""

import asyncio
import contextvars
import logging

log = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()


def spawn(coro, name: str = "") -> asyncio.Task:
    # 后台任务不继承「现在谁在说话」（channels.voice.SPEAKER）：要用岗位助手身份发言的地方自己设
    from .channels.voice import SPEAKER
    ctx = contextvars.copy_context()
    ctx.run(SPEAKER.set, "")
    t = asyncio.get_running_loop().create_task(coro, name=name or None, context=ctx)
    _tasks.add(t)

    def _done(task: asyncio.Task) -> None:
        _tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("后台任务 %s 出错", task.get_name(), exc_info=task.exception())

    t.add_done_callback(_done)
    return t


def running(skip: tuple[str, ...] = ()) -> list[str]:
    """还没跑完的后台任务名（演示页自动播放用来判断 Collie 是否处理完）。skip 里是要忽略的名字前缀。"""
    return sorted(n for t in _tasks if not t.done() and not (n := t.get_name()).startswith(skip))
