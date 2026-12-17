"""asyncio 消费桥: 同步 blinker 热路径 → asyncio 消费者(async 路线 Phase 0)。

背景(2026-10-10 实测, Python 3.13 / Windows Proactor, 见 agentic.md):
CTP 行情来自 C++ 回调线程, 事件循环无法被直接进入, 必须跨线程桥接。
朴素做法(每事件一次 call_soon_threadsafe)实测 ~20µs/事件, 是同步 blinker
分发(~2µs)的 10 倍; 本模块用邮箱 + 批量唤醒, 每批只跨一次线程边界。

设计契约:
  * 生产侧(CTP 回调线程)只在短锁内维护有界邮箱和唤醒标志,
    不等待消费者或网络 I/O; loop 已关闭也不向回调链抛异常;
  * 排水在 loop 线程分批完成, 经有界 asyncio.Queue 交付, 满时丢最旧
    (与 Dispatcher 行情队列同策略: 最新行情优先);
  * 单生产者下严格保序;
  * filter 在 loop 线程执行, 生产侧零额外成本;
  * 不改变 blinker 既有分发的任何行为(只是多了一个普通接收者)。

用法:
    from ctpbee.aio import AsyncFeed
    from ctpbee.signals import common_signals

    feed = AsyncFeed(common_signals.tick_signal)   # 可桥接多个信号

    async def main():
        await feed.start()
        try:
            async for event in feed:               # event 即 blinker 收到的 sender
                print(event.type, event.data)
        finally:
            await feed.close()

    # 回调风格:
    async def on_event(event): ...
    # 自行包一层: async for event in feed: await on_event(event)
"""
import asyncio
import inspect
import logging
from collections import deque
from operator import index
from threading import Lock

__all__ = ["AsyncFeed"]

logger = logging.getLogger("ctpbee.aio")

# 节流告警: 同类告警第 1 次与此后每 N 次输出一行, 不在故障期间刷爆日志
# (与 stream.py / tool_register.py 同一模式)
_LOG_STATE = {}


def _warn_throttled(key: str, msg: str, every: int = 100) -> None:
    n = _LOG_STATE.get(key, 0) + 1
    _LOG_STATE[key] = n
    if n == 1 or n % every == 0:
        logger.warning("%s (x%d)", msg, n)


# 关闭时投递的毒丸: 解除等待中的 __anext__
_SENTINEL = object()


class AsyncFeed:
    """把一个或多个 blinker 信号桥接成 `async for` 可消费的事件流。

    Args:
        *signals: blinker 信号对象(如 common_signals.tick_signal、
            app.app_signal.order_signal)。send(event) 的 event 即本流
            的产出。
        maxsize: 交付队列上限, 满时丢最旧; 默认 100_000。
        mailbox_maxsize: 生产侧邮箱上限, 默认与 maxsize 相同, 满时丢最旧。
        batch_size: 每次排水回调最多处理的事件数, 默认 1024。
        filter: 可选同步谓词 `filter(event) -> bool`, 在 loop 线程执行,
            不满足的事件直接丢弃(不占用队列)。
        loop: 所属事件循环; start 和迭代必须在此循环中调用。close 可从
            其他运行中的循环调用, 并等待所属循环完成清理。

    计数器(生产侧共享状态由锁保护, 静息时读取可验证守恒):
        received: 生产侧收到的事件数(过滤前)
        delivered: 进入交付队列的事件数(含后来被挤出队列的)
        dropped: 队列满时被丢弃的最旧事件数(含 close 时为毒丸腾位
            而挤出的那条), 以及邮箱溢出和所属循环关闭时的事件
        mailbox_dropped: dropped 中尚未交付就被丢弃的数量
        filtered: 被 filter 谓词拒绝的事件数
        filter_errors: filter 谓词抛异常的事件数(按拒绝处理)
        qsize: 交付队列当前积压(消费侧)

    守恒律(任意静息时刻): 已消费 + qsize + dropped + filtered
    + filter_errors + 邮箱残留 == received。qsize 不包含终止标记。
    delivered + mailbox_dropped + filtered + filter_errors + 邮箱残留
    == received。排水中的一批事件仅在回调执行期间暂时不在等式中。

    注意: 本流面向【单消费者】, 重叠的 __anext__ 调用会抛 RuntimeError。
    过滤器须快速返回; batch_size 不能抢占一个阻塞的用户过滤器。
    """

    def __init__(self, *signals, maxsize: int = 100_000, filter=None, loop=None,
                 mailbox_maxsize=None, batch_size: int = 1024):
        if not signals:
            raise ValueError("至少提供一个 blinker 信号")
        maxsize = self._positive_size("maxsize", maxsize)
        if mailbox_maxsize is None:
            mailbox_maxsize = maxsize
        mailbox_maxsize = self._positive_size("mailbox_maxsize", mailbox_maxsize)
        batch_size = self._positive_size("batch_size", batch_size)
        if filter is not None and (
                not callable(filter) or inspect.iscoroutinefunction(filter)
                or inspect.isasyncgenfunction(filter)
                or inspect.iscoroutinefunction(getattr(filter, "__call__", None))):
            raise TypeError("filter 必须是同步谓词")
        self._signals = list(signals)
        self._maxsize = maxsize
        self._mailbox_maxsize = mailbox_maxsize
        self._batch_size = batch_size
        self._filter = filter
        self._loop = loop

        self._mailbox = deque()
        # All producers and the drain share this short metadata lock. Never
        # hold it while scheduling callbacks, invoking filters or touching I/O.
        self._state_lock = Lock()
        self._wake_pending = False

        self._queue = None
        self._close_waiter = None
        self._started = False
        self._closed = False
        self._finished = False
        self._exhausted = False
        self._consumer_pending = False

        self.received = 0
        self.delivered = 0
        self.dropped = 0
        self.mailbox_dropped = 0
        self.filtered = 0
        self.filter_errors = 0

    @staticmethod
    def _positive_size(name, value):
        value = index(value)
        if value < 1:
            raise ValueError(name + " 必须 >= 1")
        return value

    # ------------------------------------------------------------------ #
    # 生产侧: CTP 回调线程
    # ------------------------------------------------------------------ #
    def _on_signal(self, sender, **kwargs):
        """blinker 接收者 —— 热路径, 只做入队与(节流后的)唤醒"""
        dead_loop = False
        discarded = None
        with self._state_lock:
            if self._closed or not self._started:
                return
            self.received += 1
            if self._loop.is_closed():
                # Count this event as well as the backlog; no further signal
                # may accumulate after the owner loop has disappeared.
                count = len(self._mailbox) + 1
                self.dropped += count
                self.mailbox_dropped += count
                discarded = self._mailbox
                self._mailbox = deque()
                self._closed = True
                self._wake_pending = False
                dead_loop = True
            else:
                if len(self._mailbox) >= self._mailbox_maxsize:
                    # Keep the evicted reference until after the lock exits:
                    # a payload finalizer may emit a signal recursively.
                    discarded = self._mailbox.popleft()
                    self.dropped += 1
                    self.mailbox_dropped += 1
                self._mailbox.append(sender)
                if self._wake_pending:
                    return
                self._wake_pending = True
        del discarded  # Payload finalizers must run outside the metadata lock.
        if dead_loop:
            self._disconnect_signals()
            return
        try:
            self._loop.call_soon_threadsafe(self._drain)
        except RuntimeError:
            self._abort_closed_loop()

    def _abort_closed_loop(self):
        with self._state_lock:
            self._closed = True
            discarded = self._mailbox
            count = len(discarded)
            self.dropped += count
            self.mailbox_dropped += count
            self._mailbox = deque()
            self._wake_pending = False
        self._disconnect_signals()

    # ------------------------------------------------------------------ #
    # 消费侧: loop 线程
    # ------------------------------------------------------------------ #
    def _drain(self):
        """Process one bounded batch, yielding the loop between batches."""
        with self._state_lock:
            batch = [self._mailbox.popleft()
                     for _ in range(min(len(self._mailbox), self._batch_size))]
        try:
            filter_ = self._filter
            for event in batch:
                if filter_ is not None:
                    try:
                        result = filter_(event)
                        if inspect.isawaitable(result) or inspect.isasyncgen(result):
                            if inspect.iscoroutine(result):
                                result.close()
                            raise TypeError("filter 必须返回同步结果, 不能返回 awaitable")
                        keep = bool(result)
                    except Exception as e:  # noqa: BLE001 —— 用户谓词的锅不能杀死流
                        self.filter_errors += 1
                        _warn_throttled("filter_error",
                                        f"AsyncFeed filter 抛异常, 事件被拒: {e!r}")
                        continue
                    if not keep:
                        self.filtered += 1
                        continue
                self._put_event(event)
                self.delivered += 1
        finally:
            # Decide continuation and release the wake flag under the same
            # lock as append: neither multiple producers nor batch boundaries
            # can strand a mailbox without a scheduled drain.
            with self._state_lock:
                more = bool(self._mailbox)
                self._wake_pending = more
                finish = self._closed and not more and not self._finished
            if more:
                self._loop.call_soon(self._drain)
            elif finish:
                self._finish_close()

    def _put_event(self, event):
        """Owner-loop only: keep the newest events, including the stop marker."""
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._queue.get_nowait()
            with self._state_lock:
                self.dropped += 1
            self._queue.put_nowait(event)

    def _finish_close(self):
        if self._finished:
            return
        self._put_event(_SENTINEL)
        self._finished = True
        if not self._close_waiter.done():
            self._close_waiter.set_result(None)

    def _disconnect_signals(self):
        for signal in self._signals:
            try:
                signal.disconnect(self._on_signal)
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def start(self):
        """连接信号并创建交付队列(幂等)。也可省略 —— 首次迭代自动调用。"""
        running = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not running:
            raise RuntimeError("start 必须在 feed 所属事件循环中调用")
        if self._closed:
            raise RuntimeError("feed 已关闭, 不能重新启动")
        if self._started:
            return self
        self._loop = running
        # asyncio.Queue 绑定 loop, 必须在 loop 线程创建
        self._queue = asyncio.Queue(maxsize=self._maxsize)
        self._close_waiter = running.create_future()
        try:
            for signal in self._signals:
                signal.connect(self._on_signal, weak=False)
            with self._state_lock:
                if self._closed:
                    raise RuntimeError("feed 在启动期间已关闭")
                self._started = True
        except BaseException:
            self._disconnect_signals()
            self._queue = None
            self._close_waiter = None
            raise
        return self

    async def close(self):
        """Stop receiving, flush accepted events in batches, then end iteration.

        Awaiting close waits for the final stop marker. Cancelling the caller
        does not cancel cleanup. Cross-loop close is forwarded to the owner.
        """
        with self._state_lock:
            if not self._started:
                self._closed = True
                return
            loop = self._loop
        if loop.is_closed():
            self._abort_closed_loop()
            return
        if asyncio.get_running_loop() is not loop:
            if not loop.is_running():
                raise RuntimeError("feed 所属事件循环未运行, 无法完成关闭")
            closing = self.close()
            try:
                future = asyncio.run_coroutine_threadsafe(closing, loop)
            except RuntimeError:
                closing.close()
                self._abort_closed_loop()
                return
            await asyncio.shield(asyncio.wrap_future(future))
            return
        with self._state_lock:
            self._closed = True
            schedule = not self._wake_pending and not self._finished
            if schedule:
                self._wake_pending = True
        self._disconnect_signals()
        if schedule:
            loop.call_soon(self._drain)
        await asyncio.shield(self._close_waiter)

    # ------------------------------------------------------------------ #
    # 异步迭代
    # ------------------------------------------------------------------ #
    @property
    def qsize(self) -> int:
        """交付队列当前事件积压数, 不含终止标记(诊断用)。"""
        if self._queue is None:
            return 0
        marker = int(self._finished and not self._exhausted)
        return max(0, self._queue.qsize() - marker)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._started and asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("迭代必须在 feed 所属事件循环中执行")
        # 未 start 就 close: 干净终止而不是让 start() 抛 RuntimeError
        if self._exhausted or (self._closed and not self._started):
            raise StopAsyncIteration
        if not self._started:
            await self.start()
        if self._consumer_pending:
            raise RuntimeError("AsyncFeed 仅支持单消费者")
        self._consumer_pending = True
        try:
            while True:
                event = await self._queue.get()
                if event is _SENTINEL:
                    self._exhausted = True
                    raise StopAsyncIteration
                return event
        finally:
            self._consumer_pending = False

    def __repr__(self):
        state = "closed" if self._closed else ("started" if self._started else "idle")
        return (f"<AsyncFeed {state} signals={len(self._signals)} "
                f"received={self.received} delivered={self.delivered} "
                f"dropped={self.dropped} filtered={self.filtered} "
                f"filter_errors={self.filter_errors}>")
