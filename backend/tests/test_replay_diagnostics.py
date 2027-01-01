from datetime import UTC, datetime, timedelta

from app.replay.diagnostics import Journal


def test_recent_tail_and_incremental_retention():
    start = datetime(2025, 1, 1, tzinfo=UTC)
    journal = Journal(retain=3)
    for i in range(5):
        journal.append(time=start+timedelta(minutes=i))
    recent = journal.page(start+timedelta(minutes=3),None,2)
    assert [r["seq"] for r in recent["rows"]] == [3,4]
    assert recent["reset"] and recent["truncated"]
    incremental = journal.page(start+timedelta(minutes=4),3,1)
    assert [r["seq"] for r in incremental["rows"]] == [4]
    assert incremental["more"] and not incremental["reset"]
    assert journal.page(start+timedelta(minutes=4),4,1)["next"] == 5
    recovered = journal.page(start+timedelta(minutes=4),0,1)
    assert recovered["reset"] and recovered["truncated"]
    assert recovered["next"] == 5
    before = journal.page(start,None,2)
    assert not before["rows"] and before["next"] == 2


def test_same_bar_entry_and_protection_exit_and_observation_failure():
    from types import SimpleNamespace
    from decimal import Decimal
    from unittest.mock import patch
    from app.replay.diagnostics import ReplayDiagnostics

    start = datetime(2025, 1, 1, tzinfo=UTC)
    finish = start+timedelta(minutes=1)
    candle = SimpleNamespace(open_time=start, close_time=finish)
    trade = dict(order_id="lot", opened_at=finish, closed_at=finish, side="short",
                 entry=Decimal(100), exit=Decimal(101), quantity=Decimal(1),
                 net_pnl=Decimal(-1), reason="stop_loss")
    execution = SimpleNamespace(account=SimpleNamespace(positions={}, trades=[trade]), command_log=[])
    diag = ReplayDiagnostics(60)
    diag.capture(execution,candle,())
    assert [(e["kind"],e["price"]) for e in diag.events.items]==[("entry","100"),("exit","101")]
    assert diag.events.items[-1]["reason"]=="stop_loss"
    diag.capture(execution,candle,())
    assert len(diag.events.items)==2
    with patch.object(diag,"_capture",side_effect=RuntimeError("observation only")):
        diag.capture(execution,candle,())
    assert diag.error and len(diag.events.items)==2


def test_visual_signal_available_after_gap_not_backdated():
    from app.backtest.data import InstrumentKey
    from app.models.market import Timeframe
    from app.replay.diagnostics import ReplayDiagnostics
    from app.backtest.runner import StrategyExecution
    from app.strategies.sdk import StrategyEnvironment
    from app.strategies.visual import VisualStrategy
    from app.technical.api import PeriodSpec
    from app.trading import AccountConfig
    from test_backtest_runner import START, MIN, bar
    from test_strategy_service import visual

    instrument = InstrumentKey(exchange="bybit",market="linear",symbol="BTCUSDT")
    definition = visual().definition.model_copy(update={"signal_timeframe":Timeframe.M5,
        "indicators":(PeriodSpec(id="ema",kind="ema",period=1),)})
    diag = ReplayDiagnostics(60,definition.indicators)
    env = StrategyEnvironment(instrument,Timeframe.M5,START)
    execution = StrategyExecution(instrument,AccountConfig(),START,(),
                                  lambda:VisualStrategy(env,definition,observer=diag.observe_visual))
    execution.advance(bar(0,100))
    assert not diag.samples.items
    execution.advance(bar(11,110))
    sample = diag.samples.items[0]
    assert sample["signal_close"] == START+5*MIN
    assert sample["bar_open"] == START+11*MIN
    assert sample["time"] == START+12*MIN
    assert sample["values"]["ema"]["value"] == 100
    assert not diag.samples.page(START+10*MIN,None,10)["rows"]
