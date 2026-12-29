from datetime import datetime, timedelta, UTC
from decimal import Decimal as D, localcontext, Context
import csv
from io import StringIO

from app.statistics import EquityPoint
from app.strategies.optimization import HoldoutResult, Trial, WalkForwardWindow, WalkForwardResult
from app.strategies.walk_forward_analytics import OOSAccumulator, analytics_csv, BUCKETS_PER_WINDOW

START=datetime(2025,1,1,tzinfo=UTC)
HOUR=timedelta(hours=1)


def window(i,is_return="10",oos_return="5",values=(1,),skip=False):
    begin=START+i*HOUR
    trial=Trial(index=0,values=values,status="completed",return_pct=D(is_return),trade_count=1)
    oos=None if skip else Trial(index=0,values=values,status="completed",return_pct=D(oos_return),trade_count=3,
                                 max_drawdown_pct=D(25),run_id="run")
    return WalkForwardWindow(index=i,input_id="train",training_warmup_start=begin,
        trials=(trial,),ranking=() if skip else (0,),
        holdout=HoldoutResult(full_input_id="full",input_id="oos",training_start=begin,
            warmup_start=begin,start=begin+HOUR,end=begin+2*HOUR,trial=oos))


def points(i,values):
    return [EquityPoint(START+(i+1)*HOUR+j*timedelta(minutes=1),D(v),None) for j,v in enumerate(values)]


def test_chained_index_global_drawdown_and_wfe():
    a=OOSAccumulator()
    a.add(0,points(0,[100,120,90,110]),D(100))
    a.add(1,points(1,[100,80,120,105]),D(100))
    result=a.summarize([window(0,"20","10"),window(1,"10","5",(2,))])
    assert result.curve_status=="complete"
    assert result.final_index==D("115.5")
    assert result.compounded_return_pct==D("15.5")
    with localcontext(Context(prec=28)):
        assert result.max_drawdown_pct==D(32)/D(120)*100
    assert (result.profitable_windows,result.losing_windows,result.flat_windows)==(2,0,0)
    assert result.total_trades==6
    assert result.mean_is_return_pct==D(15) and result.mean_oos_return_pct==D("7.5")
    assert result.wfe_pct==D(50)
    assert result.parameter_changes==result.adjacent_comparisons==1
    assert result.parameters[0].dominant_share_pct==D(50)
    assert result.parameters[0].distinct_values==2
    assert result.curve[-1].equity_index==result.final_index
    assert max(p.drawdown_pct for p in result.curve)==result.max_drawdown_pct


def test_exact_extrema_bounded_sampling_and_partial_coverage():
    a=OOSAccumulator()
    values=[100]*2000
    values[123]=200
    values[234]=50
    a.add(0,points(0,values),D(100))
    a.add(2,points(2,[100,90]),D(100))
    result=a.summarize([window(0,"-1","0"),window(1,skip=True),window(2,"-1","-10")])
    assert result.curve_status=="partial" and result.final_index==D(90)
    assert result.max_drawdown_pct==D(75)
    assert result.observed_points==2002
    assert len(result.curve)<=BUCKETS_PER_WINDOW*3+4
    assert max(p.drawdown_pct for p in result.curve)==D(75)
    assert {p.window_index for p in result.curve}=={0,2}
    assert result.wfe_pct is None
    assert result.adjacent_comparisons==0 and result.parameter_changes==0
    assert result.profitable_windows==0 and result.flat_windows==1 and result.losing_windows==1
    wf=WalkForwardResult(windows=(window(0,"-1","0"),window(1,skip=True),window(2,"-1","-10")),
        evaluated_windows=2,skipped_windows=1,unused_tail_minutes=0,analytics=result)
    rows=list(csv.DictReader(StringIO(analytics_csv(wf,"walk-forward").decode("utf-8-sig"))))
    assert len(rows)==3 and rows[1]["oos_status"]=="skipped"
    assert len(list(csv.DictReader(StringIO(analytics_csv(wf,"oos-curve").decode("utf-8-sig")))))==len(result.curve)
    summary=analytics_csv(wf,"walk-forward-summary").decode("utf-8-sig")
    assert "compounded_return_pct,-10" in summary


def test_nonpositive_and_no_evaluation_are_not_synthetic_returns():
    a=OOSAccumulator()
    a.add(0,points(0,[100,-5,110]),D(100))
    a.add(1,points(1,[100,120]),D(100))
    result=a.summarize([window(0),window(1)])
    assert result.curve_status=="nonpositive_equity"
    assert result.curve==() and result.final_index is None and result.max_drawdown_pct is None
    empty=OOSAccumulator().summarize([window(0,skip=True)])
    assert empty.curve_status=="no_evaluated_windows"
    assert empty.compounded_return_pct is None and empty.profitable_share_pct is None and empty.wfe_pct is None
