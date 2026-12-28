"""Optional local Docker service smoke: public history, virtual strategy, durable report."""
import argparse
from datetime import UTC,date,datetime,time,timedelta
from pathlib import Path
from time import monotonic,sleep
from uuid import uuid4

import httpx

EXAMPLES=Path(__file__).resolve().parents[1]/"strategy_examples"


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url",default="http://127.0.0.1:8005")
    parser.add_argument("--exchange",choices=("bybit","moex"),required=True)
    parser.add_argument("--date",type=date.fromisoformat,required=True)
    parser.add_argument("--kind",choices=("visual","python"),default="visual")
    parser.add_argument("--environment-image",help="Approved Python environment image ID")
    parser.add_argument("--check-talib",action="store_true",help="Assert TA-Lib works inside selected environment")
    parser.add_argument("--timeout",type=float,default=300)
    parser.add_argument("--report-dir",type=Path)
    args=parser.parse_args()
    if (args.environment_image or args.check_talib) and args.kind!="python":
        parser.error("Environment options require --kind python")
    if args.check_talib and not args.environment_image:
        parser.error("--check-talib requires an approved --environment-image")
    start=datetime.combine(args.date,time.min,tzinfo=UTC)
    end=start+timedelta(days=1)
    if end>datetime.now(UTC) or args.timeout<=0:
        parser.error("Choose a completed UTC day and positive timeout")
    if args.report_dir:
        args.report_dir.mkdir(parents=True,exist_ok=True)
        for name in ("report.json","input.json","trades.csv","equity.csv","statistics.csv","orders.csv","commands.csv"):
            if (args.report_dir/name).exists():
                parser.error(f"Existing output file: {name}")
    moex=args.exchange=="moex"
    import json
    definition=json.loads((EXAMPLES/f"ema_cross_{args.exchange}.json").read_text())
    definition["name"]=f"API smoke {args.exchange} {args.date} {uuid4().hex[:6]}"
    config=json.loads((EXAMPLES/f"{args.exchange}_scenario.json").read_text())
    with httpx.Client(base_url=args.base_url,timeout=30) as client:
        def call(method,path,**kwargs):
            result=client.request(method,path,**kwargs)
            if result.is_error:
                raise RuntimeError(f"{result.status_code} {result.text[:1000]}")
            return result
        if args.kind=="python":
            capabilities=call("GET","/api/strategies/capabilities").json()
            if not capabilities.get("python_enabled"):
                raise RuntimeError("Python broker not enabled; check opt-in compose and host socket")
            margin="10000" if moex else "1000"
            source=f"""from decimal import Decimal
from app.strategies.sdk import SignalStrategy, OrderRequest, Submit, Close

class RoundTrip(SignalStrategy):
    def __init__(self, environment):
        super().__init__(environment)
        self.submitted = False

    def on_signal(self, context):
        if context.account.positions:
            return [Close(position_id=p.id) for p in context.account.positions if not p.close_pending]
        if not self.submitted:
            self.submitted = True
            return [Submit(request=OrderRequest(side="long", margin=Decimal("{margin}")))]
"""
            if args.check_talib:
                source=("import numpy as np\nimport talib\n"
                        "assert float(talib.EMA(np.array([1.,2.,3.,4.,5.]), timeperiod=3)[-1]) == 4.0\n"
                        +source)
            draft={"kind":"python","name":f"Python API smoke {args.exchange} {uuid4().hex[:6]}",
                   "source":source,"signal_timeframe":"5m","environment_image":args.environment_image}
        else:
            draft={"kind":"visual","definition":definition}
        strategy=call("POST","/api/strategies",json=draft).json()
        payload=dict(strategy_id=strategy["id"],revision=1,
            instrument=dict(exchange=args.exchange,market="shares" if moex else "linear",
                            symbol="SBER" if moex else "BTCUSDT"),
            start=start.isoformat(),end=end.isoformat(),warmup_start=(start-timedelta(days=1)).isoformat(),
            config=config)
        job=call("POST","/api/backtests",json=payload).json()
        key=job["id"]
        print(f"Strategy: {strategy['id']}; job: {key}",flush=True)
        deadline=monotonic()+args.timeout
        previous=None
        while monotonic()<deadline:
            job=call("GET",f"/api/backtests/{key}").json()
            state=job["status"]
            status=(state,job["processed_bars"],job["total_bars"])
            if status!=previous:
                print(f"{state}: {status[1]}/{status[2] or '?'}",flush=True)
                previous=status
            if state=="completed": break
            if state in ("failed","cancelled"):
                raise RuntimeError(job["error"] or state)
            sleep(.5)
        else:
            raise TimeoutError(f"Run {key} still in progress; consult /api/backtests/{key}")
        report=call("GET",f"/api/backtests/{key}/report").json()
        assert report["metadata"]["input_id"]==job["summary"]["metadata"]["input_id"]
        if args.kind=="python":
            from hashlib import sha256
            meta=report["metadata"]
            assert meta["strategy_name"]=="isolated-python",meta
            assert meta["strategy_parameters"]["source_sha256"]==sha256(source.encode()).hexdigest()
            assert meta["strategy_parameters"]["image_id"].startswith("sha256:")
            if args.environment_image:
                assert meta["strategy_parameters"]["image_id"]==args.environment_image
            if args.check_talib:
                print("PASS: TA-Lib EMA executed inside selected environment")
            assert len(report["trades"])==1,"Expected one completed virtual round-trip"
            print("PASS: persisted Python revision, source digest, runner image and one virtual trade")
        print(f"Trades: {len(report['trades'])}; Equity: {report['account']['final_equity']}; "
              f"input: {report['metadata']['input_id']}")
        if args.report_dir:
            for kind in ("report","input","trades","equity","statistics","orders","commands"):
                extension="json" if kind in ("report","input") else "csv"
                content=call("GET",f"/api/backtests/{key}/export/{kind}").content
                with (args.report_dir/f"{kind}.{extension}").open("xb") as file:
                    file.write(content)
        print("PASS: persisted virtual run and report; scenario parameters; no real orders")


if __name__=="__main__":
    main()
