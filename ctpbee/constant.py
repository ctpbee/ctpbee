"""
"""

import os
import sys
from dataclasses import dataclass
from datetime import datetime, date
from enum import Enum
from logging import INFO
from typing import Any


def __set_attr__(self, key, value):
    # 热路径说明: 本函数在每个 Entity 属性写入时都会执行, 行情 tick 的
    # TickData 构造一次就要走 ~40 回。原先用 inspect.getframeinfo 取调用方
    # 函数名, 单次 ~14µs(内部构造 traceback 并读源码行); sys._getframe(1)
    # .f_code.co_name 与其完全等价(同为栈上一帧的函数名), 单次 <1µs。
    father = sys._getframe(1).f_code.co_name
    if father.startswith("_"):
        self.__dict__[key] = value
    else:
        raise AttributeError(f"Attr:{key} has been protected. do not change it in function: '{father}'")


def frozen(cls):
    cls.__setattr__ = __set_attr__
    return cls


def _exchange_code(exchange) -> str:
    """Exchange 枚举与字符串统一为交易所代码字符串(如 "SHFE")。

    getattr 默认值惯用法替代原先的 try/except 兜底: 枚举取 .value,
    字符串没有 .value 回落到自身。语义与各 Entity __post_init__ 里的
    旧 try/except 完全一致, 无异常机制、单行。
    """
    return getattr(exchange, "value", exchange)


class Missing:
    value = "属性缺失"


class Direction(Enum):
    """
    Direction of order/trade/position.
    """
    LONG = "多"
    SHORT = "空"
    NET = "净"


class Mode(Enum):
    API = 1
    DISPATCHER = 2


class Offset(Enum):
    """
    Offset of order/trade.
    """
    NONE = ""
    OPEN = "开"
    CLOSE = "平"
    CLOSETODAY = "平今"
    CLOSEYESTERDAY = "平昨"


class Status(Enum):
    """
    Order status.
    """
    SUBMITTING = "提交中"
    NOTTRADED = "未成交"
    PARTTRADED = "部分成交"
    ALLTRADED = "全部成交"
    CANCELLED = "已撤销"
    REJECTED = "拒单"


class Product(Enum):
    """
    Product class.
    """
    SPREAD = "价差"
    EQUITY = "股票"
    FUTURES = "期货"
    OPTION = "期权"


class OrderType(Enum):
    """
    Order type.
    """
    LIMIT = "限价"
    MARKET = "市价"
    STOP = "STOP"
    FAK = "FAK"
    FOK = "FOK"


class OptionType(Enum):
    """
    Option type.
    """
    CALL = "看涨期权"
    PUT = "看跌期权"


class Exchange(Enum):
    """
    Exchange.
    """
    CFFEX = "CFFEX"
    SHFE = "SHFE"
    CZCE = "CZCE"
    DCE = "DCE"
    INE = "INE"
    GFEX = "GFEX"
    CTP = "ctp"
    TTS = "tts"


TODAY_EXCHANGE = [Exchange.INE, Exchange.SHFE]
EXCHANGE_MAPPING = {
    "CFFEX": Exchange.CFFEX,
    "SHFE": Exchange.SHFE,
    "CZCE": Exchange.CZCE,
    "DCE": Exchange.DCE,
    "INE": Exchange.INE,
    "CTP": Exchange.CTP,
    "TTS": Exchange.TTS,
    "GFEX": Exchange.GFEX
}


class Interval(Enum):
    """
    Interval of bar data.
    """
    MINUTE = "1m"
    HOUR = "1h"
    DAILY = "d"
    WEEKLY = "w"


class ToolRegisterType(Enum):
    TICK = 'tick'
    ORDER = 'order'
    TRADE = 'trade'
    POSITION = 'position'
    ACCOUNT = 'account'
    WHATEVER = 'whatever'
    BAR = "bar"


enums = [Interval, Exchange, OptionType, OrderType, Product, Status, Offset, Direction]

ACTIVE_STATUSES = {Status.NOTTRADED, Status.PARTTRADED}

EVENT_LOG = "log"
EVENT_CONTRACT = "contract"
EVENT_TICK = "tick"
EVENT_BAR = "bar"
EVENT_ERROR = "error"
EVENT_POSITION = "position"
EVENT_TRADE = "trade"
EVENT_ORDER = "order"
EVENT_ACCOUNT = "account"
EVENT_SHARED = "shared"
EVENT_LAST = "last"
EVENT_INIT_FINISHED = "init"
EVENT_WARNING = "warning"


@dataclass(init=False, repr=False)
@frozen
class Entity:
    """
    Any data object needs a gateway_name as source
    and should inherit base data.
    """

    gateway_name: str
    local_symbol: str

    def __new__(cls, **kwargs):
        args = super().__new__(cls)
        args.__set_hole__("__name__", cls.__name__)
        return args

    def __init__(self, **mapping):
        # 批量并入实例字典, 与原先逐键 setattr 等价——frozen 的 __set_attr__
        # 对来自 "__init__"(下划线开头调用方)的写入本就直接写 __dict__,
        # 这里只是把 ~40 次单写合并成一次字典更新。保护语义不受影响:
        # 构造之后再从公开函数 setattr 仍会被 __set_attr__ 拒绝。
        self.__dict__.update(mapping)
        if hasattr(self, "__post_init__"):
            self.__post_init__()

    def __init_subclass__(cls, **kwargs):
        ann = cls.__dict__.get('__annotations__')
        if ann is None:
            cls.__annotations__ = ann = {}
        ann['gateway_name'] = str
        if cls.__name__ not in ('AccountData', 'LogData'):
            ann['local_symbol'] = str

    def __repr__(self):
        mat = []
        for key in dir(self):
            if key.startswith("_") or key.startswith("create"):
                continue
            mat.append(f" {key}={getattr(self, key, None)}, ")
        return f"{self.__name__}({''.join(mat)})"

    def __set_hole__(self, key, value):
        setattr(self, key, value)

    @classmethod
    def _create_class(cls, kwargs: dict):
        """ 根据字典值创建类实例 """
        args = super().__new__(cls)
        args.__init__(**kwargs)
        setattr(args, "__name__", cls.__name__)
        return args

    def _serialize(self, data):
        items = data.items() if isinstance(data, dict) else data
        for key, value in items:
            setattr(self, key, value)

    def _to_dict(self) -> dict:
        """ 转换enum为value的字典 """
        temp = {}
        for x in dir(self):
            if x.startswith("_") or x.startswith("create"):
                continue
            if isinstance(getattr(self, x), Enum):
                temp[x] = getattr(self, x).value
                continue
            temp[x] = getattr(self, x)
        return temp

    def _to_df(self):
        try:
            from pandas import DataFrame
            temp = {}
            for x in dir(self):
                if x.startswith("_") or x.startswith("create"):
                    continue
                if isinstance(getattr(self, x), Enum):
                    temp[x] = getattr(self, x).value
                    continue
                temp[x] = getattr(self, x)
            # 旧代码 columns=list(temp.keys()).remove("datetime") ——
            # list.remove() 返回 None, columns=None 只是被 pandas 当作
            # "用字典全部键"而碰巧等价; 显式传入全部键, 再把 datetime
            # 置为索引(显式列选择会丢掉 datetime, 不能提前剔除)
            if temp.get("datetime", None) is not None:
                return DataFrame([temp], columns=list(temp.keys())).set_index(['datetime'])
            return DataFrame([temp], columns=list(temp.keys()))
        except ImportError:
            raise ImportError("请使用pip install pandas 以获取此特性")

    def _asdict(self):
        """ 转换为字典 里面会有enum """
        temp = {}
        for x in dir(self):
            if x.startswith("_") or x.startswith("create"):
                continue
            temp[x] = getattr(self, x)
        return temp


@dataclass(init=False, repr=False)
class BaseRequest:
    """
    Any data object needs a gateway_name as source
    and should inherit base data.
    """

    def __new__(cls, **kwargs):
        args = super().__new__(cls)
        setattr(args, "__name__", cls.__name__)
        return args

    def __init__(self, **mapping):
        for key, value in mapping.items():
            setattr(self, key, value)
        if hasattr(self, "__post_init__"):
            self.__post_init__()

    def __repr__(self):
        mat = []
        for key in dir(self):
            if key.startswith("_") or key.startswith("create"):
                continue
            mat.append(f" {key}={getattr(self, key)}, ")
        return f"{self.__name__}({''.join(mat)})"

    @classmethod
    def _create_class(cls, kwargs: dict):
        """ 根据字典值创建类 """
        args = super().__new__(cls)
        args.__init__(**kwargs)
        setattr(args, "__name__", cls.__name__)
        return args

    def _serialize(self, data):
        items = data.items() if isinstance(data, dict) else data
        for key, value in items:
            setattr(self, key, value)

    def _to_dict(self) -> dict:
        """ 转换enum为value的字典 """
        temp = {}
        for x in dir(self):
            if x.startswith("_") or x.startswith("create"):
                continue
            if isinstance(getattr(self, x), Enum):
                temp[x] = getattr(self, x).value
                continue
            temp[x] = getattr(self, x)
        return temp

    def _asdict(self):
        """ 转换为字典 里面会有enum """
        temp = {}
        for x in dir(self):
            if x.startswith("_") or x.startswith("create"):
                continue
            temp[x] = getattr(self, x)
        return temp


class TickData(Entity):
    """
    Tick Attributes
    """
    datetime: datetime
    symbol: str
    exchange: Any
    name: str = ""
    # CTP 原始交易日("YYYYMMDD" 字符串, 深度行情的 TradingDay 字段)。
    # 与 datetime(行情时间, ActionDay 口径)不同: 夜盘 >=20:00 的 tick 其
    # trading_day 是次一交易日, 节假日跨度也由交易所口径给出。保持原始
    # 字符串——由使用方(如 ctpbee_kline)按需解析, 避免序列化歧义。
    trading_day: str = ""
    volume: float = 0
    last_price: float = 0
    last_volume: float = 0
    limit_up: float = 0
    limit_down: float = 0
    open_interest: int = 0
    average_price: float = 0
    settlement_price: float = 0
    pre_settlement_price: float = 0
    pre_open_interest: int = 0
    open_price: float = 0
    high_price: float = 0
    low_price: float = 0
    pre_close: float = 0
    turnover: float = 0

    bid_price_1: float = 0
    bid_price_2: float = 0
    bid_price_3: float = 0
    bid_price_4: float = 0
    bid_price_5: float = 0

    ask_price_1: float = 0
    ask_price_2: float = 0
    ask_price_3: float = 0
    ask_price_4: float = 0
    ask_price_5: float = 0

    bid_volume_1: float = 0
    bid_volume_2: float = 0
    bid_volume_3: float = 0
    bid_volume_4: float = 0
    bid_volume_5: float = 0

    ask_volume_1: float = 0
    ask_volume_2: float = 0
    ask_volume_3: float = 0
    ask_volume_4: float = 0
    ask_volume_5: float = 0

    def __post_init__(self):
        """"""
        l = getattr(self, "local_symbol", None)
        if l is not None:
            # 单次 split(旧实现 split 了两遍, 结果相同); 若已显式传入
            # Exchange 枚举(如 jsond 反序列化往返), 保留枚举不被字符串覆写
            parts = l.split(".")
            self.__dict__["symbol"] = parts[0]
            if not isinstance(self.__dict__.get("exchange"), Exchange):
                self.__dict__["exchange"] = parts[1]
        else:
            self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"


class BarData(Entity):
    """
    Candlestick bar data of a certain trading period.
    """
    symbol: str
    exchange: Exchange
    datetime: datetime

    interval: Interval = None
    volume: float = 0
    open_price: float = 0
    high_price: float = 0
    low_price: float = 0
    close_price: float = 0
    is_next: bool = False
    is_last: bool = False

    def __post_init__(self):
        """"""
        l = getattr(self, "local_symbol", None)
        if l is not None:
            # 单次 split(旧实现 split 了两遍, 结果相同); 保留显式传入的 Exchange 枚举
            parts = l.split(".")
            self.__dict__["symbol"] = parts[0]
            if not isinstance(self.__dict__.get("exchange"), Exchange):
                self.__dict__["exchange"] = parts[1]
        else:
            self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"


class OrderData(Entity):
    """
    Order data contains information for tracking lastest status
    of a specific order.
    """
    local_order_id: str = ""
    symbol: str
    exchange: Exchange
    order_id: str

    type: OrderType = OrderType.LIMIT
    direction: Direction = ""
    offset: Offset = Offset.NONE
    price: float = 0
    volume: float = 0
    traded: float = 0
    status: Status = Status.SUBMITTING
    time: str = ""
    is_local: bool = True

    def __post_init__(self):
        """"""
        self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"
        self.local_order_id = f"{self.gateway_name}.{self.order_id}"

    def _is_active(self):
        """
        Check if the order is active.
        """
        if self.status in ACTIVE_STATUSES:
            return True
        else:
            return False

    def create_cancel_request(self):
        """
        Create cancel request object from order.
        """
        req = CancelRequest(
            order_id=self.order_id, symbol=self.symbol, exchange=self.exchange
        )
        return req


class TradeData(Entity):
    """
    Trade data contains information of a fill of an order. One order
    can have several trade fills.
    """
    local_order_id: str = ""
    local_trade_id: str = ""
    symbol: str
    exchange: Exchange
    order_id: str
    tradeid: str
    direction: Direction = ""

    offset: Offset = Offset.NONE
    price: float = 0
    volume: float = 0
    time: str = ""
    order_time: str = ""
    is_local: bool = True

    def __post_init__(self):
        """"""
        self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"
        self.local_order_id = f"{self.gateway_name}.{self.order_id}"
        self.local_trade_id = f"{self.gateway_name}.{self.tradeid}"


class PositionData(Entity):
    """
    Positon data is used for tracking each individual position holding.
    """
    local_position_id: str = ""
    symbol: str
    exchange: Exchange
    direction: Direction

    volume: float = 0
    frozen: float = 0
    price: float = 0
    pnl: float = 0
    yd_volume: float = 0
    open_price: float = 0
    float_pnl: float = 0

    def __post_init__(self):
        """"""
        self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"
        self.local_position_id = f"{self.local_symbol}.{self.direction}"


class AccountData(Entity):
    """
    Account data contains information about balance, frozen and
    available.
    """
    local_account_id: str = ""
    accountid: str

    balance: float = 0
    frozen: float = 0
    available: float = 0

    def __post_init__(self):
        """"""
        self.local_account_id = f"{self.gateway_name}.{self.accountid}"


class LogData(Entity):
    """
    Log data is used for recording log messages on GUI or in log files.
    """
    time: datetime = None
    msg: str
    level: int = INFO

    def __post_init__(self):
        """"""
        if self.time is None:
            self.time = datetime.now()


class LastData(Entity):
    symbol: str
    exchange: Exchange
    pre_open_interest: float
    open_interest: float
    volume: int
    last_price: float

    def __post_init__(self):
        self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"


class ContractData(Entity):
    """
    Contract data contains basic information about each contract traded.
    """

    symbol: str
    exchange: Exchange
    name: str
    product: Product
    size: int
    pricetick: float

    min_volume: float = 1
    stop_supported: bool = False
    net_position: bool = False

    option_strike: float = 0
    option_underlying: str = ""
    option_type: OptionType = None
    option_expiry: datetime = None

    create_date: date
    open_date: date
    expire_date: date
    start_delivery_date: date
    end_delivery_date: date

    inst_life_phase: str
    is_trading: bool

    position_type: str
    position_date_type: str
    long_margin_ratio: float
    short_margin_ratio: float
    max_margin_side_algorithm: bool
    if_last: bool = False

    gateway_name = ""

    def __post_init__(self):
        """"""
        self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"


@dataclass
class QueryContract(BaseRequest):
    index: int = 0
    name: str = "ctpbee"

    def __post_init__(self):
        pass


class SubscribeRequest(BaseRequest):
    """
    Request sending to specific gateway for subscribing tick data update.
    """
    local_symbol: str = ""
    symbol: str
    exchange: Exchange

    def __post_init__(self):
        """"""
        self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"


class OrderRequest(BaseRequest):
    """
    Request sending to specific gateway for creating a new order.
    """
    local_symbol: str = ""
    symbol: str
    exchange: Exchange
    direction: Direction
    type: OrderType
    volume: float
    price: float = 0
    offset: Offset = Offset.NONE

    def __post_init__(self):
        """"""
        self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"

    def _create_order_data(self, order_id: str, gateway_name: str, time=None):
        """
        Create order data from request.
        """
        order = OrderData(
            symbol=self.symbol,
            exchange=self.exchange,
            order_id=order_id,
            type=self.type,
            direction=self.direction,
            offset=self.offset,
            price=self.price,
            volume=self.volume,
            gateway_name=gateway_name,
            time=time
        )
        return order


class CancelRequest(BaseRequest):
    """
    Request sending to specific gateway for canceling an existing order.
    """
    local_symbol: str = ""
    order_id: str
    symbol: str
    exchange: Exchange

    def __post_init__(self):
        """"""
        # _exchange_code: 枚举/字符串都接受——字符串 exchange 的 OrderData
        # 经 create_cancel_request() 透传时原本在这里 AttributeError
        self.local_symbol = f"{self.symbol}.{_exchange_code(self.exchange)}"


class SharedData(Entity):
    local_symbol: str
    datetime: datetime

    open_interest: int = 0
    volume: float = 0
    last_price: float = 0
    average_price: float = 0


# type check
# https://www.jianshu.com/p/36bfc4a927a4
# 查询银行账号
class AccountRegisterRequest(BaseRequest):
    bank_id: str = ""
    # bank_branch_id: str = ""
    currency_id: str = "CNY"


# 查询银行余额
class AccountBanlanceRequest(BaseRequest):
    bank_id: str
    # bank_branch_id: str
    # broker_branch_id: str
    bank_account: str
    bank_password: str
    currency_id: str = "CNY"


# 证券与银行互转请求
class TransferRequest(BaseRequest):
    bank_id: str
    # bank_branch_id: str

    # broker_branch_id: str
    # 银行
    bank_account: str
    band_password: str
    # 币
    trade_account: int
    currency_id: str = "CNY"


class TransferSerialRequest(BaseRequest):
    """ 查询转账流水 """
    bank_id: str
    currency_id: str = "CNY"


class MarketDataRequest(BaseRequest):
    """ 请求市场数据 """
    symbol: str
    exchange: Exchange


EVENT_TIMER = "timer"


class Event:
    """
    Event object consists of a type string which is used
    by event engine for distributing event, and a data
    object which contains the real data.
    """

    def __init__(self, type: str, data: Any = None):
        """"""
        self.type = type
        self.data = data

    def __str__(self):
        return "Event(type={})".format(self.type)


class Msg:
    ZH_NO_BEE_APP_ERROR = "没有载入CtpBee,请尝试通过init_app载入app"
    EN_NO_BEE_APP_ERROR = "not loading Ctpbee, please try to load app by init_app"

    def __init__(self, language: str = "zh"):
        """
        相关文本字符串提醒 注意是一次性提取
        """
        # for i,v in self.__dict__:
        #     if isinstance()


msg = Msg(os.environ.get("MESSAGE_LANGUAGE", "zh"))

data_class = [TickData,
              ContractData,
              BarData,
              OrderData,
              TradeData,
              PositionData,
              AccountData,
              LogData,
              SharedData]
request_class = [SubscribeRequest, OrderRequest,
                 QueryContract, CancelRequest,
                 AccountRegisterRequest,
                 AccountBanlanceRequest,
                 TransferRequest,
                 TransferSerialRequest]
