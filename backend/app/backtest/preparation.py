"""Market-data preparation boundary; execution remains fully offline."""
from datetime import UTC, datetime

from app.backtest.data import (
    BacktestInput, HistoricalDataset, InstrumentKey, normalize_period, validate_account_settings,
)
from app.market_data.loader import HistoryLoader
from app.providers.base import MarketDataProvider
from app.providers.bybit_risk import historical_risk, validate_marks
from app.trading import AccountConfig


async def prepare_backtest_input(
    loader: HistoryLoader, provider: MarketDataProvider, *,
    instrument: InstrumentKey, warmup_start: datetime, start: datetime, end: datetime,
    config: AccountConfig,
) -> BacktestInput:
    """Load once, freeze history/config, and return a reusable offline input.

    The caller owns provider/HTTP lifecycle and supplies instrument specifications.
    Future end dates are rejected rather than silently truncated by HistoryLoader.
    Missing trading periods remain gaps; no fabricated candles or funding events.
    """
    warmup_start, start, end = normalize_period(instrument, warmup_start, start, end)
    if end > datetime.now(UTC):
        raise ValueError("Backtest end must not be in the future")
    # Detach the mutable config (including risk tiers) before the first await.
    config = AccountConfig.model_validate(config.model_dump())
    validate_account_settings(instrument, config)
    if config.historical_risk and not callable(getattr(provider, "_get", None)):
        raise ValueError("Historical risk requires a Bybit risk-capable provider")
    rows = await loader.load(provider, instrument.exchange, instrument.market, instrument.symbol,
                             instrument.base_timeframe, warmup_start, end)
    if not any(row.open_time >= start and row.close_time <= end for row in rows):
        raise ValueError("No complete trading candles in period")

    marks, funding = {}, {}
    if config.historical_risk:
        marks, funding = await historical_risk(provider, instrument.symbol, start, end)
        # Match Replay's stricter 1m historical mark coverage on Bybit Linear.
        validate_marks(marks, start, end)

    dataset = HistoricalDataset.from_history(
        instrument=instrument, warmup_start=warmup_start, start=start, end=end,
        candles=rows, marks=marks, funding=funding,
    )
    return BacktestInput.from_config(dataset, config)
