"""
回测数据模块
数据应该是需要被特殊处理的， 这样才可以达到最佳访问速度
todo: 优化数据访问速度
--------- >
"""
from datetime import datetime

# data_api 是未随 ctpbee 开源的可选数据包(见 app.add_basic_info 的 todo),
# 来自它的实体需要在回放时转成内部的 Bumblebee。
#
# 为什么要缓存探测结果: 【失败】的 import 不会写入 sys.modules, 每次尝试都要把
# PathFinder 的 sys.path 逐条拼接 + stat 走满一遍。last_bar 是每根 bar/tick 都
# 执行一次的回测主循环, 旧实现把这个 import 放在循环体里: cProfile 在 origin/dev
# 上量到每根 bar 9.1 次 nt.stat(19800 根 bar 共 179823 次), 一次 import 探测
# 1.2~1.8ms, 即回测总耗时的 ~8 成。此处改为至多探测一次。
#
# 取值: None 尚未探测 / () data_api 不可用 / (Tick, Kline) 可用类型。
# 空元组让 isinstance 恒为 False, 调用点因此不需要分支。
_DATA_API_TYPES = None


def data_api_types() -> tuple:
    """探测可选依赖 data_api 的 (Tick, Kline); 结果缓存, 至多 import 一次。

    Returns:
      tuple: data_api 可用时为 (Tick, Kline), 否则为空元组
    """
    global _DATA_API_TYPES
    if _DATA_API_TYPES is None:
        try:
            from data_api import Tick, Kline
        except ImportError:
            _DATA_API_TYPES = ()
        else:
            _DATA_API_TYPES = (Tick, Kline)
    return _DATA_API_TYPES


class Bumblebee(dict):
    """  """
    __slots__ = ()
    __setattr__ = dict.__setitem__
    __delattr__ = dict.__delitem__

    datetime_type = "datetime"

    def __getattr__(self, item):
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        return self.get(item)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if kwargs.get("last_price") is not None:
            self['type'] = "tick"
        else:
            self['type'] = "bar"
        # 需要在此处自动转换datetime数据类型
        self.datetime = Bumblebee.covert_datetime(self.datetime)

    @staticmethod
    def covert_datetime(datetime_data):
        """
        此函数接受三种格式的数据转换过程
        :param datetime_data  str/int

        性能(2026-10-10 审查): 回测每根 bar 都要走一次此处。字符串日期的
        strptime 实测 ~3.3µs, 手工拆分只要 ~0.4µs。快路径只接受严格的
        "YYYY-MM-DD HH:MM:SS" 形态(含单数字段, 与 strptime 的宽松行为
        一致); 其余任何输入(带 .%f 微秒 / 怪异格式 / 越界字段)原样落回
        下面的双 strptime 旧逻辑, 值与异常都与旧实现完全一致。
        """
        if isinstance(datetime_data, datetime):
            return datetime_data
        if isinstance(datetime_data, str):
            """ 支持.f 或者非.f的构建 """
            try:
                day, tim = datetime_data.split(" ")
                y, mo, d = day.split("-")
                h, mi, s = tim.split(":")
                # 门卫(与 strptime 的接受集合精确重合): %Y 恰好 4 位数字
                # (\d\d\d\d 接受全角数字, int() 同样接受); 其余字段为
                # 1-2 位【ASCII】数字 —— strptime 的 %m/%d/%H/%M/%S 用
                # [0-9] 字符类, 全角数字会被拒绝, 而 int()/isdigit() 都
                # 放过它们。int() 还接受 '20_6'/' 1' 等, isdigit 放过
                # 上标; 数值范围(月13/分61/日0)由 datetime() 构造器校验,
                # 越界落回旧链。任何不符原样落回下面的双 strptime。
                if not (len(y) == 4 and y.isdigit()
                        and all(f.isascii() and len(f) in (1, 2) and f.isdigit()
                                for f in (mo, d, h, mi, s))):
                    raise ValueError("non-strptime-shaped datetime field")
                return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s))
            except Exception:
                try:
                    return datetime.strptime(datetime_data, "%Y-%m-%d %H:%M:%S")
                except Exception:
                    return datetime.strptime(datetime_data, "%Y-%m-%d %H:%M:%S.%f")
        if isinstance(datetime_data, (int, float)) and not isinstance(datetime_data, bool):
            """
            判断s/ms/us/ns的转换
            """
            ts = datetime_data
            abs_ts = abs(ts)
            if abs_ts >= 1e17:
                ts = ts / 1e9
            elif abs_ts >= 1e14:
                ts = ts / 1e6
            elif abs_ts >= 1e11:
                ts = ts / 1e3
            return datetime.fromtimestamp(ts)
        raise ValueError(f"不支持的时间格式: {datetime_data!r}")


class VessData:
    def __init__(self, *data):
        self.inner_data = {}
        self.init_flag = False
        self.data = data
        self.the_buffer = {}
        self.product_type = "future"
        self.data_provider = "ctpbee"
        self.data_type = None
        self.slice = 0
        try:
            def _normalize_row(value):
                if isinstance(value, Bumblebee):
                    return value
                if isinstance(value, dict):
                    return Bumblebee(**value)
                api_types = data_api_types()
                if api_types and isinstance(value, api_types):
                    return value
                return Bumblebee(**value)

            for source in data:
                stream = map(_normalize_row, source)
                first = next(stream, None)
                if first is None:
                    continue
                symbol = first["local_symbol"] if isinstance(first, dict) else first.local_symbol
                if symbol in self.inner_data:
                    raise ValueError("duplicate data source for " + symbol)
                self.inner_data[symbol] = stream
                self.the_buffer[symbol] = first
                if self.data_type is None:
                    self.data_type = first.type if hasattr(first, "type") else None
        except (TypeError, KeyError, ValueError, AttributeError) as exc:
            raise ValueError("数据格式不合法: " + str(exc)) from exc
        if not self.the_buffer:
            raise ValueError("回测数据不能为空")
        self.init_flag = True

    @property
    def last_bar(self):
        """ 时间缓冲器
        实现同步回放多个数据源， 实现过程为
        先找到实现数据时间探针
        每次pop第一个时间轴最小的data_entity。
        """
        if not self.the_buffer:
            raise StopIteration
        key, current = min(self.the_buffer.items(), key=lambda item: item[1].datetime)
        try:
            self.the_buffer[key] = next(self.inner_data[key])
        except StopIteration:
            # Exhausting one source must still deliver its final row and leave
            # the remaining sources available for chronological replay.
            del self.the_buffer[key]
            del self.inner_data[key]
        if isinstance(current, data_api_types()):
            return current.to_bumblebee()
        return current

    def __next__(self):
        """
        实现生成器协议使得这个类可以被next函数不断调用
        主要用来数据的回放控制， 基于此你可以有序的对数据进行回放,实现多个行情的同时进行回放，
        比如A B A A B A
        他们的时间是按照顺序进行回放的
        注意他不是并发推入的 而是一个一个的进行回放。
        """
        return self.last_bar

    def __iter__(self):
        return self

    @property
    def type(self):
        """ 数据类型 """
        return self.data_type

    @property
    def product(self):
        """ 产品类型 """
        return self.product_type
