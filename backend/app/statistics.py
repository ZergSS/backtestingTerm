"""Deterministic analytics for manual replay and future strategy runs."""
from decimal import Decimal as D
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class EquityPoint:
    time: datetime
    equity: D
    balance: D


def ratio(a,b):
    return a/b if b else None


def daily_ratios(points, annual_periods=365, timezone="UTC"):
    """Zero risk-free rate; last observed equity per local day.
    Exclude first and last observed dates (possibly incomplete sessions).
    No synthetic returns for days without observations.
    """
    zone = ZoneInfo(timezone)
    daily = {}
    for p in points:
        daily[p.time.astimezone(zone).date()] = p.equity
    values = list(daily.values())[:-1]
    returns = [(b/a)-1 for a,b in zip(values, values[1:]) if a>0 and b>0]
    count = len(returns)
    result = dict(sharpe_ratio=None, sortino_ratio=None, daily_return_count=count,
                  annual_periods=annual_periods, risk_free_rate=D(0))
    if count<2 or any(v<=0 for v in values):
        return result
    mean = sum(returns,D(0))/count
    variance = sum(((r-mean)**2 for r in returns),D(0))/(count-1)
    downside = sum((min(r,D(0))**2 for r in returns),D(0))/count
    scale = D(annual_periods).sqrt()
    if variance>0:
        result["sharpe_ratio"]=mean/variance.sqrt()*scale
    if downside>0:
        result["sortino_ratio"]=mean/downside.sqrt()*scale
    return result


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
    maes=[t["mae"] for t in trades if t.get("mae") is not None]
    mfes=[t["mfe"] for t in trades if t.get("mfe") is not None]
    return dict(average_mae=ratio(sum(maes,D(0)),len(maes)),
                average_mfe=ratio(sum(mfes,D(0)),len(mfes)),
                maximum_mae=max(maes,default=None), maximum_mfe=max(mfes,default=None),
                excursion_count=len(maes),
                trade_count=count,wins=len(wins),losses=len(losses),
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


def equity_statistics(points, *, curve_stride=1):
    """Compute risk over every point; optionally retain only chart samples."""
    if curve_stride < 1:
        raise ValueError("Expected positive curve stride")
    peak=None
    max_dd=max_dd_pct=D(0)
    curve=[]
    for i,p in enumerate(points):
        peak=p.equity if peak is None else max(peak,p.equity)
        dd=peak-p.equity
        pct=dd/peak*100 if peak>0 else None
        max_dd=max(max_dd,dd)
        if pct is not None: max_dd_pct=max(max_dd_pct,pct)
        if i % curve_stride == 0:
            curve.append(dict(time=p.time,equity=p.equity,balance=p.balance,drawdown=dd,drawdown_pct=pct))
    if curve and i % curve_stride:
        last=dict(time=p.time,equity=p.equity,balance=p.balance,drawdown=dd,drawdown_pct=pct)
        if curve[-1]!=last:
            curve.append(last)
    return dict(max_drawdown=max_dd,max_drawdown_pct=max_dd_pct,curve=curve)


def report(trades,points,initial_balance,annual_periods=365,timezone='UTC', *, curve_stride=1):
    overall=trade_statistics(trades)
    risk=equity_statistics(points,curve_stride=curve_stride)
    final_equity=points[-1].equity if points else initial_balance
    return dict(overall=overall,long=trade_statistics([t for t in trades if t["side"]=="long"]),
                short=trade_statistics([t for t in trades if t["side"]=="short"]),
                initial_balance=initial_balance,final_equity=final_equity,
                return_pct=ratio((final_equity-initial_balance)*100,initial_balance),
                recovery_factor=ratio(final_equity-initial_balance,risk["max_drawdown"]),
                **daily_ratios(points,annual_periods,timezone), **risk)
