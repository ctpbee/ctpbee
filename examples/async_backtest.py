"""Offline asyncio backtest. Run from the repository: python -m examples.async_backtest"""
import asyncio
from datetime import datetime, timedelta

from ctpbee import CtpBee, CtpbeeApi
from ctpbee.constant import ContractData, Exchange


class Strategy(CtpbeeApi):
    async def on_init(self, ready):
        self.bar_count = 0

    async def on_bar(self, bar):
        # Replace this yield with actual asynchronous I/O if needed.
        await asyncio.sleep(0)
        self.bar_count += 1
        if self.bar_count == 1:
            self.action.buy_open(bar.close_price, 1, bar)
        elif self.bar_count == 4:
            self.action.cover(bar.close_price, 1, bar)


async def main():
    app = CtpBee("async_demo", "ctpbee", engine_method="async")
    app.config.from_mapping({
        "PATTERN": "looper", "LOG_OUTPUT": False,
        "LOOPER": {
            "initial_capital": 1000000,
            "size_map": {"ag2612.SHFE": 15},
            "margin_ratio": {"ag2612.SHFE": 0.1},
            "commission_ratio": {"ag2612.SHFE": {"close": 0.0001, "close_today": 0.0002}},
        },
    })
    app.add_local_contract(ContractData(symbol="ag2612", exchange=Exchange.SHFE,
                                         size=15, pricetick=1, net_position=False))
    strategy = Strategy("demo")
    app.add_extension(strategy)
    start = datetime(2026, 11, 6, 9)
    app.add_data([dict(local_symbol="ag2612.SHFE", datetime=start + timedelta(minutes=i),
                       open_price=5000+i, close_price=5000+i, high_price=5001+i,
                       low_price=4999+i, volume=10) for i in range(6)])
    trader = await app.run_async()
    print("bars={}, trades={}, balance={:.2f}".format(
        strategy.bar_count, len(trader.get_trades()), trader.account.balance))


if __name__ == "__main__":
    asyncio.run(main())
