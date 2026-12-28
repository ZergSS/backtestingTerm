"""Optional read-only public history smoke test; all orders are virtual."""
import argparse
import asyncio
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D
import os
import ssl
from time import perf_counter

import certifi
import httpx

from app.backtest.data import InstrumentKey, StrategySpec
from app.backtest.preparation import prepare_backtest_input
from app.backtest.reporting import build_report
from app.backtest.runner import Close, Strategy, Submit, run_backtest
from app.cache.candles import CandleCache
from app.market_data.loader import HistoryLoader
from app.providers.bybit import BybitProvider
from app.providers.moex import MoexProvider
from app.providers.network import ReliableTransport, RequestPacer, bybit_verify
from app.trading import AccountConfig, OrderRequest


class PaperRoundTrip(Strategy):
    """Fixed smoke-test scenario, not an investment strategy."""
    def __init__(self, side, margin):
        self.side = side
        self.margin = margin

    def on_bar(self, c):
        if c.index == 0:
            return [Submit(request=OrderRequest(side=self.side, margin=self.margin))]
        if c.index == 1 and c.positions:
            return [Close(position_id=c.positions[0].id)]


async def run(args):
    bybit = args.exchange == "bybit"
    instrument = InstrumentKey(exchange=args.exchange, market="linear" if bybit else "shares",
                               symbol="BTCUSDT" if bybit else "SBER")
    start = datetime.combine(args.date, time.min, tzinfo=UTC)
    end = start+timedelta(days=1)
    if end > datetime.now(UTC):
        raise ValueError("Choose a completed UTC day")
    if args.historical_risk and not bybit:
        raise ValueError("Historical risk is only supported for Bybit Linear")

    # Explicit smoke-test values, not verified historical instrument specifications.
    config = (AccountConfig(balance=D(10000), max_leverage=D(1), historical_risk=args.historical_risk)
              if bybit else AccountConfig(balance=D(100000), max_leverage=D(1),
                                          quantity_step=D(10), min_quantity=D(10), price_step=D(".01")))
    margin = D(1000 if bybit else 10000)
    context = ssl.create_default_context(cafile=certifi.where())
    if not bybit and os.getenv("MOEX_CA_BUNDLE"):
        context.load_verify_locations(cafile=os.environ["MOEX_CA_BUNDLE"])
    if bybit:
        context = bybit_verify(context)
    t = perf_counter()
    async with httpx.AsyncClient(
        base_url="https://api.bybit.com" if bybit else "https://iss.moex.com",
        timeout=30, transport=ReliableTransport(RequestPacer(.1), verify=context),
    ) as client:
        provider = BybitProvider(client) if bybit else MoexProvider(client)
        prepared = await prepare_backtest_input(
            HistoryLoader(CandleCache()), provider, instrument=instrument,
            warmup_start=start, start=start, end=end, config=config)
    print(f"History: {instrument.exchange.value}/{instrument.symbol}, "
          f"{len(prepared.dataset.candles)} candles, {perf_counter()-t:.3f}s")
    if args.paper_round_trip and len(prepared.dataset.candles) < 3:
        raise ValueError("Paper round trip requires at least three observed candles")
    factory = (lambda: PaperRoundTrip(args.paper_round_trip, margin)) if args.paper_round_trip else Strategy
    spec = StrategySpec.from_parameters("public-history-smoke", "1",
        {"paper_side": args.paper_round_trip, "scenario_margin": margin if args.paper_round_trip else None})
    t = perf_counter()
    first = run_backtest(prepared, factory, strategy_spec=spec)
    again = run_backtest(prepared, factory, strategy_spec=spec)
    report = build_report(first)
    assert first == again
    assert report.to_json() == build_report(again).to_json()
    if args.paper_round_trip and len(first.trades) != 1:
        raise RuntimeError(f"Expected one virtual round trip, got {len(first.trades)}; "
                           f"orders={first.orders}, commands={first.command_log}")
    print(f"Offline repeat: {first.processed_bars} candles/run, {len(first.trades)} virtual trades, "
          f"{len(first.equity_history)} equity points, {perf_counter()-t:.3f}s")
    print(f"Equity: {first.final_state['equity']}; input: {first.input_id}; run: {first.run_id}")
    print("PASS: identical offline results (scenario parameters; no real orders)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exchange", choices=("bybit", "moex"), required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="Closed UTC day YYYY-MM-DD")
    parser.add_argument("--paper-round-trip", choices=("long", "short"),
                        help="Optional single virtual trade with fixed scenario parameters")
    parser.add_argument("--historical-risk", action="store_true", help="Load Bybit Mark Price and Funding")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
