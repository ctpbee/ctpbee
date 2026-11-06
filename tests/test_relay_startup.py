"""Redis readiness must precede native market/trading startup.

All clients and account interfaces are simulated. Run directly:
python tests/test_relay_startup.py
"""
import asyncio
import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctpbee import CtpBee
from ctpbee.async_dispatcher import AsyncDispatcher
from ctpbee.constant import Mode
from ctpbee.signals import common_signals
from ctpbee.stream import RedisStartupError


class Pub:
    def __init__(self, owner):
        self.owner = owner
        self.channel = None
        self.pending = False
        self.closed = False
        self.stopped = threading.Event()

    def subscribe(self, channel):
        self.owner.trace.append("subscribe")
        if self.owner.fail == "subscribe":
            raise PermissionError("SUBSCRIBE denied")
        self.channel = channel
        self.pending = self.owner.fail != "ack"

    def get_message(self, timeout=0):
        if self.pending:
            self.pending = False
            self.owner.trace.append("ack")
            return {"type": "subscribe", "channel": self.channel, "data": 1}
        self.stopped.wait(timeout)

    def close(self):
        self.closed = True
        self.stopped.set()


class Client:
    def __init__(self, fail=None):
        self.fail = fail
        self.trace = []
        self.pub = Pub(self)
        self.closed = False
        self.subscriptions = 0

    def ping(self):
        self.trace.append("ping")
        if self.fail == "ping":
            raise ConnectionError("connection refused")
        return True

    def pubsub_numsub(self, channel):
        self.trace.append("numsub")
        if self.fail == "numsub":
            raise PermissionError("PUBSUB NUMSUB denied")
        return [(channel, 0)]

    def pubsub(self):
        self.subscriptions += 1
        return self.pub

    def publish(self, channel, payload):
        return 0

    def close(self):
        self.closed = True
        self.pub.close()


class AsyncPub:
    def __init__(self, owner):
        self.owner = owner
        self.queue = asyncio.Queue()
        self.closed = False

    async def subscribe(self, channel):
        self.owner.trace.append("subscribe")
        if self.owner.fail == "subscribe":
            raise PermissionError("SUBSCRIBE denied")
        if self.owner.fail != "ack":
            self.queue.put_nowait({"type": "subscribe", "channel": channel, "data": 1})

    async def get_message(self, timeout=0):
        try:
            message = await asyncio.wait_for(self.queue.get(), timeout)
        except asyncio.TimeoutError:
            return None
        if message["type"] == "subscribe":
            self.owner.trace.append("ack")
        return message

    async def aclose(self):
        self.closed = True


class AsyncClient(Client):
    def __init__(self, fail=None):
        super().__init__(fail)
        self.pub = AsyncPub(self)

    async def ping(self):
        await asyncio.sleep(0)
        return super().ping()

    async def pubsub_numsub(self, channel):
        await asyncio.sleep(0)
        return super().pubsub_numsub(channel)

    async def publish(self, channel, payload):
        return 0

    async def aclose(self):
        self.closed = True
        await self.pub.aclose()


def make_app(engine, client, mode=Mode.DISPATCHER):
    app = CtpBee("preflight_" + engine, "ctpbee", engine_method=engine, work_mode=mode)
    app.logger = Mock()
    app.config.from_mapping({"LOG_OUTPUT": False, "MD_FUNC": False, "TD_FUNC": False,
                             "REFRESH_INTERVAL": 100, "TIMER_INTERVAL": 100,
                             "RELAY_STARTUP_TIMEOUT": 0.05})

    def native():
        client.trace.append("native")
        app._init_interface = True

    app.init_interface = Mock(side_effect=native)
    return app


class ThreadStartupTests(unittest.TestCase):
    def failure(self, stage):
        for runner in ("start", "run"):
            with self.subTest(runner=runner):
                client = Client(stage)
                app = make_app("thread", client)
                try:
                    with patch("ctpbee.stream.Redis", return_value=client), patch("ctpbee.stream.Thread") as worker:
                        with self.assertRaisesRegex(RedisStartupError, r"127\.0\.0\.1:6379"):
                            getattr(app, runner)()
                        worker.assert_not_called()
                    app.init_interface.assert_not_called()
                    self.assertNotIn("ctpbee_dispatcher", app._extensions)
                    self.assertTrue(client.closed)
                    self.assertIsNone(app.r)
                    self.assertFalse(app.active)
                finally:
                    app.release()

    def test_connection_failure_prevents_native_start(self):
        self.failure("ping")

    def test_subscriber_query_failure_prevents_native_start(self):
        self.failure("numsub")

    def test_order_channel_permission_failure_prevents_native_start(self):
        self.failure("subscribe")

    def test_unacknowledged_subscription_prevents_native_start(self):
        self.failure("ack")

    def test_native_start_follows_subscription_ack_and_reuses_connection(self):
        client = Client()
        app = make_app("thread", client)
        try:
            with patch("ctpbee.stream.Redis", return_value=client) as redis:
                app.start()
            self.assertLess(client.trace.index("ping"), client.trace.index("native"))
            self.assertLess(client.trace.index("ack"), client.trace.index("native"))
            self.assertEqual(client.subscriptions, 1)
            self.assertEqual(redis.call_args.kwargs["socket_connect_timeout"], 0.05)
            self.assertEqual(redis.call_args.kwargs["socket_timeout"], 0.05)
            app.init_interface.assert_called_once()
        finally:
            app.release()
        dispatcher = app._extensions["ctpbee_dispatcher"]
        self.assertFalse(dispatcher._listen_thread.is_alive())
        self.assertFalse(dispatcher._tick_thread.is_alive())
        self.assertTrue(client.pub.closed)
        self.assertTrue(client.closed)

    def test_api_mode_does_not_require_redis(self):
        client = Client()
        app = make_app("thread", client, Mode.API)
        try:
            with patch("ctpbee.stream.Redis") as redis:
                app.start()
                redis.assert_not_called()
            self.assertEqual(client.trace, ["native"])
        finally:
            app.release()

    def test_console_stop_after_preflight_prevents_native_start(self):
        client = Client()
        app = make_app("thread", client)
        app._console_registration = SimpleNamespace(poll=app.stop)
        try:
            with patch("ctpbee.stream.Redis", return_value=client):
                app.start()
            app.init_interface.assert_not_called()
            self.assertEqual(client.trace[:4], ["ping", "numsub", "subscribe", "ack"])
        finally:
            app.release()


class AsyncStartupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.apps = []

    async def asyncTearDown(self):
        for app in self.apps:
            await app.aclose()
        for name in common_signals.event:
            getattr(common_signals, name + "_signal").receivers.clear()

    def setup_app(self, client, mode=Mode.DISPATCHER):
        app = make_app("async", client, mode)
        self.apps.append(app)
        return app

    def inject(self, client):
        return patch("ctpbee.async_dispatcher.AsyncDispatcher",
                     side_effect=lambda name, app: AsyncDispatcher(name, app, client=client))

    async def failure(self, stage):
        for runner in ("start", "run_async"):
            with self.subTest(runner=runner):
                client = AsyncClient(stage)
                app = self.setup_app(client)
                with self.inject(client):
                    with self.assertRaisesRegex(RedisStartupError, r"127\.0\.0\.1:6379"):
                        await getattr(app, runner)()
                app.init_interface.assert_not_called()
                self.assertNotIn("ctpbee_dispatcher", app._extensions)
                self.assertTrue(client.closed)
                self.assertTrue(client.pub.closed)
                self.assertFalse(app.active)
                self.assertTrue(app.async_engine._consumer.done())
                self.assertFalse(app.async_engine._signals)

    async def test_connection_failure_prevents_native_start(self):
        await self.failure("ping")

    async def test_subscriber_query_failure_prevents_native_start(self):
        await self.failure("numsub")

    async def test_order_channel_permission_failure_prevents_native_start(self):
        await self.failure("subscribe")

    async def test_unacknowledged_subscription_prevents_native_start(self):
        await self.failure("ack")

    async def test_native_start_follows_subscription_ack_and_reuses_connection(self):
        client = AsyncClient()
        app = self.setup_app(client)
        with self.inject(client):
            await app.start()
        self.assertLess(client.trace.index("ping"), client.trace.index("native"))
        self.assertLess(client.trace.index("ack"), client.trace.index("native"))
        self.assertEqual(client.subscriptions, 1)
        app.init_interface.assert_called_once()
        dispatcher = app.async_engine._dispatcher
        await app.aclose()
        self.assertTrue(client.closed)
        self.assertTrue(client.pub.closed)
        self.assertTrue(all(task.done() for task in dispatcher._tasks))

    async def test_cancelled_preflight_closes_subscription_without_native_start(self):
        client = AsyncClient("ack")
        app = self.setup_app(client)
        app.config["RELAY_STARTUP_TIMEOUT"] = 5
        with self.inject(client):
            task = asyncio.ensure_future(app.start())
            while "subscribe" not in client.trace:
                await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        app.init_interface.assert_not_called()
        self.assertTrue(client.closed)
        self.assertTrue(client.pub.closed)

    async def test_api_mode_does_not_require_redis(self):
        client = AsyncClient()
        app = self.setup_app(client, Mode.API)
        with patch("ctpbee.async_dispatcher.AsyncDispatcher") as dispatcher:
            await app.start()
            dispatcher.assert_not_called()
        self.assertEqual(client.trace, ["native"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
