"""Regression coverage for replay completeness and event-stream lifecycle.

Run directly: python tests/test_review_20261106.py
No broker or Redis server is used.
"""
import asyncio
import os
import queue
import sys
import threading
import unittest
from collections import OrderedDict
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blinker import NamedSignal

from ctpbee.aio import AsyncFeed
from ctpbee.app import CtpBee
from ctpbee.constant import Direction, Exchange, Offset, OrderRequest, OrderType
from ctpbee.looper.data import Bumblebee, VessData
from ctpbee.looper.interface import LocalLooper
from ctpbee.signals import AppSignal
from ctpbee.stream import Dispatcher


def row(minute, symbol="ag2612.SHFE", price=5000):
    return dict(local_symbol=symbol,
                datetime=datetime(2026, 11, 6, 9) + timedelta(minutes=minute),
                open_price=price, high_price=price + 1, low_price=price - 1,
                close_price=price, volume=10)


def replay(source):
    out = []
    while True:
        try:
            out.append(next(source))
        except StopIteration:
            return out


class ReplayTests(unittest.TestCase):
    def test_single_row_is_delivered(self):
        self.assertEqual([bar.datetime for bar in replay(VessData([row(0)]))],
                         [row(0)["datetime"]])

    def test_unequal_sources_are_fully_merged(self):
        first = [row(0), row(2)]
        second = [row(i, "rb2612.SHFE") for i in (0, 1, 3, 4)]
        actual = replay(VessData(first, second))
        expected = sorted(first + second, key=lambda value: value["datetime"])
        self.assertEqual([(bar.local_symbol, bar.datetime) for bar in actual],
                         [(bar["local_symbol"], bar["datetime"]) for bar in expected])

    def test_iteration_protocol_returns_rows(self):
        source = VessData([row(0), row(1)])
        self.assertIs(iter(source), source)
        self.assertEqual([bar.datetime for bar in source],
                         [row(0)["datetime"], row(1)["datetime"]])

    def test_empty_source_does_not_hide_other_sources(self):
        self.assertEqual(len(replay(VessData([], [row(0)]))), 1)

    def test_generator_source(self):
        self.assertEqual(len(replay(VessData(row(i) for i in range(3)))), 3)

    def test_duplicate_symbol_sources_are_rejected(self):
        with self.assertRaises(ValueError):
            VessData([row(0)], [row(1)])

    def test_empty_input_has_clear_error(self):
        for args in ((), ([],)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                VessData(*args)

    def test_first_bar_order_and_next_bar_fill_use_current_time(self):
        app = SimpleNamespace(logger=Mock())
        looper = LocalLooper(AppSignal("review_clock"), app)
        looper.account.update_params({
            "initial_capital": 1000000,
            "size_map": {"ag2612.SHFE": 15},
            "margin_ratio": {"ag2612.SHFE": 0.1},
            "commission_ratio": {"ag2612.SHFE": {"close": 0.0001,
                                                    "close_today": 0.0002}},
        })
        app.recorder = SimpleNamespace(position_manager=Mock())
        orders = []
        callbacks = []

        def on_event(kind, data):
            if kind != "bar":
                return
            callbacks.append((looper.datetime, looper.date))
            if not orders:
                request = OrderRequest(symbol="ag2612", exchange=Exchange.SHFE,
                                       direction=Direction.LONG, offset=Offset.OPEN,
                                       type=OrderType.LIMIT, volume=1, price=5000)
                looper.send_order(request)
                orders.extend(looper.pending.values())

        looper.on_event = on_event
        looper(Bumblebee(**row(0)))
        looper(Bumblebee(**row(1)))
        self.assertEqual(orders[0].time, row(0)["datetime"])
        self.assertEqual(next(iter(looper.traded_order_mapping.values())).time,
                         row(1)["datetime"])
        self.assertEqual(callbacks,
                         [(row(i)["datetime"], row(i)["datetime"].date()) for i in (0, 1)])


class AsyncLifecycleTests(unittest.TestCase):
    def test_close_flushes_pending_mailbox_before_termination(self):
        async def scenario():
            signal = NamedSignal("close_pending")
            feed = await AsyncFeed(signal).start()
            for event in range(5):
                signal.send(event)
            # No yield: the scheduled drain has not run yet.
            await feed.close()
            result = [event async for event in feed]
            await asyncio.sleep(0)
            self.assertEqual(result, list(range(5)))
            self.assertEqual(feed.qsize, 0)
            self.assertFalse(feed._mailbox)
        asyncio.run(scenario())

    def test_close_with_pending_overflow_keeps_latest_event(self):
        async def scenario():
            signal = NamedSignal("close_pending_full")
            feed = await AsyncFeed(signal, maxsize=2).start()
            for event in range(5):
                signal.send(event)
            await feed.close()
            result = [event async for event in feed]
            await asyncio.sleep(0)
            self.assertEqual(result, [4])
            self.assertEqual(len(result) + feed.dropped, feed.received)
            self.assertEqual(feed.qsize, 0)
        asyncio.run(scenario())

    def test_exhausted_iterator_stays_exhausted(self):
        async def scenario():
            feed = await AsyncFeed(NamedSignal("repeat_next")).start()
            await feed.close()
            for _ in range(2):
                with self.assertRaises(StopAsyncIteration):
                    await asyncio.wait_for(feed.__anext__(), timeout=0.1)
        asyncio.run(scenario())

    def test_filter_truth_value_error_is_isolated(self):
        class BadTruth:
            def __bool__(self):
                raise ValueError("invalid predicate result")

        async def scenario():
            signal = NamedSignal("filter_truth")
            feed = await AsyncFeed(signal,
                                   filter=lambda event: BadTruth() if event == 0 else True).start()
            try:
                signal.send(0)
                signal.send(1)
                await asyncio.sleep(0)
                self.assertEqual(feed.filter_errors, 1)
                self.assertEqual(await asyncio.wait_for(feed.__anext__(), 0.1), 1)
            finally:
                await feed.close()
        asyncio.run(scenario())

    def test_producer_in_flight_at_close_cannot_enqueue_after_marker(self):
        entered, release = threading.Event(), threading.Event()
        producer_ref = [None]

        class PausedLock:
            def __init__(self):
                self.actual = threading.Lock()

            def __enter__(self):
                # Pause before acquiring the metadata lock, while close is
                # still allowed to finish on the owner loop.
                if threading.current_thread() is producer_ref[0]:
                    entered.set()
                    if not release.wait(1):
                        raise RuntimeError("test producer was not released")
                self.actual.acquire()

            def __exit__(self, *args):
                self.actual.release()

        async def scenario():
            signal = NamedSignal("in_flight_close")
            feed = await AsyncFeed(signal).start()
            feed._state_lock = PausedLock()
            producer = threading.Thread(target=signal.send, args=(42,))
            producer_ref[0] = producer
            producer.start()
            try:
                self.assertTrue(entered.wait(1))
                await feed.close()
                self.assertEqual([event async for event in feed], [])
            finally:
                release.set()
                producer.join(1)
                await feed.close()
            self.assertFalse(producer.is_alive())
            await asyncio.sleep(0)
            self.assertEqual(feed.qsize, 0)
            self.assertFalse(feed._mailbox)
            # Closing wins the lock; this callback has not been accepted.
            self.assertEqual(feed.received, 0)
            self.assertEqual(feed.dropped, 0)
        asyncio.run(scenario())


def dispatcher():
    result = object.__new__(Dispatcher)
    result._closed = False
    result._stop_event = threading.Event()
    result._pubsub = None
    result._tick_queue = queue.Queue(maxsize=2)
    result._tick_dropped = 0
    result._tick_skipped = 0
    result._tick_subscribers = 1
    result._tick_lock = threading.Lock()
    result.order_key_map = OrderedDict()
    result.rd_client = Mock()
    result.order_up_kernel = "orders"
    return result


class DispatcherLifecycleTests(unittest.TestCase):
    def test_close_full_queue_stops_publisher(self):
        instance = dispatcher()
        instance.on_tick("old")
        instance.on_tick("new")
        instance.close()
        instance._publish_tick = Mock()
        worker = threading.Thread(target=instance._tick_publisher, daemon=True)
        worker.start()
        worker.join(0.2)
        # Free a regressed worker so the test itself never leaves a waiting thread.
        if worker.is_alive():
            instance._tick_queue.put_nowait(None)
            worker.join(0.2)
            self.fail("publisher did not terminate after close with a full queue")

    def test_tick_after_close_cannot_evict_stop_signal(self):
        instance = dispatcher()
        instance.close()
        instance.on_tick("late")
        self.assertEqual(instance._tick_queue.qsize(), 1)
        self.assertIsNone(instance._tick_queue.get_nowait())

    def test_listener_closes_subscription_after_failure(self):
        instance = dispatcher()
        pubsub = Mock()

        def fail(**kwargs):
            instance._closed = True
            raise RuntimeError("disconnected")

        pubsub.get_message.side_effect = fail
        instance.rd_client.pubsub.return_value = pubsub
        instance._RECONNECT_SLEEP = 0
        instance.listen()
        pubsub.close.assert_called_once()

    def test_close_releases_blocked_subscription(self):
        instance = dispatcher()
        instance._pubsub = Mock()
        subscription = instance._pubsub
        instance.close()
        subscription.close.assert_called_once()
        self.assertTrue(instance._stop_event.is_set())

    def test_reconnect_releases_each_subscription(self):
        instance = dispatcher()
        first, second = Mock(), Mock()
        first.get_message.side_effect = RuntimeError("connection lost")

        def finish(**kwargs):
            instance._closed = True
            return iter(())

        second.get_message.side_effect = finish
        instance.rd_client.pubsub.side_effect = [first, second]
        instance._RECONNECT_SLEEP = 0
        instance.listen()
        self.assertEqual(instance.rd_client.pubsub.call_count, 2)
        first.close.assert_called_once()
        second.close.assert_called_once()
        self.assertIsNone(instance._pubsub)


class AppLifecycleTests(unittest.TestCase):
    def test_reload_reinitializes_closed_interfaces(self):
        # Exercise the real init_interface gate without a broker connection.
        app = object.__new__(CtpBee)
        app.market = Mock()
        app.trader = Mock()
        app._init_interface = True
        app.config = {"PATTERN": "real", "MD_FUNC": True, "TD_FUNC": True,
                      "CONNECT_INFO": {}}
        app.app_signal = AppSignal("reload_test")
        app._running = app.init_interface
        market_factory, trader_factory = Mock(), Mock()
        with patch("ctpbee.app.sleep"), patch("ctpbee.app.Interface.get_interface",
                                               return_value=(market_factory, trader_factory)):
            app.reload()
        market_factory.return_value.connect.assert_called_once_with({})
        trader_factory.return_value.connect.assert_called_once_with({})
        self.assertIs(app.market, market_factory.return_value)
        self.assertIs(app.trader, trader_factory.return_value)


if __name__ == "__main__":
    unittest.main(verbosity=2)
