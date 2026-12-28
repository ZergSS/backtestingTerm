from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.statistics import EquityPoint, daily_ratios, report, trade_statistics
from app.trading import AccountConfig, OrderRequest, TradingEngine
from app.spot import SpotEngine
from app.inverse import InverseEngine
from app.moex_futures import MoexFuturesEngine
from app.models.market import Candle

NOW = datetime(2024, 1, 1, tzinfo=UTC)


def points(values):
    return [EquityPoint(NOW + timedelta(days=i), D(v), D(v))
            for i, v in enumerate(values)]


def test_trade_metrics_and_direction_breakdown():
    trades = [dict(side=side, net_pnl=D(v), entry_fee=D(1), exit_fee=D(1),
                   funding_paid=D(".5"), opened_at=NOW,
                   closed_at=NOW+timedelta(minutes=2), mae=D(3), mfe=D(8))
              for side, v in [("long", 20), ("short", 10), ("long", -5),
                              ("short", -10), ("long", 0)]]
    r = report(trades, points([1000, 1015]), D(1000))
    a = r["overall"]
    assert a["net_profit"] == 15
    assert a["gross_profit"] == 30
    assert a["gross_loss"] == 15
    assert a["profit_factor"] == 2
    assert a["win_rate"] == 40
    assert a["expectancy"] == 3
    assert a["payoff_ratio"] == 2
    assert a["max_consecutive_wins"] == 2
    assert a["max_consecutive_losses"] == 2
    assert a["breakeven"] == 1
    assert a["commissions"] == 10
    assert a["funding"] == D("2.5")
    assert a["average_duration_seconds"] == 120
    assert a["average_mae"] == 3
    assert a["average_mfe"] == 8
    assert r["long"]["net_profit"] == 15
    assert r["short"]["net_profit"] == 0
    assert r["return_pct"] == D("1.5")


def test_drawdown_uses_running_peak():
    r = report([], points([1000, 1200, 900, 1100, 1300, 1170]), D(1000))
    assert r["max_drawdown"] == 300
    assert r["max_drawdown_pct"] == 25
    assert r["curve"][-1]["drawdown"] == 130
    assert r["curve"][-1]["drawdown_pct"] == 10
    assert r["recovery_factor"] == D(170)/300


def test_daily_ratios_known_returns():
    # +10%, -10%, +10%; final observed day is excluded.
    r = daily_ratios(points(["100", "110", "99", "108.9", "1"]), annual_periods=252)
    returns = [D(".1"), D("-.1"), D(".1")]
    mean = sum(returns)/3
    sd = (sum((x-mean)**2 for x in returns)/2).sqrt()
    downside = (D(".01")/3).sqrt()
    assert r["daily_return_count"] == 3
    assert float(r["sharpe_ratio"]) == pytest.approx(float(mean/sd*D(252).sqrt()))
    assert float(r["sortino_ratio"]) == pytest.approx(float(mean/downside*D(252).sqrt()))


def test_empty_and_undefined_metrics():
    a = trade_statistics([])
    for field in ("profit_factor", "win_rate", "expectancy", "average_mae"):
        assert a[field] is None
    r = report([], [], D(1000))
    assert r["return_pct"] == 0
    assert r["max_drawdown"] == 0
    assert r["sharpe_ratio"] is None
    assert r["sortino_ratio"] is None


def test_constant_returns_and_nonpositive_equity():
    r = daily_ratios(points([100, 110, 121, 133]))
    assert r["sharpe_ratio"] is None
    assert r["sortino_ratio"] is None
    r = daily_ratios(points([100, 0, 100, 110, 120]))
    assert r["sharpe_ratio"] is None


def bar(i, op=100, hi=100, lo=100, close=100):
    return Candle(open_time=NOW+timedelta(minutes=i),
                  close_time=NOW+timedelta(minutes=i+1),
                  open=op, high=hi, low=lo, close=close, volume=10)


@pytest.mark.parametrize("model,extra,margin,leverage,mae,mfe", [
    (TradingEngine, {}, "100", 2, "10", "20"),
    (TradingEngine, {"margin_mode":"cross"}, "100", 2, "10", "20"),
    (SpotEngine, {}, "200", 1, "10", "20"),
    (SpotEngine, {"quantity_step":D(2), "min_quantity":D(2)}, "200", 1, "10", "20"),
    (InverseEngine, {"quantity_step":D(1), "min_quantity":D(1)}, ".02", 1,
     str(D(2)*(1/D(95)-1/D(100))), str(D(2)*(1/D(100)-1/D(110)))),
    (MoexFuturesEngine, {"contract_margin":D(10), "tick_value":D(2),
                        "price_step":D(1), "quantity_step":D(1), "min_quantity":D(1)},
     "2", 1, "20", "40"),
])
def test_excursions_and_closed_equity(model, extra, margin, leverage, mae, mfe):
    a = model(AccountConfig(fee_rate=D(0), **extra), NOW, D(100))
    order = a.submit(OrderRequest(side="long", margin=D(margin), leverage=leverage), NOW)
    a.on_candle(bar(0))
    a.on_candle(bar(1, hi=110, lo=95))
    a.request_close(NOW+timedelta(minutes=2), order.id)
    # Exit at open: later extrema must not be attributed to closed position.
    a.on_candle(bar(2, op=105, hi=150, lo=50, close=105))
    assert not a.positions
    t = a.trades[-1]
    assert float(t["mae"]) == pytest.approx(float(D(mae)))
    assert float(t["mfe"]) == pytest.approx(float(D(mfe)))
    assert a.snapshot()["equity"] == a.config.balance+t["net_pnl"]

def test_sampled_equity_curve_preserves_exact_metrics_and_final_point():
    history=points([1000,1200,900,1100,1300,1170])
    full=report([],history,D(1000))
    sampled=report([],history,D(1000),curve_stride=3)
    expected=full["curve"][::3]+[full["curve"][-1]]
    assert sampled["curve"]==expected
    assert sampled["max_drawdown"]==300  # low at an omitted chart sample
    assert {k:v for k,v in full.items() if k!="curve"}=={k:v for k,v in sampled.items() if k!="curve"}
    assert report([],[],D(1000),curve_stride=3)["curve"]==[]
