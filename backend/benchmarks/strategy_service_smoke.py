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
    parser.add_argument("--timeout",type=float,default=300)
    parser.add_argument("--report-dir",type=Path)
    args=parser.parse_args()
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
        strategy=call("POST","/api/strategies",json={"kind":"visual","definition":definition}).json()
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
