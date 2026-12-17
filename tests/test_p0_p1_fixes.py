"""Regression tests for P0-P1 fixes across CLI, positions, gateways, indicators, and jsond."""
import os
import pathlib
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from ctpbee import cmdline, dumps, loads
from ctpbee.constant import (
    CancelRequest,
    Direction,
    Exchange,
    Offset,
    OrderData,
    OrderRequest,
    OrderType,
    Product,
    Status,
    TickData,
    TradeData,
)
from ctpbee.data_handle.local_position import LocalPositionManager, PositionHolding
from ctpbee.indicator import indicator
from ctpbee.signals import AppSignal


class CliSecurityTests(unittest.TestCase):
    def test_exec_command_does_not_leak_password_or_use_shell(self):
        secret = "s3cr3t;rm -rf /"
        with patch.object(cmdline.subprocess, "run") as mock_run, \
                patch.object(cmdline.click, "echo") as mock_echo:
            cmdline.exec_command(secret, "locale-gen")
            mock_run.assert_called_once_with(
                ["sudo", "-S", "locale-gen"],
                input=f"{secret}\n",
                universal_newlines=True,
                check=True,
            )
            for call in mock_echo.call_args_list:
                self.assertNotIn(secret, str(call))

    def test_append_text_to_locale_uses_stdin_password_and_positional_arg(self):
        secret = "p@ss|word"
        with patch.object(cmdline.subprocess, "run") as mock_run, \
                patch.object(cmdline.click, "echo") as mock_echo:
            cmdline.append_text_to_locale(secret, "en_US.UTF-8 UTF-8")
            args, kwargs = mock_run.call_args
            self.assertEqual(
                args[0],
                ["sudo", "-S", "sh", "-c", 'printf "%s\\n" "$1" >> /etc/locale.gen', "_", "en_US.UTF-8 UTF-8"],
            )
            self.assertEqual(kwargs["input"], f"{secret}\n")
            for call in mock_echo.call_args_list:
                self.assertNotIn(secret, str(call))


class LocalPositionFixesTests(unittest.TestCase):
    def test_shfe_and_ine_close_deducts_yesterday_even_when_today_exists(self):
        for sym, ex in (("rb2605.SHFE", Exchange.SHFE), ("sc2605.INE", Exchange.INE)):
            ph = PositionHolding(sym, contract=SimpleNamespace(size=10))
            ph.short_yd = 3
            ph.short_td = 2
            ph.short_pos = 5
            tr = TradeData(
                symbol=sym.split(".")[0],
                exchange=ex,
                order_id="1",
                tradeid="t1",
                direction=Direction.LONG,
                offset=Offset.CLOSE,
                price=3500.0,
                volume=2,
                gateway_name="ctp",
            )
            ph.update_trade(tr)
            self.assertEqual(ph.short_yd, 1, sym)
            self.assertEqual(ph.short_td, 2, sym)
            self.assertEqual(ph.short_pos, 3, sym)

    def test_update_order_records_first_order_for_new_symbol(self):
        mgr = LocalPositionManager(SimpleNamespace(get_contract=lambda s: SimpleNamespace(size=10)))
        order = OrderData(
            symbol="rb2605",
            exchange=Exchange.SHFE,
            order_id="101",
            direction=Direction.SHORT,
            offset=Offset.CLOSETODAY,
            price=3500.0,
            volume=2,
            status=Status.NOTTRADED,
            gateway_name="ctp",
        )
        mgr.update_order(order)
        holding = mgr["rb2605.SHFE"]
        self.assertIn(order.local_order_id, holding.active_orders)
        self.assertEqual(holding.long_td_frozen, 2)
        self.assertEqual(holding.long_pos_frozen, 2)

    def test_convert_order_request_lock_caps_yd_volume_and_uses_closeyesterday(self):
        for sym, ex in (("rb2605.SHFE", Exchange.SHFE), ("sc2605.INE", Exchange.INE)):
            ph = PositionHolding(sym, contract=SimpleNamespace(size=10))
            ph.short_yd = 3
            ph.short_pos = 3
            req = OrderRequest(
                symbol=sym.split(".")[0],
                exchange=ex,
                direction=Direction.LONG,
                type=OrderType.LIMIT,
                volume=10,
                price=3500.0,
                offset=Offset.OPEN,
            )
            reqs = ph.convert_order_request_lock(req)
            self.assertEqual([(r.offset, r.volume) for r in reqs], [
                (Offset.CLOSEYESTERDAY, 3),
                (Offset.OPEN, 7),
            ])

    def test_convert_order_request_handles_ine(self):
        mgr = LocalPositionManager(
            SimpleNamespace(get_contract=lambda s: SimpleNamespace(size=1000, net_position=False))
        )
        ph = PositionHolding("sc2605.INE", contract=SimpleNamespace(size=1000))
        ph.short_td = 1
        ph.short_yd = 2
        ph.short_pos = 3
        mgr["sc2605.INE"] = ph
        req = OrderRequest(
            symbol="sc2605",
            exchange=Exchange.INE,
            direction=Direction.LONG,
            type=OrderType.LIMIT,
            volume=2,
            price=500.0,
            offset=Offset.CLOSE,
        )
        reqs = mgr.convert_order_request(req, lock=False)
        self.assertEqual([(r.offset, r.volume) for r in reqs], [
            (Offset.CLOSETODAY, 1),
            (Offset.CLOSEYESTERDAY, 1),
        ])

    def test_exchange_ctp_and_all_position_objects_normalize_exchange(self):
        mgr = LocalPositionManager(SimpleNamespace(get_contract=lambda s: SimpleNamespace(size=10)))
        ph = PositionHolding("rb2605.ctp", contract=SimpleNamespace(size=10))
        ph.long_pos = 2
        ph.long_td = 2
        mgr["rb2605.ctp"] = ph
        p1 = ph.get_position_by_direction(Direction.LONG)
        self.assertEqual(p1.exchange, Exchange.CTP)
        objs = mgr.get_all_position_objects()
        self.assertEqual(len(objs), 1)
        self.assertEqual(objs[0].exchange, Exchange.CTP)


class GatewayFixesTests(unittest.TestCase):
    def test_ctp_and_rohon_instrument_fields_not_wrapped_in_tuples(self):
        from ctpbee.interface.ctp import lib as ctp_lib
        from ctpbee.interface.ctp.td_api import BeeTdApi
        from ctpbee.interface.ctp_rohon import lib as rh_lib
        from ctpbee.interface.ctp_rohon.td_api import RHTdApi

        for cls, lib in ((BeeTdApi, ctp_lib), (RHTdApi, rh_lib)):
            sig = AppSignal("t_" + cls.__name__)
            api = cls(sig)
            # RHTdApi must have LoginRequired initialized
            self.assertFalse(api.connect_required)
            self.assertFalse(api.login_required)
            self.assertFalse(api._api_created)

            received = []
            api.on_event = lambda type, data: received.append((type, data))
            raw = {
                "InstrumentID": "ag2606C5000",
                "ExchangeID": "SHFE",
                "InstrumentName": "ag option",
                "ProductClass": lib.THOST_FTDC_PC_Options,
                "MaxMarketOrderVolume": 100,
                "MinMarketOrderVolume": 1,
                "MaxLimitOrderVolume": 100,
                "MinLimitOrderVolume": 1,
                "VolumeMultiple": 15,
                "PriceTick": 1.0,
                "DeliveryMonth": 6,
                "DeliveryYear": 2026,
                "LongMarginRatio": 0.1,
                "ShortMarginRatio": 0.1,
                "CombinationType": "0",
                "EndDelivDate": "20260615",
                "StartDelivDate": "20260601",
                "OpenDate": "20250601",
                "IsTrading": 0,
                "CreateDate": "20250520",
                "UnderlyingInstrID": "ag2606",
                "OptionsType": lib.THOST_FTDC_CP_CallOptions,
                "StrikePrice": 5000.0,
                "ExpireDate": "20260525",
            }
            api.onRspQryInstrument(raw, {}, 1, False)
            contract = received[0][1]
            self.assertIsInstance(contract.end_delivery_date, datetime)
            self.assertIsInstance(contract.start_delivery_date, datetime)
            self.assertIsInstance(contract.open_date, datetime)
            self.assertIs(contract.is_trading, False)
            self.assertEqual(contract.option_underlying, "ag2606")
            self.assertEqual(contract.option_strike, 5000.0)
            self.assertIsInstance(contract.option_expiry, datetime)

    def test_ctp_mini_open_cost_dict_and_lifecycle_flags_and_unsubscribe(self):
        from ctpbee.interface.ctp_mini import lib as mini_lib
        from ctpbee.interface.ctp_mini.md_api import MMdApi
        from ctpbee.interface.ctp_mini.td_api import MTdApi

        sig = AppSignal("t_mini")
        td = MTdApi(sig)
        self.assertIsInstance(td.open_cost_dict, dict)
        td.on_event = lambda type, data: None
        td.login = Mock()
        td.onFrontConnected()
        self.assertTrue(td.connect_required)
        td.login_required = True
        td.onFrontDisconnected(0)
        self.assertFalse(td.connect_required)
        self.assertFalse(td.login_required)

        mini_lib.symbol_exchange_map["rb2605"] = Exchange.SHFE
        mini_lib.symbol_size_map["rb2605"] = 10
        pos_data = {
            "InstrumentID": "rb2605",
            "PosiDirection": mini_lib.THOST_FTDC_PD_Long,
            "YdPosition": 1,
            "TodayPosition": 0,
            "Position": 1,
            "PositionProfit": 100.0,
            "PositionCost": 35000.0,
            "ShortFrozen": 0,
            "LongFrozen": 0,
            "OpenCost": 35000.0,
        }
        td.onRspQryInvestorPosition(pos_data, {}, 1, True)
        self.assertTrue(td.position_required)

        # Out-of-order trade should not raise KeyError
        trade_events = []
        td.on_event = lambda type, data: trade_events.append((type, data))
        td.onRtnTrade({
            "InstrumentID": "rb2605",
            "OrderSysID": "unknown_sysid",
            "TradeDate": "20260105",
            "TradeTime": "09:01:02",
            "TradeID": "T1",
            "Direction": mini_lib.THOST_FTDC_D_Buy,
            "OffsetFlag": mini_lib.THOST_FTDC_OF_Open,
            "Price": 3500.0,
            "Volume": 1,
        })
        self.assertEqual(trade_events[0][1].time, "09:01:02")
        self.assertEqual(trade_events[0][1].order_id, "")

        # String exchange in cancel_order should not crash
        td.reqOrderAction = Mock()
        td.cancel_order(CancelRequest(order_id="1_2_3", symbol="rb2605", exchange="SHFE"))
        self.assertEqual(td.reqOrderAction.call_args[0][0]["ExchangeID"], "SHFE")

        # MMdApi unsubscribe and trading_day
        md = MMdApi(sig)
        md.unSubscribeMarketData = Mock(return_value=0)
        md.login_status = True
        md.subscribed.add("rb2605")
        self.assertEqual(md.unsubscribe("rb2605"), 0)
        self.assertNotIn("rb2605", md.subscribed)

        ticks = []
        md.on_event = lambda type, data: ticks.append(data)
        md.onRtnDepthMarketData({
            "InstrumentID": "rb2605",
            "ActionDay": "20260105",
            "TradingDay": "20260106",
            "UpdateTime": "21:00:01",
            "UpdateMillisec": 500,
            "Volume": 10,
            "LastPrice": 3500.0,
            "UpperLimitPrice": 3800.0,
            "LowerLimitPrice": 3200.0,
            "OpenInterest": 100,
            "OpenPrice": 3500.0,
            "HighestPrice": 3510.0,
            "LowestPrice": 3490.0,
            "PreClosePrice": 3495.0,
            "Turnover": 100000.0,
            "AveragePrice": 3500.0,
            "PreSettlementPrice": 3495.0,
            "SettlementPrice": 0.0,
            "PreOpenInterest": 90,
        })
        self.assertEqual(ticks[0].trading_day, "20260106")

    def test_ctp_connect_uses_os_path_join(self):
        from ctpbee.interface.ctp import md_api, td_api

        sig = AppSignal("t_path")
        m = md_api.BeeMdApi(sig)
        m.createFtdcMdApi = Mock()
        m.registerFront = Mock()
        m.init = Mock()
        with patch.object(md_api, "get_folder_path", return_value=pathlib.Path("/tmp/ctp/u1")):
            m.connect({"userid": "u1", "password": "p", "brokerid": "b", "md_address": "tcp://1:1"})
        expected = os.path.join(str(pathlib.Path("/tmp/ctp/u1")), "Md")
        m.createFtdcMdApi.assert_called_once_with(expected)

        t = td_api.BeeTdApi(sig)
        t.login = Mock()
        t.on_event = lambda type, data: None
        t.onFrontConnected()
        self.assertTrue(t.connect_required)


class IndicatorFixesTests(unittest.TestCase):
    def test_ewma_alpha_direction_period1_and_exact_row_multiple(self):
        arr = np.array([100.0] * 20 + [200.0])
        e5 = indicator.ewma(arr, 5)
        e50 = indicator.ewma(arr, 50)
        # Shorter period reacts faster than longer period
        self.assertGreater(e5[-1], e50[-1])
        # Exact reference check: alpha = 2/(1+5) = 1/3 -> 100 + 1/3 * 100 = 133.333...
        self.assertAlmostEqual(e5[-1], 100.0 + (2.0 / 6.0) * 100.0, places=6)
        # period=1 returns input unchanged
        np.testing.assert_allclose(indicator.ewma(arr, 1), arr)
        # trailing_n == 0 chunked path matches unchunked
        long_arr = np.linspace(1.0, 50.0, 20)
        np.testing.assert_allclose(
            indicator.ewma(long_arr, 5, row_size=10),
            indicator.ewma(long_arr, 5, row_size=100),
            rtol=1e-6,
        )

    def test_macd_positive_on_uptrend(self):
        up = np.linspace(100.0, 200.0, 60)
        macd_line, sig_line, hist = indicator.macd(up, 12, 26, 9)
        self.assertGreater(macd_line[-1], 0.0)

    def test_ewma_vectorized_2d_negative_axis(self):
        mat = np.arange(12.0).reshape(3, 4)
        np.testing.assert_allclose(
            indicator.ewma_vectorized_2d(mat, 0.5, axis=-2),
            indicator.ewma_vectorized_2d(mat, 0.5, axis=0),
        )
        np.testing.assert_allclose(
            indicator.ewma_vectorized_2d(mat, 0.5, axis=-1),
            indicator.ewma_vectorized_2d(mat, 0.5, axis=1),
        )

    def test_rolling_windows_include_current_bar(self):
        c = np.array([10.0] * 10 + [20.0])
        h = np.array([11.0] * 10 + [21.0])
        l = np.array([9.0] * 10 + [19.0])
        k, d, j = indicator.kdj(c, h, l, n=5)
        self.assertTrue(np.all((k >= 0.0) & (k <= 100.0)))
        sk, sd = indicator.stochastic(c, h, l, k_period=5, d_period=3)
        valid_sk = sk[~np.isnan(sk)]
        self.assertTrue(len(valid_sk) > 0 and np.all((valid_sk >= 0.0) & (valid_sk <= 100.0)))
        wr = indicator.williams_r(c, h, l, period=5)
        valid_wr = wr[~np.isnan(wr)]
        self.assertTrue(np.all((valid_wr >= -100.0) & (valid_wr <= 0.0)))
        cci_vals = indicator.cci(c, h, l, period=5)
        self.assertFalse(np.isnan(cci_vals[4]))
        self.assertGreater(cci_vals[-1], 0.0)
        pvi, mvi = indicator.vortex_indicator(h, l, c, period=5)
        self.assertFalse(np.isnan(pvi[5]))

    def test_rvi_returns_arrays_and_handles_short_input(self):
        n = 30
        c = np.linspace(100.0, 130.0, n)
        h = c + 2.0
        l = c - 1.0
        r, s = indicator.rvi(c, h, l, period=10)
        self.assertEqual(len(r), n)
        self.assertEqual(len(s), n)
        self.assertFalse(np.isnan(r[-1]))
        self.assertFalse(np.isnan(s[-1]))
        # Short input returns NaN arrays instead of raising
        r_short, s_short = indicator.rvi(c[:5], h[:5], l[:5], period=10)
        self.assertTrue(np.all(np.isnan(r_short)))
        self.assertTrue(np.all(np.isnan(s_short)))


class JsondFixesTests(unittest.TestCase):
    def test_empty_strings_and_microseconds_roundtrip(self):
        dt = datetime(2026, 1, 5, 9, 0, 1, 200000)
        tick = TickData(
            symbol="rb2605",
            exchange=Exchange.SHFE,
            datetime=dt,
            name="",
            trading_day="",
            last_price=3500.0,
            gateway_name="ctp",
        )
        restored = loads(dumps(tick))
        self.assertIsInstance(restored, TickData)
        self.assertEqual(restored.name, "")
        self.assertEqual(restored.trading_day, "")
        self.assertEqual(restored.datetime, dt)
        self.assertEqual(restored.local_symbol, "rb2605.SHFE")

    def test_order_offset_none_preserved_while_time_stays_str(self):
        order = OrderData(
            symbol="rb2605",
            exchange=Exchange.SHFE,
            order_id="1_2_3",
            direction=Direction.LONG,
            offset=Offset.NONE,
            price=3500.0,
            volume=1,
            time="",
            gateway_name="ctp",
        )
        restored = loads(dumps(order))
        self.assertIsInstance(restored, OrderData)
        self.assertEqual(restored.exchange, Exchange.SHFE)
        self.assertEqual(restored.offset, Offset.NONE)
        self.assertEqual(restored.time, "")

    def test_plain_dict_empty_string_not_corrupted(self):
        restored = loads(dumps({"k": "", "n": 1}))
        self.assertEqual(restored, {"k": "", "n": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
