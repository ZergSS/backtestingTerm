import {InstrumentSpecification} from './instrument-specification';
import {warmupAdvice} from './warmup-advice';
import {DatasetPicker} from './archive-datasets';
import {useEffect,useRef,useState} from 'react';
import {createChart,ColorType,LineSeries,type UTCTimestamp} from 'lightweight-charts';
import {DateTimeField} from './date-time-field';
import {StrategyEditor} from './strategy-editor';
import {OptimizationView} from './optimization-view';
import {api,errorText} from './strategy-api';
import {PythonEnvironments} from './python-environments';
import {PythonProjects} from './python-projects';
import {blankPython,changeScenarioSymbol,parameterText,endAfterDays,makeRun,marketOptions,normalizeUtcMinute,preset,template,validatePeriod,maxBacktestEnd,MAX_BACKTEST_WARMUP_DAYS,type Draft,type Scenario,type PythonEnvironment,type StrategyContext,type ParameterHint,type SpecificationOrigin} from './strategy-model';
import {metricLabels, type MetricKey} from './metric-labels';
import './strategy-workbench.css';

type StrategyRow={id:string;name:string;revision:number;kind:Draft['kind'];archived:boolean};
type Saved=StrategyRow&{selected_revision?:number;draft:Draft};
type Revision={revision:number;created_at:string}&Partial<StrategyContext>;
type Run={strategy_context?:StrategyContext;id:string;strategy_id:string;revision:number;status:string;processed_bars:number;total_bars:number|null;error:string|null;cancel_requested:boolean;created_at:string;request:{specification_origin?:SpecificationOrigin|null;instrument:{exchange:string;market:string;symbol:string};start:string;end:string};summary?:Summary|null};
type Scalar=string|number|null;
type Summary={metadata:Record<string,Scalar>;account:Record<string,Scalar>;statistics:Record<string,unknown>;execution:Record<string,unknown>};
type CurvePoint={time:string;equity:Scalar;balance:Scalar};
type Report=Summary&{statistics:Summary['statistics']&{curve:CurvePoint[];overall:Record<string,Scalar>;long:Record<string,Scalar>;short:Record<string,Scalar>};trades:Record<string,Scalar>[]};
const statusNames:Record<string,string>={queued:'В очереди',preparing:'Загрузка истории',running:'Расчёт',reporting:'Отчёт',completed:'Готово',failed:'Ошибка',cancelled:'Отменён'};
const active=(r:Run)=>['queued','preparing','running','reporting'].includes(r.status);
const fmt=(v:unknown,digits=2)=>v===null||v===undefined||v===''?'—':Number.isFinite(Number(v))?Number(v).toLocaleString('ru-RU',{maximumFractionDigits:digits}):String(v);
const when=(v:unknown)=>typeof v==='string'?v.slice(0,16).replace('T',' '):'—';
const labels:Record<string,string>={balance:'Начальный баланс',fee_rate:'Комиссия (доля)',max_leverage:'Макс. плечо',quantity_step:'Шаг количества',min_quantity:'Мин. количество',price_step:'Шаг цены',slippage_bps:'Проскальзывание, bps',min_notional:'Мин. номинал',contract_margin:'ГО на контракт',tick_value:'Стоимость шага',leverage_step:"Шаг плеча",min_price:"Мин. цена",max_price:"Макс. цена",max_quantity:"Макс. количество",max_market_quantity:"Макс. рыночный ордер"};
function ScenarioEditor({scenario,switchMarket,setScenario,native,draft,hints}:{native:boolean;draft:Draft;hints:ParameterHint[];scenario:Scenario;switchMarket:(e:string,m:string)=>void;setScenario:(s:Scenario)=>void}){
  const max=new Date().toISOString().slice(0,16);
  const period=validatePeriod(scenario);
  const maxEnd=maxBacktestEnd(scenario.start,scenario.warmupDays);
  const advice=warmupAdvice(draft,scenario,[],hints);
  const rangeOptions=[1,7,30,90,180,365].map(days=>{const end=endAfterDays(scenario.start,days);return {days,end:end&&maxEnd&&end<=maxEnd?end:null};});
  return <section className="sw-setup"><h3>Параметры Backtest</h3><div className="sw-fields"><label>Биржа<select value={scenario.exchange} onChange={e=>switchMarket(e.target.value,marketOptions[e.target.value][0])}><option value="bybit">Bybit</option><option value="moex">Московская биржа</option></select></label>
    <label>Рынок<select value={scenario.market} onChange={e=>switchMarket(scenario.exchange,e.target.value)}>{marketOptions[scenario.exchange].map(m=><option key={m}>{m}</option>)}</select></label><label>Тикер<input value={scenario.symbol} onChange={e=>setScenario(changeScenarioSymbol(scenario,e.target.value))}/></label>
    <label>Начало (UTC)<DateTimeField required max={max} retainInvalidText normalizeText={normalizeUtcMinute} ariaLabel="Начало (UTC)" value={scenario.start} onChange={start=>setScenario({...scenario,start})}/></label>
    <label>Конец (UTC, не включается)<DateTimeField required max={max} retainInvalidText normalizeText={normalizeUtcMinute} ariaLabel="Конец (UTC)" value={scenario.end} onChange={end=>setScenario({...scenario,end})}/></label>
    <label>Прогрев, дней<input type="number" min={0} max={MAX_BACKTEST_WARMUP_DAYS} step={1} value={Number.isFinite(scenario.warmupDays)?scenario.warmupDays:''} onChange={e=>setScenario({...scenario,warmupDays:e.target.valueAsNumber})}/></label></div>
    {advice?<div className="sw-row"><span className="sw-note">Оценка прогрева: {advice.signalBars} сигнальных свечей, ≈ {advice.days} кал. дней{advice.insufficient?" (текущий прогрев меньше оценки)":""}. Не гарантия покрытия торговых сессий.</span><button type="button" className="secondary" disabled={advice.days>MAX_BACKTEST_WARMUP_DAYS||!validatePeriod({...scenario,warmupDays:advice.days}).ok} onClick={()=>setScenario({...scenario,warmupDays:advice.days})}>Применить {advice.days} дн.</button></div>:<p className="sw-note">Для пользовательского Python укажите прогрев вручную, если период индикатора неизвестен.</p>}
    <DatasetPicker exchange={scenario.exchange} market={scenario.market} symbol={scenario.symbol} value={scenario.datasetId??""} onChange={datasetId=>setScenario({...scenario,datasetId})}/>
    <div className="sw-range"><span>Установить конец от начала:</span><div className="sw-create">{rangeOptions.map(({days,end})=><button type="button" className="secondary" key={days} disabled={!end} onClick={()=>end&&setScenario({...scenario,end})}>{days} {days===1?'день':'дней'}</button>)}<button type="button" className="secondary" disabled={!maxEnd} onClick={()=>maxEnd&&setScenario({...scenario,end:maxEnd})}>Максимум 2 года</button></div></div>
    <p className="sw-note">Дату можно ввести без времени (00:00 UTC). Например, 1 декабря: начало 2025-12-01, конец 2025-12-02.</p>
    {period.ok?<p className="sw-period-ok" role="status">Торги: {fmt(period.tradingDays,4)} дн. · с прогревом: {fmt(period.totalDays,4)} / {fmt(period.maxDays,0)} дн.</p>:<p className="sw-error sw-period-error" role="alert">{period.message}</p>}
    <p className="sw-note">Базовые свечи 1m. Исторический период вместе с прогревом до 24 календарных месяцев (2 года).</p><h3>Сценарные условия исполнения</h3>{!native&&<InstrumentSpecification scenario={scenario} onChange={setScenario}/>}<p className="sw-note">Все операции виртуальные; текущие параметры биржи не подтверждают историческую спецификацию.</p>
    {native&&<p className="sw-note">Backtesting.py: исполнение на выбранном таймфрейме, целое количество единиц, плечо 1, единая комиссия, максимум 60 000 свечей вместе с прогревом. Биржевые шаги, лоты, ГО, funding и проскальзывание не моделируются.</p>}<div className="sw-fields">{Object.entries(scenario.config).filter(([k])=>!native||['balance','fee_rate','max_leverage','slippage_bps'].includes(k)).map(([k,v])=><label key={k}>{labels[k]??k}<input type="number" step="any" value={v} onChange={e=>setScenario({...scenario,config:{...scenario.config,[k]:e.target.value}})}/></label>)}</div>
  </section>;
}
function EquityChart({curve}:{curve:CurvePoint[]}){
  const host=useRef<HTMLDivElement>(null);
  useEffect(()=>{
    if(!host.current||!curve.length)return;
    const chart=createChart(host.current,{autoSize:true,layout:{background:{type:ColorType.Solid,color:'#111827'},textColor:'#aab8ca'},grid:{vertLines:{color:'#233043'},horzLines:{color:'#233043'}},timeScale:{timeVisible:true,secondsVisible:false},rightPriceScale:{borderColor:'#37465b'}});
    // Deduplicate equal timestamps (initial point) before handing ordered points to the chart.
    const rows=new Map<number,{time:UTCTimestamp;value:number}>();
    for(const p of curve){const time=(Date.parse(p.time)/1000) as UTCTimestamp,value=Number(p.equity);if(p.equity!==null&&Number.isFinite(time)&&Number.isFinite(value))rows.set(time,{time,value});}
    const data=[...rows.values()].sort((a,b)=>a.time-b.time);
    const line=chart.addSeries(LineSeries,{color:'#2dd4bf',lineWidth:2,priceLineVisible:false});
    line.setData(data);chart.timeScale().fitContent();return()=>chart.remove();
  },[curve]);
  return <div ref={host} className="sw-equity" aria-label="Кривая капитала (Equity Curve)"/>;
}
function ResultView({run,report,error,loading}:{run:Run|null;report:Report|null;error:string;loading:boolean}){
  const [page,setPage]=useState(0);
  useEffect(()=>setPage(0),[run?.id]);
  if(!run)return error?<p className="sw-error" role="alert">{error}</p>:<p className="sw-note">Выберите запуск в истории.</p>;
  const s=run.summary;
  const native=s?.metadata.engine==='backtesting';
  const stats=s?.statistics??{};
  const overall=(stats.overall??{}) as Record<string,unknown>;
  const cards:[MetricKey,unknown][]=[['final_equity',s?.account.final_equity],['equity_change',s?.account.equity_change],['return_pct',stats.return_pct],['closed_execution_count',s?.execution.closed_execution_count],['win_rate',overall.win_rate],['profit_factor',overall.profit_factor],['max_drawdown_pct',stats.max_drawdown_pct],['total_commissions',s?.account.total_commissions]];
  return <section className="sw-results"><div className="sw-row"><h3>{run.request.instrument.symbol} · v{run.revision}</h3><span className={'sw-status '+run.status}>{statusNames[run.status]??run.status}</span></div>
    <p className="sw-note">{run.request.instrument.exchange.toUpperCase()} / {run.request.instrument.market} · {when(run.request.start)} — {when(run.request.end)} UTC</p>
    {run.request.specification_origin&&<p className="sw-note">Спецификация: {run.request.specification_origin.mode==="manual_override"?"ручной override":"текущий снимок"} · {when(run.request.specification_origin.observed_at)} UTC (не историческое подтверждение).</p>}
    <p className="sw-note">TF: {run.strategy_context?.signal_timeframe??"—"}{parameterText(run.strategy_context)?" · "+parameterText(run.strategy_context):""}{s?.metadata.warmup_bars!=null?" · прогрев (базовые свечи): "+s.metadata.warmup_bars:""}</p><p>{run.processed_bars} / {run.total_bars??'…'} свечей {run.cancel_requested&&' · отмена запрошена'}</p>
    {active(run)&&<progress max={run.total_bars??1} value={run.total_bars?run.processed_bars:undefined}/>}
    {run.error&&<p role="alert" className="sw-error">{run.error}</p>}
    {s&&<>{native&&<p className="sw-note">Движок Backtesting.py {s.metadata.engine_version} · {fmt(s.metadata.signal_bars,0)} торговых свечей сигнала. Нативная модель исполнения, без биржевого риск-движка. Капитал учитывает возможные остаточные открытые позиции.</p>}<div className="sw-metrics">{cards.map(([key,value])=><div key={key}><span>{metricLabels[key]}</span><strong>{fmt(value)}</strong></div>)}</div>
      <p className="sw-note">Валюта (Currency): {s.metadata.currency} · {metricLabels.open_position_count}: {fmt(s.execution.open_position_count,0)} · {metricLabels.closed_net_pnl}: {fmt(s.account.closed_net_pnl)}</p>
      <div className="sw-exports">{(native?['report','input','trades','equity','statistics']:['report','input','trades','equity','statistics','orders','commands']).map(k=><a key={k} href={'/api/backtests/'+run.id+'/export/'+k} download>{k}.{['report','input'].includes(k)?'json':'csv'}</a>)}</div></>}
    {loading&&<p>Загрузка отчёта…</p>}{error&&<p className="sw-error" role="alert">{error}</p>}
    {report&&<><h3>Кривая капитала (Equity Curve)</h3>{Number(report.metadata.sample_count)>report.statistics.curve.length&&<p className="sw-note">График: {report.statistics.curve.length.toLocaleString('ru-RU')} из {fmt(report.metadata.sample_count,0)} точек. Полная история — в экспорте.</p>}<EquityChart curve={report.statistics.curve}/><h3>Закрытые исполнения</h3>
      <div className="sw-table-wrap"><table><thead><tr>{['№',...(['side','opened_at','closed_at','entry','exit','quantity','net_pnl','reason'] as const).map(k=>metricLabels[k])].map(h=><th key={h}>{h}</th>)}</tr></thead><tbody>{report.trades.slice(page*50,(page+1)*50).map((t,i)=><tr key={i}><td>{t.execution_number}</td><td>{t.side==='long'?'Лонг (Long)':t.side==='short'?'Шорт (Short)':t.side}</td><td>{when(t.opened_at)}</td><td>{when(t.closed_at)}</td><td>{fmt(t.entry,8)}</td><td>{fmt(t.exit,8)}</td><td>{fmt(t.quantity,8)}</td><td className={Number(t.net_pnl)<0?'sw-negative':'sw-positive'}>{fmt(t.net_pnl)}</td><td>{t.reason}</td></tr>)}</tbody></table>{!report.trades.length&&<p>Закрытых сделок нет.</p>}</div>
      <div className="sw-row"><button className="secondary" disabled={!page} onClick={()=>setPage(p=>p-1)}>←</button><span>{report.trades.length?Math.min(page*50+1,report.trades.length):0}–{Math.min((page+1)*50,report.trades.length)} из {report.trades.length}</span><button className="secondary" disabled={(page+1)*50>=report.trades.length} onClick={()=>setPage(p=>p+1)}>→</button></div>
      <details><summary>Статистика длинных (Long) и коротких (Short) позиций</summary><div className="sw-table-wrap"><table><thead><tr><th>Показатель (Metric)</th><th>Лонг (Long)</th><th>Шорт (Short)</th></tr></thead><tbody>{(['trade_count','net_profit','win_rate','profit_factor','commissions','expectancy'] as const).map(k=><tr key={k}><td>{metricLabels[k]}</td><td>{fmt(report.statistics.long[k])}</td><td>{fmt(report.statistics.short[k])}</td></tr>)}</tbody></table></div></details></>}
  </section>;
}
export function StrategyWorkbench({exchange,market,symbol,onClose}:{exchange:string;market:string;symbol:string;onClose:()=>void}){
  const [draft,setDraft]=useState<Draft>(()=>template(exchange));
  const [saved,setSaved]=useState<Saved|null>(null);
  const [baseline,setBaseline]=useState(()=>JSON.stringify(template(exchange)));
  const [scenario,setScenario]=useState(()=>preset(exchange,market,symbol));
  const [strategies,setStrategies]=useState<StrategyRow[]>([]);
  const [showArchived,setShowArchived]=useState(false);
  const [revisions,setRevisions]=useState<Revision[]>([]);
  const [parameterHints,setParameterHints]=useState<ParameterHint[]>([]);
  const [runs,setRuns]=useState<Run[]>([]);
  const [offset,setOffset]=useState(0);
  const [runId,setRunId]=useState('');
  const [run,setRun]=useState<Run|null>(null);
  const [report,setReport]=useState<Report|null>(null);
  const [reportError,setReportError]=useState('');
  const [error,setError]=useState('');
  const [notice,setNotice]=useState('');
  const [busy,setBusy]=useState(false);
  const [pythonEnabled,setPythonEnabled]=useState(false);
  const [pythonError,setPythonError]=useState<string|null>(null);
  const [parallelLimit,setParallelLimit]=useState(1);
  const [environments,setEnvironments]=useState<PythonEnvironment[]>([]);
  const [loadingReport,setLoadingReport]=useState(false);
  const [tab,setTab]=useState<'editor'|'results'|'optimization'|'environments'|'projects'>('editor');
  const [optimizationId,setOptimizationId]=useState('');
  const lock=useRef(false);
  const dialogRef=useRef<HTMLElement>(null);
  useEffect(()=>{const previous=document.activeElement;dialogRef.current?.focus();return()=>{if(previous instanceof HTMLElement&&previous.isConnected)previous.focus();};},[]);
  const changed=JSON.stringify(draft)!==baseline;
  const dirty=!saved||changed;
  const version=saved?.selected_revision??saved?.revision;
  useEffect(()=>{
    setParameterHints([]);
    if(!saved||!version||draft.kind!=="python")return;
    const c=new AbortController();
    api<ParameterHint[]>("/strategies/"+saved.id+"/revisions/"+version+"/parameters","GET",undefined,c.signal)
      .then(rows=>{if(!c.signal.aborted)setParameterHints(rows);}).catch(()=>{});
    return()=>c.abort();
  },[saved?.id,version,draft.kind]);
  const older=!!saved&&version!==saved.revision;
  const archived=!!saved?.archived;
  const strategyKind=draft.kind;
  const native=draft.kind==='python'&&draft.engine==='backtesting';
  const nativeInvalid=native&&(!['shares','linear'].includes(scenario.market)||Number(scenario.config.max_leverage)!==1||Number(scenario.config.slippage_bps)!==0);
  const environmentMissing=draft.kind==='python'&&!!draft.environment_image&&!environments.some(p=>p.image_id===draft.environment_image);
  const period=validatePeriod(scenario);
  const [projectsDirty,setProjectsDirty]=useState(false);
  function allowDiscard(){return (!changed&&!projectsDirty)||window.confirm('Несохранённые изменения будут потеряны. Продолжить?');}
  function switchTab(next:typeof tab){if(next===tab)return;if(tab==='projects'&&projectsDirty&&!window.confirm('Закрыть файлы проекта без сохранения?'))return;setProjectsDirty(false);setTab(next);}
  const close=()=>{if(!lock.current&&allowDiscard())onClose();};
  async function refreshStrategies(){setStrategies(await api<StrategyRow[]>('/strategies?archived='+showArchived));}
  async function refreshRuns(page=offset){setRuns(await api<Run[]>('/backtests?limit=50&offset='+page));}
  useEffect(()=>{const c=new AbortController();api<StrategyRow[]>('/strategies?archived='+showArchived,'GET',undefined,c.signal).then(setStrategies).catch(e=>{if(!c.signal.aborted)setError(errorText(e));});return()=>c.abort();},[showArchived]);
  useEffect(()=>{
    let stopped=false;let timer:number|undefined;const c=new AbortController();
    const poll=async()=>{try{const caps=await api<{python_enabled:boolean;python_parallel_limit?:number;python_error?:string|null}>('/strategies/capabilities','GET',undefined,c.signal);if(!stopped){setPythonEnabled(caps.python_enabled===true);setPythonError(caps.python_error??null);setParallelLimit(Math.min(8,Math.max(1,caps.python_parallel_limit??1)));}const profiles=await api<PythonEnvironment[]>('/strategies/environments','GET',undefined,c.signal);if(!stopped)setEnvironments(profiles);}catch{if(!stopped){setPythonEnabled(false);setPythonError(null);setEnvironments([]);}}finally{if(!stopped)timer=window.setTimeout(poll,5000);}};
    void poll();return()=>{stopped=true;c.abort();window.clearTimeout(timer);};
  },[]);
  useEffect(()=>{
    let stop=false;let timer:number|undefined;const c=new AbortController();
    const poll=async()=>{try{const rows=await api<Run[]>('/backtests?limit=50&offset='+offset,'GET',undefined,c.signal);if(!stop)setRuns(rows);}catch(e){if(!stop)setError(errorText(e));}finally{if(!stop)timer=window.setTimeout(poll,2500);}};
    void poll();return()=>{stop=true;c.abort();window.clearTimeout(timer);};
  },[offset]);
  useEffect(()=>{
    setRun(null);setReport(null);setReportError('');
    if(!runId)return;
    let stop=false;let timer:number|undefined;const c=new AbortController();
    const poll=async()=>{try{const r=await api<Run>('/backtests/'+runId,'GET',undefined,c.signal);if(stop)return;setRun(r);setReportError('');if(active(r))timer=window.setTimeout(poll,800);}catch(e){if(!stop){setReportError(errorText(e));timer=window.setTimeout(poll,3000);}}};
    void poll();return()=>{stop=true;c.abort();window.clearTimeout(timer);};
  },[runId]);
  useEffect(()=>{
    if(run?.status!=='completed')return;
    const c=new AbortController();setLoadingReport(true);setReportError('');
    api<Report>('/backtests/'+run.id+'/preview','GET',undefined,c.signal).then(r=>{if(!c.signal.aborted)setReport(r);}).catch(e=>{if(!c.signal.aborted)setReportError(errorText(e));}).finally(()=>{if(!c.signal.aborted)setLoadingReport(false);});
    return()=>{c.abort();setLoadingReport(false);};
  },[run?.id,run?.status]);
  async function action(fn:()=>Promise<void>){if(lock.current)return;lock.current=true;setBusy(true);setError('');setNotice('');try{await fn();}catch(e){setError(errorText(e));}finally{lock.current=false;setBusy(false);}}
  function adopt(row:Saved){setSaved(row);setDraft(row.draft);setBaseline(JSON.stringify(row.draft));}
  async function load(id:string,revision?:number){if(!allowDiscard())return;await action(async()=>{const row=await api<Saved>('/strategies/'+id+(revision?'/revisions/'+revision:''));const versions=await api<Revision[]>('/strategies/'+id+'/revisions');adopt(row);setRevisions(versions);setTab(previous=>previous==='optimization'?'optimization':'editor');});}
  function create(kind:Draft['kind']){if(!allowDiscard())return;setShowArchived(false);const next=kind==='visual'?template(scenario.exchange):blankPython();setSaved(null);setBaseline(JSON.stringify(next));setRevisions([]);setDraft(next);setTab('editor');setError('');setNotice('');}
  async function save(){if(archived)return;await action(async()=>{const row=await api<Saved>(saved?'/strategies/'+saved.id:'/strategies',saved?'PUT':'POST',saved?{expected_revision:saved.revision,draft}:draft);adopt(row);setNotice('Сохранена версия '+row.revision);setRevisions(await api<Revision[]>('/strategies/'+row.id+'/revisions'));await refreshStrategies();});}
  function clearSelection(){const next=template(scenario.exchange);setSaved(null);setDraft(next);setBaseline(JSON.stringify(next));setRevisions([]);}
  function switchArchive(value:boolean){if(value===showArchived||!allowDiscard())return;clearSelection();setStrategies([]);setShowArchived(value);setTab('editor');setError('');setNotice('');}
  async function archive(){if(!saved||!window.confirm('Переместить стратегию в архив? Несохранённые правки будут потеряны. История запусков сохранится.'))return;await action(async()=>{await api('/strategies/'+saved.id,'DELETE');clearSelection();await refreshStrategies();setNotice('Стратегия перемещена в архив.');});}
  async function restore(){if(!saved||!archived)return;await action(async()=>{await api('/strategies/'+saved.id+'/restore','POST');clearSelection();await refreshStrategies();setNotice('Стратегия восстановлена.');});}
  async function purge(){if(!saved||!archived||!window.confirm('Удалить навсегда «'+saved.name+'»? Будут удалены все её версии, результаты Backtest и оптимизаций, файлы отчётов в базе. Это действие нельзя отменить.'))return;await action(async()=>{await api('/strategies/'+saved.id+'/permanent','DELETE');setRunId('');setOptimizationId('');setRun(null);setReport(null);clearSelection();await refreshStrategies();setOffset(0);await refreshRuns(0);setNotice('Стратегия и её история удалены.');});}
  async function launch(){if(!saved||archived||dirty||!version||environmentMissing||nativeInvalid||(draft.kind==='python'&&!pythonEnabled))return;await action(async()=>{const body=makeRun(saved.id,version,scenario,draft.kind==='visual'?draft.definition:undefined);const r=await api<Run>('/backtests','POST',body);setRunId(r.id);setTab('results');setOffset(0);setNotice('Запуск поставлен в очередь.');await refreshRuns(0);});}
  async function cancel(){if(!run)return;await action(async()=>{const r=await api<Run>('/backtests/'+run.id+'/cancel','POST');setRun(r);await refreshRuns();});}
  function switchMarket(e:string,m:string){setError('');setScenario(prev=>({...preset(e,m),start:prev.start,end:prev.end,warmupDays:prev.warmupDays}));}
  return <div className="sw-overlay"><section ref={dialogRef} tabIndex={-1} className="sw-window" role="dialog" aria-modal="true" aria-label="Стратегии и Backtest" onKeyDown={e=>{
    e.stopPropagation();
    if(e.key==='Escape'){e.preventDefault();close();}
    if(e.key==='Tab'){
      const items=Array.from(dialogRef.current?.querySelectorAll<HTMLElement>('button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),a[href],summary')??[]).filter(el=>el.getClientRects().length>0);
      if(!items.length){e.preventDefault();return;}
      if(e.shiftKey&&(document.activeElement===items[0]||document.activeElement===dialogRef.current)){e.preventDefault();items.at(-1)?.focus();}
      else if(!e.shiftKey&&document.activeElement===items.at(-1)){e.preventDefault();items[0].focus();}
    }
  }}>
    <div className="sw-top"><h2>Стратегии и Backtest</h2><div className="sw-row"><button className={tab==='editor'?'active':'secondary'} onClick={()=>switchTab('editor')}>Конструктор</button><button className={tab==='optimization'?'active':'secondary'} onClick={()=>switchTab('optimization')}>Оптимизация</button><button className={tab==='results'?'active':'secondary'} onClick={()=>switchTab('results')}>Результаты</button><button className={tab==='projects'?'active':'secondary'} onClick={()=>switchTab('projects')}>Python-проекты</button><button className={tab==='environments'?'active':'secondary'} onClick={()=>switchTab('environments')}>Python-окружения</button><button className="secondary" disabled={busy} onClick={close}>Закрыть ×</button></div></div>
    {error&&<div className="sw-error sw-message" role="alert">{error}</div>}{notice&&<div className="sw-message" role="status">{notice}</div>}
    {strategyKind==='python'&&!pythonEnabled&&pythonError&&<div className="sw-error sw-message" role="alert">Брокер Python недоступен: {pythonError}. Визуальные стратегии остаются доступны.</div>}
    <div className={'sw-layout'+((tab==='environments'||tab==='projects')?' sw-environments-layout':'')}>
      <aside className="sw-side"><div className="sw-row"><h3>Стратегии</h3><button className="secondary" disabled={busy} onClick={()=>void action(refreshStrategies)}>↻</button></div>
        <div className="sw-row sw-archive-tabs"><button className={!showArchived?'active':'secondary'} disabled={busy} onClick={()=>switchArchive(false)}>Активные</button><button className={showArchived?'active':'secondary'} disabled={busy} onClick={()=>switchArchive(true)}>Архив</button></div><div className="sw-create"><button disabled={busy} onClick={()=>create('visual')}>+ Визуальная</button><button className="secondary" disabled={busy} onClick={()=>switchTab('projects')}>+ Python</button><button className="secondary" disabled={busy} onClick={()=>create('python')}>+ SDK</button></div>
        <div className="sw-list">{strategies.map(s=><button key={s.id} disabled={busy} className={saved?.id===s.id?'active':'secondary'} onClick={()=>void load(s.id)}><b>{s.name}</b><small>{s.kind} · v{s.revision}</small></button>)}{!strategies.length&&<p className="sw-note">{showArchived?'Архив пуст.':'Нет сохранённых стратегий.'}</p>}</div>
        <h3>История запусков</h3><div className="sw-list">{runs.map(r=><button key={r.id} className={runId===r.id?'active':'secondary'} onClick={()=>{setRunId(r.id);switchTab('results');}}><b>{r.request.instrument.symbol} · v{r.revision}</b><small>{r.strategy_context?.name??strategies.find(s=>s.id===r.strategy_id)?.name??r.strategy_id.slice(0,8)} · TF {r.strategy_context?.signal_timeframe??"—"}</small>{parameterText(r.strategy_context)&&<small title={parameterText(r.strategy_context)}>{parameterText(r.strategy_context)}</small>}<small>{when(r.created_at)} UTC</small><span className={'sw-status '+r.status}>{statusNames[r.status]??r.status}</span></button>)}</div>
        <div className="sw-row"><button className="secondary" disabled={!offset} onClick={()=>setOffset(x=>Math.max(0,x-50))}>←</button><span>{runs.length?offset+1:0}–{runs.length?offset+runs.length:0}</span><button className="secondary" disabled={runs.length<50} onClick={()=>setOffset(x=>x+50)}>→</button></div>
      </aside>
      <div className="sw-center">{tab==='projects'?<PythonProjects onDirty={setProjectsDirty} onConnect={id=>{setShowArchived(false);void refreshStrategies();void load(id);}}/>:tab==='environments'?<PythonEnvironments profiles={environments}/>:tab==='optimization'?<OptimizationView draft={draft} scenario={scenario} strategyId={saved?.id??''} version={version}
        dirty={dirty} archived={archived} busy={busy} pythonAvailable={pythonEnabled&&!environmentMissing} parallelLimit={parallelLimit} selectedId={optimizationId} setSelectedId={setOptimizationId}
        revisions={revisions} parameterHints={parameterHints} latestVersion={saved?.revision} onRevision={v=>saved&&void load(saved.id,v)}
        onSaved={(id,revision)=>{void refreshStrategies();void load(id,revision);}}
        strategyNames={Object.fromEntries(strategies.map(s=>[s.id,s.name]))}
        onBacktest={id=>{setRunId(id);setOffset(0);setTab('results');}}
        />:tab==='editor'?<><div className="sw-row sw-editor-heading"><strong>{strategyKind==='visual'?'Визуальный редактор':'Python редактор'}{dirty?' · не сохранено':''}</strong>
        {saved&&<select aria-label="Версия стратегии" disabled={busy} value={version} onChange={e=>void load(saved.id,Number(e.target.value))}>{revisions.map(v=><option key={v.revision} value={v.revision}>v{v.revision}{v.signal_timeframe?" · "+v.signal_timeframe:""}{v.parameters&&Object.keys(v.parameters).length?" · "+Object.entries(v.parameters).map(([k,p])=>k+"="+p.value).join("; "):""}</option>)}</select>}
        <button disabled={busy||older||archived||!dirty} onClick={()=>void save()}>{saved?'Сохранить версию':'Сохранить'}</button>{saved&&(archived?<><button className="secondary" disabled={busy} onClick={()=>void restore()}>Восстановить</button><button className="secondary sw-delete" disabled={busy} onClick={()=>void purge()}>Удалить навсегда</button></>:<button className="secondary" disabled={busy} onClick={()=>void archive()}>В архив</button>)}</div>
        {archived&&<p className="sw-note">Стратегия в архиве. Восстановите её для редактирования и запуска.</p>}
        {older&&!archived&&<p className="sw-note">Историческая версия доступна для просмотра и запуска. Для редактирования выберите текущую.</p>}
        {draft.research_origin&&<div className="sw-row"><span className="sw-note">Исходный кандидат{draft.research_origin.source_revision?" из v"+draft.research_origin.source_revision:""}: TF {draft.research_origin.scenario.signal_timeframe}, лимит плеча {String(draft.research_origin.scenario.config.max_leverage)}, комиссия {String(draft.research_origin.scenario.config.fee_rate)}. Обычный Backtest использует условия справа.</span><button className="secondary" disabled={busy||archived} onClick={()=>void action(async()=>{const origin=draft.research_origin!;const r=await api<Run>('/optimizations/'+origin.optimization_id+'/trials/'+origin.candidate_index+'/backtest'+(origin.window==null?'':'?window='+origin.window),'POST');setRunId(r.id);setTab('results');setOffset(0);})}>Backtest исходного кандидата</button></div>}
        <StrategyEditor draft={draft} setDraft={setDraft} disabled={older||archived||busy} environments={environments} documentKey={(saved?.id??'new')+':'+(version??0)} onSave={()=>{if(dirty&&!older&&!archived&&!busy)void save();}}/></>:<><ResultView run={run} report={report} error={reportError} loading={loadingReport}/>{run&&active(run)&&<button disabled={busy||run.cancel_requested} className="secondary" onClick={()=>void cancel()}>Отменить запуск</button>}</>}</div>
      <aside className="sw-config"><ScenarioEditor native={native} draft={draft} hints={parameterHints} scenario={scenario} switchMarket={switchMarket} setScenario={next=>{setScenario(next);setError('');}}/>{tab!=='optimization'&&<><button className="sw-launch" disabled={busy||!saved||archived||dirty||environmentMissing||nativeInvalid||(strategyKind==='python'&&!pythonEnabled)||!period.ok} onClick={()=>void launch()}>Запустить Backtest</button>
        {nativeInvalid?<p className="sw-error">Backtesting.py: выберите MOEX shares или Bybit linear, плечо 1 и нулевое проскальзывание.</p>:strategyKind==='python'&&!pythonEnabled?<p className="sw-note">Для запуска Python подключите локальный брокер исполнителя. Визуальные стратегии остаются доступны.</p>:environmentMissing?<p className="sw-note">Выбранное окружение недоступно. Установите его на хосте или выберите другое и сохраните версию.</p>:dirty?<p className="sw-note">Сохраните стратегию перед запуском.</p>:saved&&<p className="sw-note">Будет выполнена версия v{version}.</p>}</>}</aside>
    </div>
  </section></div>;
}
