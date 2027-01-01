"""Read-only Replay observations; no callbacks into user code or market data."""
from collections import deque
from itertools import islice
from math import isfinite
import json
import logging
from uuid import uuid4

RETAIN = 10000
log = logging.getLogger(__name__)


class Journal:
    def __init__(self, retain=RETAIN):
        self.items = deque(maxlen=retain)
        self.sequence = 0

    def append(self, **row):
        self.sequence += 1
        self.items.append({"seq": self.sequence, **row})

    def page(self, as_of, after, limit):
        first = self.items[0]["seq"] if self.items else self.sequence+1
        # A fresh reader receives a useful recent tail, incremental readers
        # never silently skip events unless the retention boundary was crossed.
        reset = after is None or after < first-1 or after > self.sequence
        if reset:
            rows = list(islice((r for r in reversed(self.items) if r["time"] <= as_of), limit+1))
            truncated = len(rows)>limit or first>1
            rows = list(reversed(rows[:limit]))
        else:
            rows = list(islice((r for r in islice(self.items, max(0, after-first+1), None)
                                 if r["time"] <= as_of), limit+1))
            truncated = False
        more = not reset and len(rows)>limit
        rows = rows[:limit]
        return {"rows": rows, "next": rows[-1]["seq"] if rows else (first-1 if reset else after),
                "reset": reset, "truncated": truncated, "more": more}


class ReplayDiagnostics:
    def __init__(self, base_seconds, indicators=()):
        self.id = uuid4().hex
        self.base_seconds = base_seconds
        self.indicators = [spec.model_dump(mode="json") for spec in indicators]
        self.events = Journal()
        self.samples = Journal()
        self.error = None
        self.trades_seen = 0
        self.commands_seen = 0

    def observe_visual(self, context, values):
        # Actual values of the signal evaluated by the visual strategy. If a
        # closed higher bucket becomes known later, locate it at that base close.
        if self.error is not None:
            return
        try:
            self.samples.append(time=context.account.time, bar_open=context.account.candle.open_time,
                                signal_close=context.candle.close_time,
                                values={key:{line:value if value is not None and isfinite(value) else None
                                             for line,value in lines.items()}
                                        for key,lines in values.items()})
        except Exception:
            self.fail()

    def fail(self):
        # Diagnostics must not change an economic result. Retain the prior
        # prefix and expose a distinct error instead of retrying a partial log.
        log.exception("Replay diagnostics failed")
        self.error = "Replay diagnostics unavailable; execution continues"

    def capture(self, execution, candle, pending):
        """Collect once per consumed base candle, including same-bar exits.
        Only actual account records create fill markers. Intrabar order of
        independent fills is not implied by the journal.
        """
        if self.error is not None:
            return
        try:
            self._capture(execution, candle, pending)
        except Exception:
            self.fail()

    def _capture(self, execution, candle, pending):
        account = execution.account
        trades = account.trades[self.trades_seen:]
        self.trades_seen = len(account.trades)
        base = dict(time=candle.close_time, bar_open=candle.open_time)
        entry_ids = set()
        for p in list(account.positions.values()):
            if p.opened_at == candle.close_time:
                entry_ids.add(p.order_id)
                self.events.append(**base, kind="entry", action="Fill", target_id=p.order_id,
                                   side=p.side, price=str(p.entry))
        for trade in trades:
            pid = trade["order_id"]
            if trade["opened_at"] == candle.close_time and pid not in entry_ids:
                entry_ids.add(pid)
                self.events.append(**base, kind="entry", action="Fill", target_id=pid,
                                   side=trade["side"], price=str(trade["entry"]))
            self.events.append(**base, kind="exit", action="Exit", target_id=pid,
                               side=trade["side"], price=str(trade["exit"]),
                               quantity=str(trade["quantity"]), pnl=str(trade["net_pnl"]),
                               reason=trade["reason"])
        for order in pending:
            if order.status == "rejected":
                self.events.append(**base, kind="rejected", action="Fill", target_id=order.id,
                                   side=order.request.side, reason=order.reason, accepted=False)
            elif order.status == "cancelled" and order.reason:
                self.events.append(**base, kind="cancelled", action="Cancel", target_id=order.id,
                                   side=order.request.side, reason=order.reason, accepted=True)
        for outcome in execution.command_log[self.commands_seen:]:
            parameters = json.loads(outcome.parameters_json)
            self.events.append(**base, kind="command", action=outcome.action, target_id=outcome.target_id,
                               side=parameters.get("request", {}).get("side"),
                               accepted=outcome.accepted, reason=outcome.reason, parameters=parameters,
                               index=outcome.index)
        self.commands_seen = len(execution.command_log)

    def report(self, as_of, after_events, after_samples, limit):
        return {"id": self.id, "base_seconds": self.base_seconds, "indicators": self.indicators,
                "diagnostics_error": self.error,
                "events": self.events.page(as_of, after_events, limit),
                "samples": self.samples.page(as_of, after_samples, limit)}
