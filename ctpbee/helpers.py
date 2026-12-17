""" 工具函数 """
import ctypes
import inspect
import os
import pkgutil
import random
import sys
import time
import types
import warnings
from datetime import date, datetime, time
from functools import wraps
from io import TextIOWrapper
from threading import RLock
from time import sleep
from typing import AnyStr, IO

from ctpbee.constant import Event, EVENT_TIMER, EVENT_INIT_FINISHED, EVENT_LOG
from ctpbee.date import _is_trading_session

_missing = object()


class locked_cached_property(object):
    def __init__(self, func, name=None, doc=None):
        self.__name__ = name or func.__name__
        self.__module__ = func.__module__
        self.__doc__ = doc or func.__doc__
        self.func = func
        self.lock = RLock()

    def __get__(self, obj, type=None):
        if obj is None:
            return self
        with self.lock:
            value = obj.__dict__.get(self.__name__, _missing)
            if value is _missing:
                value = self.func(obj)
                obj.__dict__[self.__name__] = value
            return value


def find_package(import_name):
    root_mod_name = import_name.split('.')[0]
    loader = pkgutil.get_loader(root_mod_name)
    if loader is None or import_name == '__main__':
        package_path = os.getcwd()
    else:
        if hasattr(loader, 'get_filename'):
            filename = loader.get_filename(root_mod_name)
        elif hasattr(loader, 'archive'):
            filename = loader.archive
        else:
            __import__(import_name)
            filename = sys.modules[import_name].__file__
        package_path = os.path.abspath(os.path.dirname(filename))
        if _matching_loader_thinks_module_is_package(
                loader, root_mod_name):
            package_path = os.path.dirname(package_path)

    site_parent, site_folder = os.path.split(package_path)
    py_prefix = os.path.abspath(sys.prefix)
    if package_path.startswith(py_prefix):
        return py_prefix, package_path
    elif site_folder.lower() == 'site-packages':
        parent, folder = os.path.split(site_parent)
        # Windows like installations
        if folder.lower() == 'lib':
            base_dir = parent
        elif os.path.basename(parent).lower() == 'lib':
            base_dir = os.path.dirname(parent)
        else:
            base_dir = site_parent
        return base_dir, package_path
    return None, package_path


def _matching_loader_thinks_module_is_package(loader, mod_name):
    if hasattr(loader, 'is_package'):
        return loader.is_package(mod_name)
    # importlib's namespace loaders do not have this functionality but
    # all the modules it loads are packages, so we can take advantage of
    # this information.
    elif (loader.__class__.__module__ == '_frozen_importlib' and
          loader.__class__.__name__ == 'NamespaceLoader'):
        return True
    # Otherwise we need to fail with an error that explains what went
    # wrong.
    raise AttributeError(
        ('%s.is_package() method is missing but is required by CtpBee of '
         'PEP 302 import hooks.  If you do not use import hooks and '
         'you encounter this error please file a bug against Flask.') %
        loader.__class__.__name__)


def check(type_: AnyStr):
    """
    检查接口是否存在

      Args:
         type_ (AnyStr): 类型

      Returns:
         bool: 检查结果,返回True/False
    """

    def middle(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if type_ == "market":
                if args[0].app.market is None:
                    raise ValueError("当前账户行情api未连接,请检查你的代码中是否使用了行情接口API")
            elif type_ == "trader":
                if args[0].app.trader is None:
                    raise ValueError("当前账户交易api未连接,请检查你的代码中是否使用了交易接口API")
            else:
                raise ValueError("非法字符串")
            return func(*args, **kwargs)

        return wrapper

    return middle


def graphic_pattern(version, engine_method):
    first = f"""                                                            
               @             @                           
                )           (                                 
            #####################                               
          ##                     ##                            
         ##                       ##                                                  
        ##   ctpbee   :{version.ljust(12, ' ')}##                          
        ##                         ##                          
        ##   engine   :{engine_method.ljust(12, ' ')}##                          
         ##                       ##                          
          ++++++++    +    ++++++++                      
       (|||||||||| + +++ + ||||||||||)                          
          +++++++ +++++++++ +++++++                            
                   +++++++
                      T                                        
        """

    second = f"""             
         @@@                     @@@                             
            @@                 @@                              
              @               @                                 
          +#######################+                            
         ##                       ##                                                  
         ##  ctpbee:    {version.ljust(10, ' ')}##                          
         ##                       ##                          
         ##  engine:    {engine_method.ljust(10, ' ')}##                          
         ##                       ##                          
          ++++++++    +    ++++++++                      
       (|||||||||| + +++ + ||||||||||)                          
          +++++++ +++++++++ +++++++                            
                   +++++++
                      T                                        
        """
    three = f"""
    {"*" * 60}                                                               
    *                                                          *
    *          -------------------------------------           *
    *          |                                   |           *
    *          |      ctpbee:    {version.ljust(16, " ")}  |           *
    *          |                                   |           *
    *          |      engine:    {engine_method.ljust(16, " ")}  |           *
    *          |                                   |           *
    *          -------------------------------------           *
    *                                                          *
    {"*" * 60}                       
             """

    return random.choice([first, second, three])


def dynamic_loading_api(f):
    """
    主要是用来通过文件动态载入策略。 返回策略类的实例, 应该通过CtpBee.add_extension() 加以载入
    你需要在策略代码文件中显式指定ext

      Args:
         f (fs): 文件IO对象

      Returns:
         CtpbeeApi: 编译好的CtpbeeApi实例对象
    """
    if not isinstance(f, IO) and not isinstance(f, TextIOWrapper):
        raise ValueError(f"请确保你传入的是文件流(IO),而不是{str(type(f))}")
    d = types.ModuleType("object")
    d.__file__ = f.name
    exec(compile(f.read(), f.name, 'exec'), d.__dict__)
    if not hasattr(d, "ext"):
        raise AttributeError("请检查你的策略中是否包含ext变量")
    return d.ext


def auth_time(timed: datetime):
    """
     检查时间是否合法
     todo: 添加市场以兼容股票或者其他的市场

      Args:
         timed (datetime): 时间对象

      Returns:
         bool: 验证结果
    """

    data_time = timed.time()
    if not isinstance(data_time, time):
        raise TypeError("参数类型错误, 期望为datatime.time}")
    DAY_START = time(8, 45)  # 日盘启动和停止时间
    DAY_END = time(15, 5)
    NIGHT_START = time(20, 45)  # 夜盘启动和停止时间
    NIGHT_END = time(2, 35)
    return _is_trading_session(timed, DAY_START, DAY_END, NIGHT_START, NIGHT_END)


def run_forever(app):
    """
   永久运行一个APP

    Args:
       app (CtpBee): app实例

    Returns:
       None
    """
    running_status = True
    while True:
        if not app.p_flag:
            break
        current_time = datetime.now()
        # Saturday early morning can still belong to Friday's night session;
        # testing only today's calendar membership would suspend it too early.
        running_me = auth_time(current_time)
        if running_me and not running_status:
            """ 到了该启动的时间但是没运行 """
            app.recorder.clear_all()  # 清空记录器中所有的数据
            app.reload()  # 重载接口
            for x in app._extensions.keys():
                app.enable_extension(x)
            print(f"重新进行自动登录, 时间: {str(current_time)}")
            running_status = True

        elif running_me and running_status:
            """ 到了该启动的时间已经在运行 """

        elif not running_me and running_status:
            """ 非交易日 并且在运行 """
            for x in app._extensions.keys():
                app.suspend_extension(x)
                # 旧代码重置的 f_init 属性并不存在(真实标记是名字改写后的
                # _CtpbeeApi__init_ready), 恢复运行后 on_init 从未再次触发
                if hasattr(app._extensions[x], "_reset_init"):
                    app._extensions[x]._reset_init()
            print(f"当前时间不允许, 时间: {str(current_time)}, 即将阻断运行")
            running_status = False

        elif not running_me and not running_status:
            """  非交易日 并且不运行 """

        sleep(1)


def refresh_query(app, signals, refresh):
    """
    fixme: 或许此函数会消耗大量性能 能不能按照0.5s 作为一次判断 
    针对流控,实现循环查询,此函数应该在另外一个线程调用
    
    同时给common_signal传递1s一个信号基准

    Args:
       app (CtpBee): App实例
       signals(CommonSignals): 公共信号
       refresh(bool): 是否后台更新持仓和账户数据
    """
    p = datetime.now()
    c = datetime.now()

    while True:
        now = datetime.now()
        if not app.r_flag:
            break
        trader = app.trader
        if refresh and trader is not None and (now - p).total_seconds() >= app.config['REFRESH_INTERVAL']:
            trader.query_account()
            p = now
            if getattr(trader, "ready", False) and not getattr(trader, "init_local", False):
                trader.on_event(type=EVENT_INIT_FINISHED, data={})
                trader.on_event(type=EVENT_LOG, data="交易接口初始化完成")
                trader.init_local = True
        if signals is not None and (now - c).total_seconds() >= app.config['TIMER_INTERVAL']:
            event = Event(type=EVENT_TIMER)
            signals.timer_signal.send(event)
            c = now
        if not app.r_flag:
            break
        stop_event = getattr(app, "_thread_stop", None)
        if stop_event is not None:
            stop_event.wait(0.1)
        else:
            sleep(0.1)


def call(func):
    """
    此装饰器是为了减少代码, 主要是用来执行插件的回调方法
    Args:
       func (FunctionType): 函数对象
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        d = func(*args, **kwargs)
        self, event = args
        for ext in self.app._extensions.values():
            if (self.app.config.get('INSTRUMENT_INDEPEND')
                    and not getattr(ext, '_bypass_instrument_filter', False)):
                if len(ext.instrument_set) == 0:
                    warnings.warn(
                        "你当前开启策略对应订阅行情功能, 当前策略的订阅行情数量为0,请确保你的订阅变量是否为instrument_set,以及订阅具体代码")
                if event.data.local_symbol in ext.instrument_set:
                    ext(event)
            else:
                ext(event)
        return d

    return wrapper


def async_call(func):
    """
    异步的Call装饰器,在2.0的时候可能会被使用

    Args:
       func (FunctionType): 函数对象
    """

    @wraps(func)
    async def wrapper(*args, **kwargs):
        d = await func(*args, **kwargs)
        self, event = args
        for value in self.app._extensions.values():
            if (self.app.config.get('INSTRUMENT_INDEPEND')
                    and not getattr(value, '_bypass_instrument_filter', False)):
                if len(value.instrument_set) == 0:
                    warnings.warn(
                        "你当前开启策略对应订阅行情功能, 当前策略的订阅行情数量为0,请确保你的订阅变量是否为instrument_set,以及订阅具体代码")
                if event.data.local_symbol in value.instrument_set:
                    await value(event)
            else:
                await value(event)
        return d

    return wrapper


def _async_raise(tid, exctype):
    tid = ctypes.c_long(tid)
    if not inspect.isclass(exctype):
        exctype = type(exctype)
    res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
        tid, ctypes.py_object(exctype))
    if res == 0:
        raise ValueError("invalid thread id")
    elif res != 1:
        # """if it returns a number greater than one, you're in trouble,
        # and you should call it again with exc=NULL to revert the effect"""
        ctypes.pythonapi.PyThreadState_SetAsyncExc(tid, None)
        raise SystemError("PyThreadState_SetAsyncExc failed")


def end_thread(thread):
    """
     强行杀掉线程, 不应该被用户使用
    """
    _async_raise(thread.ident, SystemExit)


def exec_intercept(self, func):
    """
    此函数主要用于CtpbeeApi的Action结果拦截,保证用户简单调用,实现暗地结果处理, 用户不应该关注, 不做过多解释
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        if func:
            result = func(*args, **kwargs)
            self.api._resolve_callback(func.__name__, result)
            return result
        else:
            return None

    return wrapper


# --------------------------------------------------------------------------- #
# 行情时间戳快速构造(onRtnDepthMarketData 每 tick 调用)
# --------------------------------------------------------------------------- #
# ActionDay 在整个会话内不变, 缓存其 (年, 月, 日) 三元组避免每 tick 重复解析;
# 键含 date.today() 实例, 跨零点自动切换到新的一天, 缓存体积每天至多几条。
_tick_ymd_cache = {}


def build_tick_datetime(action_day, update_time, update_millisec, use_today=False):
    """CTP 深度行情时间戳 → datetime(交易所本地时间)。

    与原 strptime 实现逐值等价, 仅去掉字符串拼接与格式解析
    (基准: 旧 ~4µs/次 → 新 ~0.3µs/次):
      build_tick_datetime("20260821", "21:00:01", 550)
        == datetime.strptime("20260821 21:00:01.5", "%Y%m%d %H:%M:%S.%f")
    * 毫秒保持历史行为的 100ms 量化(int(UpdateMillisec/100) 的旧语义),
      即 550ms → ".5" → 500ms;
    * use_today=True: 大商所分支(ActionDay 为交易日而非自然日, 用本机
      今天拼时间戳, see ctpbee issue #165);
    * ActionDay 缺失/畸形时回退今天(旧实现此路径会抛 ValueError)。

    action_day/update_time 为 CTP 原始字符串("20260821"/"21:00:01"),
    update_millisec 为 0-999 整数。
    """
    ymd = None
    if not use_today and action_day:
        ymd = _tick_ymd_cache.get(action_day)
        if ymd is None:
            digits = "".join(ch for ch in action_day if ch.isdigit())
            if len(digits) >= 8:
                ymd = (int(digits[0:4]), int(digits[4:6]), int(digits[6:8]))
                _tick_ymd_cache[action_day] = ymd
    if ymd is None:
        today = date.today()
        ymd = _tick_ymd_cache.get(today)
        if ymd is None:
            _tick_ymd_cache[today] = ymd = (today.year, today.month, today.day)
    ut = update_time
    # 旧实现拼 ".{int(毫秒/100)}" 后交给 %f: ".5" 表示 500000µs,
    # 故量化后的厘秒 ×100000 才是等价微秒数。
    return datetime(ymd[0], ymd[1], ymd[2],
                    int(ut[0:2]), int(ut[3:5]), int(ut[6:8]),
                    int(update_millisec / 100) * 100000)
