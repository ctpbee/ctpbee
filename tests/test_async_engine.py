"""Async engine integration without a broker or Redis server.

Run directly: python tests/test_async_engine.py
"""
import asyncio
import os
import sys
import threading
import unittest
import warnings
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctpbee import CtpBee, CtpbeeApi, Tool, del_app, get_app
from ctpbee.context import proxy as context_proxy
from ctpbee.async_engine import AsyncEngineOverflow, AsyncRecorder
from ctpbee.constant import (AccountData, ContractData, Direction, Event, Exchange,
                             Mode, Offset, OrderData, OrderRequest, OrderType,
                             Status, TickData, TradeData, ToolRegisterType)
from ctpbee.signals import common_signals
from ctpbee.stream import UDDR
from ctpbee.tool_register import tool_register

warnings.filterwarnings("ignore", message="no size passed")


def tick(price=5000, symbol="ag2612"):
    return TickData(symbol=symbol, exchange=Exchange.SHFE, gateway_name="fake",
                    datetime=datetime(2026, 11, 6, 9), last_price=price,
                    pre_settlement_price=5000)


def request():
    return OrderRequest(symbol="ag2612", exchange=Exchange.SHFE, direction=Direction.LONG,
                        offset=Offset.OPEN, type=OrderType.LIMIT, price=5000, volume=1)


class FakeTrader:
    def __init__(self, app):
        self.app = app
        self.closed = False
        self.ready = True
        self.init_local = False
        self.queries = 0
        self.sent = []

    def query_account(self):
        self.queries += 1

    def send_order(self, req):
        self.sent.append((threading.get_ident(), req))
        order = req._create_order_data("42", "fake")
        self.app.app_signal.order_signal.send(Event("order", order))
        return order.local_order_id

    def cancel_order(self, req):
        return 1

    def close(self):
        self.closed = True


class FakePubSub:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.subscribed = False
        self.closed = False

    async def subscribe(self, channel):
        self.subscribed = True
        self.queue.put_nowait({"type": "subscribe", "channel": channel, "data": 1})

    async def get_message(self, timeout=0):
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except asyncio.TimeoutError:
            return None

    async def listen(self):
        while True:
            yield await self.queue.get()

    async def aclose(self):
        self.closed = True


class FakeRedis:
    def __init__(self):
        self.pub = FakePubSub()
        self.published = []
        self.closed = False
        self.fail = False
        self.tick_subscribers = 1

    def pubsub(self):
        return self.pub

    async def ping(self):
        if self.fail:
            raise RuntimeError("Redis unavailable")
        return True

    async def publish(self, channel, payload):
        await asyncio.sleep(0)
        if self.fail:
            raise RuntimeError("Redis unavailable")
        self.published.append((channel, payload))
        return self.tick_subscribers

    async def pubsub_numsub(self, channel):
        if self.fail:
            raise RuntimeError("Redis unavailable")
        return [(channel, self.tick_subscribers)]

    async def aclose(self):
        self.closed = True


class AsyncEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for name in common_signals.event:
            getattr(common_signals, name + "_signal").receivers.clear()
        self.apps = []

    async def asyncTearDown(self):
        for app in self.apps:
            try:
                await app.aclose()
            except (Exception, asyncio.CancelledError):
                pass
        for name in common_signals.event:
            getattr(common_signals, name + "_signal").receivers.clear()

    def app(self, **config):
        app = CtpBee("engine_" + str(len(self.apps)), "ctpbee", engine_method="async")
        app.logger = Mock()
        app.config.from_mapping({"LOG_OUTPUT": False, "MD_FUNC": False, "TD_FUNC": False,
                                 "TIMER_INTERVAL": 100, "REFRESH_INTERVAL": 100,
                                 "ASYNC_SHUTDOWN_TIMEOUT": 1, **config})
        self.apps.append(app)
        app.connections = []

        def initialize():
            trader = FakeTrader(app)
            app.trader = trader
            app.connections.append((threading.get_ident(), trader))
            app._init_interface = True

        if app.config["PATTERN"] == "real":
            app.init_interface = initialize
        return app

    async def until(self, condition, timeout=2):
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition():
            if asyncio.get_running_loop().time() >= deadline:
                self.fail("condition did not become true")
            await asyncio.sleep(0.001)

    async def test_start_creates_loop_tasks_and_connects_off_loop(self):
        app = self.app()
        self.assertIsInstance(app.recorder, AsyncRecorder)
        self.assertFalse(common_signals.tick_signal.receivers)
        owner = threading.get_ident()
        self.assertIs(await app.start(), app)
        self.assertNotEqual(app.connections[0][0], owner)
        self.assertIsNone(app.r)
        self.assertIsInstance(app._async_engine._consumer, asyncio.Task)
        self.assertIsInstance(app._async_engine._refresh, asyncio.Task)
        trader = app.trader
        await app.release()
        self.assertTrue(trader.closed)
        self.assertFalse(common_signals.tick_signal.receivers)
        self.assertFalse(app.active)

    async def test_cross_thread_tick_ordering_and_awaited_callbacks(self):
        app = self.app()
        got = []
        owner = threading.get_ident()

        class Strategy(CtpbeeApi):
            async def on_tick(self, value):
                self_test.assertEqual(threading.get_ident(), owner)
                self_test.assertIs(self.recorder.get_tick(value.local_symbol), value)
                await asyncio.sleep(0)
                got.append(value.last_price)

        self_test = self
        app.add_extension(Strategy("s"))
        await app.start()
        await asyncio.get_running_loop().run_in_executor(
            None, lambda: [common_signals.tick_signal.send(Event("tick", tick(i))) for i in range(100)])
        await app.flush_async()
        self.assertEqual(got, list(range(100)))

    async def test_order_submission_is_direct_and_nested_order_event_is_flushed(self):
        app = self.app()
        calls = []
        owner = threading.get_ident()

        class Strategy(CtpbeeApi):
            async def on_tick(self, value):
                order_id = self.action.buy_open(value.last_price, 1, value)
                calls.append(order_id)
                await asyncio.sleep(0)

            async def on_order(self, order):
                calls.append(order.order_id)

        app.add_extension(Strategy("s"))
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await app.flush_async()
        self.assertEqual(calls, ["fake.42", "42"])
        self.assertEqual(app.trader.sent[0][0], owner)
        self.assertIn("fake.42", app.recorder.orders)

    async def test_market_overflow_preserves_order_and_trade_events(self):
        app = self.app(ASYNC_TICK_QUEUE_SIZE=1)
        await app.start()
        contract = ContractData(symbol="ag2612", exchange=Exchange.SHFE, size=15,
                                pricetick=1, net_position=False, gateway_name="fake")
        app.app_signal.contract_signal.send(Event("contract", contract))
        await app.flush_async()
        order = OrderData(symbol="ag2612", exchange=Exchange.SHFE, order_id="1", gateway_name="fake",
                          status=Status.NOTTRADED, offset=Offset.OPEN, direction=Direction.LONG,
                          volume=1, price=5000)
        trade = TradeData(symbol="ag2612", exchange=Exchange.SHFE, order_id="1", tradeid="t1",
                          gateway_name="fake", offset=Offset.OPEN, direction=Direction.LONG,
                          volume=1, price=5000)
        app.app_signal.order_signal.send(Event("order", order))
        for i in range(20):
            common_signals.tick_signal.send(Event("tick", tick(5000 + i)))
        app.app_signal.trade_signal.send(Event("trade", trade))
        await app.flush_async()
        self.assertEqual(app._async_engine._inbox.dropped, 19)
        self.assertIn(order.local_order_id, app.recorder.orders)
        self.assertIn(trade.local_trade_id, app.recorder.trades)
        self.assertEqual(app.recorder.get_tick("ag2612.SHFE").last_price, 5019)
        self.assertEqual(app.recorder.position_manager.get_position("ag2612.SHFE").long_pos, 1)

    async def test_reliable_overflow_stops_trading_and_is_reported(self):
        app = self.app(ASYNC_EVENT_QUEUE_SIZE=1)
        await app.start()
        app.app_signal.log_signal.send(Event("log", "first"))
        app.app_signal.log_signal.send(Event("log", "overflow"))
        with self.assertRaisesRegex(RuntimeError, "submission disabled"):
            app.action.send_order(request())
        with self.assertRaises(AsyncEngineOverflow):
            await asyncio.wait_for(app.wait_async(), 1)
        self.assertFalse(app.active)
        self.assertFalse(common_signals.tick_signal.receivers)

    async def test_sync_async_callbacks_tools_and_failure_isolation(self):
        app = self.app()
        got = []

        class Broken(CtpbeeApi):
            async def on_tick(self, value):
                raise ValueError("strategy failure")

        class Good(CtpbeeApi):
            def on_tick(self, value):
                got.append("strategy")

        async def tool_tick(value):
            await asyncio.sleep(0)
            got.append("tool")

        app.tools["tool"] = SimpleNamespace(name="tool", on_tick=tool_tick)
        app.add_extension(Broken("bad"))
        app.add_extension(Good("good"))
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await app.flush_async()
        self.assertEqual(got, ["tool", "strategy"])
        self.assertEqual(len(app.recorder.errors), 1)

    async def test_instrument_filter_suspend_and_resume(self):
        app = self.app(INSTRUMENT_INDEPEND=True)
        got = []

        class Strategy(CtpbeeApi):
            async def on_tick(self, value):
                got.append(value.symbol)

        strategy = Strategy("s")
        strategy.instrument_set.add("ag2612.SHFE")
        app.add_extension(strategy)
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick(symbol="rb2612")))
        common_signals.tick_signal.send(Event("tick", tick()))
        await app.flush_async()
        app.suspend_extension("s")
        common_signals.tick_signal.send(Event("tick", tick()))
        await app.flush_async()
        app.enable_extension("s")
        common_signals.tick_signal.send(Event("tick", tick()))
        await app.flush_async()
        self.assertEqual(got, ["ag2612", "ag2612"])

    async def test_refresh_timer_and_init_once(self):
        app = self.app(TIMER_INTERVAL=0.005, REFRESH_INTERVAL=0.005)
        got = []

        class Strategy(CtpbeeApi):
            async def on_init(self, ready):
                got.append("init")

            async def on_realtime(self):
                got.append("timer")

        app.add_extension(Strategy("s"))
        await app.start()
        await self.until(lambda: got.count("timer") >= 3)
        self.assertEqual(got.count("init"), 1)
        self.assertGreaterEqual(app.trader.queries, 3)
        self.assertTrue(app.init_finished)

    async def test_current_app_is_task_local_across_await(self):
        first, second = self.app(), self.app()
        seen = []

        class Strategy(CtpbeeApi):
            async def on_tick(self, value):
                before = context_proxy.current_app.name
                await asyncio.sleep(0)
                seen.append((self.app.name, before, context_proxy.current_app.name))

        for app in (first, second):
            app.add_extension(Strategy("s"))
            await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await asyncio.gather(first.flush_async(), second.flush_async())
        self.assertEqual(sorted(seen), sorted([(app.name, app.name, app.name) for app in (first, second)]))

    async def test_concurrent_start_initializes_once_and_reloads(self):
        app = self.app()
        await asyncio.gather(app.start(), app.start())
        self.assertEqual(len(app.connections), 1)
        old = app.trader
        await app.reload()
        self.assertTrue(old.closed)
        self.assertIsNot(old, app.trader)
        self.assertEqual(len(app.connections), 2)

    async def test_start_failure_cleans_connections_and_tasks(self):
        app = self.app()
        trader = FakeTrader(app)

        def fail():
            app.trader = trader
            raise ValueError("native connect failed")

        app.init_interface = fail
        with self.assertRaisesRegex(ValueError, "native connect failed"):
            await app.start()
        self.assertTrue(trader.closed)
        self.assertFalse(common_signals.tick_signal.receivers)
        self.assertTrue(app._async_engine._consumer.done())

    async def test_cancelled_start_waits_for_native_init_then_cleans_up(self):
        app = self.app()
        entered, release = threading.Event(), threading.Event()
        trader = FakeTrader(app)

        def connect():
            entered.set()
            release.wait(2)
            app.trader = trader

        app.init_interface = connect
        starting = asyncio.ensure_future(app.start())
        try:
            await self.until(entered.is_set)
            starting.cancel()
            await asyncio.sleep(0.01)
            self.assertFalse(starting.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await starting
        self.assertTrue(trader.closed)
        self.assertIsNone(app.trader)

    async def test_stop_requested_inside_strategy_closes_cleanly(self):
        app = self.app()

        class Strategy(CtpbeeApi):
            async def on_tick(self, value):
                self.app.stop()

        app.add_extension(Strategy("s"))
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await asyncio.wait_for(app.wait_async(), 1)
        self.assertFalse(app.active)

    async def test_cancelled_close_still_completes(self):
        app = self.app()
        gate = asyncio.Event()
        entered = asyncio.Event()

        class Strategy(CtpbeeApi):
            async def on_tick(self, value):
                entered.set()
                await gate.wait()

        app.add_extension(Strategy("s"))
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await entered.wait()
        closing = asyncio.ensure_future(app.aclose())
        await asyncio.sleep(0)
        closing.cancel()
        await asyncio.gather(closing, return_exceptions=True)
        gate.set()
        await asyncio.wait_for(app.aclose(), 1)
        self.assertTrue(app._async_engine._consumer.done())

    async def test_callback_timeout_does_not_stop_other_strategies(self):
        app = self.app(ASYNC_CALLBACK_TIMEOUT=0.01)
        got = []

        class Slow(CtpbeeApi):
            async def on_tick(self, value):
                await asyncio.sleep(10)

        class Good(CtpbeeApi):
            def on_tick(self, value):
                got.append(value.last_price)

        app.add_extension(Slow("slow"))
        app.add_extension(Good("good"))
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await app.flush_async()
        self.assertEqual(got, [5000])
        self.assertEqual(len(app.recorder.errors), 1)

    async def test_wrong_loop_is_rejected_without_stopping_owner(self):
        app = self.app()
        await app.start()

        async def foreign():
            with self.assertRaisesRegex(RuntimeError, "owner loop"):
                await app.flush_async()

        await asyncio.get_running_loop().run_in_executor(None, lambda: asyncio.run(foreign()))
        self.assertTrue(app.active)

    async def test_async_dispatcher_wire_protocol_and_task_shutdown(self):
        from ctpbee.async_dispatcher import AsyncDispatcher
        client = FakeRedis()
        client.tick_subscribers = 0
        app = self.app()
        app.work_mode = Mode.DISPATCHER
        with patch("ctpbee.async_dispatcher.AsyncDispatcher",
                   side_effect=lambda name, app: AsyncDispatcher(name, app, client=client)):
            await app.start()
        dispatcher = app._async_engine._dispatcher
        await self.until(lambda: client.pub.subscribed)
        message = UDDR(request(), index=7, parse=False).encode()
        await client.pub.queue.put({"type": "message", "data": message})
        await self.until(lambda: bool(client.published))
        import json
        self.assertEqual(json.loads(client.published[0][1])["index"], 7)
        self.assertEqual(app.trader.sent[0][0], threading.get_ident())
        # No Redis market subscribers: retain local recorder/strategy events,
        # while discarding only the external relay's copy.
        common_signals.tick_signal.send(Event("tick", tick(5001)))
        await app.flush_async()
        self.assertEqual(app.recorder.get_tick("ag2612.SHFE").last_price, 5001)
        self.assertTrue(dispatcher._tick_queue.empty())
        self.assertFalse(any(channel == dispatcher.tick_kernel for channel, _ in client.published))
        client.tick_subscribers = 1
        await self.until(lambda: dispatcher._tick_subscribers == 1)
        common_signals.tick_signal.send(Event("tick", tick(5002)))
        await app.flush_async()
        await self.until(lambda: any(channel == dispatcher.tick_kernel for channel, _ in client.published))
        market = [payload for channel, payload in client.published if channel == dispatcher.tick_kernel]
        from ctpbee.stream import DDDR
        self.assertEqual([DDDR(payload, parse=True).order.last_price for payload in market], [5002])
        client.fail = True
        self.assertFalse(await dispatcher._publish("test", "bad"))
        client.fail = False
        self.assertTrue(await dispatcher._publish("test", "ok"))
        await app.aclose()
        self.assertTrue(client.closed)
        self.assertTrue(client.pub.closed)
        self.assertTrue(all(task.done() for task in dispatcher._tasks))
        self.assertNotIn(dispatcher.extension_name, app._extensions)

    async def test_backtest_matches_sync_trades_balance_and_all_bars(self):
        rows = []
        for day in range(3):
            base = datetime(2026, 11, 4 + day)
            for minute, hour in ((0, 9), (1, 9), (59, 14)):
                price = 5000 + len(rows)
                rows.append(dict(local_symbol="ag2612.SHFE", datetime=base.replace(hour=hour, minute=minute),
                                 open_price=price, close_price=price, high_price=price+1,
                                 low_price=price-1, volume=10))
        looper = {"initial_capital": 1000000, "margin_ratio": {"ag2612.SHFE": 0.1},
                  "commission_ratio": {"ag2612.SHFE": {"close": 0.0001, "close_today": 0.0002}},
                  "size_map": {"ag2612.SHFE": 15}}
        seen_sync, seen_async = [], []

        def trade(strategy, bar, seen):
            seen.append(bar.datetime)
            if len(seen) == 1:
                strategy.action.buy_open(bar.close_price, 1, bar)
            elif len(seen) == 4:
                strategy.action.cover(bar.close_price, 1, bar)

        class SyncStrategy(CtpbeeApi):
            def on_bar(self, bar):
                trade(self, bar, seen_sync)

        class AsyncStrategy(CtpbeeApi):
            async def on_bar(self, bar):
                await asyncio.sleep(0)
                trade(self, bar, seen_async)

        sync = CtpBee("sync_compare", "ctpbee")
        sync.config.from_mapping({"PATTERN": "looper", "LOG_OUTPUT": False, "LOOPER": looper})
        sync.add_extension(SyncStrategy("s"))
        sync.add_data(rows)
        sync_trader = sync.start()
        sync.release()
        for name in common_signals.event:
            getattr(common_signals, name+"_signal").receivers.clear()
        app = self.app(PATTERN="looper", LOOPER=looper)
        app.add_extension(AsyncStrategy("s"))
        app.add_data(rows)
        trader = await app.start()
        self.assertEqual(seen_async, seen_sync)
        self.assertEqual(len(seen_async), len(rows))
        self.assertEqual(trader.account.balance, sync_trader.account.balance)
        self.assertEqual(trader.account.daily_life, sync_trader.account.daily_life)
        normalize = lambda t: (t.price, t.volume, t.direction, t.offset, t.time)
        self.assertEqual([normalize(t) for t in trader.get_trades()],
                         [normalize(t) for t in sync_trader.get_trades()])
        self.assertEqual(len(trader.get_trades()), 2)
        self.assertFalse(app.active)
        self.assertFalse(common_signals.bar_signal.receivers)

    async def test_async_tool_subscriptions_are_awaited_in_order(self):
        app = self.app()
        got = []
        tool = Tool("tool", app)

        async def first(result):
            await asyncio.sleep(0)
            got.append("first")

        async def broken(result):
            raise ValueError("hook failed")

        tool.add_func(first, ToolRegisterType.TICK)
        tool.add_func(broken, ToolRegisterType.TICK)
        tool.add_func(lambda result: got.append("last"), ToolRegisterType.TICK)
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await app.flush_async()
        self.assertEqual(got, ["first", "last"])

    async def test_shutdown_timeout_is_explicit_and_cancels_callback(self):
        app = self.app(ASYNC_SHUTDOWN_TIMEOUT=0.01)
        entered = asyncio.Event()
        finalized = []

        class Strategy(CtpbeeApi):
            async def on_tick(self, value):
                entered.set()
                try:
                    await asyncio.sleep(10)
                finally:
                    finalized.append(True)

        app.add_extension(Strategy("s"))
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await entered.wait()
        with self.assertRaisesRegex(RuntimeError, "shutdown timed out"):
            await app.aclose()
        self.assertEqual(finalized, [True])
        self.assertTrue(app._async_engine._consumer.done())
        self.assertFalse(common_signals.tick_signal.receivers)

    async def test_internal_recorder_failure_is_reported_and_stops_engine(self):
        app = self.app()
        await app.start()
        app.app_signal.trade_signal.send(Event("trade", object()))
        with self.assertRaises(AttributeError):
            await asyncio.wait_for(app.wait_async(), 1)
        self.assertFalse(app.active)
        self.assertTrue(app._async_engine._consumer.done())

    async def test_partial_signal_registration_is_rolled_back(self):
        app = self.app()
        with patch.object(common_signals.tick_signal, "connect", side_effect=ValueError("broken signal")):
            with self.assertRaisesRegex(ValueError, "broken signal"):
                await app.start()
        for name in common_signals.event:
            self.assertFalse(getattr(common_signals, name + "_signal").receivers)

    async def test_refresh_survives_transient_query_error(self):
        app = self.app(TIMER_INTERVAL=0.005, REFRESH_INTERVAL=0.005)
        await app.start()
        calls = []

        def query():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("query failed")

        app.trader.query_account = query
        await self.until(lambda: len(calls) >= 3)
        self.assertTrue(app.active)
        self.assertTrue(app.trader.init_local)

    async def test_reload_reinitializes_strategy_once_for_new_gateway(self):
        app = self.app(REFRESH_INTERVAL=0.005)
        initialized = []

        class Strategy(CtpbeeApi):
            async def on_init(self, value):
                initialized.append(self.app.trader)

        app.add_extension(Strategy("s"))
        await app.start()
        await self.until(lambda: len(initialized) == 1)
        first = app.trader
        await app.reload()
        await self.until(lambda: len(initialized) == 2)
        self.assertIs(initialized[0], first)
        self.assertIs(initialized[1], app.trader)
        self.assertIsNone(app._async_engine.failure)

    async def test_del_app_releases_async_application_once(self):
        app = self.app()
        await app.start()
        trader = app.trader
        await del_app(app.name)
        self.assertTrue(trader.closed)
        self.assertIsNone(get_app(app.name))
        self.assertFalse(common_signals.tick_signal.receivers)

    async def test_concurrent_backtest_start_shares_one_replay(self):
        app = self.app(PATTERN="looper", LOOPER={"initial_capital": 1000000})
        bars = []

        class Strategy(CtpbeeApi):
            async def on_bar(self, bar):
                await asyncio.sleep(0)
                bars.append(bar.datetime)

        app.add_extension(Strategy("s"))
        app.add_data([dict(local_symbol="ag2612.SHFE", datetime=datetime(2026, 11, 6, 9, i),
                           open_price=5000, close_price=5000, high_price=5001, low_price=4999,
                           volume=10) for i in range(3)])
        first, second = await asyncio.gather(app.start(), app.start())
        self.assertIs(first, second)
        self.assertEqual(len(bars), 3)
        self.assertIs(await app.start(), first)

    async def test_decorated_async_tool_delivers_awaited_result_to_hooks(self):
        app = self.app()
        values = []

        class CustomTool(Tool):
            @tool_register(ToolRegisterType.TICK)
            async def on_tick(self, value):
                await asyncio.sleep(0)
                return value.last_price

        tool = CustomTool("custom", app)

        async def hook(value):
            await asyncio.sleep(0)
            values.append(value)

        tool.add_func(hook, ToolRegisterType.TICK)
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await app.flush_async()
        self.assertEqual(values, [5000])

    async def test_callback_flush_and_close_fail_fast_instead_of_deadlocking(self):
        app = self.app()
        errors = []

        class Strategy(CtpbeeApi):
            async def on_tick(self, value):
                for operation in (self.app.flush_async, self.app.aclose):
                    try:
                        await operation()
                    except RuntimeError as exc:
                        errors.append(str(exc))

        app.add_extension(Strategy("s"))
        await app.start()
        common_signals.tick_signal.send(Event("tick", tick()))
        await asyncio.wait_for(app.flush_async(), 1)
        self.assertEqual(len(errors), 2)
        self.assertTrue(app.active)

    async def test_gateway_and_refresh_use_their_own_app_context(self):
        first, second = self.app(REFRESH_INTERVAL=0.005), self.app(REFRESH_INTERVAL=0.005)
        seen = []
        for app in (first, second):
            original = app.init_interface

            def initialize(app=app, original=original):
                seen.append((app.name, context_proxy.current_app.name))
                original()
                app.trader.query_account = lambda app=app: seen.append(
                    (app.name, context_proxy.current_app.name))

            app.init_interface = initialize
        await asyncio.gather(first.start(), second.start())
        await self.until(lambda: len(seen) >= 6)
        self.assertTrue(all(expected == actual for expected, actual in seen))

    async def test_legacy_global_timer_does_not_duplicate_async_app_timer(self):
        app = self.app()
        got = []

        class Strategy(CtpbeeApi):
            async def on_realtime(self):
                got.append(1)

        app.add_extension(Strategy("s"))
        await app.start()
        for _ in range(10):
            common_signals.timer_signal.send(Event("timer"))
        await app.flush_async()
        self.assertEqual(got, [])
        app.async_engine.enqueue(Event("timer"))
        await app.flush_async()
        self.assertEqual(got, [1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
