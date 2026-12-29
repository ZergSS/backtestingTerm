"""Integration demo only, not a trading recommendation."""
from backtesting import Strategy


def direction(current, previous):
    return 1 if current > previous else -1 if current < previous else 0


class MyStrategy(Strategy):
    def init(self):
        pass

    def next(self):
        if len(self.data.Close) < 2:
            return
        signal = direction(self.data.Close[-1], self.data.Close[-2])
        if self.position:
            if (self.position.is_long and signal < 0) or (self.position.is_short and signal > 0):
                self.position.close()
        elif signal > 0:
            self.buy(size=1)
        elif signal < 0:
            self.sell(size=1)
