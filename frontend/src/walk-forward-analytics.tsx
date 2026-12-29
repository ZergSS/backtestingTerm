import {useEffect,useRef} from 'react';
import {ColorType,LineSeries,createChart,type UTCTimestamp} from 'lightweight-charts';
import {axisLabel,walkForwardSeries,type OptimizationReport,type WalkForwardPoint} from './optimization-model';

const fmt=(v:string|number|null|undefined,d=4)=>v==null?"—":Number.isFinite(Number(v))?Number(v).toLocaleString("ru-RU",{maximumFractionDigits:d}):String(v);
const percent=(v:string|null)=>v==null?"—":fmt(v)+" %";

function WalkCurve({points,kind}:{points:WalkForwardPoint[];kind:"equity_index"|"drawdown_pct"}){
  const host=useRef<HTMLDivElement>(null);
  const title=kind==="equity_index"?"Нормализованный капитал (Equity Index)":"Просадка (Drawdown), %";
  useEffect(()=>{
    if(!host.current||!points.length)return;
    const c=createChart(host.current,{autoSize:true,layout:{background:{type:ColorType.Solid,color:"#111827"},textColor:"#aab8ca"},
      grid:{vertLines:{color:"#233043"},horzLines:{color:"#233043"}},timeScale:{timeVisible:true,secondsVisible:false},rightPriceScale:{borderColor:"#37465b"}});
    for(const group of walkForwardSeries(points,kind)){
      const line=c.addSeries(LineSeries,{color:kind==="equity_index"?"#2dd4bf":"#ef5350",lineWidth:2,
        priceLineVisible:false,lastValueVisible:false,priceFormat:{type:"price",precision:6,minMove:0.000001}});
      line.setData(group.data.map(p=>({...p,time:p.time as UTCTimestamp})));
    }
    c.timeScale().fitContent();
    return()=>c.remove();
  },[points,kind]);
  return <section><h4>{title}</h4><div ref={host} className="sw-equity sw-wf-curve" role="img" aria-label={title}/></section>;
}

export function WalkForwardAnalyticsView({report,jobId}:{report:OptimizationReport;jobId:string}){
  const a=report.walk_forward_result?.analytics;
  if(!a)return <p className="sw-note">Для этого сохранённого отчёта сводная аналитика недоступна. Запустите новое исследование Walk-Forward.</p>;
  const cards:[string,string][]=[
    ["Итоговая доходность OOS (Compounded Return)",percent(a.compounded_return_pct)],
    ["Максимальная просадка (Max Drawdown)",percent(a.max_drawdown_pct)],
    ["Эффективность Walk-Forward (WFE)",percent(a.wfe_pct)],
    ["Прибыльные окна (Profitable Windows)",a.profitable_share_pct==null?"—":percent(a.profitable_share_pct)],
    ["Сделок OOS (Closed Trades)",fmt(a.total_trades)],
    ["Изменения комбинации (Parameter Changes)",fmt(a.parameter_changes)+" / "+fmt(a.adjacent_comparisons)]
  ];
  return <section className="sw-wf-analytics">
    <h3>Сводные результаты (Walk-Forward Analytics)</h3>
    <div className="sw-opt-plan">{cards.map(([label,value])=><div key={label}><span>{label}</span><strong>{value}</strong></div>)}</div>
    <div className="sw-table-wrap"><table><thead><tr><th>Метрика (Metric)</th><th>Значение (Value)</th></tr></thead><tbody>
      {[
        ["Прибыльные / убыточные / нулевые окна (Win / Loss / Flat)",[a.profitable_windows,a.losing_windows,a.flat_windows].join(" / ")],
        ["Средняя доходность IS (Mean IS Return)",percent(a.mean_is_return_pct)],
        ["Средняя доходность OOS (Mean OOS Return)",percent(a.mean_oos_return_pct)],
        ["Медианная доходность OOS (Median OOS Return)",percent(a.median_oos_return_pct)],
        ["Лучшее окно OOS (Best OOS Return)",percent(a.best_oos_return_pct)],
        ["Худшее окно OOS (Worst OOS Return)",percent(a.worst_oos_return_pct)],
        ["Худшая просадка одного окна (Worst Window Drawdown)",percent(a.worst_window_drawdown_pct)],
        ["Доходность IS в день (IS Daily Return)",percent(a.is_daily_return_pct)],
        ["Доходность OOS в день (OOS Daily Return)",percent(a.oos_daily_return_pct)]
      ].map(([label,value])=><tr key={label}><td>{label}</td><td>{value}</td></tr>)}
    </tbody></table></div>
    <p className="sw-note">WFE = простая доходность OOS в день / доходность IS в день × 100%; при IS ≤ 0 показатель не определён. Перекрывающиеся IS оцениваются как отдельные наблюдения.</p>
    {a.curve_status==="partial"&&<p className="sw-note">Частичное покрытие: индекс учитывает только проверенные окна; пропущенным периодам доходность не присваивается.</p>}
    {a.curve_status==="nonpositive_equity"&&<p className="sw-note">Композитный индекс недоступен: капитал хотя бы одного окна достиг нуля или стал отрицательным. Отдельные метрики сохранены.</p>}
    {a.curve_status==="no_evaluated_windows"&&<p className="sw-note">Нет проверенных контрольных окон.</p>}
    {a.curve.length>0&&<><p className="sw-note">Начальный индекс = 100. Доходности независимых OOS-счетов последовательно нормализованы; это не непрерывная торговля с переносом позиций. На графиках {fmt(a.curve.length)} из {fmt(a.observed_points)} точек, максимальная просадка по всем наблюдениям.</p>
      <WalkCurve points={a.curve} kind="equity_index"/><WalkCurve points={a.curve} kind="drawdown_pct"/></>}
    {a.parameters.length>0&&<><h3>Устойчивость параметров (Parameter Stability)</h3><div className="sw-table-wrap"><table><thead><tr><th>Параметр (Parameter)</th><th>Различных (Distinct)</th><th>Мин. — макс. (Range)</th><th>Частота выбора (Frequency)</th><th>Доля моды (Modal Share)</th></tr></thead><tbody>
      {a.parameters.map(p=><tr key={p.axis_index}><td>{axisLabel(report.template,report.spec.axes[p.axis_index])}</td><td>{p.distinct_values}</td><td>{fmt(p.minimum)} — {fmt(p.maximum)}</td><td>{p.frequencies.map(f=>fmt(f.value)+": "+f.count).join("; ")}</td><td>{percent(p.dominant_share_pct)}</td></tr>)}
    </tbody></table></div><div className="sw-table-wrap"><table><thead><tr><th>Комбинация (Combination)</th><th>Выбрана в окнах (Count)</th></tr></thead><tbody>{a.combinations.map(c=><tr key={JSON.stringify(c.values)}><td>{c.values.map((v,i)=>axisLabel(report.template,report.spec.axes[i])+"="+v).join("; ")}</td><td>{c.count}</td></tr>)}</tbody></table></div></>}
    <div className="sw-exports">{[["walk-forward-summary","Сводка CSV"],["walk-forward","Окна CSV"],["oos-curve","Кривая CSV"]].map(([kind,label])=><a key={kind} href={"/api/optimizations/"+jobId+"/export/"+kind} download>{label}</a>)}</div>
  </section>;
}
