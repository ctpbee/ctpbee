"""Subscriber-aware market relays, without a Redis server or trading gateway.

Run directly: python tests/test_relay_subscribers.py
"""
import asyncio
import os
import queue
import sys
import threading
import time
import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctpbee.async_dispatcher import AsyncDispatcher
from ctpbee.constant import Exchange, TickData
from ctpbee.stream import DDDR, Dispatcher


def tick(price):
    return TickData(symbol="ag2612", exchange=Exchange.SHFE,
                    gateway_name="fake", last_price=price)


class Redis:
    def __init__(self):
        self.subscribers = {"orders": 2, "ticks": 0}
        self.published = []
        self.checks = []
        self.failed = False
        self.closed = False

    def pubsub_numsub(self, channel):
        self.checks.append(channel)
        if self.failed:
            raise RuntimeError("Redis unavailable")
        return [(channel, self.subscribers.get(channel, 0))]

    def publish(self, channel, payload):
        if self.failed:
            raise RuntimeError("Redis unavailable")
        count = self.subscribers.get(channel, 0)
        if count:
            self.published.append((channel, payload))
        return count

    def close(self):
        self.closed = True


class AsyncRedis(Redis):
    async def pubsub_numsub(self, channel):
        await asyncio.sleep(0)
        return super().pubsub_numsub(channel)

    async def publish(self, channel, payload):
        await asyncio.sleep(0)
        return super().publish(channel, payload)

    async def aclose(self):
        self.closed = True


def thread_relay():
    relay = object.__new__(Dispatcher)
    relay.rd_client = Redis()
    relay.tick_kernel = "ticks"
    relay.order_down_kernel = "orders"
    relay.order_key_map = OrderedDict()
    relay._tick_queue = queue.Queue(maxsize=2)
    relay._tick_dropped = 0
    relay._tick_skipped = 0
    relay._tick_subscribers = 0
    relay._subscriber_interval = 0.01
    relay._tick_lock = threading.Lock()
    relay._stop_event = threading.Event()
    relay._pubsub = None
    relay._closed = False
    return relay


class ThreadRelayTests(unittest.TestCase):
    def setUp(self):
        self.relay = thread_relay()
        self.addCleanup(self.relay.close)

    def connect(self):
        self.relay.rd_client.subscribers["ticks"] = 1
        self.relay._refresh_tick_subscribers()

    def test_unsubscribed_ticks_never_enter_queue_or_touch_redis(self):
        for price in range(1000):
            self.relay.on_tick(tick(price))
        self.assertTrue(self.relay._tick_queue.empty())
        self.assertEqual(self.relay._tick_dropped, 0)
        self.assertEqual(self.relay._tick_skipped, 1000)
        self.assertEqual(self.relay.rd_client.checks, [])
        self.assertEqual(self.relay.rd_client.published, [])

    def test_order_subscribers_do_not_enable_market_queue(self):
        self.relay._refresh_tick_subscribers()
        self.relay.on_tick(tick(1))
        self.assertTrue(self.relay._tick_queue.empty())
        self.assertEqual(self.relay.rd_client.checks, ["ticks"])

    def test_disconnect_clears_queue_and_reconnect_has_no_old_ticks(self):
        self.connect()
        self.relay.on_tick(tick(1))
        self.relay.on_tick(tick(2))
        self.assertEqual(self.relay._tick_queue.qsize(), 2)
        self.relay.rd_client.subscribers["ticks"] = 0
        self.relay._refresh_tick_subscribers()
        self.relay.on_tick(tick(3))
        self.assertTrue(self.relay._tick_queue.empty())
        self.connect()
        self.relay.on_tick(tick(4))
        self.assertEqual(self.relay._tick_queue.get_nowait().last_price, 4)
        self.assertTrue(self.relay._tick_queue.empty())

    def test_zero_publish_receivers_immediately_clear_backlog(self):
        self.connect()
        self.relay.on_tick(tick(1))
        self.relay.on_tick(tick(2))
        self.relay.rd_client.subscribers["ticks"] = 0
        self.relay._publish_tick(self.relay._tick_queue.get_nowait())
        self.relay.on_tick(tick(3))
        self.assertTrue(self.relay._tick_queue.empty())
        self.assertEqual(self.relay.rd_client.published, [])

    def test_failed_subscriber_check_discards_and_recovers(self):
        self.connect()
        self.relay.on_tick(tick(1))
        self.relay.rd_client.failed = True
        self.relay._refresh_tick_subscribers()
        self.relay.on_tick(tick(2))
        self.assertTrue(self.relay._tick_queue.empty())
        self.relay.rd_client.failed = False
        self.relay._refresh_tick_subscribers()
        self.relay.on_tick(tick(3))
        self.assertEqual(self.relay._tick_queue.get_nowait().last_price, 3)

    def test_failed_market_publish_disables_admission(self):
        self.connect()
        self.relay.on_tick(tick(1))
        self.relay.rd_client.failed = True
        self.assertFalse(self.relay._publish_tick(tick(2)))
        self.relay.on_tick(tick(3))
        self.assertTrue(self.relay._tick_queue.empty())

    def test_reliable_channel_works_without_market_subscribers(self):
        self.assertTrue(self.relay._publish("orders", "order"))
        self.assertEqual(self.relay.rd_client.published, [("orders", "order")])
        self.assertEqual(self.relay._tick_subscribers, 0)

    def test_background_worker_detects_connections_and_sends_only_new_ticks(self):
        worker = threading.Thread(target=self.relay._tick_publisher)
        self.relay._tick_thread = worker
        worker.start()
        self.relay.on_tick(tick(1))
        self.relay.rd_client.subscribers["ticks"] = 1
        deadline = time.monotonic() + 2
        while not self.relay._tick_subscribers and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertEqual(self.relay._tick_subscribers, 1)
        self.relay.on_tick(tick(2))
        while not self.relay.rd_client.published and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertEqual(len(self.relay.rd_client.published), 1)
        payload = self.relay.rd_client.published[0][1]
        self.assertEqual(DDDR(payload, parse=True).order.last_price, 2)
        self.relay.rd_client.subscribers["ticks"] = 0
        while self.relay._tick_subscribers and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertEqual(self.relay._tick_subscribers, 0)
        self.relay.on_tick(tick(3))
        self.assertTrue(self.relay._tick_queue.empty())
        self.relay.close()
        self.assertFalse(worker.is_alive())

    def test_concurrent_producer_cannot_enqueue_after_disconnect(self):
        self.connect()
        started = threading.Event()

        def produce():
            started.set()
            for _ in range(10000):
                self.relay.on_tick(tick(1))

        worker = threading.Thread(target=produce)
        worker.start()
        self.assertTrue(started.wait(1))
        self.relay.rd_client.subscribers["ticks"] = 0
        self.relay._refresh_tick_subscribers()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.relay._tick_queue.empty())

    def test_backlog_disposal_does_not_hold_the_callback_lock(self):
        self.connect()
        self.relay.on_tick(tick(1))
        self.relay.on_tick(tick(2))
        old_queue = self.relay._tick_queue
        entered, resume, callback_done = threading.Event(), threading.Event(), threading.Event()
        original_get = old_queue.get_nowait

        def slow_disposal():
            entered.set()
            resume.wait(2)
            return original_get()

        old_queue.get_nowait = slow_disposal
        clearing = threading.Thread(target=lambda: self.relay._set_tick_subscribers(0))
        callback = threading.Thread(target=lambda: (self.relay.on_tick(tick(3)), callback_done.set()))
        clearing.start()
        try:
            self.assertTrue(entered.wait(1))
            callback.start()
            self.assertTrue(callback_done.wait(0.5), "callback blocked behind backlog cleanup")
            self.assertTrue(self.relay._tick_queue.empty())
        finally:
            resume.set()
            clearing.join(2)
            if callback.ident is not None:
                callback.join(2)


class AsyncRelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = SimpleNamespace(config={"ASYNC_TICK_QUEUE_SIZE": 2,
                                      "RELAY_SUBSCRIBER_INTERVAL": 0.01,
                                      "TICK_KERNEL": "ticks", "ORDER_DOWN_KERNEL": "orders"},
                              _extensions={})
        self.client = AsyncRedis()
        self.relay = AsyncDispatcher("relay", app, client=self.client)

    async def asyncTearDown(self):
        await self.relay.aclose()

    async def connect(self):
        self.client.subscribers["ticks"] = 1
        await self.relay._refresh_tick_subscribers()

    async def test_unsubscribed_ticks_never_enter_queue_or_touch_redis(self):
        for price in range(1000):
            self.relay.on_tick(tick(price))
        self.assertTrue(self.relay._tick_queue.empty())
        self.assertEqual(self.relay._tick_dropped, 0)
        self.assertEqual(self.relay._tick_skipped, 1000)
        self.assertEqual(self.client.checks, [])
        self.assertEqual(self.client.published, [])

    async def test_order_subscribers_do_not_enable_market_queue(self):
        await self.relay._refresh_tick_subscribers()
        self.relay.on_tick(tick(1))
        self.assertTrue(self.relay._tick_queue.empty())
        self.assertEqual(self.client.checks, ["ticks"])

    async def test_disconnect_clears_queue_and_reconnect_has_no_old_ticks(self):
        await self.connect()
        self.relay.on_tick(tick(1))
        self.relay.on_tick(tick(2))
        self.assertEqual(self.relay._tick_queue.qsize(), 2)
        self.client.subscribers["ticks"] = 0
        await self.relay._refresh_tick_subscribers()
        self.relay.on_tick(tick(3))
        await asyncio.wait_for(self.relay._tick_queue.join(), 1)
        self.assertTrue(self.relay._tick_queue.empty())
        await self.connect()
        self.relay.on_tick(tick(4))
        self.assertEqual(self.relay._tick_queue.get_nowait().last_price, 4)
        self.relay._tick_queue.task_done()
        self.assertTrue(self.relay._tick_queue.empty())

    async def test_zero_publish_receivers_immediately_clear_backlog(self):
        await self.connect()
        self.relay.on_tick(tick(1))
        self.relay.on_tick(tick(2))
        self.client.subscribers["ticks"] = 0
        await self.relay._publish("ticks", DDDR(tick(3)).encode())
        self.relay.on_tick(tick(4))
        await asyncio.wait_for(self.relay._tick_queue.join(), 1)
        self.assertTrue(self.relay._tick_queue.empty())
        self.assertEqual(self.client.published, [])

    async def test_failed_subscriber_check_discards_and_recovers(self):
        await self.connect()
        self.relay.on_tick(tick(1))
        self.client.failed = True
        await self.relay._refresh_tick_subscribers()
        self.relay.on_tick(tick(2))
        self.assertTrue(self.relay._tick_queue.empty())
        self.client.failed = False
        await self.relay._refresh_tick_subscribers()
        self.relay.on_tick(tick(3))
        self.assertEqual(self.relay._tick_queue.get_nowait().last_price, 3)
        self.relay._tick_queue.task_done()

    async def test_failed_market_publish_disables_admission(self):
        await self.connect()
        self.relay.on_tick(tick(1))
        self.client.failed = True
        self.assertFalse(await self.relay._publish("ticks", "bad"))
        self.relay.on_tick(tick(2))
        self.assertTrue(self.relay._tick_queue.empty())

    async def test_reliable_channel_works_without_market_subscribers(self):
        self.assertTrue(await self.relay._publish("orders", "order"))
        self.assertEqual(self.client.published, [("orders", "order")])
        self.assertEqual(self.relay._tick_subscribers, 0)

    async def test_background_tasks_detect_connections_and_send_only_new_ticks(self):
        self.relay._tasks = [asyncio.ensure_future(self.relay._publish_ticks()),
                             asyncio.ensure_future(self.relay._watch_tick_subscribers())]
        self.relay.on_tick(tick(1))
        self.client.subscribers["ticks"] = 1
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2
        while not self.relay._tick_subscribers and loop.time() < deadline:
            await asyncio.sleep(0.001)
        self.assertEqual(self.relay._tick_subscribers, 1)
        self.relay.on_tick(tick(2))
        while not self.client.published and loop.time() < deadline:
            await asyncio.sleep(0.001)
        self.assertEqual(len(self.client.published), 1)
        self.assertEqual(DDDR(self.client.published[0][1], parse=True).order.last_price, 2)
        self.client.subscribers["ticks"] = 0
        while self.relay._tick_subscribers and loop.time() < deadline:
            await asyncio.sleep(0.001)
        self.assertEqual(self.relay._tick_subscribers, 0)
        self.relay.on_tick(tick(3))
        await self.relay.aclose()
        self.assertTrue(self.client.closed)
        self.assertTrue(all(task.done() for task in self.relay._tasks))
        await asyncio.wait_for(self.relay._tick_queue.join(), 1)

    async def test_cancelled_subscriber_check_is_not_swallowed(self):
        entered = asyncio.Event()

        async def blocked(channel):
            entered.set()
            await asyncio.Event().wait()

        self.client.pubsub_numsub = blocked
        task = asyncio.ensure_future(self.relay._watch_tick_subscribers())
        self.relay._tasks = [task]
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_old_positive_publish_cannot_reopen_a_disconnected_gate(self):
        await self.connect()
        entered, resume = asyncio.Event(), asyncio.Event()

        async def delayed_publish(channel, payload):
            entered.set()
            await resume.wait()
            return 1

        self.client.publish = delayed_publish
        publishing = asyncio.ensure_future(self.relay._publish("ticks", "old-ack"))
        await asyncio.wait_for(entered.wait(), 1)
        self.client.subscribers["ticks"] = 0
        await self.relay._refresh_tick_subscribers()
        resume.set()
        await publishing
        self.relay.on_tick(tick(1))
        self.assertEqual(self.relay._tick_subscribers, 0)
        self.assertTrue(self.relay._tick_queue.empty())

    async def test_old_positive_check_cannot_override_a_zero_receiver_publish(self):
        await self.connect()
        entered, resume = asyncio.Event(), asyncio.Event()
        original_check = self.client.pubsub_numsub

        async def delayed_check(channel):
            entered.set()
            await resume.wait()
            return [(channel, 1)]

        self.client.pubsub_numsub = delayed_check
        checking = asyncio.ensure_future(self.relay._refresh_tick_subscribers())
        await asyncio.wait_for(entered.wait(), 1)
        self.client.subscribers["ticks"] = 0
        await self.relay._publish("ticks", "zero-receivers")
        resume.set()
        await checking
        self.relay.on_tick(tick(1))
        self.assertEqual(self.relay._tick_subscribers, 0)
        self.assertTrue(self.relay._tick_queue.empty())
        # A later fresh observation must still allow real reconnects.
        self.client.pubsub_numsub = original_check
        await self.connect()
        self.relay.on_tick(tick(2))
        self.assertEqual(self.relay._tick_queue.get_nowait().last_price, 2)
        self.relay._tick_queue.task_done()


class ConfigurationTests(unittest.TestCase):
    def test_invalid_intervals_fail_before_registration_or_worker_start(self):
        for key in ("RELAY_SUBSCRIBER_INTERVAL", "RELAY_STARTUP_TIMEOUT"):
            for interval in (0, -1, float("inf"), float("nan")):
                for cls in (Dispatcher, AsyncDispatcher):
                    with self.subTest(key=key, interval=interval, dispatcher=cls.__name__):
                        app = SimpleNamespace(config={key: interval},
                                          _extensions={})
                        with patch("ctpbee.stream.Thread") as thread:
                            with self.assertRaises(ValueError):
                                cls("relay", app)
                            thread.assert_not_called()
                        self.assertEqual(app._extensions, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
