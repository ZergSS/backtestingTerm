"""Opt-in real Docker acceptance on the user's Linux machine; no real orders."""
import argparse
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import perf_counter

from app.backtest.data import BacktestInput, HistoricalDataset, InstrumentKey
from app.models.market import Candle
from app.strategies.isolated.host import run_isolated
from app.strategies.isolated.protocol import SandboxError
from app.strategies.isolated.transport import DEFAULT_IMAGE
from app.trading import AccountConfig

GOOD_SOURCE = """
from app.strategies.sdk import SignalStrategy, OrderRequest, Submit, Close
from decimal import Decimal
class Demo(SignalStrategy):
    def on_signal_warmup(self, bar):
        self.last = bar.candle.close
    def on_signal(self, context):
        assert self.last > 0
        if not context.account.positions and context.index == 2:
            return [Submit(request=OrderRequest(side="long", margin=Decimal("10")))]
        if context.account.positions:
            return [Close(position_id=context.account.positions[0].id)]
"""

CHECK_SOURCE = """
from app.strategies.sdk import SignalStrategy
import os, socket
class Check(SignalStrategy):
    def __init__(self, environment):
        super().__init__(environment)
        assert os.getuid() == 65532
        assert not os.path.exists('/var/run/docker.sock')
        assert not os.path.exists('/app/.env')
        assert not any(k in os.environ for k in ('POSTGRES_PASSWORD','BYBIT_API_KEY','MOEX_CA_BUNDLE'))
        assert {name for _, name in socket.if_nameindex()} == {'lo'}
        try:
            with open('/opt/runner/test-write', 'w') as f:
                f.write('unexpected')
        except OSError:
            pass
        else:
            raise RuntimeError('runner filesystem writable')
    def on_signal(self, context):
        return None
"""

TIMEOUT_SOURCE = """
from app.strategies.sdk import SignalStrategy
class Forever(SignalStrategy):
    def on_signal(self, context):
        while True:
            pass
"""

FLOOD_SOURCE = """
from app.strategies.sdk import SignalStrategy
import os
class Flood(SignalStrategy):
    def on_signal(self, context):
        os.write(1, b'x' * 100000)
"""

WARMUP_SOURCE = """
from app.strategies.sdk import SignalStrategy, Submit, OrderRequest
class IllegalWarmup(SignalStrategy):
    def on_signal_warmup(self, bar):
        return [Submit(request=OrderRequest(side='long', margin=1))]
"""


def fixture():
    start = datetime(2025, 12, 1, tzinfo=UTC)
    minute = timedelta(minutes=1)
    rows = [Candle(open_time=start+i*minute, close_time=start+(i+1)*minute,
                   open=100+i, high=102+i, low=99+i, close=101+i, volume=1)
            for i in range(-2, 8)]
    data = HistoricalDataset.from_history(
        instrument=InstrumentKey(exchange="bybit", market="linear", symbol="BTCUSDT"),
        warmup_start=start-2*minute, start=start, end=start+8*minute, candles=rows)
    return BacktestInput.from_config(data, AccountConfig(balance=Decimal("1000")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    args = parser.parse_args()
    inputs = fixture()
    def run(source):
        return run_isolated(inputs, source, image=args.image, signal_timeframe="1m", total_seconds=60)

    begin = perf_counter()
    first, repeat = run(GOOD_SOURCE), run(GOOD_SOURCE)
    assert first.processed_bars == 8 and len(first.trades) == 1
    assert first.run_id == repeat.run_id and first.final_state == repeat.final_state
    print("PASS: isolated SDK commands and deterministic economic result")
    assert run(CHECK_SOURCE).processed_bars == 8
    print("PASS: uid, isolated network, no Docker socket or backend secrets, read-only filesystem")
    for title, source, expected in (
        ("infinite loop", TIMEOUT_SOURCE, "time limit"),
        ("oversized output", FLOOD_SOURCE, "byte limit"),
        ("warmup trading", WARMUP_SOURCE, "Warmup must not"),
    ):
        try:
            run(source)
        except SandboxError as exc:
            assert expected.lower() in str(exc).lower(), (title, str(exc))
            print("PASS: rejected", title)
        else:
            raise AssertionError("Unexpected success: " + title)
    print(f"PASS: Docker isolated strategy smoke ({perf_counter()-begin:.2f}s); no real orders")


if __name__ == "__main__":
    main()
