# asyncio 引擎

`CtpBee(..., engine_method="async")` 支持同步和异步策略混用、异步工具订阅、
CTP 跨线程事件、定时查询、Redis 中继及逐条等待策略的回测。需要 Python 3.7+。
原生 CTP 仍从其回调线程投递事件；策略、数据记录和中继协程在所属事件循环中运行。

## 运行方式

离线示例包含六条行情、一次开仓和一次平仓，不连接柜台或 Redis：

```bash
python -m examples.async_backtest
```

策略继续继承 `CtpbeeApi`，按需要将回调改为 `async def`：

```python
import asyncio
from ctpbee import CtpBee, CtpbeeApi

class Strategy(CtpbeeApi):
    async def on_init(self, ready):
        self.info("ready")

    async def on_tick(self, tick):
        await asyncio.sleep(0)  # 可以在此等待异步数据服务
        self.info((tick.datetime, tick.last_price))

app = CtpBee("async", __name__, engine_method="async")
app.add_extension(Strategy("strategy"))
# 按现有方式加载 CONNECT_INFO、MD_FUNC、TD_FUNC 等柜台配置。
# app.config.from_mapping(...)

app.run()  # 持续运行，Windows Ctrl+C / Ctrl+Break 会清理退出
```

已有事件循环时使用明确的生命周期：

```python
await app.start()  # 等价于 await app.start_async()
try:
    await app.wait_async()  # 等待停止；引擎故障会向调用方抛出
finally:
    await app.aclose()  # await app.release() 也可以
```

`start()` 在 async 模式下返回协程，必须等待。不要只写
`asyncio.run(app.start())` 后结束循环；实时运行应使用 `run_async()`。
回测的 `await app.start()` 会等待整个回测结束并返回 trader，随后可调用现有 `get_result()`。
并发启动同一个回测共享一次回放，完成后重复等待不会重放数据。
控制台退出的两种引擎通用说明见 [Windows Ctrl+C 退出](console-shutdown.md)。

## 事件、状态和下单

- 一个应用按接收顺序串行处理事件，先更新 Recorder 和持仓，再按顺序等待工具与策略。
  不会为每条行情创建独立策略任务，因此同一策略不会被并发重入。
- 行情队列与可靠事件队列分别有上限，按接收序号合并消费。行情过载只丢旧行情，
  订单、成交、账户、持仓和初始化事件不会被行情挤掉。
- 可靠队列超限时保留已接收事件及触发超限的那条，停止接收后续事件、禁用新单并关闭引擎，
  `wait_async()` / `aclose()` 抛出 `AsyncEngineOverflow`。恢复时应补查柜台状态。
- `self.action.buy_open(...)` 等下单接口保持直接同步调用，不需要 `await`，不会绕经任务队列。
  委托回报仍通过事件队列进入异步 Recorder，状态按事件推进。
- 回测每条输入都等待其回调及回调引出的委托事件处理完成，再推进下一条，避免未来行情提前进入。
  现有列表和生成器来源均可使用，外部异步数据源尚未纳入 `add_data`。
- 同步回调直接在循环中执行；异步回调会被等待。同步重计算、阻塞 I/O 应由调用方移到执行器。
  `current_app` 在异步策略任务及其子任务中按应用隔离。
- 回调异常会被记录并隔离；Recorder 自身状态更新失败会停止引擎。可以设置回调超时。

## 工具、暂停与关闭

`Tool.add_func` / `subscribe` 支持异步回调，按注册顺序等待，单个钩子失败不影响其余钩子。
`suspend_extension`、`enable_extension`、路由和初始化一次语义继续有效。

`await app.flush_async()` 等待当前事件及其引出的事件处理完毕，适合测试和外部协调；
不能在策略回调里等待它。回调内停止应用使用 `self.app.stop()`，由引擎在回调结束后清理。
重载应在策略回调之外 `await app.reload()`。

关闭会取消定时任务、停止原生接口、断开信号并等待已接收事件处理完成；
调用方取消关闭等待不会取消实际清理。超过关闭时限会取消尚未完成的回调并显式报错。
原生接口连接和关闭在执行器中完成；启动被取消时会等待原生初始化返回后再清理。
原生适配器自身仍需能够结束连接和关闭操作。

实时应用关闭后需要新建应用实例；日常重连使用 `await app.reload()`。
通过应用注册表删除异步应用时使用 `await del_app(name)`。
所有引擎操作应在其所属循环中完成，跨线程请求停止可使用 `app.stop()`。

## Redis 中继

选择 `work_mode=Mode.DISPATCHER` 后，引擎自动使用 `AsyncDispatcher`，监听和行情发布均为协程任务。
需要 `redis.asyncio`，可安装：

```bash
pip install -e ".[async]"
```

通道键、UDDR/DDDR 协议、订单索引映射与现有中继兼容。Redis 发布失败会告警，恢复后继续；
中继保留原先的尽力发布语义，不提供持久化确认。关闭时可丢弃尚未发布的旧行情。
thread 和 async 中继都会在 CTP 行情/交易账户连接前完成 Redis 启动检查：`PING`、
`PUBSUB NUMSUB TICK_KERNEL`，以及订单上行通道的 `SUBSCRIBE` 确认。
检查失败、权限不足或订阅确认超时会立即终止启动，异常包含 Redis 地址和原始原因，
不会等到账户启动后才第一次尝试订单订阅。成功后沿用已确认的订阅连接，运行中断线仍自动重连。
订阅监听使用带等待时限的读取；正常空闲无需重连。`Mode.API` 不要求 Redis。
thread 和 async 中继均按行情通道 `TICK_KERNEL` 的订阅人数控制入队：有人订阅才缓存发送，
无人订阅直接丢弃；检测到断开或 Redis 故障时清空待发队列，恢复连接不补发旧 tick。
订阅检查在后台执行，默认间隔 0.5 秒；行情回调不会查询 Redis。
客户端使用 `SUBSCRIBE TICK_KERNEL`（现有 local 行情接口的订阅方式）；仅连接 Redis 或订阅
订单通道不算行情订阅，`PSUBSCRIBE` 模式订阅不计入人数。
每次行情发布返回零接收者也会立即关闭入队并清空积压。
异步检查使用状态版本排除过期的正向响应；发布成功的旧确认不能重新打开已关闭的入队。
thread 清理积压时先在短锁内更换队列，随后在锁外丢弃旧队列，避免阻塞行情回调。
此规则仅针对外部转发行情，本地 recorder 和策略仍照常处理行情。
发单返回的 `gateway.order_id` 会归一化为裸订单号，与回报及撤单使用同一客户索引映射；
测试接口也按真实柜台约定返回本地订单号。

## 配置

| 配置 | 默认值 | 含义 |
|---|---:|---|
| `ASYNC_TICK_QUEUE_SIZE` | 100000 | tick/bar 队列上限，满时丢最旧行情 |
| `ASYNC_EVENT_QUEUE_SIZE` | 10000 | 可靠事件队列上限，超限显式停止 |
| `ASYNC_BATCH_SIZE` | 1024 | 至多处理这么多事件后主动让出循环 |
| `ASYNC_CALLBACK_TIMEOUT` | `None` | 单次异步回调的秒数上限；同步阻塞代码无法抢占 |
| `ASYNC_SHUTDOWN_TIMEOUT` | 10 | 等待已接收回调排空的秒数上限 |
| `ASYNC_REDIS_TIMEOUT` | 5 | Redis 连接和命令超时 |
| `ASYNC_RECONNECT_INTERVAL` | 5 | Redis 监听重连间隔 |
| `RELAY_SUBSCRIBER_INTERVAL` | 0.5 | thread / async 行情中继的订阅状态检查间隔（秒，须有限且大于零） |
| `RELAY_STARTUP_TIMEOUT` | 5 | async 启动检查总时限；thread 网络读写及订阅确认时限（秒）；thread 后续 Redis 命令也使用该读写时限 |
| `REFRESH_INTERVAL` | 3 | 原有账户查询间隔，支持小数秒 |
| `TIMER_INTERVAL` | 1 | 每应用定时回调间隔，支持小数秒 |

异步引擎不订阅其他 thread 引擎广播的全局 timer，避免多个应用重复触发定时回调。

启动后通过 `app.async_engine.stats` 查看接收量、行情丢弃量和两个队列的积压。
`app.async_engine.failure` 记录导致停止的故障。

## 验证

`python tests/test_async_engine.py` 覆盖跨线程投递、混合回调、直接下单、可靠事件隔离、
超限停止、定时查询、工具钩子、重载、取消、关闭超时、任务局部上下文、Redis 协议、
并发回测启动和同步/异步回测结果对比。均使用模拟 CTP/Redis；真实柜台和 Redis 服务尚未联调。
