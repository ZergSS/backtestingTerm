import type {OptimizationReport,Trial} from './optimization-model.ts';

// Use mixed-radix indices, never floating-point equality of decimal labels.
export function heatmapSlice(report:OptimizationReport,x:number,y:number,fixed:number[]){
  const axes=report.spec.axes;
  if(x===y||!axes[x]||!axes[y]||fixed.length!==axes.length)return [];
  const byIndex=new Map(report.trials.map(t=>[t.index,t]));
  return axes[y].values.map((_,row)=>axes[x].values.map((_,col)=>{
    const index=axes.reduce((i,axis,n)=>i*axis.values.length+(n===x?col:n===y?row:fixed[n]),0);
    return byIndex.get(index)??null;
  }));
}
export function heatmapColors(cells:(Trial|null)[][],minimize:boolean){
  const scores=cells.flat().filter(t=>t?.status==='completed'&&t.score!=null).map(t=>Number(t!.score)).filter(Number.isFinite);
  const low=Math.min(...scores),high=Math.max(...scores);
  return cells.map(row=>row.map(t=>{
    if(!t||t.status!=='completed'||t.score==null||!Number.isFinite(Number(t.score)))return null;
    const scaled=high===low?.5:(Number(t.score)-low)/(high-low);
    return minimize?1-scaled:scaled;
  }));
}
export function comparisonMode(report:OptimizationReport){
  return report.walk_forward_result?'Walk-Forward':report.holdout?'IS / OOS':'In-Sample';
}
export function comparisonValues(report:OptimizationReport){
  const best=report.trials.find(t=>t.index===(report.holdout?report.holdout.trial?.index:report.ranking[0]));
  const wf=report.walk_forward_result;
  const a=wf?.analytics;
  return {best,holdout:report.holdout?.trial,windows:wf?.evaluated_windows,
    oosReturn:a?.compounded_return_pct,oosDrawdown:a?.max_drawdown_pct,oosTrades:a?.total_trades,curveStatus:a?.curve_status};
}
