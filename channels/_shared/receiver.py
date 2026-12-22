"""带启动就绪信号、可取消退避和运行状态的长连接接收器。"""

import asyncio
from abc import abstractmethod

from agent.channel.channel_types import ChannelStatus
from channels._shared.service_channel import C, ServiceChannel
from core.log import log


class ReceivingChannel(ServiceChannel[C]):
    def __init__(self) -> None:
        self._receiver: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        super().__init__()

    @abstractmethod
    async def receive(self) -> None:
        """打开传输并持续接收，完成登录或订阅后调用 connected。"""

    def connected(self) -> None:
        self._ready.set()
        if self.status != ChannelStatus.ERROR:
            self._status = ChannelStatus.RUNNING

    async def connect_events(self) -> None:
        self._ready.clear()
        self._receiver = asyncio.create_task(self._run_receiver(), name=self.channel_id + "-receiver")
        async with asyncio.timeout(45):
            await self._ready.wait()

    async def disconnect_events(self) -> None:
        if self._receiver:
            self._receiver.cancel()
            await asyncio.gather(self._receiver, return_exceptions=True)
            self._receiver = None
        self._ready.clear()

    async def _run_receiver(self) -> None:
        delay = 1
        while True:
            try:
                await self.receive()
            except Exception as exc:
                log(f"{self.display_name} 接收连接恢复: {type(exc).__name__}", "WARNING", tag="通道")
            if self._ready.is_set():
                delay = 1
            self._ready.clear()
            if self.status != ChannelStatus.ERROR:
                self._status = ChannelStatus.RECONNECTING
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)
