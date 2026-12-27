"""句级 TTS 流式管线 — 文本增量流 → 断句 → 预取合成 → 有序 PCM 块流。

数据流：
    LLM 增量文本流 → SentenceSplitter 断句 → 句队列
      → 预取窗口（tts_prefetch_sentences 句并行合成，当前句播放时
        后续句已在合成——首句延迟压到一句的合成耗时，后续零等待）
      → 句级失败降级（providers.synthesize_sentence 的优先级链）
      → 有序 PCM16 块输出（播放链逐块消费）

取消纪律：cancel() 终止全部在途合成任务并清空句队列（barge-in 打断时
播放链随之清空）；管线自身不持有事件循环资源，任务随 cancel 收束。
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from typing import Any, AsyncGenerator, Optional

from core.config import get_config_int
from core.log import log

from .providers import TtsStream, get_tts_registry, synthesize_sentence
from .sentences import SentenceSplitter, strip_for_speech

_LOG_TAG = "语音合成"


class TtsPipeline:
    """句级流式合成管线（一次对话轮一个实例，cancel 后可弃）。"""

    def __init__(self, *, voice: str = "", sample_rate: int = 24000) -> None:
        self._voice = voice
        self._sample_rate = sample_rate
        self._splitter = SentenceSplitter()
        self._sentences: asyncio.Queue[Optional[str]] = asyncio.Queue()
        self._tasks: set[asyncio.Task[TtsStream | None]] = set()
        self._cancelled = False
        self.incomplete = False

    def feed(self, delta: str) -> None:
        """推入 LLM 增量文本（经朗读清洗 + 断句入队）。"""
        if self._cancelled:
            return
        for sentence in self._splitter.feed(delta):
            cleaned = strip_for_speech(sentence)
            if cleaned:
                self._sentences.put_nowait(cleaned)

    def finish(self) -> None:
        """文本流收尾：残句入队并放置结束哨兵。"""
        if self._cancelled:
            self._sentences.put_nowait(None)
            return
        for sentence in self._splitter.flush():
            cleaned = strip_for_speech(sentence)
            if cleaned:
                self._sentences.put_nowait(cleaned)
        self._sentences.put_nowait(None)

    def is_cancelled(self) -> bool:
        """打断状态（外部 cancel 修改，读取走方法防调用点误判）。"""
        return self._cancelled

    def cancel(self) -> None:
        """打断：清空句队列、取消在途合成（已交付的音频块不受影响）。"""
        self._cancelled = True
        self._splitter.reset()
        while not self._sentences.empty():
            try:
                self._sentences.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._sentences.put_nowait(None)
        for task in self._tasks:
            task.cancel()

    async def _prepare(self, sentence: str, chain: list[Any], timeout: float) -> TtsStream | None:
        """在首块预算内完成提供者选择与首块预取。"""
        try:
            async with asyncio.timeout(timeout):
                stream = await synthesize_sentence(sentence, voice=self._voice, sample_rate=self._sample_rate, chain=chain)
            if stream is None:
                log("全部 TTS 提供者失败，跳过一句", "WARNING", tag=_LOG_TAG)
            return stream
        except TimeoutError:
            log("句子合成超时（跳过该句，检查 TTS 提供者网络）", "WARNING", tag=_LOG_TAG)
        except Exception as exc:
            log(f"句子合成失败（跳过该句）: {exc}", "WARNING", tag=_LOG_TAG)
        return None

    async def stream(self) -> AsyncGenerator[tuple[int, bytes], None]:
        """仅消费音频时保留采样率、PCM 二元接口。"""
        async with aclosing(self.stream_with_text()) as stream:
            async for rate, chunk, _ in stream:
                yield rate, chunk

    async def stream_with_text(self) -> AsyncGenerator[tuple[int, bytes, str], None]:
        """按序产出 PCM。每句只在首个非空音频块上携带实际交给提供者的口播稿。"""
        prefetch = max(1, get_config_int("tts_prefetch_sentences", 2))
        slots = asyncio.Semaphore(1 + prefetch)
        timeout = max(5.0, get_config_int("tts_sentence_timeout_s", 20))
        pending: asyncio.Queue[tuple[str, asyncio.Task[TtsStream | None]] | None] = asyncio.Queue()

        async def produce() -> None:
            chain = None
            try:
                while (sentence := await self._sentences.get()) is not None:
                    await slots.acquire()
                    if self.is_cancelled():
                        break
                    if chain is None:
                        async with asyncio.timeout(timeout):
                            chain = await get_tts_registry().available_chain()
                    task = asyncio.create_task(self._prepare(sentence, chain, timeout), name="tts.sentence")
                    self._tasks.add(task)
                    pending.put_nowait((sentence, task))
            finally:
                pending.put_nowait(None)

        producer = asyncio.create_task(produce(), name="tts.produce")
        try:
            while (prepared := await pending.get()) is not None:
                text, task = prepared
                if self.is_cancelled():
                    return
                try:
                    stream = await task
                except asyncio.CancelledError:
                    if self.is_cancelled():
                        return
                    raise
                self._tasks.discard(task)
                if stream is None:
                    self.incomplete = True
                else:
                    async with aclosing(stream):
                        try:
                            while True:
                                # 超时只统计等待提供者的时间，排播背压不占合成预算。
                                async with asyncio.timeout(timeout):
                                    chunk = await anext(stream.chunks, None)
                                if chunk is None:
                                    break
                                if self.is_cancelled():
                                    return
                                if chunk:
                                    yield stream.sample_rate, chunk, text
                                    text = ""
                        except Exception as exc:
                            self.incomplete = True
                            log(f"句子播放中断，继续下一句: {exc}", "WARNING", tag=_LOG_TAG)
                slots.release()
            await producer
        finally:
            producer.cancel()
            for task in self._tasks:
                task.cancel()
            results = await asyncio.gather(producer, *self._tasks, return_exceptions=True)
            self._tasks.clear()
            for result in results:
                if isinstance(result, TtsStream):
                    await result.aclose()
