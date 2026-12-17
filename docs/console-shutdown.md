# Windows Ctrl+C 退出

`thread`、`async` 两个引擎均使用 `app.run()` 作为控制台阻塞入口。
它在主线程接收 Ctrl+C，触发清理后返回。Windows 的 Ctrl+Break 也受支持。

```python
from ctpbee import CtpBee

app = CtpBee("ctp", __name__, engine_method="thread")  # 也可以填 "async"
# 按现有方式设置 CONNECT_INFO、MD_FUNC、TD_FUNC，添加策略。

if __name__ == "__main__":
    app.run()
```

异步应用已有事件循环时可以 `await app.run_async()`；循环应在主线程运行，才能自行处理控制台信号。
后台线程里的应用由宿主处理信号，再调用 `app.stop()`。

## 关闭行为

- `thread`：通知账户刷新和维护循环停止，协作等待刷新线程退出，关闭 CTP 与 Redis，
  等待中继工作线程结束并注销信号回调。关闭不再使用 ctypes 强制注入线程异常。
- `async`：取消定时任务，关闭原生接口，停止接收新事件，等待已接收回调完成，关闭 Redis 任务。
  超过配置的关闭时限会取消未完成的回调并报告错误。
- 回测会在当前条处理后停止，保留已回放部分的结果。
- 在原生接口连接过程中收到 Ctrl+C，会在初始化返回后关闭接口，避免后台初始化完成后重新留下连接。
- CTP、mini、Rohon 的行情和交易适配器按底层 API 是否已创建来释放，
  不依赖当前登录或连接状态；连接失败、尚未登录和已经断线时同样执行释放，重复关闭不会二次释放。
- 第一次 Ctrl+C 请求优雅关闭；重复中断会抛出 `KeyboardInterrupt`。运行结束后恢复原有信号处理函数。
- 信号处理器仅记录停止标记，不获取锁或直接执行 `stop()`。thread 在主循环和回测行间检查标记，
  async 使用轻量协程检查后执行清理，避免信号打断 `Event.wait()` 持锁代码时死锁。
- 同一主线程中的多个 `run_async()` 共享进程级信号处理器，一次 Ctrl+C 停止全部应用；
  最后一个应用退出后恢复最初的处理器，应用退出顺序不影响恢复。

Windows 下主线程使用有限超时等待，确保能执行 Python 信号处理器，
不把退出工作拖到解释器等待非 daemon 线程的阶段。
原生适配器仍需能从连接、查询和关闭调用返回。

## 嵌入其他程序

`start()` 保留非阻塞的嵌入用法，不代替宿主的主循环。
控制台脚本应把原先末尾的 `app.start()` 改为 `app.run()`。

主动停止两种引擎都使用 `app.stop()`。使用非阻塞启动时，由调用方完成清理：

```python
# thread
app.stop()
app.release()

# async
app.stop()
await app.aclose()
```

## 验证

`python tests/test_console_shutdown.py` 在独立子进程中检查两个引擎的退出。
Windows 用独立隐藏控制台接收真实 `CTRL_C_EVENT` 和 `CTRL_BREAK_EVENT`，
验证正常退出、接口关闭、信号恢复且无遗留工作线程；也覆盖初始化中断、回测中断、
主动停止和 thread Redis 中继。测试使用模拟柜台与 Redis，不连接实际交易服务。
`python tests/test_native_lifecycle.py` 另用 mock 检查六个适配器的释放、重复关闭及连接失败路径。
`python tests/test_review_regressions.py` 检查持锁时的信号重入、并行应用乱序退出、
一次信号停止全部应用，以及本地订单号、撤单和客户索引的一致性。
