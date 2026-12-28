"""Common execution-model factory and equity recording for Replay and Backtest."""
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal as D

from app.inverse import InverseEngine
from app.moex_futures import MoexFuturesEngine
from app.spot import SpotEngine
from app.statistics import EquityPoint
from app.trading import AccountConfig, TradingEngine


def create_trading_engine(market: str | None, config: AccountConfig, now: datetime,
                          mark: D | None = None,
                          *, order_id_factory: Callable[[], str] | None = None) -> TradingEngine:
    # Preserve the existing Replay default (Linear) when no stream spec is present.
    model = {
        "linear": TradingEngine,
        "spot": SpotEngine,
        "inverse": InverseEngine,
        "shares": TradingEngine,
        "futures": MoexFuturesEngine,
    }.get(market, TradingEngine)
    engine = model(config, now, mark)
    if order_id_factory is not None:
        engine.order_id_factory = order_id_factory
    return engine


def equity_point(account: TradingEngine, time: datetime) -> EquityPoint:
    balance = account.cash + sum((p.margin for p in account.positions.values()), D(0))
    return EquityPoint(time, account.equity(), balance)
