import csv
from io import StringIO
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.statistics import EquityPoint
from app.statistics_export import export_csv

NOW = datetime(2024, 1, 1, tzinfo=UTC)
META = dict(exchange="bybit", market="linear", symbol="BTCUSDT",
            currency="USDT", as_of=NOW)


def rows(kind, trades=(), points=(), metadata=META):
    data = export_csv(kind, trades, points, D(1000), metadata)
    assert data.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(StringIO(data.decode("utf-8-sig"))))


def test_trade_export_includes_all_executions():
    trades = [dict(order_id="same", side="long", net_pnl=D("-0.00000001"),
                   quantity=D(".001"), reason="manual", closed_at=NOW)
              for _ in range(120)]
    result = rows("trades", trades)
    assert len(result) == 120
    assert result[-1]["execution_number"] == "120"
    assert result[0]["net_pnl"] == "-0.00000001"
    assert result[0]["symbol"] == "BTCUSDT"
    assert result[0]["mae"] == ""


def test_equity_export_not_downsampled():
    points = [EquityPoint(NOW + timedelta(minutes=i), D(1000)-i, D(1000))
              for i in range(2100)]
    result = rows("equity", points=points)
    assert len(result) == 2100
    assert D(result[20]["drawdown"]) == 20
    assert D(result[20]["drawdown_pct"]) == 2


def test_statistics_export_scopes_and_undefined_values():
    result = rows("statistics")
    metrics = {(r["scope"], r["metric"]): r["value"] for r in result}
    assert metrics["overall", "trade_count"] == "0"
    assert metrics["overall", "profit_factor"] == ""
    assert metrics["short", "trade_count"] == "0"
    assert metrics["account", "initial_balance"] == "1000"


def test_text_formula_escaping():
    result = rows("trades", [dict(order_id="=1+1", reason="manual")])
    assert result[0]["order_id"] == "'=1+1"


def test_unknown_export_kind():
    with pytest.raises(ValueError, match="Unsupported"):
        rows("unknown")
