# -*- coding: utf-8 -*-
"""Regression suite for 2026-12-17 calendar & full-codebase audit fixes.

Run directly: python tests/test_audit_fixes_20261217.py
No broker, Redis, or external network required.
"""
import copy
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import warnings
from collections import defaultdict
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
warnings.simplefilter("ignore")

from ctpbee import dumps, loads
from ctpbee.app import CtpBee
from ctpbee.async_engine import AsyncEngine
from ctpbee.center import BasicCenterModel, Center, PositionModel
from ctpbee.constant import (
    AccountData,
    BarData,
    CancelRequest,
    ContractData,
    Direction,
    EVENT_ACCOUNT,
    EVENT_BAR,
    EVENT_INIT_FINISHED,
    EVENT_ORDER,
    EVENT_POSITION,
    EVENT_TICK,
    EVENT_TIMER,
    EVENT_TRADE,
    Event,
    Exchange,
    LastData,
    LogData,
    Offset,
    OrderData,
    OrderRequest,
    OrderType,
    PositionData,
    Status,
    SubscribeRequest,
    TickData,
    ToolRegisterType,
    TradeData,
)
from ctpbee.context.proxy import LocalStack
from ctpbee.data_handle.local_position import LocalPositionManager, PositionHolding
from ctpbee.func import Helper, get_current_trade_day
from ctpbee.indicator import Indicator, indicator as ind, read_indicator_from_data
from ctpbee.indicator.back import VectorBackTest
from ctpbee.interface.func import LoginRequired
from ctpbee.interface.local.market import MdApi as LocalMdApi
from ctpbee.interface.local.trading import TdApi as LocalTdApi
from ctpbee.interface.looper.td_api import LooperYou
from ctpbee.level import Action, CtpbeeApi, Tool
from ctpbee.looper.account import Account
from ctpbee.looper.data import Bumblebee
from ctpbee.looper.interface import LocalLooper
from ctpbee.looper.report import render_result
from ctpbee.record import Recorder
from ctpbee.signals import AppSignal, common_signals
from ctpbee.stream import DDDR, Dispatcher


class CalendarAndHelperTests(unittest.TestCase):
    def test_get_current_trade_day_holiday_early_morning_and_horizon(self):
        # Holiday eves have no night session, so the first holiday early morning is closed.
        for dt_val in (
            datetime(2027, 1, 1, 1, 0),
            datetime(2027, 2, 5, 1, 0),
            datetime(2027, 6, 9, 1, 0),
            datetime(2027, 10, 1, 1, 0),
        ):
            self.assertIsNone(get_current_trade_day(dt_val), str(dt_val))
        # Normal Saturday early morning still maps to Monday.
        self.assertEqual(get_current_trade_day(datetime(2027, 1, 9, 1, 0)), "2027-01-11")
        # End of calendar horizon returns None cleanly instead of IndexError.
        self.assertIsNone(get_current_trade_day(datetime(2027, 12, 31, 15, 30)))
        self.assertIsNone(get_current_trade_day(datetime(2028, 1, 1, 1, 0)))

    def test_helper_requests_and_gfex_support(self):
        mr = Helper.generate_market_request("rb2701.SHFE", "SHFE")
        self.assertEqual(mr.symbol, "rb2701")
        self.assertEqual(mr.exchange, "SHFE")

        cr = Helper.generate_cancel_req_by_str("si2701.GFEX", "gfex", "ord1")
        self.assertEqual(cr.symbol, "si2701")
        self.assertEqual(cr.exchange, Exchange.GFEX)
        self.assertEqual(cr.local_symbol, "si2701.GFEX")

    def test_docs_index_html_calendar_horizon_updated(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "docs", "index.html"), encoding="utf-8") as f:
            html = f.read()
        self.assertIn("2027-12-31", html)
        self.assertNotIn("<b>2026-12-31</b>", html)


class CoreRuntimeAndPositionTests(unittest.TestCase):
    def test_recorder_clear_all_timer_frozen_and_tool_dispatch(self):
        app = CtpBee("audit_rec", "ctpbee")
        app.config.from_mapping({"PATTERN": "real", "LOG_OUTPUT": False})
        seen = {"realtime": 0, "routed_timer": 0, "tool_pos": 0, "tool_acc": 0, "tool_bar": 0}

        class Strat(CtpbeeApi):
            def on_tick(self, tick):
                pass

            def on_realtime(self):
                seen["realtime"] += 1

        class MyTool(Tool):
            def on_position(self, position):
                seen["tool_pos"] += 1

            def on_account(self, account):
                seen["tool_acc"] += 1

        s = Strat("s")
        app.add_extension(s)
        t = MyTool("t")
        app.add_tool(t)
        base_tool = Tool("base")
        app.add_tool(base_tool)

        # Frozen extension must not receive timer events.
        app.suspend_extension("s")
        app.recorder.process_timer_event(Event(EVENT_TIMER))
        self.assertEqual(seen["realtime"], 0)
        app.enable_extension("s")
        app.recorder.process_timer_event(Event(EVENT_TIMER))
        self.assertEqual(seen["realtime"], 1)

        # @route(EVENT_TIMER) is honored.
        @s.route(EVENT_TIMER)
        def custom_timer(self_api):
            seen["routed_timer"] += 1

        app.recorder.process_timer_event(Event(EVENT_TIMER))
        self.assertEqual(seen["routed_timer"], 1)

        # Duck-typed tool without on_position / on_account must not crash Recorder.
        app.add_tool(SimpleNamespace(name="duck", on_tick=lambda tk: None))

        # Tool receives position/account and does not crash on bar.
        pos = PositionData(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                           volume=2, yd_volume=1, price=3500, open_price=3500, gateway_name="ctp")
        acc = AccountData(accountid="1", balance=10000, available=8000, gateway_name="ctp")
        bar = BarData(symbol="rb2701", exchange=Exchange.SHFE, datetime=datetime(2027, 1, 4, 9, 1),
                      close_price=3510, gateway_name="ctp")
        app.recorder.process_position_event(Event(EVENT_POSITION, pos))
        app.recorder.process_account_event(Event(EVENT_ACCOUNT, acc))
        app.recorder.process_bar_event(Event(EVENT_BAR, bar))
        self.assertEqual(seen["tool_pos"], 1)
        self.assertEqual(seen["tool_acc"], 1)
        self.assertIn("rb2701.SHFE", app.recorder.position_manager)

        # Action.cancel preserves dotted bare order_id and supports single local_symbol kwarg.
        cancelled = []
        app.trader = SimpleNamespace(cancel_order=lambda req, **kw: cancelled.append(req))
        dotted_order = OrderData(symbol="rb2701", exchange=Exchange.SHFE, order_id="1.2.3",
                                 direction=Direction.LONG, offset=Offset.OPEN, price=3500,
                                 volume=1, status=Status.NOTTRADED, gateway_name="ctp")
        app.recorder.process_order_event(Event(EVENT_ORDER, dotted_order))
        app.action.cancel("1.2.3", dotted_order)
        app.action.cancel("1.2.3")
        app.action.cancel("99", None, local_symbol="rb2701.SHFE")
        self.assertEqual([r.order_id for r in cancelled], ["1.2.3", "1.2.3", "99"])
        self.assertEqual(cancelled[-1].exchange, Exchange.SHFE)
        with self.assertRaises(ValueError):
            app.action.cancel("99", None, exchange=Exchange.SHFE)

        # clear_all must also clear position_manager.
        app.recorder.clear_all()
        self.assertEqual(len(app.recorder.position_manager), 0)
        app.release()

    def test_update_action_class_rebinds_methods(self):
        class CustomAction(Action):
            def buy(self, *args, **kwargs):
                return "custom_buy"

        app = CtpBee("audit_action", "ctpbee")
        app.update_action_class(CustomAction)
        self.assertEqual(app.buy(), "custom_buy")
        app.release()

    def test_not_implemented_errors(self):
        class EmptyApi(CtpbeeApi):
            pass

        with self.assertRaises(NotImplementedError):
            EmptyApi("e").on_tick(None)
        with self.assertRaises(NotImplementedError):
            LoginRequired().connect()
        with self.assertRaises(NotImplementedError):
            VectorBackTest()
        with self.assertRaises(NotImplementedError):
            read_indicator_from_data()
        with self.assertRaises(NotImplementedError):
            Indicator().flush()

    def test_position_holding_shfe_close_frozen_and_stare_pnl_sig(self):
        h = PositionHolding("rb2701.SHFE", SimpleNamespace(size=10))
        h.long_td = 2
        h.long_yd = 2
        h.calculate_position()
        o = OrderData(symbol="rb2701", exchange=Exchange.SHFE, order_id="1",
                      direction=Direction.SHORT, offset=Offset.CLOSE,
                      volume=2, status=Status.NOTTRADED, gateway_name="ctp")
        h.update_order(o)
        self.assertEqual((h.long_td_frozen, h.long_yd_frozen), (0, 2))

        h2 = PositionHolding("rb2701.SHFE", SimpleNamespace(size=10))
        h2.long_pos = 1
        h2.long_price = 3500
        h2.long_open_price = 3500
        t1 = SimpleNamespace(last_price=3600)
        h2.update_tick(t1, 3500)
        self.assertEqual(h2.long_stare_pnl, 1000)
        p = PositionData(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                         volume=1, yd_volume=1, pnl=1000, price=3500, open_price=3400, gateway_name="ctp")
        h2.update_position(p)
        h2.update_tick(t1, 3500)
        self.assertEqual(h2.long_stare_pnl, 2000)

    def test_constant_asdict_serialize_and_center(self):
        acc = AccountData(accountid="u1", balance=100.0, available=90.0, gateway_name="ctp")
        d = acc._asdict()
        self.assertEqual(d["accountid"], "u1")
        self.assertEqual(d["balance"], 100.0)

        req = OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                           type=OrderType.LIMIT, volume=1, price=3500, offset=Offset.OPEN)
        rd = req._asdict()
        self.assertEqual(rd["direction"], Direction.LONG)
        self.assertEqual(rd["symbol"], "rb2701")

        # String exchange accepted on TickData/LastData/ContractData/SubscribeRequest
        t_str = TickData(symbol="rb2701", exchange="SHFE", datetime=datetime(2027, 1, 4, 9, 0), gateway_name="ctp")
        self.assertEqual(t_str.local_symbol, "rb2701.SHFE")
        ld = LastData(symbol="rb2701", exchange="SHFE", pre_open_interest=1, open_interest=1, volume=1, last_price=1, gateway_name="ctp")
        self.assertEqual(ld.local_symbol, "rb2701.SHFE")
        sr = SubscribeRequest(symbol="rb2701", exchange="SHFE")
        self.assertEqual(sr.local_symbol, "rb2701.SHFE")

        # LogData preserves explicit time
        custom_t = datetime(2027, 1, 4, 10, 0)
        log_obj = LogData(msg="hi", time=custom_t, gateway_name="ctp")
        self.assertEqual(log_obj.time, custom_t)

        # BasicCenterModel subclasses do not share __dict__
        class SubModel(BasicCenterModel):
            pass

        s1, s2 = SubModel(), SubModel()
        s1.x = 1
        s2.x = 2
        self.assertEqual(s1.x, 1)
        self.assertIsNot(s1.__dict__, s2.__dict__)

        # PositionModel handles single-sided None & getattr default
        pos = PositionData(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG, volume=2, gateway_name="ctp")
        pm = PositionModel(pos, None)
        self.assertEqual(pm.long_volume, 2)
        self.assertIsNone(getattr(pm, "missing_attr", None))
        self.assertIsNotNone(copy.deepcopy(pm))

        # Center.last_order on empty returns None
        fake_app = SimpleNamespace(recorder=SimpleNamespace(get_all_orders=lambda: []), _extensions={})
        ctr = Center(fake_app)
        self.assertIsNone(ctr.last_order)
        self.assertIsNone(ctr.last_order_id)


class JsondTests(unittest.TestCase):
    def test_jsond_key_value_order_and_immutability(self):
        orig = {"SHFE": 123, "lst": [Exchange.DCE]}
        encoded = dumps(orig)
        self.assertEqual(orig, {"SHFE": 123, "lst": [Exchange.DCE]})
        decoded = loads(encoded)
        self.assertEqual(decoded[Exchange.SHFE], 123)

        enc2 = dumps({Exchange.SHFE: datetime(2027, 1, 4, 9, 0)})
        self.assertIsInstance(enc2, str)
        self.assertIsInstance(dumps({Exchange.SHFE}), str)
        self.assertEqual(loads((1, 2)), (1, 2))
        self.assertEqual(loads(b"abc"), b"abc")

    def test_jsond_roundtrip_preserves_types_and_exchange_enum(self):
        t = TickData(symbol="rb2701", exchange=Exchange.SHFE, datetime=datetime(2027, 1, 4, 9, 0),
                     last_price=3500.0, gateway_name="ctp")
        t2 = loads(dumps(t))
        self.assertIsInstance(t2, TickData)
        self.assertEqual(t2.exchange, Exchange.SHFE)

        # Fresh deserialization of OrderData/AccountData/LogData without prior dumps
        o = OrderData(symbol="rb2701", exchange=Exchange.SHFE, order_id="1",
                      direction=Direction.LONG, offset=Offset.OPEN, price=3500.0,
                      volume=1, status=Status.NOTTRADED, gateway_name="ctp")
        o_json = dumps(o)
        o2 = loads(o_json)
        self.assertIsInstance(o2, OrderData)
        self.assertEqual(o2.gateway_name, "ctp")

        acc = AccountData(accountid="a1", balance=1000.0, available=900.0, gateway_name="ctp")
        acc2 = loads(dumps(acc))
        self.assertIsInstance(acc2, AccountData)
        self.assertEqual(acc2.gateway_name, "ctp")


class ContextAndRelayTests(unittest.TestCase):
    def test_context_star_import_and_local_stack(self):
        ns = {}
        exec("from ctpbee.context import *", ns)
        self.assertIn("current_app", ns)

        st = LocalStack()
        self.assertIsNone(st.pop())
        a1 = SimpleNamespace(name="dup", release=lambda: None)
        a2 = SimpleNamespace(name="dup", release=lambda: None)
        st.push("dup", a1)
        st.push("dup", a2)
        st.del_app("dup")
        self.assertIsNone(st.top)

        a3 = SimpleNamespace(name="x", release=lambda: None)
        st.push("x", a3)
        st.push("x", a3)  # duplicate push must not leave an orphan on pop()
        self.assertIs(st.pop(), a3)
        self.assertIsNone(st.top)
        self.assertIsNone(st.get_app("x"))
        self.assertFalse(st.switch("x"))

    def test_async_engine_request_stop_closed_loop_safe(self):
        eng = object.__new__(AsyncEngine)
        eng.loop = MagicMock()
        eng.loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
        eng._ensure_close = lambda: None
        eng.request_stop()  # must not raise

    def test_dispatcher_bypasses_instrument_independ(self):
        self.assertTrue(getattr(Dispatcher, "_bypass_instrument_filter", False))


class LocalAndLooperInterfaceTests(unittest.TestCase):
    def test_local_interface_does_not_mutate_connect_info_and_closes(self):
        info = {"host": "127.0.0.1", "port": 6379, "index": 3,
                "tick_kernel": "tk", "order_up_kernel": "up", "order_down_kernel": "dn"}
        snapshot = dict(info)

        trade_msg = DDDR(
            obj=TradeData(symbol="rb2701", exchange=Exchange.SHFE, order_id="1",
                          tradeid="t1", direction=Direction.LONG, offset=Offset.OPEN,
                          price=3500.0, volume=1, gateway_name="ctp"),
            index=None,
        ).encode()
        pos_msg = DDDR(
            obj=PositionData(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                             volume=1, yd_volume=0, price=3500.0, gateway_name="ctp"),
            index=None,
        ).encode()
        acc_msg = DDDR(
            obj=AccountData(accountid="u1", balance=10000.0, available=9000.0, gateway_name="ctp"),
            index=None,
        ).encode()
        contract_msg = DDDR(
            obj=ContractData(symbol="rb2701", exchange=Exchange.SHFE, name="rb",
                             size=10, pricetick=1.0, if_last=True, gateway_name="ctp"),
            index=3,
        ).encode()
        td_queue = [
            {"type": "message", "data": trade_msg},
            {"type": "message", "data": pos_msg},
            {"type": "message", "data": acc_msg},
            {"type": "message", "data": contract_msg},
        ]

        class FakePubSub:
            def __init__(self, messages=None):
                self.channels = []
                self.closed = False
                self._messages = list(messages or [])

            def subscribe(self, ch):
                self.channels.append(ch)

            def get_message(self, timeout=0.1):
                if self._messages:
                    return self._messages.pop(0)
                time.sleep(0.01)
                return None

            def close(self):
                self.closed = True

        class FakeRedis:
            def __init__(self, **kw):
                self.kw = kw
                self.pub = FakePubSub(td_queue if kw.get("_is_td") else None)
                self.published = []
                self.closed = False

            def pubsub(self):
                return self.pub

            def publish(self, ch, msg):
                self.published.append((ch, msg))

            def close(self):
                self.closed = True

        import ctpbee.interface.local.market as lm
        import ctpbee.interface.local.trading as lt

        orig_mr, orig_tr = lm.Redis, lt.Redis
        lm.Redis = lambda **kw: FakeRedis(**kw)
        lt.Redis = lambda **kw: FakeRedis(_is_td=True, **kw)
        md = td = None
        try:
            received = []
            sig = AppSignal("local_test")
            for ev_name in ("trade", "position", "account", "contract", "init"):
                getattr(sig, ev_name + "_signal").connect(lambda ev, n=ev_name: received.append((n, ev.data)), weak=False)
            md = LocalMdApi(sig)
            td = LocalTdApi(sig)
            md.connect(info)
            td.connect(info)
            self.assertEqual(info, snapshot)
            self.assertEqual(td.index, 3)
            self.assertEqual(td.order_up_kernel, "up")
            self.assertTrue(md.md_status)
            self.assertTrue(td.td_status)
            deadline = time.monotonic() + 2.0
            while len(received) < 5 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual([k for k, _ in received], ["trade", "position", "account", "contract", "init"])
            self.assertIs(received[-1][1], True)
            md.subscribe("rb2701.SHFE")
            md.subscribe("rb2701.SHFE")
            md.unsubscribe("rb2701.SHFE")
            self.assertEqual(md.subscribe_items, [])
        finally:
            if md is not None:
                md.close()
            if td is not None:
                td.close()
            lm.Redis, lt.Redis = orig_mr, orig_tr
        self.assertFalse(md.md_status)
        self.assertFalse(td.td_status)

    def test_looper_you_query_account_and_position(self):
        events = []
        sig = AppSignal("ly_test")
        sig.account_signal.connect(lambda ev: events.append(ev), weak=False)
        sig.position_signal.connect(lambda ev: events.append(ev), weak=False)
        td = LooperYou(sig, SimpleNamespace())
        td.account.update_params({"initial_capital": 50000.0})
        td.account.position_manager.update_position(
            PositionData(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                         volume=2, yd_volume=1, price=3500, open_price=3500, gateway_name="ctp")
        )
        self.assertEqual(td.query_account(), 1)
        self.assertEqual(td.query_position(), 1)
        acc_events = [e.data for e in events if e.type == EVENT_ACCOUNT]
        pos_events = [e.data for e in events if e.type == EVENT_POSITION]
        self.assertEqual(len(acc_events), 1)
        self.assertIsInstance(acc_events[0], AccountData)
        self.assertEqual(acc_events[0].available, 50000.0)
        self.assertEqual(len(pos_events), 1)
        self.assertIsInstance(pos_events[0], PositionData)

    def test_local_trading_init_complete_and_closed_guards(self):
        import json as _json
        import ctpbee.interface.local.trading as lt

        init_payload = _json.dumps({
            "data": _json.dumps({"type": "init_complete", "count": 0}),
            "index": 7,
        })

        class FakePubSub:
            def __init__(self, msgs):
                self._msgs = list(msgs)
                self.closed = False

            def subscribe(self, ch):
                pass

            def get_message(self, timeout=0.1):
                if self.closed or not self._msgs:
                    time.sleep(0.01)
                    return None
                return self._msgs.pop(0)

            def close(self):
                self.closed = True

        class FakeRedis:
            def __init__(self, **kw):
                self.published = []
                self._pub = FakePubSub([{"type": "message", "data": init_payload}])

            def pubsub(self):
                return self._pub

            def publish(self, ch, payload):
                self.published.append((ch, payload))

            def close(self):
                pass

        orig_tr = lt.Redis
        lt.Redis = lambda **kw: FakeRedis(**kw)
        td = None
        try:
            inits = []
            sig = AppSignal("local_init_zero")
            sig.init_signal.connect(lambda ev: inits.append(ev.data), weak=False)
            td = LocalTdApi(sig)
            td.connect({"host": "127.0.0.1", "index": 7, "order_up_kernel": "up", "order_down_kernel": "down"})
            deadline = time.monotonic() + 2.0
            while not inits and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(inits, [True])
            # Reconnect must close cleanly and not have stale listener clobber td_status.
            td.connect({"host": "127.0.0.1", "index": 7, "order_up_kernel": "up", "order_down_kernel": "down"})
            self.assertTrue(td.td_status)
            td.close()
            self.assertFalse(td.td_status)
            # Post-close calls must not raise AttributeError when self.rd is None.
            td.query_contract()
            td.send_order(OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                                       type=OrderType.LIMIT, volume=1, price=3500.0, offset=Offset.OPEN))
            td.cancel_order(CancelRequest(symbol="rb2701", exchange=Exchange.SHFE, order_id="1_1_1"))
        finally:
            if td is not None:
                td.close()
            lt.Redis = orig_tr

    def test_native_gateway_sync_reject_and_empty_last_position(self):
        try:
            from ctpbee.interface.ctp.td_api import BeeTdApi, symbol_exchange_map, symbol_size_map
        except ImportError:
            self.skipTest("native ctpbee_api DLL unavailable in this environment")

        sig = AppSignal("native_audit_td")
        events = []
        for ev_name in ("order", "error", "position"):
            getattr(sig, ev_name + "_signal").connect(lambda ev, n=ev_name: events.append((n, ev.data)), weak=False)

        td = BeeTdApi.__new__(BeeTdApi)
        td.app_signal = sig
        td.gateway_name = "ctp"
        td.frontid = 1
        td.sessionid = 2
        td.order_ref = 0
        td._order_ref_lock = threading.Lock()
        td.reqid = 0
        td.userid = "u"
        td.brokerid = "b"
        td.positions = {}
        td.open_cost_dict = defaultdict(dict)
        td.position_instrument_mapping = {}
        td.position_required = False
        td.reqOrderInsert = lambda req, reqid: -3

        req = OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                           type=OrderType.LIMIT, volume=1, price=3600.0, offset=Offset.OPEN)
        ret_id = td.send_order(req)
        self.assertEqual(ret_id, "")
        order_statuses = [d.status for k, d in events if k == "order"]
        self.assertEqual(order_statuses, [Status.SUBMITTING, Status.REJECTED])
        self.assertTrue(any(k == "error" and d.get("ErrorID") == -3 for k, d in events))

        # onErrRtnOrderAction must emit EVENT_ERROR.
        td.onErrRtnOrderAction({}, {"ErrorID": 26, "ErrorMsg": "already cancelled"})
        self.assertTrue(any(k == "error" and d.get("ErrorID") == 26 for k, d in events))

        # onRspQryInvestorPosition must flush buffered positions even when last=True has empty data.
        symbol_exchange_map["rb2701"] = Exchange.SHFE
        symbol_size_map["rb2701"] = 10
        td.onRspQryInvestorPosition({
            "InstrumentID": "rb2701", "PosiDirection": "2",
            "YdPosition": 0, "TodayPosition": 2, "Position": 2,
            "PositionProfit": 100.0, "PositionCost": 72000.0,
            "ShortFrozen": 0, "LongFrozen": 0, "OpenCost": 72000.0,
        }, {}, 1, False)
        td.onRspQryInvestorPosition({}, {}, 1, True)
        pos_events = [d for k, d in events if k == "position"]
        self.assertEqual(len(pos_events), 1)
        self.assertEqual(pos_events[0].volume, 2)
        self.assertTrue(td.position_required)
        self.assertEqual(td.positions, {})


class LooperAndReportTests(unittest.TestCase):
    def _make_looper(self, capital=100000.0, deal_pattern="match"):
        sig = AppSignal(f"lp_{id(self)}_{deal_pattern}")
        app = SimpleNamespace(recorder=SimpleNamespace(active_orders={}, position_manager=MagicMock()),
                              logger=MagicMock())
        lo = LocalLooper(sig, app)
        lo.datetime = datetime(2027, 1, 4, 9, 1)
        lo.params["deal_pattern"] = deal_pattern
        lo.account.update_params({
            "initial_capital": capital,
            "size_map": {"rb2701.SHFE": 10},
            "margin_ratio": {"rb2701.SHFE": 0.1},
            "commission_ratio": {"rb2701.SHFE": {"close": 0.0001, "close_today": 0.0001}},
        })
        return lo

    def test_balance_unaffected_by_pending_order_and_turnover_includes_size(self):
        lo = self._make_looper(100000.0)
        req = OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                           type=OrderType.LIMIT, volume=2, price=3600.0, offset=Offset.OPEN)
        self.assertEqual(lo.send_order(req), 1)
        self.assertAlmostEqual(lo.account.balance, 100000.0, places=6)

        lo.data_entity = Bumblebee(local_symbol="rb2701.SHFE", datetime="2027-01-04 09:02:00",
                                   open_price=3600.0, close_price=3600.0, high_price=3600.0,
                                   low_price=3600.0, volume=10)
        lo.price_mapping["rb2701.SHFE"] = 3600.0
        lo.match_deal()
        self.assertAlmostEqual(lo.account.turnover, 2 * 3600.0 * 10, places=4)
        # Filled order releases frozen state and records traded volume.
        h = lo.account.position_manager.get_position("rb2701.SHFE")
        self.assertEqual(len(h.active_orders), 0)
        self.assertEqual(h.long_pos_frozen, 0)

    def test_duplicate_close_rejected_and_reentrant_cancel_safe(self):
        lo = self._make_looper(100000.0)
        lo.send_order(OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                                   type=OrderType.LIMIT, volume=2, price=3600.0, offset=Offset.OPEN))
        lo.data_entity = Bumblebee(local_symbol="rb2701.SHFE", datetime="2027-01-04 09:02:00",
                                   open_price=3600.0, close_price=3600.0, high_price=3600.0,
                                   low_price=3600.0, volume=10)
        lo.price_mapping["rb2701.SHFE"] = 3600.0
        lo.match_deal()

        close_req = OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.SHORT,
                                 type=OrderType.LIMIT, volume=2, price=3600.0, offset=Offset.CLOSETODAY)
        self.assertEqual(lo.send_order(close_req), 1)
        # Second close order for the same already-frozen 2 lots must be rejected.
        self.assertEqual(lo.send_order(close_req), 0)

        # Re-entrant cancel_all inside on_trade must not raise KeyError or drop
        # a second same-bar fill.
        lo2 = self._make_looper(100000.0)
        lo2.send_order(OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                                    type=OrderType.LIMIT, volume=1, price=3600.0, offset=Offset.OPEN))
        lo2.send_order(OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                                    type=OrderType.LIMIT, volume=1, price=3600.0, offset=Offset.OPEN))
        trades_seen = []
        orders_seen = []
        lo2.app_signal.order_signal.connect(lambda ev: orders_seen.append(ev.data.status), weak=False)
        lo2.app_signal.trade_signal.connect(lambda ev: (trades_seen.append(ev.data), lo2.cancel_all()), weak=False)
        lo2.data_entity = Bumblebee(local_symbol="rb2701.SHFE", datetime="2027-01-04 09:02:00",
                                    open_price=3600.0, close_price=3600.0, high_price=3600.0,
                                    low_price=3600.0, volume=10)
        lo2.price_mapping["rb2701.SHFE"] = 3600.0
        lo2.match_deal()
        self.assertEqual(len(trades_seen), 2)
        self.assertNotIn(Status.CANCELLED, orders_seen)
        self.assertEqual(len(lo2.pending), 0)

    def test_simnow_respects_limit_price(self):
        lo = self._make_looper(100000.0, deal_pattern="simnow")
        lo.send_order(OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                                   type=OrderType.LIMIT, volume=1, price=101.0, offset=Offset.OPEN))
        lo.data_entity = Bumblebee(local_symbol="rb2701.SHFE", datetime="2027-01-04 09:02:00",
                                   last_price=100.0, ask_price_1=105.0, bid_price_1=99.0, volume=10)
        lo.price_mapping["rb2701.SHFE"] = 100.0
        lo.match_deal()
        self.assertEqual(len(lo.traded_order_mapping), 0)

    def test_daily_bar_settlement_and_cal_result_day1(self):
        common_signals.bar_signal.receivers.clear()
        app = CtpBee("audit_daily", "ctpbee")
        app.config.from_mapping({
            "PATTERN": "looper",
            "LOG_OUTPUT": False,
            "LOOPER": {
                "initial_capital": 100000.0,
                "size_map": {"rb2701.SHFE": 10},
                "margin_ratio": {"rb2701.SHFE": 0.1},
                "commission_ratio": {"rb2701.SHFE": {"close": 0.0001, "close_today": 0.0001}},
            },
        })
        rows = [
            dict(local_symbol="rb2701.SHFE", datetime="2027-01-04 15:00:00",
                 open_price=3600, close_price=3600, high_price=3610, low_price=3590, volume=100),
            dict(local_symbol="rb2701.SHFE", datetime="2027-01-05 15:00:00",
                 open_price=3610, close_price=3610, high_price=3620, low_price=3600, volume=100),
            dict(local_symbol="rb2701.SHFE", datetime="2027-01-06 15:00:00",
                 open_price=3620, close_price=3620, high_price=3630, low_price=3610, volume=100),
        ]
        app.add_data(rows)
        trader = app.start()
        self.assertGreaterEqual(len(trader.account.daily_life), 2)
        app.release()

        # Day-1 loss reflected in drawdown and annual return; 1-day backtest has no NaN sharpe.
        acc = Account(interface=None)
        acc.update_params({"initial_capital": 100000.0})
        acc.daily_life[date(2027, 1, 4)] = dict(
            date=date(2027, 1, 4), balance=80000.0, margin=0.0, available=80000.0,
            short_balance=80000.0, long_balance=80000.0, commission=0.0,
            net_pnl=-20000.0, count=1, turnover=1000.0,
        )
        res1 = acc.result
        self.assertEqual(res1["max_draw_down / 最大回撤"], -20000.0)
        self.assertEqual(res1["sharpe / 年化夏普率"], "计算出错")
        self.assertEqual(res1["volatility / 波动率"], "0.0%")
        self.assertEqual(res1["return_std / 年化标准差"], "0.0%")

    def test_bumblebee_and_report_fixes(self):
        b = Bumblebee(local_symbol="rb2701.SHFE", datetime=1700000000000,
                      type="1m", last_price=None, close_price=3500.0)
        self.assertEqual(b.type, "bar")
        self.assertIn("close_price", b.keys())
        self.assertEqual(b.get("close_price"), 3500.0)
        self.assertIsNone(b.nonexistent)
        self.assertEqual(b.datetime, datetime.fromtimestamp(1700000000))
        b_plain = Bumblebee(local_symbol="rb2701.SHFE", datetime="2027-01-04 09:01:00", close_price=3500.0)
        b_copy = copy.deepcopy(b_plain)
        self.assertNotIn("last_price", b_copy)
        self.assertNotIn("ask_price_1", b_copy)

        with tempfile.TemporaryDirectory() as tmp:
            fp = os.path.join(tmp, "sub", "out.html")
            tp = os.path.join(tmp, "sub", "out-trade.html")
            sample_trade = TradeData(
                symbol="rb2701", exchange=Exchange.SHFE, order_id="1-1-1",
                tradeid="t1", direction=Direction.LONG, offset=Offset.OPEN,
                price=3600.0, volume=2, time="2027-01-04 09:02:00", gateway_name="looper",
            )
            out = render_result({}, trade_data=[dumps(sample_trade)], strategy=["s"], net_pnl={},
                                account_data={}, position_data={}, cost_time="0s",
                                file_path=fp, trade_file_path=tp)
            self.assertTrue(os.path.exists(out))
            self.assertTrue(os.path.exists(tp))
            with open(tp, "r", encoding="utf8") as f:
                trade_html = f.read()
            self.assertIn('<td data-label="', trade_html)
            self.assertIn('html += "</tr>";', trade_html)
            self.assertIn("rb2701", trade_html)
            self.assertNotIn("</div>\n            </div>\n        </div>\n    </div>", trade_html)

    def test_td_yd_buckets_fee_check_clear_frozen_and_async_settle_order(self):
        # 1. SHFE CLOSETODAY must check td bucket (not total long_available),
        #    and send_order must reject negative volumes.
        lo = self._make_looper(100000.0)
        lo.account.position_manager.update_position(
            PositionData(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
                         volume=2, yd_volume=1, price=3600.0, open_price=3600.0, gateway_name="looper")
        )
        neg_req = OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.SHORT,
                               type=OrderType.LIMIT, volume=-1, price=3600.0, offset=Offset.CLOSETODAY)
        self.assertEqual(lo.send_order(neg_req), 0)
        td_close = OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.SHORT,
                                type=OrderType.LIMIT, volume=1, price=3600.0, offset=Offset.CLOSETODAY)
        self.assertEqual(lo.send_order(td_close), 1)
        # Second CLOSETODAY exceeds remaining long_td (0) even though long_yd=1.
        self.assertEqual(lo.send_order(td_close), 0)
        # CLOSEYESTERDAY for the 1 yd lot is still accepted.
        yd_close = OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.SHORT,
                                type=OrderType.LIMIT, volume=1, price=3600.0, offset=Offset.CLOSEYESTERDAY)
        self.assertEqual(lo.send_order(yd_close), 1)

        # 2. clear_frozen must cancel pending orders on recorder and clear frozen.
        rec_pm = LocalPositionManager(SimpleNamespace())
        rec_orders = {}
        rec_active = {}
        for oid, ord_obj in lo.pending.items():
            rec_orders[ord_obj.local_order_id] = ord_obj
            rec_active[ord_obj.local_order_id] = ord_obj
        lo.app.recorder = SimpleNamespace(active_orders=rec_active, orders=rec_orders, position_manager=rec_pm)
        lo.account.clear_frozen()
        self.assertEqual(len(rec_active), 0)
        self.assertTrue(all(o.status == Status.CANCELLED for o in rec_orders.values()))

        # 3. update_params ignores repeat initial_capital and is_traded checks open fee.
        acc = Account(interface=None)
        acc.update_params({"initial_capital": 10000.0, "size_map": {"rb2701.SHFE": 10},
                           "margin_ratio": {"rb2701.SHFE": 0.1},
                           "commission_ratio": {"rb2701.SHFE": {"close": 0.01, "close_today": 0.01}}})
        acc.update_params({"initial_capital": 999999.0})
        self.assertEqual(acc.initial_capital, 10000.0)
        # Margin = 3600*10*0.1*2 = 7200, open fee ~ 720; capital=7500 fails with fee.
        acc2 = Account(interface=None)
        acc2.update_params({"initial_capital": 7500.0, "size_map": {"rb2701.SHFE": 10},
                            "margin_ratio": {"rb2701.SHFE": 0.1},
                            "commission_ratio": {"rb2701.SHFE": {"close": 0.01, "close_today": 0.01}}})
        big_open = OrderData(symbol="rb2701", exchange=Exchange.SHFE, order_id="o1",
                             direction=Direction.LONG, offset=Offset.OPEN, price=3600.0,
                             volume=2, gateway_name="looper")
        ok, _ = acc2.is_traded(big_open)
        self.assertFalse(ok)

        # 4. Async-mode forced liquidation settle must enqueue _looper_settle AFTER
        #    EVENT_TRADE so recorder.position_manager stays consistent with account.
        queued = []
        rec_pm_async = LocalPositionManager(SimpleNamespace(get_contract=lambda sym: None))
        fake_engine = SimpleNamespace(enqueue=lambda ev: queued.append(ev))
        sig_a = AppSignal("lp_async_settle")
        app_a = SimpleNamespace(
            engine_method="async",
            _async_engine=fake_engine,
            recorder=SimpleNamespace(active_orders={}, orders={}, position_manager=rec_pm_async),
            logger=MagicMock(),
            action=None,
        )
        lo_a = LocalLooper(sig_a, app_a)
        app_a.action = SimpleNamespace(
            cover=lambda price, volume, origin, **kw: lo_a.send_order(
                OrderRequest(symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.SHORT,
                             type=OrderType.LIMIT, volume=volume, price=price, offset=Offset.CLOSETODAY)
            )
        )
        lo_a.account.update_params({
            "initial_capital": 40000.0,
            "size_map": {"rb2701.SHFE": 10},
            "margin_ratio": {"rb2701.SHFE": 0.1},
            "commission_ratio": {"rb2701.SHFE": {"close": 0.0001, "close_today": 0.0001}},
        })
        bar1 = Bumblebee(local_symbol="rb2701.SHFE", datetime="2027-01-04 14:59:00",
                         open_price=3600.0, close_price=3600.0, high_price=3600.0, low_price=3600.0, volume=100)
        lo_a(bar1)
        self.assertEqual(lo_a.send_order(OrderRequest(
            symbol="rb2701", exchange=Exchange.SHFE, direction=Direction.LONG,
            type=OrderType.LIMIT, volume=10, price=3600.0, offset=Offset.OPEN)), 1)
        lo_a.match_deal()
        # Drain day-1 trades into recorder position_manager as AsyncEngine would.
        for ev in queued:
            if ev.type == EVENT_TRADE:
                rec_pm_async.update_trade(ev.data)
        queued.clear()
        # Price drops so available < 0 before day-2 rollover.
        lo_a.price_mapping["rb2701.SHFE"] = 3500.0
        lo_a.account.position_manager.update_bar(
            Bumblebee(local_symbol="rb2701.SHFE", datetime="2027-01-04 15:00:00",
                      open_price=3500.0, close_price=3500.0, high_price=3500.0, low_price=3500.0, volume=100),
            3600.0,
        )
        bar2 = Bumblebee(local_symbol="rb2701.SHFE", datetime="2027-01-05 09:01:00",
                         open_price=3500.0, close_price=3500.0, high_price=3500.0, low_price=3500.0, volume=100)
        lo_a(bar2)
        event_types = [ev.type for ev in queued]
        self.assertIn(EVENT_TRADE, event_types)
        self.assertIn("_looper_settle", event_types)
        self.assertLess(event_types.index(EVENT_TRADE), event_types.index("_looper_settle"))
        # Apply queued events in order (mirroring AsyncRecorder.dispatch).
        for ev in queued:
            if ev.type == EVENT_TRADE:
                rec_pm_async.update_trade(ev.data)
            elif ev.type == "_looper_settle":
                rec_pm_async.covert_to_yesterday_holding(**ev.data)
        rec_h = rec_pm_async.get_position("rb2701.SHFE")
        acc_h = lo_a.account.position_manager.get_position("rb2701.SHFE")
        self.assertEqual(rec_h.long_td, 0)
        self.assertEqual(rec_h.long_yd, acc_h.long_yd)
        self.assertEqual(rec_h.long_pos, acc_h.long_pos)


class IndicatorTests(unittest.TestCase):
    def test_indicator_fixes(self):
        high = np.linspace(105, 155, 50)
        low = np.linspace(95, 145, 50)
        close = np.linspace(100, 150, 50)
        adx_v, pdi, mdi = ind.adx(high, low, close, 14)
        self.assertTrue(np.all(np.isfinite(adx_v)))
        self.assertGreater(adx_v[-1], 0)

        ew2 = ind.ewma(np.array([[1.0, 2.0], [3.0, 4.0]]), period=3)
        self.assertEqual(ew2.shape, (4,))

        sd = ind.std_dev([10.1] * 25, 20)
        self.assertEqual(sd[-1], 0.0)

        self.assertEqual(len(ind.sma([10.0, 20.0], 5)), 2)
        self.assertEqual(len(ind.ma([10.0, 20.0], 5)), 2)
        self.assertEqual(len(ind.wma([10.0, 20.0], 5)), 2)
        self.assertEqual(len(ind.rsi([100, 101, 102], 14)), 3)
        self.assertEqual(ind.rsi([100.0] * 20, 14)[-1], 50.0)
        self.assertEqual(ind.rsi(np.linspace(100, 120, 25), 14)[-1], 100.0)

        k, d = ind.stochastic(close, high, low, 14, 3)
        self.assertTrue(np.isnan(k[0]))
        self.assertTrue(np.isnan(d[14]))
        self.assertTrue(np.isfinite(d[15]))

        # List inputs and empty inputs
        self.assertEqual(len(ind.cci(list(close), list(high), list(low), 20)), 50)
        self.assertEqual(len(ind.mass_index(list(high), list(low))), 50)
        self.assertEqual(len(ind.chaikin_oscillator(list(high), list(low), list(close), [10.0] * 50)), 50)
        self.assertEqual(len(ind.atr([], [], [])), 0)
        self.assertEqual(len(ind.obv([], [])), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
