"""Complete offline report and exports, using the same analytics as Replay."""
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Context, Decimal as D, ROUND_HALF_EVEN, localcontext
import json
from pathlib import Path
from io import StringIO

from app.backtest.runner import BacktestRun
from app.models.market import Exchange
from app.statistics import report
from app.statistics_export import (
    EQUITY_FIELDS, METADATA_FIELDS, TRADE_FIELDS, write_csv_rows, statistics_rows,
)
from app.trading import AccountConfig

REPORT_SCHEMA_VERSION = 1
BACKTEST_METADATA_FIELDS = (*METADATA_FIELDS, "base_timeframe", "dataset_id", "input_id",
                            "run_id", "execution_version", "strategy_name", "strategy_version")
ORDER_FIELDS = ("order_number", "order_id", "created_at", "status", "reason",
                "side", "kind", "margin", "leverage", "price", "stop_loss", "take_profit",
                "sl_mode", "tp_mode")
COMMAND_FIELDS = ("command_number", "time", "index", "action", "target_id",
                  "accepted", "reason", "parameters_json")
CSV_KINDS = ("trades", "equity", "statistics", "orders", "commands")


def _json_value(value):
    if isinstance(value, D):
        if not value.is_finite():
            raise ValueError("Nonfinite decimal in result")
        # Never turn financial Decimal values into binary floats.
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Unsupported report value: {type(value).__name__}")


def json_chunks(value):
    """Serialize canonical JSON in bounded batches (including million-point arrays)."""
    def encode(v):
        return json.dumps(v, default=_json_value, allow_nan=False, sort_keys=True,
                          ensure_ascii=False, separators=(",",":")).encode("utf-8")
    if isinstance(value,dict):
        yield b"{"
        for i,key in enumerate(sorted(value)):
            if i: yield b","
            yield encode(key)+b":"
            yield from json_chunks(value[key])
        yield b"}"
    elif isinstance(value,(list,tuple)):
        yield b"["
        for i in range(0,len(value),2048):
            if i: yield b","
            yield encode(value[i:i+2048])[1:-1]
        yield b"]"
    else:
        yield encode(value)


def report_preview(payload, max_points=5000):
    """Exact statistics and trades, with a bounded equity chart, no other bulky arrays."""
    stats=payload["statistics"]
    curve=stats["curve"]
    stride=max(1,(len(curve)+max_points-3)//(max_points-1))
    sampled=curve[::stride]
    if curve and sampled[-1]!=curve[-1]:
        sampled.append(curve[-1])
    return {"metadata":payload["metadata"],"account":payload["account"],
            "execution":payload["execution"],"statistics":{**stats,"curve":sampled},
            "trades":payload["trades"]}


@dataclass(frozen=True, slots=True)
class BacktestReport:
    metadata: dict
    account_config: dict
    statistics: dict
    account: dict
    execution: dict
    orders: tuple[dict, ...]
    trades: tuple[dict, ...]
    commands: tuple[dict, ...]
    open_positions: tuple[dict, ...]
    pending_orders: tuple[dict, ...]

    def payload(self) -> dict:
        return {
            "metadata": self.metadata, "account_config": self.account_config,
            "statistics": self.statistics, "account": self.account,
            "execution": self.execution, "orders": self.orders,
            "trades": self.trades, "commands": self.commands,
            "open_positions": self.open_positions, "pending_orders": self.pending_orders,
        }

    def to_json(self) -> bytes:
        return json.dumps(self.payload(), default=_json_value, allow_nan=False,
                          sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def csv(self, kind: str) -> bytes:
        stream=StringIO()
        self.write_csv(kind,stream)
        return stream.getvalue().encode("utf-8-sig")

    def write_csv(self, kind: str, stream):
        meta = self.metadata
        if kind == "trades":
            fields = (("execution_number", "side", "opened_at", "closed_at", "entry", "exit", "quantity",
                       "gross_pnl", "commission", "net_pnl", "reason") if meta.get("engine")=="backtesting"
                      else ("execution_number", *TRADE_FIELDS))
            rows = self.trades
        elif kind == "equity":
            fields, rows = EQUITY_FIELDS, self.statistics["curve"]
        elif kind == "statistics":
            fields = ("scope", "metric", "value")
            rows = list(statistics_rows(self.statistics, meta["sample_count"]))
            rows.extend({"scope": "account_state", "metric": k, "value": v}
                        for k, v in self.account.items())
            rows.extend({"scope": "execution", "metric": k, "value": v}
                        for k, v in self.execution.items() if k != "order_status")
            rows.extend({"scope": "order_status", "metric": k, "value": v}
                        for k, v in self.execution["order_status"].items())
        elif kind == "orders":
            fields = ORDER_FIELDS
            rows = ({"order_id": o["id"], **o, **o["request"]} for o in self.orders)
        elif kind == "commands":
            fields = COMMAND_FIELDS
            rows = ({**c, "parameters_json": json.dumps(c["parameters"], sort_keys=True,
                                                        separators=(",", ":"), allow_nan=False)}
                    for c in self.commands)
        else:
            raise ValueError("Unsupported backtest export kind")
        write_csv_rows(stream, fields, rows, meta, metadata_fields=BACKTEST_METADATA_FIELDS)


def build_report(run: BacktestRun) -> BacktestReport:
    """Summarize every execution and equity point, without rerunning the strategy."""
    config = AccountConfig.model_validate_json(run.account_config_json)
    exchange = run.instrument.exchange
    is_moex = exchange == Exchange.MOEX
    annual_periods = 252 if is_moex else 365
    timezone = "Europe/Moscow" if is_moex else "UTC"
    currency = ("RUB" if is_moex else
                run.instrument.symbol[:-3] if run.instrument.market == "inverse" else "USDT")

    points = run.equity_history
    if (len(points) != run.processed_bars+1 or not points
            or points[0].time != run.start or points[-1].time != run.observed_through
            or points[0].equity != config.balance
            or points[-1].equity != run.final_state["equity"]
            or len(run.trades) != run.final_state["trade_count"]):
        raise ValueError("Inconsistent backtest result")

    with localcontext(Context(prec=28, rounding=ROUND_HALF_EVEN)):
        stats = report(run.trades, points, config.balance, annual_periods, timezone)
        positions = tuple(deepcopy(run.final_state["positions"]))
        trades = tuple({"execution_number": i, **deepcopy(t)}
                       for i, t in enumerate(run.trades, 1))
        orders = tuple({"order_number": i, **deepcopy(o)}
                       for i, o in enumerate(run.orders, 1))
        pending = tuple(o for o in orders if o["status"] == "pending")
        commands = []
        for i, c in enumerate(run.command_log, 1):
            row = asdict(c)
            row["parameters"] = json.loads(row.pop("parameters_json"))
            commands.append({"command_number": i, **row})

        overall = stats["overall"]
        closed_pnl = overall["net_profit"]
        equity_change = points[-1].equity-config.balance
        open_entry_fees = sum((p["entry_fee"] for p in positions), D(0))
        open_funding = sum((p.get("funding_paid", D(0)) for p in positions), D(0))

        account = dict(
            initial_balance=config.balance, final_cash=run.final_state["cash"],
            final_balance=points[-1].balance, final_equity=points[-1].equity,
            equity_change=equity_change, closed_net_pnl=closed_pnl,
            unrealized_pnl=run.final_state["unrealized_pnl"],
            # Includes the open position valuation/fees/funding and model adjustments.
            # Not synonymous with unrealized PnL.
            equity_change_not_in_closed_trades=equity_change-closed_pnl,
            closed_commissions=overall["commissions"], open_entry_fees=open_entry_fees,
            total_commissions=overall["commissions"]+open_entry_fees,
            closed_funding=overall["funding"], open_funding=open_funding,
            total_funding=overall["funding"]+open_funding,
        )

        status = dict.fromkeys(("pending", "filled", "cancelled", "rejected"), 0)
        status.update(Counter(o["status"] for o in orders))
        execution = dict(
            order_count=len(orders), order_status=status, closed_execution_count=len(trades),
            unique_lots_with_closed_executions=len({t["order_id"] for t in trades}),
            open_position_count=len(positions), pending_order_count=len(pending),
            open_positions_with_close_pending=sum(bool(p["close_pending"]) for p in positions),
            command_count=len(commands), accepted_command_count=sum(c["accepted"] for c in commands),
            rejected_command_count=sum(not c["accepted"] for c in commands),
        )
        spec = run.strategy_spec
        meta = dict(
            report_schema_version=REPORT_SCHEMA_VERSION, dataset_id=run.dataset_id,
            input_id=run.input_id, run_id=run.run_id, execution_version=run.execution_version,
            exchange=exchange.value, market=run.instrument.market, symbol=run.instrument.symbol,
            base_timeframe=run.base_timeframe.value, signal_timeframe=run.effective_signal_timeframe.value,
            currency=currency, warmup_start=run.warmup_start, start=run.start, end=run.end,
            observed_through=run.observed_through, as_of=run.observed_through,
            warmup_bars=run.warmup_bars, processed_bars=run.processed_bars,
            sample_count=len(points), timezone=timezone, annual_periods=annual_periods,
            strategy_name=spec.name if spec else None,
            strategy_version=spec.version if spec else None,
            strategy_parameters=spec.parameters() if spec else None,
        )
        return BacktestReport(meta, config.model_dump(), stats, account, execution,
                              orders, trades, tuple(commands), positions, pending)


def write_report_directory(result: BacktestReport, directory: str | Path):
    """Export a synthetic/local run to new files; never overwrite existing reports."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    names = ("report.json", *(f"{kind}.csv" for kind in CSV_KINDS))
    for name in names:
        if (directory/name).exists():
            raise FileExistsError(directory/name)
    with (directory/"report.json").open("xb") as file:
        for chunk in json_chunks(result.payload()):
            file.write(chunk)
    for kind in CSV_KINDS:
        with (directory/f"{kind}.csv").open("x", encoding="utf-8-sig", newline="") as file:
            result.write_csv(kind,file)
