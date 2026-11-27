"""事件驱动的 /state 长轮询通知中心。

等待者只向 Hub 注册一次 asyncio Future；引擎写入提交后，API 层调用
``notify_all`` 唤醒。等待期间没有任何线程或协程周期性读取引擎，因此不会
轮询引擎。超时、客户端断开或收到更新后，调用方都必须在 ``finally`` 中
执行 :meth:`discard`，确保等待集合不残留资源。
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable


def _complete_if_pending(future: "asyncio.Future[None]") -> None:
    if not future.done():
        future.set_result(None)


class UpdateHub:
    """保存版本号和异步等待者集合；所有状态访问均加锁。"""

    def __init__(self, revision_provider: Callable[[], int]) -> None:
        self._revision_provider = revision_provider
        self._condition = threading.Condition()
        self._waiters: set[asyncio.Future[None]] = set()

    def current_revision(self) -> int:
        return int(self._revision_provider())

    @property
    def waiter_count(self) -> int:
        with self._condition:
            return len(self._waiters)

    def register(
        self, after_revision: int
    ) -> tuple[int, "asyncio.Future[None] | None"]:
        """若已有更新则立即返回 ``(current, None)``，否则注册 Future。

        检查版本和加入等待集合在同一把锁内完成；写入端提升版本后才会获取
        同一把锁通知，因此不会漏掉“检查后、注册前”发生的更新。
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        with self._condition:
            current = self.current_revision()
            if current > after_revision:
                return current, None
            self._waiters.add(future)
            return current, future

    def discard(self, future: "asyncio.Future[None]") -> None:
        with self._condition:
            self._waiters.discard(future)

    def notify_all(self) -> None:
        """从工作线程调用；通过各 Future 所属事件循环线程安全地唤醒。"""
        with self._condition:
            waiters = list(self._waiters)

        for future in waiters:
            if future.done():
                continue
            loop = future.get_loop()
            loop.call_soon_threadsafe(_complete_if_pending, future)
