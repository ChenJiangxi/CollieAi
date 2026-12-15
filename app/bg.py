"""后台小任务：保留引用免得被回收，出错记日志；退出时 drain 等它们做完。"""

import asyncio
import contextvars
import logging

log = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()


def spawn(coro, name: str = "") -> asyncio.Task:
    # 后台任务不继承「现在谁在说话」（channels.voice.SPEAKER）：要用岗位助手身份发言的地方自己设。
    # 日志的请求号、工单号（logsetup）照样继承：后台做的事能按发起它的那件事的号搜到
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


async def tracked(coro, name: str = "", kind: str = ""):
    """长连接线程交过来的事件（run_coroutine_threadsafe 建的任务）：登记进来，退出时和后台任务一起等它们做完；
    kind 是日志请求号的来源字母（logsetup.scope）。"""
    from . import logsetup

    t = asyncio.current_task()
    if t is not None:
        if name:
            t.set_name(name)
        _tasks.add(t)
    try:
        with logsetup.scope(kind):
            return await coro
    finally:
        if t is not None:
            _tasks.discard(t)


def running(skip: tuple[str, ...] = ()) -> list[str]:
    """还没跑完的后台任务名（演示页自动播放用来判断 Collie 是否处理完）。skip 里是要忽略的名字前缀。"""
    return sorted(n for t in _tasks if not t.done() and not (n := t.get_name()).startswith(skip))


async def drain(timeout: float, cancel: tuple[str, ...] = ()) -> list[str]:
    """退出前：名字以 cancel 里的前缀开头的（还在等的重试）直接取消；其余正在做的（处理消息、按钮、整理经验……）
    等它们做完，最多 timeout 秒。等的期间新冒出来的（长连接还在收的事件、做着做着又起的后台任务）也一起等。
    到时还没做完的取消掉，再给 3 秒让它们收尾（比如把识别到一半的消息放回去）。返回被取消的任务名。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout)
    me = asyncio.current_task()
    while True:
        left = []
        for t in list(_tasks):
            if t is me or t.done():
                continue
            if cancel and t.get_name().startswith(cancel):
                t.cancel()
            else:
                left.append(t)
        remaining = deadline - loop.time()
        if not left or remaining <= 0:
            break
        await asyncio.wait(left, timeout=remaining)
    for t in left:
        t.cancel()
    if left:
        await asyncio.wait(left, timeout=3)
    return sorted(t.get_name() for t in left)
