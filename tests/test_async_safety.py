"""AsyncFeed loop ownership, overload, fairness and lifecycle regressions.

Run directly: python tests/test_async_safety.py
Uses local event loops and threads, without CTP or Redis connections.
"""
import asyncio
import inspect
import os
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from blinker import NamedSignal

from ctpbee.aio import AsyncFeed
from ctpbee.app import CtpBee


class AsyncSafetyTests(unittest.TestCase):
    def test_start_rejects_foreign_loop_before_connecting(self):
        async def scenario():
            other = asyncio.new_event_loop()
            signal = NamedSignal("foreign_loop")
            feed = AsyncFeed(signal, loop=other)
            try:
                with self.assertRaises(RuntimeError):
                    await feed.start()
                self.assertFalse(signal.receivers)
                self.assertIsNone(feed._queue)
            finally:
                await feed.close()
                other.close()
        asyncio.run(scenario())

    def test_partial_start_rolls_back_signal_connections(self):
        class BrokenSignal(NamedSignal):
            def connect(self, *args, **kwargs):
                raise ValueError("connection failed")

        async def scenario():
            first = NamedSignal("first_connected")
            feed = AsyncFeed(first, BrokenSignal("broken"))
            try:
                with self.assertRaises(ValueError):
                    await feed.start()
                self.assertFalse(first.receivers)
                self.assertIsNone(feed._queue)
                self.assertFalse(feed._started)
            finally:
                await feed.close()
        asyncio.run(scenario())

    def test_mailbox_is_bounded_while_loop_is_busy(self):
        async def scenario():
            signal = NamedSignal("bounded_mailbox")
            feed = await AsyncFeed(signal, maxsize=8).start()
            try:
                producer = threading.Thread(target=lambda: [signal.send(i) for i in range(10000)])
                producer.start()
                producer.join(2)
                self.assertFalse(producer.is_alive())
                self.assertLessEqual(len(feed._mailbox), 8)
                self.assertEqual(feed.mailbox_dropped, 9992)
            finally:
                await feed.close()
            out = [event async for event in feed]
            self.assertEqual(out, list(range(9993, 10000)))
            self.assertEqual(len(out) + feed.dropped, feed.received)
        asyncio.run(scenario())

    def test_drain_yields_to_other_loop_callbacks(self):
        async def scenario():
            signal = NamedSignal("fair_drain")
            processed = []

            def replenish(event):
                processed.append(event)
                if event < 4095:
                    signal.send(event + 1)
                return True

            feed = await AsyncFeed(signal, filter=replenish).start()
            heartbeat = asyncio.get_running_loop().create_future()
            try:
                signal.send(0)
                asyncio.get_running_loop().call_soon(
                    lambda: heartbeat.set_result(len(processed)))
                self.assertLess(await heartbeat, 4096)
            finally:
                await feed.close()
        asyncio.run(scenario())

    def test_async_filter_is_rejected(self):
        async def predicate(event):
            return False

        with self.assertRaises(TypeError):
            AsyncFeed(NamedSignal("async_filter"), filter=predicate)

    def test_awaitable_filter_result_is_rejected_and_closed(self):
        async def predicate(event):
            return False

        async def scenario():
            signal = NamedSignal("awaitable_filter")
            coroutines = []

            def wrapped(event):
                result = predicate(event)
                coroutines.append(result)
                return result

            feed = await AsyncFeed(signal, filter=wrapped).start()
            signal.send(1)
            await feed.close()
            out = [event async for event in feed]
            self.assertEqual(out, [])
            self.assertEqual(feed.filter_errors, 1)
            self.assertEqual(inspect.getcoroutinestate(coroutines[0]), inspect.CORO_CLOSED)
        asyncio.run(scenario())

    def test_iteration_rejects_foreign_loop_even_if_data_is_buffered(self):
        async def scenario():
            signal = NamedSignal("foreign_iteration")
            feed = await AsyncFeed(signal).start()
            signal.send(1)
            await asyncio.sleep(0)

            async def foreign_read():
                with self.assertRaises(RuntimeError):
                    await feed.__anext__()

            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, lambda: asyncio.run(foreign_read()))
            finally:
                await feed.close()
        asyncio.run(scenario())

    def test_overlapping_consumers_fail_without_stranding_first(self):
        async def scenario():
            signal = NamedSignal("single_consumer")
            feed = await AsyncFeed(signal).start()
            first = asyncio.ensure_future(feed.__anext__())
            await asyncio.sleep(0)
            try:
                with self.assertRaises(RuntimeError):
                    await asyncio.wait_for(feed.__anext__(), 0.1)
                signal.send(7)
                self.assertEqual(await asyncio.wait_for(first, 1), 7)
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
                await feed.close()
        asyncio.run(scenario())

    def test_cancelled_waiter_does_not_break_next_consumer(self):
        async def scenario():
            signal = NamedSignal("cancel_waiter")
            feed = await AsyncFeed(signal).start()
            waiter = asyncio.ensure_future(feed.__anext__())
            await asyncio.sleep(0)
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            signal.send(9)
            self.assertEqual(await asyncio.wait_for(feed.__anext__(), 1), 9)
            await feed.close()
        asyncio.run(scenario())

    def test_close_from_foreign_loop_waits_for_owner_cleanup(self):
        async def scenario():
            signal = NamedSignal("foreign_close")
            feed = await AsyncFeed(signal).start()
            signal.send(1)
            entered, done = threading.Event(), threading.Event()
            failures = []

            async def foreign_close():
                entered.set()
                await feed.close()

            def worker():
                try:
                    asyncio.run(foreign_close())
                except BaseException as exc:
                    failures.append(exc)
                finally:
                    done.set()

            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                # Holding the owner loop here forces close to wait for it.
                self.assertFalse(done.wait(0.05))
            finally:
                for _ in range(200):
                    if done.is_set():
                        break
                    await asyncio.sleep(0.005)
                thread.join(0.1)
                await feed.close()
            self.assertFalse(thread.is_alive())
            self.assertFalse(failures)
            self.assertTrue(feed._finished)
            self.assertEqual([event async for event in feed], [1])
        asyncio.run(scenario())

    def test_multiple_producers_conserve_events_and_batch_wakes(self):
        async def scenario():
            signal = NamedSignal("multi_producer")
            feed = await AsyncFeed(signal, maxsize=4001).start()
            loop = asyncio.get_running_loop()
            try:
                with patch.object(loop, "call_soon_threadsafe", wraps=loop.call_soon_threadsafe) as wake:
                    threads = [threading.Thread(target=lambda p=p: [signal.send((p, i)) for i in range(1000)])
                               for p in range(4)]
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join(2)
                        self.assertFalse(thread.is_alive())
                    self.assertEqual(wake.call_count, 1)
                await feed.close()
                out = [event async for event in feed]
                self.assertEqual(feed.received, 4000)
                self.assertEqual(feed.dropped, 0)
                self.assertEqual(len(set(out)), 4000)
                for producer in range(4):
                    self.assertEqual([i for p, i in out if p == producer], list(range(1000)))
            finally:
                await feed.close()
        asyncio.run(scenario())

    def test_dead_loop_discards_backlog_and_disconnects(self):
        async def scenario():
            signal = NamedSignal("dead_loop_backlog")
            feed = await AsyncFeed(signal).start()
            owner = feed._loop
            dead = asyncio.new_event_loop()
            dead.close()
            signal.send(1)  # Leave the wake flag set with a pending mailbox.
            feed._loop = dead
            try:
                signal.send(2)
                self.assertTrue(feed._closed)
                self.assertFalse(signal.receivers)
                self.assertFalse(feed._mailbox)
                self.assertEqual(feed.received, feed.dropped)
            finally:
                feed._loop = owner
                await feed.close()
        asyncio.run(scenario())

    def test_repeated_start_and_close_are_idempotent(self):
        async def scenario():
            signal = NamedSignal("idempotent")
            feed = AsyncFeed(signal)
            self.assertIs(await feed.start(), feed)
            self.assertIs(await feed.start(), feed)
            self.assertEqual(len(signal.receivers), 1)
            for i in range(3000):
                signal.send(i)
            await asyncio.gather(feed.close(), feed.close())
            self.assertTrue(feed._finished)
            self.assertFalse(signal.receivers)
            self.assertEqual([event async for event in feed], list(range(3000)))
            with self.assertRaises(StopAsyncIteration):
                await feed.__anext__()
        asyncio.run(scenario())

    def test_cancelling_close_does_not_cancel_cleanup(self):
        async def scenario():
            signal = NamedSignal("cancel_close")
            feed = await AsyncFeed(signal, batch_size=1).start()
            for event in range(100):
                signal.send(event)
            closing = asyncio.ensure_future(feed.close())
            await asyncio.sleep(0)
            closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
            await asyncio.wait_for(feed.close(), 1)
            self.assertTrue(feed._finished)
            self.assertFalse(feed._close_waiter.cancelled())
            self.assertEqual([event async for event in feed], list(range(100)))
        asyncio.run(scenario())

    def test_cancelled_foreign_close_still_finishes_on_owner(self):
        async def scenario():
            signal = NamedSignal("cancel_foreign_close")
            feed = await AsyncFeed(signal, batch_size=1).start()
            for event in range(100):
                signal.send(event)
            done = threading.Event()
            failures = []

            async def cancel_close():
                closing = asyncio.ensure_future(feed.close())
                await asyncio.sleep(0)
                closing.cancel()
                await asyncio.gather(closing, return_exceptions=True)

            def worker():
                try:
                    asyncio.run(cancel_close())
                except BaseException as exc:
                    failures.append(exc)
                finally:
                    done.set()

            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(done.wait(1))
                for _ in range(200):
                    if feed._finished:
                        break
                    await asyncio.sleep(0.005)
                self.assertTrue(feed._finished)
                self.assertFalse(failures)
                self.assertFalse(signal.receivers)
                self.assertEqual([event async for event in feed], list(range(100)))
            finally:
                await feed.close()
                thread.join(1)
        asyncio.run(scenario())

    def test_live_concurrent_producers_consumers_and_overflow_conserve_events(self):
        async def scenario():
            signal = NamedSignal("live_stress")
            feed = await AsyncFeed(signal, maxsize=32, batch_size=7,
                                   filter=lambda event: event[1] % 3 != 0).start()
            out = []

            async def consume():
                async for event in feed:
                    out.append(event)
                    await asyncio.sleep(0)

            consumer = asyncio.ensure_future(consume())
            loop = asyncio.get_running_loop()
            barrier = threading.Barrier(4)

            def produce(producer):
                barrier.wait(timeout=2)
                for i in range(5000):
                    signal.send((producer, i))

            jobs = [loop.run_in_executor(None, produce, producer) for producer in range(4)]
            await asyncio.wait_for(asyncio.gather(*jobs), 5)
            await feed.close()
            await asyncio.wait_for(consumer, 2)
            self.assertEqual(feed.received, 20000)
            self.assertEqual(len(out) + feed.dropped + feed.filtered
                             + feed.filter_errors, feed.received)
            self.assertEqual(feed.delivered + feed.mailbox_dropped + feed.filtered
                             + feed.filter_errors, feed.received)
            self.assertEqual(feed.qsize, 0)
            self.assertFalse(feed._mailbox)
            self.assertEqual(len(out), len(set(out)))
            for producer in range(4):
                values = [i for p, i in out if p == producer]
                self.assertEqual(values, sorted(values))
        asyncio.run(scenario())

    def test_unknown_engine_is_rejected(self):
        with self.assertRaisesRegex(TypeError, "thread 和 async"):
            CtpBee("async_engine_review", "ctpbee", engine_method="invalid")

    def test_discarded_events_are_finalized_outside_metadata_lock(self):
        class TrackingLock:
            def __init__(self):
                self.actual = threading.Lock()
                self.held = False

            def __enter__(self):
                self.actual.acquire()
                self.held = True

            def __exit__(self, *args):
                self.held = False
                self.actual.release()

        async def scenario():
            for mode in ("overflow", "closed-loop", "wake-failure"):
                with self.subTest(mode=mode):
                    signal = NamedSignal("finalize_" + mode)
                    feed = await AsyncFeed(signal, maxsize=2 if mode == "wake-failure" else 1).start()
                    lock = TrackingLock()
                    feed._state_lock = lock
                    finalized = []

                    class Payload:
                        def __del__(self):
                            # A destructor may emit another signal; running it
                            # under the non-reentrant state lock would deadlock.
                            finalized.append(lock.held)

                    signal.send(Payload())
                    owner = feed._loop
                    dead = None
                    if mode == "closed-loop":
                        dead = asyncio.new_event_loop()
                        dead.close()
                        feed._loop = dead
                    try:
                        if mode == "wake-failure":
                            feed._wake_pending = False
                            with patch.object(owner, "call_soon_threadsafe",
                                              side_effect=RuntimeError("closed")):
                                signal.send("replacement")
                        else:
                            signal.send("replacement")
                        self.assertEqual(finalized, [False])
                    finally:
                        feed._loop = owner
                        await feed.close()
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main(verbosity=2)
