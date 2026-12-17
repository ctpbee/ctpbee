"""Redis relay for the asyncio engine: loop tasks, no relay threads."""
import asyncio
import inspect
import json
from collections import OrderedDict

from ctpbee.constant import CancelRequest, OrderRequest, QueryContract
from ctpbee.level import CtpbeeApi
from ctpbee.stream import (DDDR, UDDR, Dispatcher, _startup_error,
                          _subscription_ready, _warn_throttled)


async def _close_resource(resource):
    close = getattr(resource, "aclose", None) or getattr(resource, "close", None)
    if close is not None:
        result = close()
        if inspect.isawaitable(result):
            await result


class AsyncDispatcher(CtpbeeApi):
    _bypass_instrument_filter = True
    _ORDER_MAP_MAX = Dispatcher._ORDER_MAP_MAX
    _remember_order = Dispatcher._remember_order

    def __init__(self, name, app, client=None):
        config = app.config
        interval = config.get("RELAY_SUBSCRIBER_INTERVAL", 0.5)
        if not 0 < interval < float("inf"):
            raise ValueError("RELAY_SUBSCRIBER_INTERVAL must be finite and positive")
        self._startup_timeout = config.get("RELAY_STARTUP_TIMEOUT", 5)
        if not 0 < self._startup_timeout < float("inf"):
            raise ValueError("RELAY_STARTUP_TIMEOUT must be finite and positive")
        if client is None:
            try:
                from redis.asyncio import Redis
            except ImportError as exc:
                raise RuntimeError("async dispatcher requires redis.asyncio; install ctpbee[async]") from exc
            client = Redis(host=config.get("RD_CLIENT_ADDR", "127.0.0.1"),
                           port=config.get("RD_CLIENT_PORT", 6379), db=config.get("RD_CLIENT_DB", 0),
                           decode_responses=True, encoding="utf8",
                           socket_timeout=config.get("ASYNC_REDIS_TIMEOUT", 5),
                           socket_connect_timeout=config.get("ASYNC_REDIS_TIMEOUT", 5))
        self.rd_client = client
        self.order_up_kernel = config.get("ORDER_UP_KERNEL", "ctpbee_order_up_kernel")
        self.order_down_kernel = config.get("ORDER_DOWN_KERNEL", "ctpbee_order_down_kernel")
        self.tick_kernel = config.get("TICK_KERNEL", "ctpbee_tick_kernel")
        self.order_key_map = OrderedDict()
        size = config.get("ASYNC_TICK_QUEUE_SIZE", 100000)
        self._tick_queue = asyncio.Queue(maxsize=size)
        self._tick_dropped = 0
        self._tick_skipped = 0
        self._tick_subscribers = 0
        self._subscriber_generation = 0
        self._subscriber_interval = interval
        self._closed = False
        self._close_task = None
        self._tasks = []
        self._pubsub = None
        self.init = False
        # Register only after construction succeeds, so a missing optional
        # dependency cannot leave a half-initialized extension in the app.
        super().__init__(name, app=app)

    async def start(self):
        if self._closed:
            raise RuntimeError("async dispatcher is closed")
        if not self._tasks:
            try:
                await asyncio.wait_for(self._preflight(), self._startup_timeout)
            except BaseException as exc:
                try:
                    await self.aclose()
                except asyncio.CancelledError:
                    raise
                except Exception as cleanup:
                    _warn_throttled("async_startup_cleanup", "Redis startup cleanup failed: {!r}".format(cleanup))
                if not isinstance(exc, Exception) or isinstance(exc, asyncio.CancelledError):
                    raise
                if isinstance(exc, asyncio.TimeoutError):
                    exc = TimeoutError("Redis startup check exceeded {} seconds".format(self._startup_timeout))
                raise _startup_error(self.app.config, exc) from exc
            self._tasks = [self.app.async_engine._spawn(self._listen()),
                           self.app.async_engine._spawn(self._publish_ticks()),
                           self.app.async_engine._spawn(self._watch_tick_subscribers())]
        return self

    async def _preflight(self):
        if not await self.rd_client.ping():
            raise ConnectionError("Redis PING did not return a response")
        counts = await self.rd_client.pubsub_numsub(self.tick_kernel)
        self._set_tick_subscribers(sum(int(count) for _, count in counts))
        self._pubsub = self.rd_client.pubsub()
        await self._pubsub.subscribe(self.order_up_kernel)
        while True:
            item = await self._pubsub.get_message(timeout=0.1)
            if _subscription_ready(item, self.order_up_kernel):
                return

    async def _publish(self, channel, payload):
        try:
            receivers = await self.rd_client.publish(channel, payload)
            if channel == self.tick_kernel and not receivers:
                self._set_tick_subscribers(0)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if channel == self.tick_kernel:
                self._set_tick_subscribers(0)
            _warn_throttled("async_publish_error", "Redis publish failed: {!r}".format(exc))
            return False

    def _set_tick_subscribers(self, count):
        # All relay callbacks run on the owner loop; admission and clearing
        # have no await point and cannot interleave with another producer.
        self._subscriber_generation += 1
        self._tick_subscribers = 0 if self._closed else count
        if not self._tick_subscribers:
            while not self._tick_queue.empty():
                self._tick_queue.get_nowait()
                self._tick_queue.task_done()
                self._tick_skipped += 1

    async def _refresh_tick_subscribers(self):
        generation = self._subscriber_generation
        try:
            counts = await self.rd_client.pubsub_numsub(self.tick_kernel)
            count = sum(int(count) for _, count in counts)
            # A zero-receiver publish may have invalidated this snapshot while
            # NUMSUB was in flight. Only a fresh check can reopen admission.
            if not count or generation == self._subscriber_generation:
                self._set_tick_subscribers(count)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._set_tick_subscribers(0)
            _warn_throttled("async_tick_subscribers", "Redis subscriber check failed: {!r}".format(exc))

    async def _watch_tick_subscribers(self):
        while not self._closed:
            await self._refresh_tick_subscribers()
            await asyncio.sleep(self._subscriber_interval)

    async def _listen(self):
        while not self._closed:
            pub = self._pubsub
            try:
                if pub is None:
                    pub = self.rd_client.pubsub()
                    self._pubsub = pub
                    await pub.subscribe(self.order_up_kernel)
                while not self._closed:
                    item = await pub.get_message(timeout=0.1)
                    if self._closed:
                        return
                    if not item or item.get("type") != "message":
                        continue
                    try:
                        await self._handle_upstream(item)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        _warn_throttled("async_upstream_error", "Redis request failed: {!r}".format(exc))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _warn_throttled("async_listen_error", "Redis listener disconnected: {!r}".format(exc))
            finally:
                self._pubsub = None
                if pub is not None:
                    try:
                        await _close_resource(pub)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        _warn_throttled("async_pubsub_close", "Redis subscription close failed: {!r}".format(exc))
            await asyncio.sleep(self.app.config.get("ASYNC_RECONNECT_INTERVAL", 5))

    async def _handle_upstream(self, item):
        message = UDDR(item["data"], parse=True)
        request = message.obj
        if isinstance(request, OrderRequest):
            order_id = self.action.send_order(request)
            if order_id:
                self._remember_order(order_id, message.index, local=True)
        elif isinstance(request, CancelRequest):
            self.action.cancel_order(request)
            self._remember_order(request.order_id, message.index)
        elif isinstance(request, QueryContract):
            recorder = self.app.recorder
            contracts = recorder.get_all_contracts()
            objects = (list(recorder.positions.values()) + contracts
                       + recorder.get_all_orders() + recorder.get_all_trades())
            for obj in objects:
                await self._publish(self.order_down_kernel, DDDR(obj=obj, index=request.index).encode())
            payload = json.dumps({"data": json.dumps({"type": "init_complete",
                                                      "count": len(contracts)}),
                                  "index": request.index}, ensure_ascii=False)
            await self._publish(self.order_down_kernel, payload)

    async def _publish_ticks(self):
        while not self._closed:
            tick = await self._tick_queue.get()
            try:
                if not self._tick_subscribers:
                    self._tick_skipped += 1
                    continue
                await self._publish(self.tick_kernel, DDDR(obj=tick, index=None).encode())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _warn_throttled("async_tick_encode", "Redis tick encode failed: {!r}".format(exc))
            finally:
                self._tick_queue.task_done()

    def on_tick(self, tick):
        if self._closed:
            return
        if not self._tick_subscribers:
            self._tick_skipped += 1
            return
        if self._tick_queue.full():
            self._tick_queue.get_nowait()
            self._tick_queue.task_done()
            self._tick_dropped += 1
        self._tick_queue.put_nowait(tick)

    async def on_order(self, order):
        if self._closed:
            return
        index = self.order_key_map.get(str(order.order_id), 0)
        await self._publish(self.order_down_kernel, DDDR(obj=order, index=index).encode())

    async def on_trade(self, trade):
        if self._closed:
            return
        await self._publish(self.order_down_kernel, DDDR(obj=trade, index=None).encode())

    async def on_position(self, position):
        if self._closed:
            return
        await self._publish(self.order_down_kernel, DDDR(obj=position, index=None).encode())

    async def on_account(self, account):
        if self._closed:
            return
        await self._publish(self.order_down_kernel, DDDR(obj=account, index=None).encode())

    def on_contract(self, contract):
        if self._closed:
            return
        if not self.init:
            for symbol in self.app.config.get("SUBSCRIBE_CONTRACT", []):
                self.action.subscribe(symbol)
            self.init = True

    async def _aclose_impl(self):
        self._closed = True
        try:
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
        finally:
            try:
                if self._pubsub is not None:
                    try:
                        await _close_resource(self._pubsub)
                    except Exception as exc:
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        _warn_throttled("async_close_pubsub", "Redis pubsub close failed: {!r}".format(exc))
            finally:
                self._pubsub = None
                # Reliable callbacks were awaited by the engine before cleanup.
                self._set_tick_subscribers(0)
                try:
                    await _close_resource(self.rd_client)
                except Exception as exc:
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    _warn_throttled("async_close_client", "Redis client close failed: {!r}".format(exc))

    async def aclose(self):
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self._aclose_impl())
        await asyncio.shield(self._close_task)
