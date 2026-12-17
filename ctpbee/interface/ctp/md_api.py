import ctpbee.signals
from blinker import NamedSignal
from ctpbee.constant import *
from ctpbee.helpers import build_tick_datetime
from ctpbee.interface.func import *

from .lib import *

# 性能(2026-10-10): tick 是每行情一次的热路径, 旧 on_event 在每个 tick 上
# f-string + 两层属性查找解析信号对象; 该对象是模块级单例、进程内不变,
# 预先绑定。connect/disconnect 语义不受影响(绑定的是同一个信号对象)。
_TICK_SIGNAL = ctpbee.signals.common_signals.tick_signal


class BeeMdApi(MdApi):
    """"""

    def __init__(self, app_signal):
        """Constructor"""
        super(BeeMdApi, self).__init__()

        self.gateway_name = "ctp"

        self.reqid = 0
        self.app_signal = app_signal
        self._api_created = False
        self.connect_status = False
        self.login_status = False
        self.subscribed = set()

        self.userid = ""
        self.password = ""
        self.brokerid = 0

    @property
    def md_status(self):
        return self.login_status

    def on_event(self, type, data):
        if type == EVENT_TICK:
            _TICK_SIGNAL.send(Event(type=type, data=data))
        else:
            event = Event(type=type, data=data)
            signal: NamedSignal = getattr(self.app_signal, f"{type}_signal")
            signal.send(event)

    def onFrontConnected(self):
        """
        Callback when front server is connected.
        """
        self.connect_status = True
        self.on_event(type=EVENT_LOG, data="行情服务器连接成功")
        self.login()

    def onFrontDisconnected(self, reason: int):
        """
        Callback when front server is disconnected.
        """
        self.connect_status = False
        self.login_status = False
        self.on_event(type=EVENT_LOG, data=f"行情连接断开，原因{reason}")

    def onRspUserLogin(self, data: dict, error: dict, reqid: int, last: bool):
        """
        Callback when user is logged in.
        """
        if not error or not error.get("ErrorID"):
            self.login_status = True
            self.on_event(type=EVENT_LOG, data="行情服务器登录成功")

            for symbol in list(self.subscribed):
                self.subscribeMarketData(symbol)
        else:
            error["detail"] = "行情登录失败"
            self.on_event(type=EVENT_ERROR, data=error)

    def onRspError(self, error: dict, reqid: int, last: bool):
        """
        Callback when error occured.
        """
        err = dict(error) if error else {}
        err['detail'] = "行情接口报错"
        self.on_event(type=EVENT_ERROR, data=err)

    def onRspSubMarketData(self, data: dict, error: dict, reqid: int, last: bool):
        """"""
        if not error or not error.get("ErrorID"):
            return
        err = dict(error)
        err['detail'] = "行情订阅失败"
        self.on_event(type=EVENT_ERROR, data=err)

    def onRtnDepthMarketData(self, data: dict):
        """
        Callback of tick data update.
        """
        symbol = data["InstrumentID"]
        exchange = symbol_exchange_map.get(symbol, None)
        if not exchange:
            exchange = Exchange.CTP
        # 针对大商所进行处理 see https://github.com/ctpbee/ctpbee/issues/165
        if exchange == Exchange.DCE:
            # ActionDay 为交易日而非自然日, 用本机今天拼时间戳
            datetimed = build_tick_datetime(
                None, data["UpdateTime"], data["UpdateMillisec"], use_today=True)
        else:
            # 正常情况下tick的处理(毫秒按历史行为量化到 100ms)
            datetimed = build_tick_datetime(
                data["ActionDay"], data["UpdateTime"], data["UpdateMillisec"])

        tick = TickData(
            symbol=symbol,
            exchange=exchange,
            datetime=datetimed,
            name=symbol_name_map.get(symbol, "None"),
            # 交易所口径的交易日(夜盘属次一交易日): K线按交易日聚合的
            # 工具(如 ctpbee_kline)以此为准, 缺失时才退回本地推断。
            trading_day=str(data.get("TradingDay", "") or ""),
            volume=data["Volume"],
            last_price=data["LastPrice"],
            limit_up=data["UpperLimitPrice"],
            limit_down=data["LowerLimitPrice"],
            open_interest=data['OpenInterest'],
            open_price=data["OpenPrice"],
            high_price=data["HighestPrice"],
            low_price=data["LowestPrice"],
            pre_close=data["PreClosePrice"],
            turnover=data['Turnover'],
            bid_price_1=data.get("BidPrice1", 0),
            bid_price_2=data.get("BidPrice2", 0),
            bid_price_3=data.get("BidPrice3", 0),
            bid_price_4=data.get("BidPrice4", 0),
            bid_price_5=data.get("BidPrice5", 0),
            ask_price_1=data.get("AskPrice1", 0),
            ask_price_2=data.get("AskPrice2", 0),
            ask_price_3=data.get("AskPrice3", 0),
            ask_price_4=data.get("AskPrice4", 0),
            ask_price_5=data.get("AskPrice5", 0),
            bid_volume_1=data.get("BidVolume1", 0),
            bid_volume_2=data.get("BidVolume2", 0),
            bid_volume_3=data.get("BidVolume3", 0),
            bid_volume_4=data.get("BidVolume4", 0),
            bid_volume_5=data.get("BidVolume5", 0),
            ask_volume_1=data.get("AskVolume1", 0),
            ask_volume_2=data.get("AskVolume2", 0),
            ask_volume_3=data.get("AskVolume3", 0),
            ask_volume_4=data.get("AskVolume4", 0),
            ask_volume_5=data.get("AskVolume5", 0),
            average_price=data['AveragePrice'],
            pre_settlement_price=data['PreSettlementPrice'],
            settlement_price=data['SettlementPrice'],
            pre_open_interest=data['PreOpenInterest'],
            gateway_name=self.gateway_name
        )
        self.on_event(type=EVENT_TICK, data=tick)

    def connect(self, info: dict):
        """
        Start connection to server.
        """
        self.userid = info['userid']
        self.password = info['password']
        self.brokerid = info['brokerid']

        # If not created, then create and start connection first.
        if not self._api_created:
            path = get_folder_path(self.gateway_name.lower() + f"/{self.userid}")
            self.createFtdcMdApi(os.path.join(str(path), "Md"))
            self._api_created = True
            self.registerFront(info['md_address'])
            self.init()
        # If already connected, then login immediately.
        elif self.connect_status and not self.login_status:
            self.login()

    def login(self):
        """
        Login onto server.
        """
        req = {
            "UserID": self.userid,
            "Password": self.password,
            "BrokerID": self.brokerid
        }

        self.reqid += 1
        self.reqUserLogin(req, self.reqid)

    def subscribe(self, symbol):
        """
        Subscribe to tick data update.
        """
        result = None
        if self.login_status and symbol not in self.subscribed:
            result = self.subscribeMarketData(symbol)
        self.subscribed.add(symbol)
        return result

    def unsubscribe(self, symbol):
        result = None
        if self.login_status and symbol in self.subscribed:
            result = self.unSubscribeMarketData(symbol)
        if symbol in self.subscribed:
            self.subscribed.remove(symbol)
        return result

    def close(self):
        """
        Close the connection.
        """
        close_native_api(self)
