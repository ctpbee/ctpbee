"""Ordered asyncio engine. Native order submission remains synchronous."""
import asyncio
import inspect
from collections import deque
from contextvars import copy_context
from threading import Lock

from ctpbee.constant import Event, EVENT_INIT_FINISHED, EVENT_LOG, EVENT_TIMER
from ctpbee.context.proxy import _async_app
from ctpbee.record import Recorder
from ctpbee.signals import common_signals


class AsyncEngineOverflow(RuntimeError):
    """Reliable events exceeded capacity; trading is stopped explicitly."""


class _EventInbox:
    """Two bounded FIFO lanes merged by arrival sequence, with one consumer.

    Market overflow drops old market data only. Reliable overflow retains the
    triggering event in one extra slot, stops acceptance, and surfaces a fatal
    error after the accepted backlog is processed. No callback thread waits
    for a strategy or accesses an asyncio queue directly.
    """

    def __init__(self, loop, market_size, reliable_size, on_failure):
        if market_size < 1 or reliable_size < 1:
            raise ValueError("async queue capacities must be positive")
        self.loop = loop
        self.market_size = market_size
        self.reliable_size = reliable_size
        self.market = deque()
        self.reliable = deque()
        self.lock = Lock()
        self.ready = asyncio.Event()
        self.waiting = False
        self.closed = False
        self.failure = None
        self.on_failure = on_failure
        self.sequence = 0
        self.received = 0
        self.dropped = 0

    def put(self, event):
        discarded = None
        failed = False
        with self.lock:
            if self.closed:
                return
            self.sequence += 1
            self.received += 1
            item = (self.sequence, event)
            if event.type in ("tick", "bar"):
                if len(self.market) >= self.market_size:
                    discarded = self.market.popleft()
                    self.dropped += 1
                self.market.append(item)
            else:
                if len(self.reliable) >= self.reliable_size:
                    self.failure = AsyncEngineOverflow(
                        "async reliable event queue overflow; trading stopped")
                    self.closed = True
                    failed = True
                self.reliable.append(item)
            wake = self.waiting
            self.waiting = False
        del discarded
        if failed:
            try:
                self.loop.call_soon_threadsafe(self.on_failure)
            except RuntimeError:
                self.close()
        if wake:
            try:
                self.loop.call_soon_threadsafe(self.ready.set)
            except RuntimeError:
                # The owner must be closed before its loop. If the caller
                # violates that lifecycle, still protect the native callback.
                self.close()

    def empty(self):
        with self.lock:
            return not self.market and not self.reliable

    async def get(self):
        while True:
            self.ready.clear()
            with self.lock:
                if self.market and (not self.reliable or self.market[0][0] < self.reliable[0][0]):
                    return self.market.popleft()[1]
                if self.reliable:
                    return self.reliable.popleft()[1]
                if self.closed:
                    if self.failure is not None:
                        raise self.failure
                    raise StopAsyncIteration
                self.waiting = True
            await self.ready.wait()

    def close(self):
        with self.lock:
            self.closed = True
            wake = self.waiting
            self.waiting = False
        if wake:
            try:
                self.loop.call_soon_threadsafe(self.ready.set)
            except RuntimeError:
                pass


class AsyncRecorder(Recorder):
    """Recorder state lives on the owner loop; sync and async callbacks mix."""

    def register_event(self):
        # AsyncEngine connects one plain receiver after the loop is running.
        # Never register the synchronous Recorder handlers as well.
        pass

    async def _invoke(self, callback, *args):
        result = callback(*args)
        if inspect.isawaitable(result):
            timeout = self.app.config.get("ASYNC_CALLBACK_TIMEOUT")
            if timeout is None:
                await result
            else:
                await asyncio.wait_for(result, timeout)

    async def _safe_invoke(self, owner, callback, *args):
        try:
            await self._invoke(callback, *args)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            message = "async callback {} failed: {!r}".format(owner, exc)
            self.errors.append({"time": self.get_local_time(), "data": message})
            self.app.logger.error(message)

    async def dispatch(self, event):
        kind, data = event.type, event.data
        if kind == "tick":
            self.ticks[data.local_symbol] = data
            self.position_manager.update_tick(data, data.pre_settlement_price)
        elif kind == "bar":
            self.bar[data.local_symbol] = data
        elif kind == "order":
            self.orders[data.local_order_id] = data
            if data._is_active():
                self.active_orders[data.local_order_id] = data
            else:
                self.active_orders.pop(data.local_order_id, None)
            self.position_manager.update_order(data)
        elif kind == "trade":
            self.trades[data.local_trade_id] = data
            self.position_manager.update_trade(data)
        elif kind == "position":
            self.positions[data.local_position_id] = data
            self.position_manager.update_position(data)
        elif kind == "account":
            self.account = data
        elif kind == "contract":
            self.contracts[data.local_symbol] = data
        elif kind == "_looper_settle":
            self.position_manager.covert_to_yesterday_holding(**data)
            return
        elif kind == EVENT_INIT_FINISHED:
            if data:
                self.app.init_finished = True
        elif kind not in ("timer",):
            # Logging, errors, warnings and last-price records have no strategy
            # fan-out in the synchronous recorder either.
            self.get_func(kind)(event)
            return

        if kind in ("tick", "bar", "order", "trade", "position", "account"):
            for tool in list(self.app.tools.values()):
                callback = getattr(tool, "on_" + kind, None)
                if callback is not None:
                    await self._safe_invoke(tool.name, callback, data)
        independent = self.app.config.get("INSTRUMENT_INDEPEND")
        for name, extension in list(self.app._extensions.items()):
            if self.app._extensions.get(name) is not extension:
                continue
            if (independent and not getattr(extension, "_bypass_instrument_filter", False)
                    and kind in ("tick", "bar", "order", "trade", "position")
                    and data.local_symbol not in extension.instrument_set):
                continue
            await self._safe_invoke(name, extension, event)


class AsyncEngine:
    def __init__(self, app):
        self.app = app
        self.loop = asyncio.get_running_loop()
        self._lock = asyncio.Lock()
        self._idle = asyncio.Event()
        self._finished = asyncio.Event()
        self._inbox = None
        self._signals = []
        self._consumer = None
        self._refresh = None
        self._dispatcher = None
        self._close_task = None
        self._busy = False
        self._started = False
        self._closing = False
        self._reloading = False
        self._closed = False
        self.failure = None
        self._replay_task = None

    def _check_loop(self):
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("async engine operation must run on its owner loop")

    def _context(self):
        token = _async_app.set(self.app)
        try:
            return copy_context()
        finally:
            _async_app.reset(token)

    def _spawn(self, coroutine):
        return self._context().run(self.loop.create_task, coroutine)

    @property
    def stats(self):
        if self._inbox is None:
            return {"received": 0, "dropped_market": 0, "pending_market": 0, "pending_reliable": 0}
        with self._inbox.lock:
            return {"received": self._inbox.received, "dropped_market": self._inbox.dropped,
                    "pending_market": len(self._inbox.market), "pending_reliable": len(self._inbox.reliable)}

    def ensure_order_allowed(self):
        failure = self.failure or (self._inbox.failure if self._inbox else None)
        if failure is not None:
            raise RuntimeError("async engine failed; order submission disabled") from failure
        if not self._started or self._closing or self._closed or self._reloading:
            raise RuntimeError("async engine is not accepting new orders")

    def enqueue(self, event, **kwargs):
        self._inbox.put(event)

    def _connect(self):
        for source in (common_signals, self.app.app_signal):
            for name in source.event:
                if source is common_signals and name == "timer":
                    continue  # Async timers belong to this app only.
                channel = getattr(source, name + "_signal")
                self._signals.append(channel)
                channel.connect(self.enqueue, weak=False)

    def _disconnect(self):
        for channel in self._signals:
            try:
                channel.disconnect(self.enqueue)
            except Exception as exc:
                if self.failure is None:
                    self.failure = exc
        self._signals.clear()

    def _task_done(self, task):
        if task.cancelled():
            if not self._closing and not (task is self._refresh and self._reloading):
                self.failure = RuntimeError("async engine task cancelled unexpectedly")
        else:
            error = task.exception()
            if error is not None and self.failure is None:
                self.failure = error
        if self.failure is not None and not self._closing:
            self._ensure_close()

    async def start(self):
        self._check_loop()
        async with self._lock:
            if self._closed:
                if (self.app.config.get("PATTERN") == "looper" and self._replay_task is not None
                        and self.failure is None):
                    return
                raise RuntimeError("async engine is closed; create a new app")
            if self._started:
                return
            config = self.app.config
            market_size = config.get("ASYNC_TICK_QUEUE_SIZE", 100000)
            reliable_size = config.get("ASYNC_EVENT_QUEUE_SIZE", 10000)
            for value in (market_size, reliable_size, config.get("ASYNC_BATCH_SIZE", 1024)):
                if not isinstance(value, int) or value < 1:
                    raise ValueError("async queue and batch sizes must be positive integers")
            for key in ("REFRESH_INTERVAL", "TIMER_INTERVAL", "ASYNC_SHUTDOWN_TIMEOUT"):
                if config.get(key, 10) <= 0:
                    raise ValueError(key + " must be positive")
            timeout = config.get("ASYNC_CALLBACK_TIMEOUT")
            if timeout is not None and timeout <= 0:
                raise ValueError("ASYNC_CALLBACK_TIMEOUT must be positive or None")
            self._inbox = _EventInbox(self.loop, market_size, reliable_size, self._ensure_close)
            self._connect()
            self._started = True
            self._consumer = self._spawn(self._consume())
            self._consumer.add_done_callback(self._task_done)
            if self.app.work_mode.name == "DISPATCHER":
                from ctpbee.async_dispatcher import AsyncDispatcher
                self._dispatcher = AsyncDispatcher("ctpbee_dispatcher", self.app)
                await self._dispatcher.start()
            if config.get("PATTERN") == "real":
                # Native API construction/connect may block; it never runs on
                # the event loop. Order submission itself stays a direct call.
                await self._open_interfaces()
                self._refresh = self._spawn(self._refresh_loop())
                self._refresh.add_done_callback(self._task_done)
            elif config.get("PATTERN") == "looper":
                self.app.init_interface()
            else:
                raise ValueError("PATTERN must be real or looper")
            self.app.active = True
            self._raise_failure()

    async def _open_interfaces(self):
        connecting = self.loop.run_in_executor(None, self._context().run, self.app.init_interface)
        try:
            await asyncio.shield(connecting)
        except asyncio.CancelledError:
            # Executor cancellation cannot stop native initialization. Wait
            # for it to finish before closing, otherwise it can resurrect an
            # interface after cleanup has already completed.
            await asyncio.gather(connecting, return_exceptions=True)
            raise

    async def _consume(self):
        token = _async_app.set(self.app)
        count = 0
        try:
            while True:
                if self._inbox.empty():
                    self._idle.set()
                try:
                    event = await self._inbox.get()
                except StopAsyncIteration:
                    return
                self._idle.clear()
                self._busy = True
                try:
                    await self.app.recorder.dispatch(event)
                finally:
                    self._busy = False
                    if self._inbox.empty():
                        self._idle.set()
                count += 1
                if count >= self.app.config.get("ASYNC_BATCH_SIZE", 1024):
                    count = 0
                    await asyncio.sleep(0)
        finally:
            self._idle.set()
            _async_app.reset(token)

    async def flush(self):
        self._check_loop()
        if asyncio.current_task() is self._consumer:
            raise RuntimeError("cannot flush from a strategy callback")
        if self._inbox is None or self._consumer is None:
            self._raise_failure()
            return
        while self._busy or not self._inbox.empty():
            self._idle.clear()
            if self._consumer.done():
                if self._consumer.cancelled():
                    self._raise_failure()
                    raise RuntimeError("async consumer cancelled before flush completed")
                await self._consumer
                break
            await self._idle.wait()
        self._raise_failure()

    async def _refresh_loop(self):
        query_at = self.loop.time() + self.app.config["REFRESH_INTERVAL"]
        timer_at = self.loop.time() + self.app.config["TIMER_INTERVAL"]
        while True:
            await asyncio.sleep(max(0, min(query_at, timer_at) - self.loop.time()))
            now = self.loop.time()
            if now >= query_at:
                trader = self.app.trader
                if self.app.refresh and trader is not None:
                    try:
                        trader.query_account()
                        if getattr(trader, "ready", False) and not getattr(trader, "init_local", False):
                            self.enqueue(Event(EVENT_INIT_FINISHED, True))
                            self.enqueue(Event(EVENT_LOG, "交易接口初始化完成"))
                            trader.init_local = True
                    except Exception as exc:
                        self.app.logger.error("async account query failed: {!r}".format(exc))
                query_at = now + self.app.config["REFRESH_INTERVAL"]
            if now >= timer_at:
                # Per-app timer: multiple async apps must not multiply each
                # other's timer events by broadcasting them globally.
                self.enqueue(Event(EVENT_TIMER))
                timer_at = now + self.app.config["TIMER_INTERVAL"]

    async def replay(self):
        self._check_loop()
        if self._replay_task is None:
            self._replay_task = self._spawn(self._replay())
            self._replay_task.add_done_callback(self._task_done)
        return await asyncio.shield(self._replay_task)

    async def _replay(self):
        from ctpbee.looper.data import VessData
        data = VessData(*self.app.data)
        trader = self.app.trader
        if self.app.basic_info is not None:
            trader.account.basic_info = self.app.basic_info
        trader.init_params(self.app.config)
        for contract in self.app._temp_contracts:
            trader.account.add_contract(contract)
            self.app.recorder.contracts[contract.local_symbol] = contract
        self.enqueue(Event(EVENT_INIT_FINISHED, None))
        await self.flush()
        for row in data:
            if self._close_task is not None:
                break
            trader(row)
            # Includes events enqueued by callbacks (orders/trades), so the
            # next row cannot race an awaited strategy or its position update.
            await self.flush()
        await self.close()
        return trader

    def _ensure_close(self):
        if self.failure is None and self._inbox is not None:
            self.failure = self._inbox.failure
        if self._close_task is None:
            self._close_task = self._spawn(self._close_impl())

    def request_stop(self):
        try:
            self.loop.call_soon_threadsafe(self._ensure_close)
        except RuntimeError:
            pass

    async def _close_interfaces(self):
        if self.app.config.get("PATTERN") == "looper":
            return  # Keep the backtest account accessible to get_result().
        for attr in ("market", "trader"):
            interface = getattr(self.app, attr)
            if interface is not None:
                setattr(self.app, attr, None)
                closing = self.loop.run_in_executor(None, self._context().run, interface.close)
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    await asyncio.gather(closing, return_exceptions=True)
                    raise
                except Exception as exc:
                    if self.failure is None:
                        self.failure = exc
        self.app._init_interface = False

    async def _close_impl(self):
        async with self._lock:
            self._closing = True
            try:
                if self._refresh is not None:
                    self._refresh.cancel()
                    await asyncio.gather(self._refresh, return_exceptions=True)
                await self._close_interfaces()
                self._disconnect()
                if self._inbox is not None:
                    self._inbox.close()
                if self._consumer is not None:
                    try:
                        await asyncio.wait_for(asyncio.shield(self._consumer),
                                               self.app.config.get("ASYNC_SHUTDOWN_TIMEOUT", 10))
                    except asyncio.TimeoutError:
                        if self.failure is None:
                            self.failure = RuntimeError("async shutdown timed out; pending events were not drained")
                        self._consumer.cancel()
                        await asyncio.gather(self._consumer, return_exceptions=True)
                    except (Exception, asyncio.CancelledError) as exc:
                        if self.failure is None:
                            self.failure = exc
                if self._dispatcher is not None:
                    try:
                        await self._dispatcher.aclose()
                    finally:
                        if self.app._extensions.get(self._dispatcher.extension_name) is self._dispatcher:
                            self.app._extensions.pop(self._dispatcher.extension_name)
            except Exception as exc:
                if self.failure is None:
                    self.failure = exc
            finally:
                self.app.active = False
                self._closed = True
                self._finished.set()

    def _raise_failure(self):
        failure = self.failure or (self._inbox.failure if self._inbox else None)
        if failure is not None:
            raise failure

    async def close(self):
        self._check_loop()
        if asyncio.current_task() is self._consumer:
            raise RuntimeError("use app.stop() inside a strategy callback instead of awaiting close")
        self._ensure_close()
        await asyncio.shield(self._close_task)
        self._raise_failure()

    async def wait(self):
        self._check_loop()
        await self._finished.wait()
        self._raise_failure()

    async def reload(self):
        self._check_loop()
        if asyncio.current_task() is self._consumer:
            raise RuntimeError("schedule reload outside a strategy callback")
        if self.app.config.get("PATTERN") != "real":
            raise RuntimeError("reload is only supported in real mode")
        close_needed = False
        try:
            async with self._lock:
                self.ensure_order_allowed()
                self._reloading = True
                try:
                    if self._refresh is not None:
                        self._refresh.cancel()
                        await asyncio.gather(self._refresh, return_exceptions=True)
                    await self._close_interfaces()
                    # Drain any tail events emitted while the old interfaces were
                    # closing before resetting init flags for the new session.
                    await self.flush()
                    self._raise_failure()
                    self.app.init_finished = False
                    for extension in self.app._extensions.values():
                        extension._reset_init()
                    if self._dispatcher is not None:
                        self._dispatcher.init = False
                    await self._open_interfaces()
                    self._refresh = self._spawn(self._refresh_loop())
                    self._refresh.add_done_callback(self._task_done)
                except BaseException as exc:
                    if self.failure is None and isinstance(exc, Exception) and not isinstance(exc, asyncio.CancelledError):
                        self.failure = exc
                    self._closing = True
                    self._ensure_close()
                    close_needed = True
                    raise
                finally:
                    self._reloading = False
        except BaseException:
            if close_needed and self._close_task is not None:
                await asyncio.shield(self._close_task)
            raise
