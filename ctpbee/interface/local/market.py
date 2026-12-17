import json
from threading import Thread, current_thread

from redis.client import Redis

import ctpbee.signals
from blinker import NamedSignal

from ctpbee.constant import EVENT_TICK, Event, EVENT_LOG, EVENT_ERROR


class MdApi:
    def __init__(self, app_signal):
        self.order_down_kernel = None
        self.order_up_kernel = None
        self.app_signal = app_signal
        self.rd = None
        self.subscribe_items = []
        self.index = 0
        self.info = {}
        self.tick_kernel = ""
        self._closed = False
        self._connected = False
        self._pubsub = None
        self._thread = None

    @property
    def md_status(self):
        return self._connected and not self._closed

    def connect(self, info: dict):
        if self._thread is not None or self._pubsub is not None or self.rd is not None:
            self.close()
        conn_info = dict(info)
        conn_info["decode_responses"] = True
        conn_info["encoding"] = "utf8"
        self.tick_kernel = conn_info.pop("tick_kernel", "ctpbee_tick_kernel")
        self.index = conn_info.pop("index", 0)
        self.order_up_kernel = conn_info.pop("order_up_kernel", "ctpbee_order_up_kernel")
        self.order_down_kernel = conn_info.pop("order_down_kernel", "ctpbee_order_down_kernel")
        self.rd = Redis(**conn_info)
        self.info = conn_info
        self._closed = False
        try:
            pub = self.rd.pubsub()
            self._pubsub = pub
            pub.subscribe(self.tick_kernel)
        except Exception:
            self.close()
            raise
        self._connected = True
        self.on_event(EVENT_LOG, "行情连接成功")
        self._thread = Thread(target=self.run, args=(pub,), daemon=True)
        self._thread.start()

    def run(self, pub=None):
        if pub is None:
            pub = self._pubsub
        from ctpbee import loads
        try:
            while not self._closed and pub is not None and self._pubsub is pub:
                try:
                    item = pub.get_message(timeout=0.1)
                except Exception as exc:
                    if self._closed or self._pubsub is not pub:
                        break
                    self.on_event(EVENT_ERROR, f"本地行情通道异常: {exc!r}")
                    break
                if not item or item.get("type") != "message":
                    continue
                tick_data = item["data"]
                if isinstance(tick_data, int):
                    continue
                try:
                    tick = loads(json.loads(tick_data)["data"])
                except Exception as exc:
                    self.on_event(EVENT_ERROR, f"本地行情解析失败: {exc!r}")
                    continue
                if getattr(tick, "symbol", None) in self.subscribe_items:
                    self.on_event(EVENT_TICK, tick)
        finally:
            if self._pubsub is pub:
                self._connected = False

    def subscribe(self, local_symbol):
        symbol = local_symbol.split(".")[0] if "." in local_symbol else local_symbol
        if symbol not in self.subscribe_items:
            self.subscribe_items.append(symbol)

    def unsubscribe(self, local_symbol):
        symbol = local_symbol.split(".")[0] if "." in local_symbol else local_symbol
        if symbol in self.subscribe_items:
            self.subscribe_items.remove(symbol)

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

    def on_event(self, type_, data):
        if type_ == EVENT_TICK:
            event = Event(type=type_, data=data)
            signal = getattr(ctpbee.signals.common_signals, f"{type_}_signal")
            signal.send(event)
        else:
            event = Event(type=type_, data=data)
            signal: NamedSignal = getattr(self.app_signal, f"{type_}_signal")
            signal.send(event)
