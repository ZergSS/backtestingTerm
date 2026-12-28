"""CSV exports of immutable replay snapshots, independent of HTTP."""
import csv
from io import StringIO
from datetime import datetime
from decimal import Decimal

from app.statistics import report, equity_statistics

TRADE_FIELDS = ("order_id", "side", "opened_at", "closed_at", "entry", "exit",
                "quantity", "margin", "leverage", "entry_liquidity", "entry_fee",
                "exit_fee", "funding_paid", "gross_pnl", "net_pnl",
                "bankruptcy_adjustment", "mae", "mfe", "reason")
EQUITY_FIELDS = ("time", "equity", "balance", "drawdown", "drawdown_pct")
METADATA_FIELDS = ("exchange", "market", "symbol", "currency", "as_of")


def cell(value):
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    # Protect spreadsheet readers from formula injection in text fields.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + value
    return value


def write_csv_rows(stream, fields, rows, metadata, *, metadata_fields=METADATA_FIELDS):
    """Write rows to a caller-owned text stream without materializing the CSV."""
    columns = (*metadata_fields, *fields)
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: cell(row.get(k, metadata.get(k))) for k in columns})


def csv_rows(fields, rows, metadata, *, metadata_fields=METADATA_FIELDS):
    """UTF-8 BOM, RFC-style CSV quoting, dot decimal separator."""
    stream = StringIO()
    write_csv_rows(stream, fields, rows, metadata, metadata_fields=metadata_fields)
    return stream.getvalue().encode("utf-8-sig")


def statistics_rows(result, sample_count):
    for scope in ("overall", "long", "short"):
        yield from ({"scope": scope, "metric": k, "value": v}
                    for k, v in result[scope].items())
    yield from ({"scope": "account", "metric": k, "value": v}
                for k, v in result.items() if k not in ("overall", "long", "short", "curve"))
    yield {"scope": "account", "metric": "sample_count", "value": sample_count}


def export_csv(kind, trades, points, initial_balance, metadata, annual_periods=365, timezone="UTC"):
    if kind == "trades":
        return csv_rows(("execution_number", *TRADE_FIELDS),
                        ({"execution_number": i, **trade} for i, trade in enumerate(trades, 1)), metadata)
    if kind == "equity":
        return csv_rows(EQUITY_FIELDS, equity_statistics(points)["curve"], metadata)
    if kind == "statistics":
        result = report(trades, points, initial_balance, annual_periods, timezone)
        return csv_rows(("scope", "metric", "value"), statistics_rows(result, len(points)), metadata)
    raise ValueError("Unsupported export kind")

