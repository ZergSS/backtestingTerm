import {useState} from 'react';
import {axisLabel,axisValueLabel,type OptimizationReport} from './optimization-model';
import {heatmapSlice,heatmapColors} from './optimization-results';
import {metricLabels} from './metric-labels';

export function OptimizationHeatmap({report,locked,onCandidate,onSave}:{report:OptimizationReport;locked:boolean;onCandidate:(index:number)=>void;onSave?:(index:number)=>void}){
  const axes=report.spec.axes;
  const [x,setX]=useState(0),[y,setY]=useState(1);
  const [fixed,setFixed]=useState(()=>axes.map(()=>0));
  const [selected,setSelected]=useState<number|null>(null);
  if(axes.length<2)return <p className="sw-note">Для тепловой карты оптимизируйте минимум два параметра.</p>;
  const cells=heatmapSlice(report,x,y,fixed),colors=heatmapColors(cells,report.spec.objective==='max_drawdown_pct');
  const trial=cells.flat().find(t=>t?.index===selected);
  const label=(i:number)=>axisLabel(report.template,axes[i]);
  return <section className="sw-heatmap"><h3>Тепловая карта (Heatmap)</h3>
    <p className="sw-note">{metricLabels[report.spec.objective]} · In-Sample. Цвет: от худшего к лучшему в данном срезе. Серые ячейки — не рассчитаны; × — недопустимые; «вне» — вне рейтинга.</p>
    <div className="sw-fields">
      <label>Ось X<select value={x} onChange={e=>{setX(Number(e.target.value));setSelected(null);}}>{axes.map((_,i)=><option key={i} value={i} disabled={i===y}>{label(i)}</option>)}</select></label>
      <label>Ось Y<select value={y} onChange={e=>{setY(Number(e.target.value));setSelected(null);}}>{axes.map((_,i)=><option key={i} value={i} disabled={i===x}>{label(i)}</option>)}</select></label>
      {axes.map((a,i)=>i===x||i===y?null:<label key={i}>{label(i)} (фикс.)<select value={fixed[i]} onChange={e=>{setFixed(f=>f.map((n,j)=>j===i?Number(e.target.value):n));setSelected(null);}}>{a.values.map((v,j)=><option key={j} value={j}>{axisValueLabel(a,v)}</option>)}</select></label>)}
    </div>
    <div className="sw-table-wrap"><table className="sw-heatmap-grid"><thead><tr><th>Y / X</th>{axes[x].values.map((v,i)=><th key={i}>{axisValueLabel(axes[x],v)}</th>)}</tr></thead><tbody>
      {cells.map((row,j)=><tr key={j}><th>{axisValueLabel(axes[y],axes[y].values[j])}</th>{row.map((t,i)=>{
        const quality=colors[j][i],value=t?.status==='invalid'?'×':t?.status==='unranked'?'вне':t?.score??'—';
        const title=label(x)+'='+axisValueLabel(axes[x],axes[x].values[i])+', '+label(y)+'='+axisValueLabel(axes[y],axes[y].values[j])+': '+value;
        return <td key={i}><button type="button" className={'sw-heatmap-cell'+(t&&t.index===selected?' selected':'')} disabled={!t} title={title} aria-label={title} aria-pressed={!!t&&t.index===selected} style={quality==null?undefined:{backgroundColor:'hsl('+Math.round(quality*135)+' 55% 26%)'}} onClick={()=>setSelected(t!.index)}>{t?.status==='completed'&&t.score!=null?Number(t.score).toLocaleString('ru-RU',{maximumFractionDigits:4}):value}</button></td>;
      })}</tr>)}
    </tbody></table></div>
    {trial&&<div className="sw-row"><span>{axes.map((a,i)=>axisLabel(report.template,a)+'='+axisValueLabel(a,trial.values[i])).join('; ')} · {trial.score??'—'} {trial.reason??''}</span><button className="secondary" disabled={locked||!trial.run_id} onClick={()=>onCandidate(trial.index)}>Backtest</button><button className="secondary" disabled={locked||!trial.run_id||!onSave} onClick={()=>onSave?.(trial.index)}>Сохранить новой версией</button></div>}
  </section>;
}
