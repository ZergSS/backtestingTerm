"""Trusted bounded Backtesting.py adapter. All library code runs in the sandbox."""
from dataclasses import dataclass
from decimal import Decimal as D
from hashlib import sha256
import math
import json
import re

from app.backtest.reporting import BacktestReport
from app.backtest.runner import BacktestCancelled
from app.statistics import EquityPoint, report
from app.technical import ClosedTimeframeStream
from app.strategies.isolated.broker_client import BrokerSandbox
from app.strategies.isolated.protocol import MAX_REQUEST, MAX_REPLY, VERSION, SandboxError, encode, decode, validate_message

MAX_BARS = 60000
MAX_TRADES = 20000
PAGE = 200
BAR_BATCH = 1000


def validate_native_scenario(instrument, config):
    if instrument.market not in ("shares", "linear"):
        raise ValueError("Backtesting.py: поддерживаются сценарии MOEX shares и Bybit linear; без биржевого риск-движка")
    if (config.max_leverage != 1 or config.slippage_bps or config.funding_rate
            or config.historical_risk or config.use_risk_tiers or config.risk_tiers
            or config.margin_mode != "isolated" or config.maker_fee is not None
            or config.taker_fee is not None):
        raise ValueError("Backtesting.py: плечо 1, единая комиссия, без funding, slippage и биржевых risk tiers")


def signal_bars(inputs, timeframe, full, cancelled):
    dataset = inputs.dataset
    stream = ClosedTimeframeStream(dataset.instrument.exchange,timeframe,
                                  dataset.instrument.base_seconds,require_full_coverage=full)
    rows = []
    warmup = 0

    def append(closed):
        nonlocal warmup
        for item in closed:
            candle = item.candle
            # A bucket crossing the trading boundary would mix warmup and
            # trading observations. Omit it rather than allow early fills.
            if candle.close_time<=dataset.start:
                warmup+=1
            elif candle.open_time<dataset.start:
                continue
            rows.append(candle)
            if len(rows)>MAX_BARS:
                raise ValueError("Backtesting.py: максимум 60 000 свечей выбранного таймфрейма с прогревом")
    for row in dataset.candles:
        if cancelled and cancelled():
            raise BacktestCancelled()
        append(stream.ingest(row))
    append(stream.advance(dataset.end))
    if len(rows)-warmup<3:
        raise ValueError("Backtesting.py: нужно минимум три закрытые торговые свечи")
    return rows,warmup


class NativeChannel:
    def __init__(self, sandbox):
        self.sandbox=sandbox
        self.seq=0

    def call(self, kind, data, timeout=5):
        raw=encode({"version":VERSION,"seq":self.seq,"kind":kind,"data":data},MAX_REQUEST)
        reply=decode(self.sandbox.exchange(raw,timeout),MAX_REPLY)
        if reply.get("ok") is False:
            validate_message(reply,("version","seq","ok","error"),self.seq)
            error=reply["error"]
            if not isinstance(error,str) or len(error)>1100:
                raise SandboxError("Invalid native error")
            raise SandboxError("Backtesting.py: "+"".join(c if c.isprintable() else " " for c in error))
        validate_message(reply,("version","seq","ok","result"),self.seq)
        if reply["ok"] is not True or not isinstance(reply["result"],dict):
            raise SandboxError("Invalid native reply")
        self.seq+=1
        return reply["result"]


def number(value):
    if type(value) not in (int,float) or not math.isfinite(value) or abs(value)>1e15:
        raise SandboxError("Invalid native numeric result")
    return D(str(value))


def integer(value, low, high):
    if type(value) is not int or not low<=value<=high:
        raise SandboxError("Invalid native integer result")
    return value


def pages(channel,kind,count):
    for offset in range(0,count,PAGE):
        result=channel.call("native_page",{"series":kind,"offset":offset})
        rows=result.get("rows")
        if set(result)!={"rows"} or not isinstance(rows,list) or len(rows)!=min(PAGE,count-offset):
            raise SandboxError("Invalid native page")
        yield from rows


@dataclass(frozen=True)
class NativeRun:
    processed_bars: int
    native_report: BacktestReport

    @property
    def input_id(self):
        return self.native_report.metadata["input_id"]

    @property
    def run_id(self):
        return self.native_report.metadata["run_id"]


def load_native_channel(sandbox, definition, config, rows, warmup):
    channel=NativeChannel(sandbox)
    if channel.call("native_init",{"module":definition.project_module,"class_name":definition.project_class,
        "cash":float(config.balance),"commission":float(config.fee_rate),"warmup_bars":warmup},15)!={}:
        raise SandboxError("Invalid native initialization response")
    for i in range(0,len(rows),BAR_BATCH):
        batch=[[int(c.open_time.timestamp()),*(float(x) for x in (c.open,c.high,c.low,c.close,c.volume))]
               for c in rows[i:i+BAR_BATCH]]
        expected=i+len(batch)
        if channel.call("native_bars",{"rows":batch})!={"received":expected}:
            raise SandboxError("Native candle count mismatch")
    return channel


def optimize_native(inputs, definition, spec, *, broker_socket, cancelled=None, total_seconds=900):
    config=inputs.account_config()
    validate_native_scenario(inputs.dataset.instrument,config)
    if not definition.project_snapshot or not definition.environment_image:
        raise SandboxError("Native engine requires an approved project")
    if spec.optimizer!="native" or spec.method!="grid" or not 1<=spec.cardinality<=32:
        raise ValueError("Invalid native optimization grid")
    rows,warmup=signal_bars(inputs,definition.signal_timeframe,definition.require_full_coverage,cancelled)
    axes={axis.field: [int(v) if axis.value_type=="int" else float(v) for v in axis.values]
          for axis in spec.axes}
    definition.validate_sweep(spec)
    axes.update({key:[value] for key,value in definition.python_parameters().items() if key not in axes})
    with BrokerSandbox(broker_socket,cancelled=cancelled,profile_image=definition.environment_image,total_seconds=total_seconds) as sandbox:
        channel=load_native_channel(sandbox,definition,config,rows,warmup)
        try:
            result=channel.call("native_optimize",{"axes":axes,"objective":spec.objective,"min_trades":spec.min_trades},122)
        except SandboxError as exc:
            if "Unknown native request" in str(exc):
                raise SandboxError("Project image predates Backtest.optimize; re-check, test and connect project using the new runner") from exc
            raise
        if set(result)!={"version","scores","best_index"} or result["version"]!="0.6.6":
            raise SandboxError("Invalid native optimization response")
        raw=result["scores"]
        if not isinstance(raw,list) or len(raw)!=spec.cardinality:
            raise SandboxError("Invalid native score count")
        scores=tuple(None if value is None else number(value) for value in raw)
        ranked=[v for v in scores if v is not None]
        best=result["best_index"]
        if ranked:
            integer(best,0,len(scores)-1)
            if scores[best]!=max(ranked):
                raise SandboxError("Invalid native winner")
        elif best is not None:
            raise SandboxError("Unexpected native winner")
        return {"version":result["version"],"scores":scores,"best_index":best}


def run_native(inputs, definition, *, broker_socket, cancelled=None, progress=None,
               parameters=None,total_seconds=900):
    dataset=inputs.dataset
    config=inputs.account_config()
    validate_native_scenario(dataset.instrument,config)
    if not definition.project_snapshot or not definition.environment_image:
        raise SandboxError("Native engine requires an approved project")
    parameters={} if parameters is None else parameters
    if not isinstance(parameters,dict):
        raise SandboxError("Native parameters must be an object")
    rows,warmup=signal_bars(inputs,definition.signal_timeframe,definition.require_full_coverage,cancelled)
    with BrokerSandbox(broker_socket,cancelled=cancelled,profile_image=definition.environment_image,total_seconds=total_seconds) as sandbox:
        channel=load_native_channel(sandbox,definition,config,rows,warmup)
        try:
            result=channel.call("native_run",{"parameters":parameters} if parameters else {},122)
        except SandboxError as exc:
            if parameters and "Unknown native request" in str(exc):
                raise SandboxError("Project image predates parameterized Backtesting.py; re-check, test and connect project using the new runner") from exc
            raise
        if set(result)!={"equity_count","trade_count","open_count","version"} or result["equity_count"]!=len(rows)-warmup:
            raise SandboxError("Native result count mismatch")
        eq_count=integer(result["equity_count"],3,MAX_BARS)
        trade_count=integer(result["trade_count"],0,MAX_TRADES)
        open_count=integer(result["open_count"],0,MAX_TRADES)
        version=result["version"]
        if not isinstance(version,str) or not re.fullmatch(r"0\.6\.(?:[5-9]|[1-9][0-9]+)",version):
            raise SandboxError("Invalid native version")
        points=[EquityPoint(dataset.start,config.balance,config.balance)]
        for candle,value in zip(rows[warmup:],pages(channel,"equity",eq_count),strict=True):
            points.append(EquityPoint(candle.close_time,number(value),None))
        trades=[]
        for i,row in enumerate(pages(channel,"trades",trade_count),1):
            if not isinstance(row,list) or len(row)!=7:
                raise SandboxError("Invalid native trade")
            entry=integer(row[0],warmup,len(rows)-1)
            exit=integer(row[1],entry,len(rows)-1)
            size,entry_price,exit_price,pnl,commission=map(number,row[2:])
            if not size or entry_price<=0 or exit_price<=0 or commission<0:
                raise SandboxError("Invalid native trade values")
            trades.append(dict(execution_number=i,order_id=str(i),side="long" if size>0 else "short",
                               opened_at=rows[entry].open_time,closed_at=rows[exit].open_time,
                               entry=entry_price,exit=exit_price,quantity=abs(size),net_pnl=pnl,
                               gross_pnl=pnl+commission,commission=commission,reason="Backtesting.py"))
        # image ID is checked by BrokerSandbox. Never trust arbitrary report
        # keys or filesystem artifacts supplied by the isolated strategy.
    is_moex=dataset.instrument.market=="shares"
    stats=report(trades,points,config.balance,252 if is_moex else 365,"Europe/Moscow" if is_moex else "UTC")
    for group, selected in (("overall",trades),("long",[x for x in trades if x["side"]=="long"]),
                            ("short",[x for x in trades if x["side"]=="short"])):
        stats[group]["commissions"]=sum((t["commission"] for t in selected),D(0))
    total=sum(1 for _ in dataset.trading_candles())
    if progress:
        progress(total)
    dataset_id,input_id=inputs.identities()
    identity="|".join((input_id,definition.project_snapshot,definition.environment_image,
                       definition.signal_timeframe.value,str(definition.require_full_coverage),version))
    if parameters:
        identity+="|"+json.dumps(parameters,sort_keys=True,separators=(",",":"),allow_nan=False)
    metadata=dict(report_schema_version=1,engine="backtesting",engine_version=version,
        dataset_id=dataset_id,input_id=input_id,run_id=sha256(identity.encode()).hexdigest(),
        execution_version="backtesting.py/"+version,exchange=dataset.instrument.exchange.value,
        market=dataset.instrument.market,symbol=dataset.instrument.symbol,currency="RUB" if is_moex else "USDT",
        base_timeframe=dataset.instrument.base_timeframe.value,signal_timeframe=definition.signal_timeframe.value,
        start=dataset.start,end=dataset.end,warmup_start=dataset.warmup_start,
        as_of=points[-1].time,observed_through=points[-1].time,warmup_bars=warmup,
        processed_bars=total,signal_bars=eq_count,sample_count=len(points),strategy_name=definition.name,
        strategy_version=definition.project_snapshot,image_id=definition.environment_image,
        finalize_trades=True,trade_on_close=False,margin=1)
    if parameters:
        metadata["strategy_parameters"]=parameters
    account=dict(initial_balance=config.balance,final_equity=points[-1].equity,
        equity_change=points[-1].equity-config.balance,closed_net_pnl=stats["overall"]["net_profit"],
        total_commissions=stats["overall"]["commissions"] if not open_count else None)
    execution=dict(closed_execution_count=trade_count,open_position_count=open_count,order_status={})
    native_report=BacktestReport(metadata,config.model_dump(),stats,account,execution,(),tuple(trades),(),(),())
    return NativeRun(total,native_report)
