"""Portable research tables; exact decimal text, no user-controlled formulas."""
import csv
from io import BytesIO, StringIO
import json


def research_rows(report):
    axes=report.spec.axes
    yield ("window","segment","candidate_index","rank","pareto","selected_for_oos","status",
           "start_utc","end_utc","input_id","run_id","signal_timeframe","fee_rate","max_leverage","slippage_bps",
           "proposal_number","duplicate_attempts","fallback",
           *(f"{a.scope}:{a.indicator_id or ''}:{a.field}" for a in axes),
           "return_pct","max_drawdown_pct","net_profit","profit_factor","sharpe_ratio","trade_count","final_equity","reason")
    contexts=report.walk_forward_result.windows if report.walk_forward_result else (report,)
    for context in contexts:
        window=context.index+1 if report.walk_forward_result else None
        rank={index:i+1 for i,index in enumerate(context.ranking)}
        front=set(context.pareto_front)
        holdout=context.holdout
        selected=holdout.trial.index if holdout and holdout.trial else None
        rows=[("IS",t) for t in context.trials]
        if holdout and holdout.trial: rows.append(("OOS",holdout.trial))
        for segment,t in rows:
            scenario=t.scenario
            config=scenario.config if scenario else None
            trace=t.sampling
            is_oos=segment=="OOS"
            yield (window,segment,t.index,None if is_oos else rank.get(t.index),
                   None if is_oos else t.index in front,t.index==selected,t.status,
                   (holdout.start if is_oos else holdout.training_start).isoformat() if holdout else None,
                   (holdout.end if is_oos else holdout.start).isoformat() if holdout else None,
                   scenario.input_id if scenario else holdout.input_id if is_oos else context.input_id,
                   t.run_id,scenario.signal_timeframe.value if scenario else
                   (report.template.signal_timeframe.value if hasattr(report.template,"signal_timeframe") else None),
                   config.fee_rate if config else None,config.max_leverage if config else None,config.slippage_bps if config else None,
                   trace.proposal_number if trace else None,trace.duplicate_attempts if trace else None,trace.fallback if trace else None,
                   *t.values,t.return_pct,t.max_drawdown_pct,t.net_profit,t.profit_factor,t.sharpe_ratio,t.trade_count,t.final_equity,t.reason)


def safe_cell(value):
    # Decimal types become exact text; arbitrary strategy/exception strings
    # cannot be interpreted as a spreadsheet formula.
    if isinstance(value,str):
        return "'"+value if value.lstrip().startswith(("=","+","-","@","\t","\r")) else value
    if value is None or isinstance(value,(int,bool)): return value
    return str(value)


def research_export(report,kind):
    if kind=="trials-csv":
        out=StringIO(newline="")
        writer=csv.writer(out)
        writer.writerows([safe_cell(v) for v in row] for row in research_rows(report))
        return out.getvalue().encode("utf-8-sig")
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    wb=Workbook(write_only=True)
    sheet=wb.create_sheet("Trials")
    sheet.freeze_panes="A2"
    for row in research_rows(report):
        # XLSX text explicitly typed; retain Decimal precision without formulas.
        cells=[]
        for value in row:
            if value is None or isinstance(value,(int,bool)):
                cells.append(value)
            else:
                cell=WriteOnlyCell(sheet,value=str(value))
                cell.data_type="s"
                cells.append(cell)
        sheet.append(cells)
    meta=wb.create_sheet("Research")
    meta.append(["Field","Value"])
    meta.append(["Input SHA-256",report.input_id])
    meta.append(["Spec",json.dumps(report.spec.model_dump(mode="json"),ensure_ascii=False)])
    out=BytesIO(); wb.save(out); return out.getvalue()
