"""Console runner shutdown, including real Windows CTRL_C/CTRL_BREAK events.

Every console event is sent to a dedicated hidden child console. The parent
and Codex console are never attached to that console or signalled.
"""
import os
import pathlib
import queue
import signal
import subprocess
import sys
import threading
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from ctpbee.lifecycle import console_shutdown

ROOT = pathlib.Path(__file__).resolve().parents[1]

CHILD = r'''
import _thread, signal, sys, threading, time
from ctpbee import CtpBee, CtpbeeApi
from ctpbee.constant import Mode

engine, mode = sys.argv[1:]
app = CtpBee('console_test', 'ctpbee', engine_method=engine)
app.config.from_mapping({'LOG_OUTPUT': False, 'MD_FUNC': False, 'TD_FUNC': False,
                         'REFRESH_INTERVAL': 100, 'TIMER_INTERVAL': 100})
native = []

class Trader:
    ready = False
    init_local = False
    closed = False
    def query_account(self): pass
    def close(self): self.closed = True

def initialize():
    print('CONNECTING', flush=True)
    if mode == 'startup': time.sleep(0.3)
    trader = Trader()
    native.append(trader)
    app.trader = trader
    app.active = True
    app._init_interface = True
    print('READY', flush=True)

app.init_interface = initialize
if mode == 'backtest':
    from datetime import datetime
    del app.init_interface
    app.config.from_mapping({'PATTERN': 'looper', 'LOOPER': {'initial_capital': 1000000}})
    count = [0]
    class Strategy(CtpbeeApi):
        def on_bar(self, bar):
            global timer
            count[0] += 1
            if count[0] == 1:
                print('READY', flush=True)
                timer = threading.Timer(0.05, _thread.interrupt_main)
                timer.start()
    app.add_extension(Strategy('backtest'))
    app.add_data(dict(local_symbol='ag2612.SHFE', datetime=datetime(2026, 11, 6, 9),
                      open_price=5000, close_price=5000, high_price=5001, low_price=4999,
                      volume=1) for _ in range(1000000))
if mode == 'relay':
    import ctpbee.stream as stream
    class Pub:
        def __init__(self): self.stopped = threading.Event(); self.channel = None
        def subscribe(self, channel): self.channel = channel
        def get_message(self, timeout=0):
            if self.channel:
                channel, self.channel = self.channel, None
                return {'type': 'subscribe', 'channel': channel, 'data': 1}
            self.stopped.wait(timeout)
        def listen(self):
            self.stopped.wait()
            if False: yield None
        def close(self): self.stopped.set()
    class Redis:
        def __init__(self, **kwargs): self.pub = Pub()
        def pubsub(self): return self.pub
        def ping(self): return True
        def publish(self, *args): return 1
        def pubsub_numsub(self, channel): return [(channel, 0)]
        def close(self): self.pub.close()
    stream.Redis = Redis
    app.work_mode = Mode.DISPATCHER

previous = signal.getsignal(signal.SIGINT)
timer = None
if mode in ('interrupt', 'startup', 'relay'):
    timer = threading.Timer(0.05 if mode == 'startup' else 0.2, _thread.interrupt_main)
elif mode == 'stop':
    timer = threading.Timer(0.2, app.stop)
if timer is not None: timer.start()
app.run()
if timer is not None: timer.join(1)
others = [t for t in threading.enumerate() if t is not threading.main_thread()]
assert (mode == 'backtest' or native) and all(t.closed for t in native)
if mode == 'backtest': assert 0 < count[0] < 1000000
assert app.r is None or not app.r.is_alive()
assert not others, [(t.name, t.daemon) for t in others]
assert not app.active
assert signal.getsignal(signal.SIGINT) == previous
print('CLOSED CLEANLY', flush=True)
'''

CONTROLLER = r'''
import ctypes, sys, time
from ctypes import wintypes
k = ctypes.WinDLL('kernel32', use_last_error=True)
k.FreeConsole()
k.AttachConsole.argtypes = [wintypes.DWORD]
k.AttachConsole.restype = wintypes.BOOL
if not k.AttachConsole(int(sys.argv[1])):
    raise ctypes.WinError(ctypes.get_last_error())
HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
handler = HANDLER(lambda event: True)
k.SetConsoleCtrlHandler.argtypes = [HANDLER, wintypes.BOOL]
k.SetConsoleCtrlHandler.restype = wintypes.BOOL
if not k.SetConsoleCtrlHandler(handler, True):
    raise ctypes.WinError(ctypes.get_last_error())
k.GenerateConsoleCtrlEvent.argtypes = [wintypes.DWORD, wintypes.DWORD]
k.GenerateConsoleCtrlEvent.restype = wintypes.BOOL
if not k.GenerateConsoleCtrlEvent(int(sys.argv[2]), 0):
    raise ctypes.WinError(ctypes.get_last_error())
time.sleep(0.3)
k.FreeConsole()
'''


class ConsoleShutdownTests(unittest.TestCase):
    def launch(self, engine, mode, event=None):
        kwargs = {}
        if event is not None:
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = subprocess.SW_HIDE
            kwargs.update(creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=startup)
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        child = subprocess.Popen([sys.executable, "-u", "-c", CHILD, engine, mode],
                                 cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, encoding="utf-8", **kwargs)
        lines = []
        ready = queue.Queue()

        def read():
            for line in child.stdout:
                lines.append(line)
                if line.strip() == "READY":
                    ready.put(True)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            if event is not None:
                ready.get(timeout=10)
                control = subprocess.run([sys.executable, "-c", CONTROLLER, str(child.pid), str(event)],
                                         capture_output=True, text=True, timeout=5,
                                         creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(control.returncode, 0, control.stdout + control.stderr)
            code = child.wait(timeout=12)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
            reader.join(2)
            child.stdout.close()
        output = "".join(lines)
        self.assertEqual(code, 0, output)
        self.assertIn("CLOSED CLEANLY", output)

    def test_interrupt_main_exits_both_engines(self):
        for engine in ("thread", "async"):
            with self.subTest(engine=engine):
                self.launch(engine, "interrupt")

    def test_interrupt_during_startup_exits_both_engines(self):
        for engine in ("thread", "async"):
            with self.subTest(engine=engine):
                self.launch(engine, "startup")

    def test_programmatic_stop_exits_both_engines(self):
        for engine in ("thread", "async"):
            with self.subTest(engine=engine):
                self.launch(engine, "stop")

    def test_backtest_interrupt_exits_both_engines(self):
        for engine in ("thread", "async"):
            with self.subTest(engine=engine):
                self.launch(engine, "backtest")

    @unittest.skipUnless(os.name == "nt", "requires Windows console API")
    def test_real_windows_ctrl_c_exits_both_engines(self):
        for engine in ("thread", "async"):
            with self.subTest(engine=engine):
                self.launch(engine, "windows", event=0)

    @unittest.skipUnless(os.name == "nt", "requires Windows console API")
    def test_real_windows_ctrl_break_exits_both_engines(self):
        for engine in ("thread", "async"):
            with self.subTest(engine=engine):
                self.launch(engine, "windows", event=1)

    def test_thread_dispatcher_workers_are_joined_on_ctrl_c(self):
        self.launch("thread", "relay")

    def test_signal_handlers_are_restored_after_error(self):
        previous = signal.getsignal(signal.SIGINT)
        with self.assertRaises(ValueError):
            with console_shutdown(lambda: None):
                self.assertIsNot(signal.getsignal(signal.SIGINT), previous)
                raise ValueError("startup failed")
        self.assertIs(signal.getsignal(signal.SIGINT), previous)


if __name__ == "__main__":
    unittest.main(verbosity=2)
