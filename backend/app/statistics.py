"""Deterministic analytics for manual replay and future strategy runs."""
from decimal import Decimal as D
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class EquityPoint:
    time: datetime
    equity: D
    balance: D


def ratio(a,b):
    return a/b if b else None


def trade_statistics(trades):
    values=[t["net_pnl"] for t in trades]
    wins=[v for v in values if v>0]
    losses=[v for v in values if v<0]
    gross_profit=sum(wins,D(0))
    gross_loss=-sum(losses,D(0))
    count=len(values)
    avg_win=ratio(gross_profit,len(wins))
    avg_loss=ratio(gross_loss,len(losses))
    win_run=loss_run=max_win=max_loss=0
    for v in values:
        win_run=win_run+1 if v>0 else 0
        loss_run=loss_run+1 if v<0 else 0
        max_win=max(max_win,win_run)
        max_loss=max(max_loss,loss_run)
    durations=[D(str((t["closed_at"]-t["opened_at"]).total_seconds()))
               for t in trades if t.get("opened_at") is not None and t.get("closed_at") is not None]
    return dict(trade_count=count,wins=len(wins),losses=len(losses),
                breakeven=count-len(wins)-len(losses),
                net_profit=sum(values,D(0)),gross_profit=gross_profit,gross_loss=gross_loss,
                profit_factor=ratio(gross_profit,gross_loss),win_rate=ratio(D(len(wins))*100,count),
                expectancy=ratio(sum(values,D(0)),count),average_win=avg_win,average_loss=avg_loss,
                payoff_ratio=ratio(avg_win,avg_loss) if avg_win is not None and avg_loss else None,
                largest_win=max(wins,default=None),largest_loss=min(losses,default=None),
                max_consecutive_wins=max_win,max_consecutive_losses=max_loss,
                average_duration_seconds=ratio(sum(durations,D(0)),len(durations)),
                commissions=sum((t.get("entry_fee",D(0))+t.get("exit_fee",D(0)) for t in trades),D(0)),
                funding=sum((t.get("funding_paid",D(0)) for t in trades),D(0)))


def equity_statistics(points):
    peak=None
    max_dd=max_dd_pct=D(0)
    curve=[]
    for p in points:
        peak=p.equity if peak is None else max(peak,p.equity)
        dd=peak-p.equity
        pct=dd/peak*100 if peak>0 else None
        max_dd=max(max_dd,dd)
        if pct is not None: max_dd_pct=max(max_dd_pct,pct)
        curve.append(dict(time=p.time,equity=p.equity,balance=p.balance,drawdown=dd,drawdown_pct=pct))
    return dict(max_drawdown=max_dd,max_drawdown_pct=max_dd_pct,curve=curve)


def report(trades,points,initial_balance):
    overall=trade_statistics(trades)
    risk=equity_statistics(points)
    final_equity=points[-1].equity if points else initial_balance
    return dict(overall=overall,long=trade_statistics([t for t in trades if t["side"]=="long"]),
                short=trade_statistics([t for t in trades if t["side"]=="short"]),
                initial_balance=initial_balance,final_equity=final_equity,
                return_pct=ratio((final_equity-initial_balance)*100,initial_balance),
                recovery_factor=ratio(final_equity-initial_balance,risk["max_drawdown"]),
                **risk)
