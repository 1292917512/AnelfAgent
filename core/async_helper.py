"""
异步操作辅助工具
提供统一的异步函数执行和线程池管理功能
"""
import asyncio
import os
from collections.abc import Awaitable
from concurrent.futures import ThreadPoolExecutor
from functools import partial, wraps
from typing import Any, Callable, Coroutine, ParamSpec, Protocol, TypeVar, cast

from core.log import log

# 定义类型变量
T = TypeVar('T')
P = ParamSpec('P')
R = TypeVar('R')


class DualModeCallable(Protocol[P, R]):
    """@dual_mode 装饰器返回的可调用对象：同步调用签名不变，并挂载 async_version 属性。"""

    async_version: Callable[P, Coroutine[Any, Any, R]]

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R: ...

# 共享线程池的工作线程数：I/O 密集型任务按 CPU 核数放大
_EXECUTOR_MAX_WORKERS = min(32, (os.cpu_count() or 4) + 4)

# 模块级共享线程池：避免每次调用新建/销毁线程池的开销
_shared_executor = ThreadPoolExecutor(
    max_workers=_EXECUTOR_MAX_WORKERS,
    thread_name_prefix="async_helper",
)


def shutdown_shared_executor() -> None:
    """关闭共享线程池（进程退出时由 Lifecycle 调用）。"""
    _shared_executor.shutdown(wait=False, cancel_futures=True)


# 强引用集合：事件循环对 task 只持弱引用，fire-and-forget 任务在
# 两次 await 之间可能被 GC 回收而静默夭折；done 回调取回异常并记日志
_background_tasks: "set[asyncio.Task]" = set()


def spawn(coro: Coroutine[Any, Any, Any], *, name: str = "") -> asyncio.Task:
    """创建受管后台任务：强引用防 GC + 异常取回记日志（替代裸 create_task）。"""
    task = asyncio.create_task(coro, name=name or None)

    def _done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            log(f"后台任务异常 ({name or t.get_name()}): "
                f"{type(exc).__name__}: {exc}", "ERROR")

    _background_tasks.add(task)
    task.add_done_callback(_done)
    return task


async def wait_or_abort(aw: Awaitable[T], abort_event: asyncio.Event | None) -> tuple[T | None, bool]:
    """与中断事件竞争。结果已完成时优先保留结果，退出前回收其余任务。"""
    if abort_event is None:
        return await aw, False
    task = asyncio.ensure_future(aw)
    if abort_event.is_set():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return None, True
    abort_task = asyncio.ensure_future(abort_event.wait())
    try:
        done, _ = await asyncio.wait({task, abort_task}, return_when=asyncio.FIRST_COMPLETED)
        if abort_task in done and task not in done:
            return None, True
        return task.result(), False
    finally:
        for pending in (task, abort_task):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, abort_task, return_exceptions=True)


async def wait_for_event(event: asyncio.Event | asyncio.Condition, timeout: float) -> bool:
    """等待唤醒，超时返回 False。直接在当前任务等待，让同时到达的外部取消仍能传播。"""
    try:
        async with asyncio.timeout(timeout):
            return await event.wait()
    except TimeoutError:
        return False


async def finish_owned(task: asyncio.Future[T]) -> T:
    """重复取消仍先收束已拥有的资源，随后向调用方传播取消。"""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def suppress_task(task: asyncio.Task) -> None:
    """等待已请求取消的任务终结并吞掉终态（清理路径专用）。

    只吞任务自身的取消/异常；若等待期间本协程被取消，CancelError
    照常向上传播。用于中断竞争胜出后收尸在途任务。
    """
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


def register_shared_executor() -> None:
    """将共享线程池的清理回调注册到 Lifecycle。"""
    from core.lifecycle import Lifecycle
    Lifecycle.register(
        "async_helper_executor",
        _shared_executor,
        cleanup=shutdown_shared_executor,
    )


class AsyncHelper:
    """异步操作辅助类"""

    @staticmethod
    async def run_in_executor(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """在共享线程池中执行同步函数

        Args:
            func: 要执行的同步函数
            *args: 位置参数
            **kwargs: 关键字参数

        Returns:
            函数执行结果
        """
        loop = asyncio.get_event_loop()
        try:
            # 使用 functools.partial 处理 kwargs 参数
            if kwargs:
                func_with_kwargs = partial(func, **kwargs)
                result = await loop.run_in_executor(_shared_executor, func_with_kwargs, *args)
            else:
                result = await loop.run_in_executor(_shared_executor, func, *args)
            return result
        except Exception as e:
            log(f"❌ 线程池执行函数失败: {func.__name__} - {str(e)}", "ERROR")
            raise

    @staticmethod
    def dual_mode(func: Callable[P, R]) -> DualModeCallable[P, R]:
        """为同步函数自动生成异步版本

        使用方法：
            @dual_mode
            def my_function(arg1, arg2):
                return result

        生成：
            my_function() - 同步版本
            my_function.async_version() - 异步版本
        """

        # 异步版本
        @wraps(func)
        async def async_version(*args: P.args, **kwargs: P.kwargs) -> R:
            return await AsyncHelper.run_in_executor(func, *args, **kwargs)

        # 将异步版本设置为原函数的属性
        wrapped = cast(DualModeCallable[P, R], func)
        wrapped.async_version = async_version

        return wrapped


# 便捷装饰器
dual_mode = AsyncHelper.dual_mode
