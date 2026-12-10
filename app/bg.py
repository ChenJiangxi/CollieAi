"""后台小任务：保留引用免得被回收，出错记日志。"""

import asyncio
import logging

log = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()


def spawn(coro, name: str = "") -> asyncio.Task:
    t = asyncio.get_running_loop().create_task(coro, name=name or None)
    _tasks.add(t)

    def _done(task: asyncio.Task) -> None:
        _tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("后台任务 %s 出错", task.get_name(), exc_info=task.exception())

    t.add_done_callback(_done)
    return t
