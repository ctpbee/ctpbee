import json
from threading import Thread, current_thread

from redis.client import Redis

from ctpbee.constant import (
    AccountData,
    CancelRequest,
    ContractData,
    EVENT_ACCOUNT,
    EVENT_CONTRACT,
    EVENT_ERROR,
    EVENT_INIT_FINISHED,
    EVENT_LOG,
    EVENT_ORDER,
    EVENT_POSITION,
    EVENT_TRADE,
    Event,
    OrderData,
    OrderRequest,
    PositionData,
    QueryContract,
    TradeData,
)
from ctpbee.stream import UDDR, DDDR


class TdApi:
    def __init__(self, app_signal):
        self.order_down_kernel = None
        self.order_up_kernel = None
        self.app_signal = app_signal
        self.rd: Redis or None = None
        self.index = 0
        self.info = {}
        self.tick_kernel = ""
        self._closed = False
        self._connected = False
        self._init_finished = False
        self._pubsub = None
        self._thread = None

    @property
    def td_status(self):
        return self._connected and not self._closed

    def on_event(self, type_, data):
        event = Event(type=type_, data=data)
        signal = getattr(self.app_signal, f"{type_}_signal")
        signal.send(event)

    def connect(self, info: dict):
        if self._thread is not None or self._pubsub is not None or self.rd is not None:
            self.close()
        conn_info = dict(info)
        conn_info["decode_responses"] = True
        conn_info["encoding"] = "utf8"
        self.tick_kernel = conn_info.pop("tick_kernel", "ctpbee_tick_kernel")
        self.order_up_kernel = conn_info.pop("order_up_kernel", "ctpbee_order_up_kernel")
        self.order_down_kernel = conn_info.pop("order_down_kernel", "ctpbee_order_down_kernel")
        self.index = conn_info.pop("index", 0)
        self.rd = Redis(**conn_info)
        self.info = conn_info
        self._closed = False
        self._init_finished = False
        # Subscribe before starting the listener and publishing QueryContract
        # so initial contract/order/trade responses cannot be lost in a race.
        try:
            pub = self.rd.pubsub()
            self._pubsub = pub
            pub.subscribe(self.order_down_kernel)
        except Exception:
            self.close()
            raise
        self._connected = True
        self._thread = Thread(target=self.listen, args=(pub,), daemon=True)
        self._thread.start()
        self.on_event(EVENT_LOG, "交易连接成功")
        self.query_contract()

    def query_contract(self):
        rd = self.rd
        if rd is None:
            return
        query = QueryContract(index=self.index)
        udr = UDDR(msg=query, index=self.index, parse=False)
        rd.publish(self.order_up_kernel, udr.encode())

    def _emit_init_finished(self):
        if not self._init_finished:
            self._init_finished = True
            self.on_event(EVENT_LOG, "合约初始化成功")
            self.on_event(EVENT_INIT_FINISHED, data=True)

    def _is_init_complete_message(self, payload: str) -> bool:
        try:
            outer = json.loads(payload)
            if not isinstance(outer, dict):
                return False
            inner = outer.get("data")
            if isinstance(inner, str):
                inner = json.loads(inner)
            return isinstance(inner, dict) and inner.get("type") == "init_complete"
        except Exception:
            return False

    def listen(self, pub=None):
        if pub is None:
            pub = self._pubsub
        try:
            while not self._closed and pub is not None and self._pubsub is pub:
                try:
                    item = pub.get_message(timeout=0.1)
                except Exception as exc:
                    if self._closed or self._pubsub is not pub:
                        break
                    self.on_event(EVENT_ERROR, f"本地交易通道异常: {exc!r}")
                    break
                if not item or item.get("type") != "message":
                    continue
                string = item["data"]
                if isinstance(string, int):
                    continue
                try:
                    odr = DDDR(string, index=None, parse=True)
                except Exception as exc:
                    self.on_event(EVENT_ERROR, f"本地交易下行消息解析失败: {exc!r}")
                    continue
                # Broadcast events (live trade/position/account from Dispatcher)
                # carry index=None; client-targeted events carry matching index.
                if odr.index is not None and odr.index != self.index:
                    continue
                if odr.order is None:
                    if self._is_init_complete_message(string):
                        self._emit_init_finished()
                    continue
                elif isinstance(odr.order, OrderData):
                    self.on_event(EVENT_ORDER, data=odr.order)
                elif isinstance(odr.order, TradeData):
                    self.on_event(EVENT_TRADE, data=odr.order)
                elif isinstance(odr.order, PositionData):
                    self.on_event(EVENT_POSITION, data=odr.order)
                elif isinstance(odr.order, AccountData):
                    self.on_event(EVENT_ACCOUNT, data=odr.order)
                elif isinstance(odr.order, ContractData):
                    self.on_event(EVENT_CONTRACT, odr.order)
                    if odr.order.if_last:
                        self._emit_init_finished()
        finally:
            if self._pubsub is pub:
                self._connected = False

    def send_order(self, order: OrderRequest, **kwargs):
        rd = self.rd
        if rd is None:
            return
        order_msg = UDDR(msg=order, index=self.index, parse=False)
        rd.publish(self.order_up_kernel, order_msg.encode())

    def cancel_order(self, cancel: CancelRequest, **kwargs):
        rd = self.rd
        if rd is None:
            return
        order_msg = UDDR(msg=cancel, index=self.index, parse=False)
        rd.publish(self.order_up_kernel, order_msg.encode())

    def query_account(self):
        pass

    def query_position(self):
        pass

    def close(self):
        self._closed = True
        self._connected = False
        pub = self._pubsub
        self._pubsub = None
        if pub is not None:
            try:
                pub.close()
            except Exception:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not current_thread():
            thread.join(timeout=2)
        rd = self.rd
        self.rd = None
        if rd is not None:
            try:
                rd.close()
            except Exception:
                pass
