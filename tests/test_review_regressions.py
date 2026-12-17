"""Regression reproductions for the 2026-11-06 change review.

Local subprocesses isolate signal handlers and terminate a regressed deadlock.
Native CTP calls and Redis are simulated.
"""
import asyncio
import json
import os
import pathlib
import runpy
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ctpbee import CtpBee
from ctpbee.async_dispatcher import AsyncDispatcher
from ctpbee.constant import (CancelRequest, Direction, Event, Exchange, Mode,
                             Offset, OrderRequest, OrderType, Status)
from ctpbee.stream import UDDR

FakeRedis = runpy.run_path(str(ROOT / "tests/test_async_engine.py"),
                          run_name="review_test_helpers")["FakeRedis"]

ASYNC_APPS = r'''
import asyncio, signal
from unittest.mock import Mock
from ctpbee import CtpBee
async def setup():
    apps = []
    for name in ('signal_a', 'signal_b'):
        app = CtpBee(name, 'ctpbee', engine_method='async')
        app.logger = Mock()
        app.config.from_mapping({'LOG_OUTPUT': False, 'REFRESH_INTERVAL': 100, 'TIMER_INTERVAL': 100})
        app.init_interface = lambda: None
        apps.append(app)
    tasks = [asyncio.ensure_future(app.run_async()) for app in apps]
    for _ in range(1000):
        if all(app.active for app in apps):
            return apps, tasks
        await asyncio.sleep(0.001)
    raise AssertionError('apps did not start')
'''


class SignalRegressionTests(unittest.TestCase):
    def child(self, code, timeout=6):
        try:
            result = subprocess.run([sys.executable, "-u", "-c", code], cwd=str(ROOT),
                                    capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=timeout,
                                    env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        except subprocess.TimeoutExpired as exc:
            self.fail("signal regression child hung: " + str(exc.stdout))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_sigint_while_event_wait_holds_lock_does_not_deadlock(self):
        self.child(r'''
import _thread, inspect, sys, threading
from ctpbee import CtpBee
from ctpbee.lifecycle import console_shutdown
app = CtpBee('locked_signal', 'ctpbee')
source, start = inspect.getsourcelines(threading.Event.wait)
target = start + next(i for i, line in enumerate(source) if 'signaled = self._flag' in line)
fired = False
def trace(frame, event, arg):
    global fired
    if (not fired and event == 'line' and frame.f_code is threading.Event.wait.__code__
            and frame.f_locals.get('self') is app._thread_stop and frame.f_lineno == target):
        fired = True
        assert app._thread_stop._cond._lock.locked()
        print('INTERRUPT_UNDER_LOCK', flush=True)
        _thread.interrupt_main()
    return trace
with console_shutdown(app.stop) as shutdown:
    sys.settrace(trace)
    app._thread_stop.wait(0.01)
    sys.settrace(None)
    shutdown.poll()
assert fired and app._stop_requested
app.release()
print('NO_DEADLOCK', flush=True)
''')

    def test_signal_defers_callbacks_and_each_registration_runs_once(self):
        self.child(r'''
import _thread
from ctpbee.lifecycle import console_shutdown
calls = []
for session in range(2):
    with console_shutdown(lambda: calls.append(session)) as shutdown:
        _thread.interrupt_main()
        assert len(calls) == session, calls
        shutdown.poll()
        shutdown.poll()
        assert calls == list(range(session + 1)), calls
''')

    def test_async_runners_restore_original_handlers_after_out_of_order_exit(self):
        self.child(ASYNC_APPS + r'''
async def main():
    original = signal.getsignal(signal.SIGINT)
    apps, tasks = await setup()
    try:
        apps[0].stop()
        await asyncio.wait_for(tasks[0], 1)
        apps[1].stop()
        await asyncio.wait_for(tasks[1], 1)
        assert signal.getsignal(signal.SIGINT) is original, 'stale handler restored'
    finally:
        signal.signal(signal.SIGINT, original)
        await asyncio.gather(*(app.aclose() for app in apps))
asyncio.run(main())
''')

    def test_one_sigint_stops_all_concurrent_async_runners(self):
        self.child(ASYNC_APPS + r'''
import _thread
async def main():
    original = signal.getsignal(signal.SIGINT)
    apps, tasks = await setup()
    try:
        _thread.interrupt_main()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        assert all(not app.active for app in apps)
        assert signal.getsignal(signal.SIGINT) is original
    finally:
        signal.signal(signal.SIGINT, original)
        await asyncio.gather(*(app.aclose() for app in apps))
asyncio.run(main())
''')


class RoutingRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = CtpBee("routing_review", "ctpbee", engine_method="async", work_mode=Mode.DISPATCHER)
        self.app.logger = Mock()
        self.app.config.from_mapping({"LOG_OUTPUT": False, "REFRESH_INTERVAL": 100, "TIMER_INTERVAL": 100})
        self.client = FakeRedis()
        self.gateway = "ctp"
        self.bare_id = "1_2_3"
        case = self

        class Trader:
            def close(self): pass
            def query_account(self): pass

            def send_order(self, req):
                self.order = req._create_order_data(case.bare_id, case.gateway)
                case.app.app_signal.order_signal.send(Event("order", self.order))
                return self.order.local_order_id

            def cancel_order(self, req):
                self.order.__set_hole__("status", Status.CANCELLED)
                case.app.app_signal.order_signal.send(Event("order", self.order))
                return 1

        self.app.init_interface = lambda: setattr(self.app, "trader", Trader())
        with patch("ctpbee.async_dispatcher.AsyncDispatcher",
                   side_effect=lambda name, app: AsyncDispatcher(name, app, client=self.client)):
            await self.app.start()
        self.relay = self.app.async_engine._dispatcher

    async def asyncTearDown(self):
        await self.app.aclose()

    async def send(self, obj, index):
        await self.relay._handle_upstream({"data": UDDR(obj, index=index, parse=False).encode()})
        await self.app.flush_async()

    def request(self):
        return OrderRequest(symbol="ag2612", exchange=Exchange.SHFE, direction=Direction.LONG,
                            offset=Offset.OPEN, type=OrderType.LIMIT, price=5000, volume=1)

    async def test_native_local_ids_route_to_requester_for_all_gateways(self):
        for gateway in ("ctp", "ctp_mini", "ctp_rohon"):
            with self.subTest(gateway=gateway):
                self.gateway = gateway
                self.relay.order_key_map.clear()
                await self.send(self.request(), 7)
                self.assertEqual(json.loads(self.client.published[-1][1])["index"], 7)

    async def test_cancel_updates_same_mapping_as_qualified_send_result(self):
        await self.send(self.request(), 7)
        await self.send(CancelRequest(order_id=self.bare_id, symbol="ag2612", exchange=Exchange.SHFE), 9)
        self.assertEqual([json.loads(payload)["index"] for _, payload in self.client.published], [7, 9])
        self.assertEqual(len(self.relay.order_key_map), 1)

    async def test_dots_inside_bare_order_id_are_preserved(self):
        self.bare_id = "1.2.3"
        await self.send(self.request(), 11)
        self.assertEqual(json.loads(self.client.published[-1][1])["index"], 11)

    async def test_numeric_bare_order_id_routes_consistently(self):
        self.bare_id = 123
        await self.send(self.request(), 13)
        self.assertEqual(json.loads(self.client.published[-1][1])["index"], 13)


if __name__ == "__main__":
    unittest.main(verbosity=2)
