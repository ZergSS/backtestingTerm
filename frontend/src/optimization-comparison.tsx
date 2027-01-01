import {comparisonMode,comparisonValues} from './optimization-results';
import {axisLabel,axisValueLabel,type OptimizationJob,type OptimizationReport} from './optimization-model';
import {metricLabels} from './metric-labels';
type RecordPair={job:OptimizationJob;report:OptimizationReport};
const format=(v:unknown)=>v==null?'—':typeof v==='string'||typeof v==='number'?String(v):'—';
export function OptimizationComparison({current,baseline,onClear}:{current:RecordPair;baseline:RecordPair;onClear:()=>void}){
  const a=current.report,b=baseline.report,av=comparisonValues(a),bv=comparisonValues(b);
  const engine=(r:OptimizationReport)=>"kind" in r.template?(r.template.engine??"sdk"):"visual";
  const comparable=engine(a)===engine(b)&&a.input_id===b.input_id&&(av.best?.scenario?.input_id??a.input_id)===(bv.best?.scenario?.input_id??b.input_id)&&a.spec.objective===b.spec.objective&&comparisonMode(a)===comparisonMode(b)&&!!a.spec.pareto===!!b.spec.pareto
    && JSON.stringify(a.spec.walk_forward??null)===JSON.stringify(b.spec.walk_forward??null)
    && a.holdout?.input_id===b.holdout?.input_id
    && (a.spec.holdout_selection??"primary")===(b.spec.holdout_selection??"primary")
    && (a.spec.holdout_max_drawdown_pct??null)===(b.spec.holdout_max_drawdown_pct??null);
  const params=(r:OptimizationReport,v:typeof av)=>v.best?r.spec.axes.map((a,i)=>axisLabel(r.template,a)+'='+axisValueLabel(a,v.best!.values[i])).join('; '):'—';
  const rows:[string,unknown,unknown][]=[
    ['Стратегия',a.template.name+' · v'+current.job.revision,b.template.name+' · v'+baseline.job.revision],
    ['Инструмент',current.job.request.instrument.exchange+'/'+current.job.request.instrument.symbol,baseline.job.request.instrument.exchange+'/'+baseline.job.request.instrument.symbol],
    ['Период UTC',current.job.request.start+' — '+current.job.request.end,baseline.job.request.start+' — '+baseline.job.request.end],
    ['Движок',engine(a),engine(b)],
    ['Режим',comparisonMode(a),comparisonMode(b)],
    ['Метод',a.spec.method,b.spec.method],
    ['Целевая метрика',metricLabels[a.spec.objective],metricLabels[b.spec.objective]],
    ['Правило отбора OOS',a.spec.holdout_selection??'primary',b.spec.holdout_selection??'primary'],
    ['Лимит просадки IS, %',a.spec.holdout_max_drawdown_pct,b.spec.holdout_max_drawdown_pct],
    ['Фронт Pareto',a.spec.pareto?a.pareto_front?.length??0:null,b.spec.pareto?b.pareto_front?.length??0:null],
    ['Выбранные параметры IS',params(a,av),params(b,bv)],
    ['Таймфрейм сигнала IS',av.best?.scenario?.signal_timeframe??a.template.signal_timeframe,bv.best?.scenario?.signal_timeframe??b.template.signal_timeframe],
    ['Комиссия IS',av.best?.scenario?.config.fee_rate??current.job.request.config?.fee_rate,bv.best?.scenario?.config.fee_rate??baseline.job.request.config?.fee_rate],
    ['Лимит плеча IS',av.best?.scenario?.config.max_leverage??current.job.request.config?.max_leverage,bv.best?.scenario?.config.max_leverage??baseline.job.request.config?.max_leverage],
    ['Проскальзывание IS, bps',av.best?.scenario?.config.slippage_bps??current.job.request.config?.slippage_bps,bv.best?.scenario?.config.slippage_bps??baseline.job.request.config?.slippage_bps],
    ...(['return_pct','net_profit','max_drawdown_pct','trade_count','profit_factor','sharpe_ratio'] as const).map(k=>[metricLabels[k]+' · IS',av.best?.[k],bv.best?.[k]] as [string,unknown,unknown]),
    ['Доходность OOS, %',av.holdout?.return_pct,bv.holdout?.return_pct],
    ['Просадка OOS, %',av.holdout?.max_drawdown_pct,bv.holdout?.max_drawdown_pct],
    ['Окон Walk-Forward',av.windows,bv.windows],
    ['Доходность Walk-Forward OOS, %',av.oosReturn,bv.oosReturn],
    ['Просадка Walk-Forward OOS, %',av.oosDrawdown,bv.oosDrawdown],
    ['Сделок Walk-Forward OOS',av.oosTrades,bv.oosTrades],
    ['Статус кривой Walk-Forward',av.curveStatus,bv.curveStatus],
  ];
  return <section><div className="sw-row"><h3>Сравнение оптимизаций</h3><button className="secondary" onClick={onClear}>Убрать сравнение</button></div>
    <p className="sw-note">{comparable?'Совпадают движок, идентификатор входных данных, целевая метрика и схема проверки.':'Различаются движок, входные данные, сценарии счёта, цель или схема проверки: результаты показаны справочно, без общего рейтинга.'} IS и OOS не объединяются; у Walk-Forward нет единственного победителя.</p>
    <div className="sw-table-wrap"><table><thead><tr><th>Показатель</th><th>Текущий · {current.job.id.slice(0,8)}</th><th>Сравниваемый · {baseline.job.id.slice(0,8)}</th></tr></thead><tbody>{rows.map(([name,v,w])=><tr key={name}><td>{name}</td><td>{format(v)}</td><td>{format(w)}</td></tr>)}</tbody></table></div>
  </section>;
}
