"""Local workbench CLI for visual JSON or explicitly trusted Python modules."""
import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib import import_module
from inspect import getfile
import json
import os
from pathlib import Path
import ssl

import certifi
import httpx

from app.backtest.data import BacktestInput, InstrumentKey, StrategySpec
from app.backtest.preparation import prepare_backtest_input
from app.backtest.reporting import build_report, write_report_directory
from app.cache.candles import CandleCache
from app.market_data.loader import HistoryLoader
from app.models.market import Timeframe
from app.history_period import validate_online_period
from app.providers.bybit import BybitProvider
from app.providers.moex import MoexProvider
from app.providers.network import ReliableTransport, RequestPacer, bybit_verify
from app.strategies.artifacts import input_chunks
from app.strategies.sdk import SignalStrategy, run_strategy
from app.strategies.visual import VisualStrategyDefinition, run_visual
from app.trading import AccountConfig


def timestamp(text: str):
    try:
        value=datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use ISO date or timezone-aware timestamp") from exc
    if value.tzinfo is None:
        if len(text)!=10:
            raise argparse.ArgumentTypeError("Timestamp must include timezone; date-only means UTC midnight")
        value=value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def prepare(args):
    if args.input_json:
        return BacktestInput.model_validate_json(args.input_json.read_text())
    instrument=InstrumentKey(exchange=args.exchange,market=args.market,symbol=args.symbol)
    start,end=args.start,args.end
    warm=start-timedelta(days=args.warmup_days)
    validate_online_period(warm,start,end)
    config=AccountConfig.model_validate_json(args.config.read_text())
    context=ssl.create_default_context(cafile=certifi.where())
    moex=instrument.exchange.value=="moex"
    if moex and os.getenv("MOEX_CA_BUNDLE"):
        context.load_verify_locations(cafile=os.environ["MOEX_CA_BUNDLE"])
    if not moex:
        context = bybit_verify(context)
    async with httpx.AsyncClient(
        base_url="https://iss.moex.com" if moex else "https://api.bybit.com",
        timeout=30,transport=ReliableTransport(RequestPacer(.5 if moex else .2),verify=context),
    ) as client:
        provider=MoexProvider(client) if moex else BybitProvider(client)
        return await prepare_backtest_input(HistoryLoader(CandleCache()),provider,instrument=instrument,
                                            warmup_start=warm,start=start,end=end,config=config)


def trusted_python(reference: str, parameters: dict):
    """CLI only: imports explicitly selected local code with the user's permissions."""
    module,separator,name=reference.partition(":")
    if not separator or not module or not name:
        raise ValueError("Python strategy must use module:Class")
    cls=getattr(import_module(module),name)
    if not isinstance(cls,type) or not issubclass(cls,SignalStrategy):
        raise ValueError("Python class must extend SDK SignalStrategy")
    source_hash=sha256(Path(getfile(cls)).read_bytes()).hexdigest()
    spec=StrategySpec.from_parameters(reference,"local-python",{"source_sha256":source_hash,"parameters":parameters})
    return lambda environment:cls(environment,**parameters),spec


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--visual",type=Path,help="Visual strategy JSON")
    mode.add_argument("--python",help="Trusted local Python module:Class (not a sandbox)")
    mode.add_argument("--isolated-python",type=Path,help="Python source in a disposable local Docker container")
    parser.add_argument("--strategy-class",help="Optional class name for isolated Python source")
    parser.add_argument("--runner-image",help="Locally built, trusted runner image (isolated Python only)")
    parser.add_argument("--python-parameters",default="{}",help="JSON object of constructor arguments")
    parser.add_argument("--signal-timeframe",choices=[t.value for t in Timeframe],help="Python strategy signal interval")
    parser.add_argument("--full-coverage",action="store_true",help="Python only: skip sparse calendar buckets")
    parser.add_argument("--input-json",type=Path,help="Previously frozen BacktestInput; no network")
    parser.add_argument("--exchange",choices=["bybit","moex"])
    parser.add_argument("--market",choices=["linear","spot","inverse","shares","futures"])
    parser.add_argument("--symbol")
    parser.add_argument("--start",type=timestamp)
    parser.add_argument("--end",type=timestamp,help="Exclusive trading end; UTC for date-only")
    parser.add_argument("--warmup-days",type=int,default=None)
    parser.add_argument("--config",type=Path,help="Explicit scenario AccountConfig JSON")
    parser.add_argument("--save-input",type=Path,help="Do not overwrite existing frozen input")
    parser.add_argument("--report-dir",type=Path,required=True)
    args=parser.parse_args()
    network_fields=(args.exchange,args.market,args.symbol,args.start,args.end,args.config,args.warmup_days)
    if args.input_json and any(x is not None for x in network_fields):
        parser.error("--input-json cannot be combined with history/configuration options")
    if not args.input_json and any(x is None for x in network_fields[:6]):
        parser.error("Provide --input-json or --exchange --market --symbol --start --end --config")
    if not args.isolated_python and (args.strategy_class or args.runner_image):
        parser.error("--strategy-class and --runner-image require --isolated-python")
    if args.visual and (args.signal_timeframe or args.full_coverage or args.python_parameters!="{}"):
        parser.error("Visual timeframe/coverage/parameters belong to the visual JSON")
    if args.warmup_days is None:
        args.warmup_days=0
    if not 0<=args.warmup_days<=730:
        parser.error("warmup-days must be in [0,730]")
    if args.save_input and args.save_input.exists():
        parser.error("Frozen input file already exists")
    if any((args.report_dir/name).exists() for name in ("report.json","equity.csv","trades.csv",
                                                       "statistics.csv","orders.csv","commands.csv")):
        parser.error("Report directory contains existing result files")
    if args.visual:
        definition=VisualStrategyDefinition.model_validate_json(args.visual.read_text())
    else:
        parameters=json.loads(args.python_parameters)
        if not isinstance(parameters,dict):
            parser.error("--python-parameters must be a JSON object")
        if args.python:
            factory,spec=trusted_python(args.python,parameters)
        else:
            source=args.isolated_python.read_text(encoding="utf-8")
    inputs=asyncio.run(prepare(args))
    if args.save_input:
        with args.save_input.open("xb") as file:
            for chunk in input_chunks(inputs):
                file.write(chunk)
    if args.isolated_python:
        from app.strategies.isolated.host import run_isolated
        from app.strategies.isolated.transport import DEFAULT_IMAGE
        from app.strategies.isolated.protocol import SandboxError
        try:
            result=run_isolated(inputs,source,signal_timeframe=args.signal_timeframe,
                                require_full_coverage=args.full_coverage,parameters=parameters,
                                class_name=args.strategy_class,image=args.runner_image or DEFAULT_IMAGE)
        except SandboxError as exc:
            parser.exit(1,f"Isolated strategy failed: {exc}\n")
    else:
        result=run_visual(inputs,definition) if args.visual else run_strategy(
            inputs,factory,signal_timeframe=args.signal_timeframe,
            require_full_coverage=args.full_coverage,strategy_spec=spec)
    write_report_directory(build_report(result),args.report_dir)
    print(f"{result.instrument.exchange.value}/{result.instrument.symbol}: "
          f"{result.processed_bars} base candles, {len(result.trades)} closed trades; "
          f"signal timeframe {result.effective_signal_timeframe.value}")
    print(f"Equity: {result.final_state['equity']}; input: {result.input_id}; run: {result.run_id}")
    print(f"Report: {args.report_dir} (virtual orders only)")


if __name__=="__main__":
    main()
