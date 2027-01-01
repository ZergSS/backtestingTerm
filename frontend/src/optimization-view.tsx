import {warmupAdvice} from "./warmup-advice";
import {OptimizationHeatmap} from "./optimization-heatmap";
import {OptimizationComparison} from "./optimization-comparison";
import {WalkForwardAnalyticsView} from "./walk-forward-analytics";
import {HoldoutSelectionFields} from "./holdout-selection-fields";
import {WalkForwardFields} from "./walk-forward-fields";
import {useEffect,useRef,useState,type Dispatch,type SetStateAction} from 'react';
import {PythonOptimizationBuilder} from "./python-optimization-builder";
import {api,errorText} from './strategy-api';
import {metricLabels} from './metric-labels';
import {availableTargets,axisLabel,axisValueLabel,autoWalkForward,defaultHoldout,isActive,makeOptimizationRequest,makePythonOptimizationRequest,MAX_AXES,MAX_BAR_EVALUATIONS,newAxis,newForm,objectives,rankedTrials,targetKey,type AxisInput,type Method,type Objective,type OptimizationForm,type OptimizationJob,type OptimizationReport,type Trial} from './optimization-model';
import {parameterText,type Definition,type Draft,type Scenario,type StrategyContext,type ParameterHint} from './strategy-model';

const stateLabels:Record<string,string>={queued:'В очереди',preparing:'Загрузка истории',running:'Расчёт',reporting:'Отчёт',completed:'Готово',failed:'Ошибка',cancelled:'Отменён',paused:'Пауза'};
const trialLabels:Record<Trial['status'],string>={completed:'Готово',invalid:'Недопустимый',unranked:'Вне рейтинга'};
const methodLabels={grid:'Полный перебор (Grid Search)',random:'Случайный поиск (Random Search)',tpe:'Optuna TPE'};
const metricColumns=['return_pct','net_profit','max_drawdown_pct','profit_factor','sharpe_ratio','trade_count','final_equity'] as const;
const format=(v:string|number|null|undefined)=>v==null?'—':Number.isFinite(Number(v))?Number(v).toLocaleString('ru-RU',{maximumFractionDigits:8}):String(v);
const when=(value:string)=>value.slice(0,16).replace('T',' ');
function Reason({trial}:{trial:Trial}){
  const reason=trial.reason;
  if(!reason)return null;
  const translated:Record<string,string>={'Minimum closed trade count not reached':'Не достигнут минимум закрытых сделок','Objective undefined':'Целевая метрика не определена'};
  return <small className="sw-note">{translated[reason]??reason}</small>;
}
function WalkForwardTable({report,jobId,locked,onCandidate,onSave}:{report:OptimizationReport;jobId:string;locked:boolean;onSave?:(window:number,index:number)=>void;onCandidate:(window:number,index:number,segment:"training"|"holdout")=>void}){
  const wf=report.walk_forward_result!;
  const [selected,setSelected]=useState(0);
  const window=wf.windows[selected];
  const winner=window.holdout.trial;
  const win=winner?window.trials.find(t=>t.index===winner.index):undefined;
  return <section><h3>Walk-Forward Analysis</h3>
    <p className="sw-note">Проверено {wf.evaluated_windows} из {wf.windows.length} окон · пропущено {wf.skipped_windows} · хвост {wf.unused_tail_minutes} мин. Счёт независим в каждом окне; единого рейтинга нет.</p>
    <div className="sw-table-wrap"><table><thead><tr><th>Окно</th><th>In-Sample (UTC)</th><th>Out-of-Sample (UTC)</th><th>Параметры</th><th>Доходность IS, %</th><th>Доходность OOS, %</th><th>Сделок OOS</th></tr></thead><tbody>
      {wf.windows.map(w=><tr key={w.index} className={selected===w.index?"sw-opt-selected":""}><td><button className="secondary" onClick={()=>setSelected(w.index)}>{w.index+1}</button></td><td>{when(w.holdout.training_start)} — {when(w.holdout.start)}</td><td>{when(w.holdout.start)} — {when(w.holdout.end)}</td><td>{w.holdout.trial?report.spec.axes.map((a,i)=>a.field+"="+axisValueLabel(a,w.holdout.trial!.values[i])).join("; "):"Нет кандидата"}</td><td>{format(w.trials.find(t=>t.index===w.holdout.trial?.index)?.return_pct)}</td><td>{format(w.holdout.trial?.return_pct)}</td><td>{format(w.holdout.trial?.trade_count)}</td></tr>)}
    </tbody></table></div>
    <WalkForwardAnalyticsView report={report} jobId={jobId}/>
    <h3>Окно {window.index+1}</h3>
    {winner?<><div className="sw-table-wrap"><table><thead><tr><th>Метрика</th><th>In-Sample</th><th>Out-of-Sample</th></tr></thead><tbody>{metricColumns.map(k=><tr key={k}><td>{metricLabels[k]}</td><td>{format(win?.[k])}</td><td>{format(winner[k])}</td></tr>)}</tbody></table></div><Reason trial={winner}/>
    <button disabled={locked||!winner.run_id} onClick={()=>onCandidate(window.index,winner.index,"holdout")}>Backtest Out-of-Sample</button></>:<p className="sw-note">Нет подходящего кандидата In-Sample.</p>}
    {window.native_result&&<p className="sw-note">Нативный победитель: {window.native_result.best_index==null?"—":report.spec.axes.map((a,i)=>a.field+"="+window.trials.find(t=>t.index===window.native_result!.best_index)?.values[i]).join("; ")}. OOS проверяет выбранного на IS кандидата.</p>}
    <TrialTable key={window.index} report={{...report,input_id:window.input_id,trials:window.trials,ranking:window.ranking,pareto_front:window.pareto_front}} locked={locked} onCandidate={index=>onCandidate(window.index,index,"training")} onSave={onSave?index=>onSave(window.index,index):undefined}/>
  </section>;
}
type Props={draft:Draft;scenario:Scenario;strategyId:string;version?:number;dirty:boolean;archived:boolean;busy:boolean;pythonAvailable:boolean;parallelLimit:number;selectedId:string;setSelectedId:Dispatch<SetStateAction<string>>;revisions:({revision:number}&Partial<StrategyContext>)[];parameterHints:ParameterHint[];onRevision:(v:number)=>void;strategyNames:Record<string,string>;onBacktest:(id:string)=>void;latestVersion?:number;onSaved:(id:string,revision:number)=>void};
type Plan=ReturnType<typeof makeOptimizationRequest>|ReturnType<typeof makePythonOptimizationRequest>;
function Builder({definition,scenario,strategyId,version,dirty,archived,locked,onLaunch}:{
  definition:Definition;scenario:Scenario;strategyId:string;version?:number;dirty:boolean;archived:boolean;locked:boolean;onLaunch:(plan:Plan)=>void;
}){
  const [form,setForm]=useState<OptimizationForm>(()=>newForm(definition));
  const targets=availableTargets(definition,scenario);
  const unused=targets.filter(t=>!form.axes.some(a=>a.target===targetKey(t)));
  const patch=(part:Partial<OptimizationForm>)=>setForm(f=>({...f,...part}));
  const changeAxis=(index:number,change:Partial<AxisInput>)=>setForm(f=>({...f,axes:f.axes.map((a,i)=>i===index?{...a,...change}:a)}));
  let plan:Plan|null=null,problem='';
  if(!strategyId||!version||dirty)problem='Сохраните стратегию перед запуском оптимизации.';
  else if(archived)problem='Восстановите стратегию из архива перед запуском.';
  else try{plan=makeOptimizationRequest(strategyId,version,scenario,definition,form);}catch(e){problem=errorText(e);}
  const advice=warmupAdvice({kind:"visual",definition},scenario,plan?.body.spec.axes??[]);
  return <form className="sw-opt-builder" onSubmit={e=>{e.preventDefault();if(!locked&&plan)onLaunch(plan);}}>
    <fieldset disabled={locked||archived} className="sw-opt-fieldset">
      <div className="sw-fields">
        <label>Метод<select value={form.method} onChange={e=>patch({method:e.target.value as Method})}>{Object.entries(methodLabels).map(([v,label])=><option key={v} value={v}>{label}</option>)}</select></label>
        <label>Целевая метрика<select value={form.objective} disabled={form.pareto} onChange={e=>patch({objective:e.target.value as Objective})}>{objectives.map(key=><option key={key} value={key}>{metricLabels[key]}</option>)}</select></label>
        <label>Лимит испытаний<input type="number" min={1} max={128} step={1} value={form.maxTrials} onChange={e=>patch({maxTrials:e.target.value})}/></label>
        <label>Мин. закрытых сделок<input type="number" min={0} max={1_000_000} step={1} value={form.minTrades} onChange={e=>patch({minTrades:e.target.value})}/></label>
        {form.method!=='grid'&&<label>Случайное зерно (Seed)<input type="number" min={0} max={2**32-1} step={1} value={form.seed} onChange={e=>patch({seed:e.target.value})}/></label>}
      </div>
      {form.method==="tpe"&&<div className="sw-fields"><label>Стартовых испытаний TPE<input type="number" min={1} max={100} value={form.tpeStartup??"10"} onChange={e=>patch({tpeStartup:e.target.value})}/></label><p className="sw-note">Optuna 4.6.0: адаптивный поиск фиксированными группами; число workers влияет на последовательность, скорость завершения контейнеров — нет.</p></div>}
      <label className="sw-check"><input type="checkbox" checked={!!form.pareto} onChange={e=>patch(e.target.checked?{pareto:true,objective:"return_pct"}:{pareto:false})}/>Pareto: максимум доходности, минимум просадки</label>
            <WalkForwardFields onAuto={()=>patch({walkForward:autoWalkForward(scenario),holdoutStart:""})} value={form.walkForward} onChange={walkForward=>patch({walkForward,holdoutStart:""})}/>
      {!form.walkForward&&<>      <div className="sw-fields">
        <label>Начало Out-of-Sample (UTC, необязательно)<input value={form.holdoutStart??""} onChange={e=>patch({holdoutStart:e.target.value})} placeholder="ГГГГ-ММ-ДД ЧЧ:ММ"/></label>
        <button type="button" className="secondary" onClick={()=>patch({holdoutStart:defaultHoldout(scenario)})}>Разделить 70 / 30</button>
        <button type="button" className="secondary" disabled={!form.holdoutStart} onClick={()=>patch({holdoutStart:""})}>Только In-Sample</button>
      </div>
      {form.holdoutStart&&<p className="sw-note">Подбор до указанной даты. После неё — независимая проверка только кандидата, выбранного на IS, с новым счётом.</p>}
</>}
      <HoldoutSelectionFields form={form} onChange={patch}/>
      <div className="sw-row"><h3>Оптимизируемые параметры</h3><button type="button" className="secondary" disabled={!unused.length||form.axes.length>=MAX_AXES} onClick={()=>unused[0]&&patch({axes:[...form.axes,newAxis(unused[0])]})}>+ Параметр</button></div>
      {form.axes.map((axis,i)=><div className="sw-opt-axis" key={i}>
        <div className="sw-opt-axis-head">
          <label>Параметр<select aria-label={'Параметр '+(i+1)} value={axis.target} onChange={e=>{const target=targets.find(t=>targetKey(t)===e.target.value);if(target)changeAxis(i,newAxis(target));}}>{targets.filter(t=>targetKey(t)===axis.target||!form.axes.some(a=>a.target===targetKey(t))).map(t=><option key={targetKey(t)} value={targetKey(t)}>{t.label}</option>)}</select></label>
          <label>Способ задания<select aria-label={'Способ задания '+(i+1)} value={axis.mode} onChange={e=>changeAxis(i,{mode:e.target.value as AxisInput['mode']})}><option value="list">Список</option><option value="range" disabled={targets.find(t=>targetKey(t)===axis.target)?.field==="signal_timeframe"}>Диапазон</option></select></label>
          <button type="button" className="secondary" aria-label={'Удалить параметр '+(i+1)} disabled={form.axes.length<=1} onClick={()=>patch({axes:form.axes.filter((_,j)=>i!==j)})}>×</button>
        </div>
        {axis.mode==='range'?<div className="sw-fields">{([['from','От'],['to','До'],['step','Шаг']] as const).map(([key,title])=><label key={key}>{title}<input aria-label={title+' '+(i+1)} inputMode="decimal" value={axis[key]} onChange={e=>changeAxis(i,{[key]:e.target.value})}/></label>)}</div>:<label>Значения<input aria-label={'Значения '+(i+1)} value={axis.values} onChange={e=>changeAxis(i,{values:e.target.value})} placeholder={targets.find(t=>targetKey(t)===axis.target)?.field==="signal_timeframe"?"5m; 15m; 1h":"5; 9; 12"}/></label>}
        <small className="sw-note">Текущее значение: {targets.find(t=>targetKey(t)===axis.target)?.current??'не задано'}</small>
      </div>)}
      {form.axes.some(a=>targets.find(t=>targetKey(t)===a.target)?.scope==="scenario")&&<p className="sw-note">Оси сценария применяются к IS и к выбранному кандидату OOS. Прогрев должен быть достаточным для самого длинного таймфрейма. Лимит плеча счёта не изменяет плечо заявки.</p>}
      <p className="sw-note">До 8 параметров, 64 значений на параметр. Для дробных чисел используйте точку; список разделяйте пробелом, запятой или точкой с запятой. Диапазон включает конечное значение, если оно попадает на шаг.</p>
    </fieldset>
    {problem&&<p className="sw-error" role="alert">{problem}</p>}
    {plan&&<div className="sw-opt-plan"><div><span>Всего комбинаций</span><strong>{format(plan.cardinality)}</strong></div><div><span>Будет проверено</span><strong>{format(plan.trialCount)}</strong></div><div><span>Свечей × испытаний (макс.)</span><strong>{format(plan.maximumBars)}</strong></div></div>}
    {advice&&<p className="sw-note">Прогрев для сетки: ≈ {advice.days} дн. ({advice.signalBars} сигнальных свечей){advice.insufficient?" — увеличьте прогрев в правой панели.":""} Оценка, не гарантия покрытия.</p>}
    {plan?.windowCount&&<p className="sw-note">Окон: {plan.windowCount}. Дополнительно до одной OOS-проверки на окно. Неиспользованный хвост: {plan.unusedTail} мин.</p>}
    {plan&&plan.maximumBars>MAX_BAR_EVALUATIONS&&<p className="sw-note">Оценка превышает лимит 20 млн свечей. Сервер проверит фактическое количество с учётом торговых сессий; расчёт может быть отклонён.</p>}
    <div className="sw-row"><p className="sw-note">Период, инструмент и счёт — в правой панели. Подбор выполняется на выбранной истории (in-sample).</p><button disabled={locked||!plan} type="submit">Запустить оптимизацию</button></div>
  </form>;
}
function TrialTable({report,locked,onCandidate,onSave}:{report:OptimizationReport;locked:boolean;onCandidate:(index:number)=>void;onSave?:(index:number)=>void}){
  const [column,setColumn]=useState<'rank'|typeof metricColumns[number]>('rank');
  const [ascending,setAscending]=useState(true);
  const [filter,setFilter]=useState<'all'|'ranked'|'other'|'pareto'>('all');
  const rank=new Map(report.ranking.map((index,i)=>[index,i+1]));
  const front=new Set(report.pareto_front??[]);
  const rows=rankedTrials(report).filter(t=>filter==='all'||(filter==='pareto'?front.has(t.index):filter==='ranked'?rank.has(t.index):!rank.has(t.index)));
  if(column!=='rank')rows.sort((a,b)=>{
    const av=a[column],bv=b[column];
    if(av==null||bv==null)return av==null&&bv==null?a.index-b.index:av==null?1:-1;
    return (Number(av)-Number(bv))*(ascending?1:-1)||a.index-b.index;
  });else if(!ascending)rows.sort((a,b)=>(rank.has(a.index)&&rank.has(b.index)?rank.get(b.index)!-rank.get(a.index)!:rank.has(a.index)?-1:rank.has(b.index)?1:a.index-b.index));
  function sort(next:typeof column){if(next===column)setAscending(a=>!a);else{setColumn(next);setAscending(next==='rank'||next==='max_drawdown_pct');}}
  const head=(key:typeof column,label:string)=><th key={key} aria-sort={column===key?(ascending?'ascending':'descending'):'none'}><button type="button" className="sw-opt-sort" onClick={()=>sort(key)}>{label}{column===key?(ascending?' ↑':' ↓'):''}</button></th>;
  return <><OptimizationHeatmap report={report} locked={locked} onCandidate={onCandidate} onSave={onSave}/><div className="sw-row"><h3>Комбинации параметров</h3><label>Показать<select value={filter} onChange={e=>setFilter(e.target.value as typeof filter)}><option value="all">Все ({report.trials.length})</option><option value="ranked">В рейтинге ({report.ranking.length})</option>{report.spec.pareto&&<option value="pareto">Фронт Pareto ({front.size})</option>}<option value="other">Вне рейтинга / недопустимые</option></select></label></div>
    <div className="sw-table-wrap sw-opt-table"><table><thead><tr>{head('rank','Место')}{report.spec.axes.map(a=><th key={targetKey(a)}>{axisLabel(report.template,a)}</th>)}{metricColumns.map(k=>head(k,metricLabels[k]))}<th>Статус</th><th>Действие</th></tr></thead>
      <tbody>{rows.map(t=><tr key={t.index} className={(report.spec.pareto?front.has(t.index):rank.get(t.index)===1)?'sw-opt-best':''}><td>{rank.get(t.index)??'—'}</td>{t.values.map((v,i)=><td key={i}>{axisValueLabel(report.spec.axes[i],v)}</td>)}{metricColumns.map(k=><td key={k} className={k==='return_pct'||k==='net_profit'?t[k]==null?'':Number(t[k])<0?'sw-negative':'sw-positive':''}>{format(t[k])}</td>)}<td className="sw-opt-trial-status"><span className={'sw-status '+(t.status==='invalid'?'failed':t.status)}>{trialLabels[t.status]}{front.has(t.index)?" · Pareto":""}</span><Reason trial={t}/></td><td><button type="button" className="secondary" disabled={locked||!t.run_id} onClick={()=>onCandidate(t.index)}>Backtest</button> <button type="button" className="secondary" disabled={locked||!t.run_id||!onSave} onClick={()=>onSave?.(t.index)}>Сохранить новой версией</button></td></tr>)}</tbody></table>
      {!rows.length&&<p className="sw-note">Нет комбинаций по этому фильтру.</p>}
    </div></>;
}
export function OptimizationView(props:Props){
  const {draft,scenario,strategyId,version,dirty,archived,busy,pythonAvailable,selectedId,setSelectedId,revisions,onRevision,strategyNames,onBacktest,latestVersion,onSaved,parameterHints}=props;
  const latestSelection=useRef({strategyId,version,dirty});
  latestSelection.current={strategyId,version,dirty};
  const [jobs,setJobs]=useState<OptimizationJob[]>([]);
  const [offset,setOffset]=useState(0);
  const [baseline,setBaseline]=useState<{job:OptimizationJob;report:OptimizationReport}|null>(null);
  const [savedNotice,setSavedNotice]=useState('');
  const [onlySelected,setOnlySelected]=useState(false);
  const [job,setJob]=useState<OptimizationJob|null>(null);
  const [loaded,setLoaded]=useState<{id:string;report:OptimizationReport}|null>(null);
  const [checkpoint,setCheckpoint]=useState<{id:string;trials:Trial[]}|null>(null);
  const [listError,setListError]=useState('');
  const [jobError,setJobError]=useState('');
  const [actionError,setActionError]=useState<{area:'builder'|'result';message:string}|null>(null);
  const [pending,setPending]=useState(false);
  const [refresh,setRefresh]=useState(0);
  const mounted=useRef(false),lock=useRef(false),scrollToResult=useRef(false);
  const resultRef=useRef<HTMLElement>(null);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
  const filter=onlySelected?strategyId:'';
  useEffect(()=>{setOffset(0);},[filter]);
  useEffect(()=>{
    let stopped=false;let timer:number|undefined;const c=new AbortController();
    const poll=async()=>{try{
      const data=await api<OptimizationJob[]>('/optimizations?limit=30&offset='+offset+(filter?'&strategy_id='+encodeURIComponent(filter):''),'GET',undefined,c.signal);
      if(!stopped){setJobs(data);setListError('');if(data.length)setSelectedId(prev=>prev||data[0].id);}
    }catch(e){if(!stopped)setListError(errorText(e));}
    finally{if(!stopped)timer=window.setTimeout(poll,2500);}};
    void poll();return()=>{stopped=true;c.abort();window.clearTimeout(timer);};
  },[filter,offset,refresh,setSelectedId]);
  useEffect(()=>{
    setJob(null);setLoaded(null);setCheckpoint(null);setJobError('');
    if(!selectedId)return;
    let stopped=false;let timer:number|undefined;const c=new AbortController();
    const poll=async()=>{try{
      const data=await api<OptimizationJob>('/optimizations/'+selectedId,'GET',undefined,c.signal);
      if(stopped)return;setJob(data);setJobError('');
      if(data.status==='completed'){
        const report=await api<OptimizationReport>('/optimizations/'+selectedId+'/report','GET',undefined,c.signal);
        if(!stopped)setLoaded({id:selectedId,report});
      }else{
        if(data.resumable&&data.processed_trials>0){
          const trials=await api<Trial[]>('/optimizations/'+selectedId+'/checkpoint?limit=20','GET',undefined,c.signal);
          if(!stopped)setCheckpoint({id:selectedId,trials});
        }
        if(!stopped&&(isActive(data)||data.status==="paused"))timer=window.setTimeout(poll,isActive(data)?800:2500);
      }
    }catch(e){if(!stopped){setJobError(errorText(e));timer=window.setTimeout(poll,4000);}}};
    void poll();return()=>{stopped=true;c.abort();window.clearTimeout(timer);};
  },[selectedId,refresh]);
  async function action(fn:()=>Promise<void>,area:'builder'|'result'='result'){if(lock.current)return;lock.current=true;setPending(true);setActionError(null);try{await fn();}catch(e){if(mounted.current)setActionError({area,message:errorText(e)});}finally{lock.current=false;if(mounted.current)setPending(false);}}
  const current=job?.id===selectedId?job:null,report=loaded?.id===selectedId?loaded.report:null;
  useEffect(()=>{if(current&&scrollToResult.current){scrollToResult.current=false;resultRef.current?.scrollIntoView({block:'start',behavior:'smooth'});}},[current?.id]);
  const locked=pending||busy;
  const canSave=!!current&&current.strategy_id===strategyId&&!!latestVersion&&!dirty&&!archived;
  function saveCandidate(index:number,windowIndex?:number){
    if(!current||!canSave||!latestVersion||!window.confirm('Создать v'+(latestVersion+1)+' из исходной версии v'+current.revision+' исследования? Существующие версии останутся неизменными.'))return;
    void action(async()=>{
      const next=await api<{id:string;revision:number}>('/optimizations/'+current.id+'/trials/'+index+'/save'+(windowIndex==null?'':'?window='+windowIndex),'POST',{expected_revision:latestVersion,source_revision:current.revision});
      if(mounted.current){setSavedNotice('Сохранена версия v'+next.revision+'.'+(report?.trials.find(t=>t.index===index)?.scenario?" Сценарий исходного кандидата сохранён в версии.":""));const active=latestSelection.current;if(active.strategyId===next.id&&!active.dirty)onSaved(next.id,next.revision);}
    });
  }
  function control(operation:"pause"|"resume"|"cancel"){
    if(!current)return;
    void action(async()=>{
      const next=await api<OptimizationJob>('/optimizations/'+current.id+'/'+operation,'POST');
      if(mounted.current){setJob(next);setRefresh(r=>r+1);}
    });
  }
  function launch(plan:Plan){void action(async()=>{
    const next=await api<OptimizationJob>("/optimizations","POST",plan.body);
    if(mounted.current){scrollToResult.current=true;setSelectedId(next.id);setOffset(0);setRefresh(r=>r+1);}
  },"builder");}
  return <section className="sw-opt">
    <div className="sw-row"><div><h3>Оптимизация стратегии</h3><strong>{draft.kind==='visual'?draft.definition.name:draft.name}{version?' · v'+version:''}</strong></div>{strategyId&&<label>Версия<select value={version} disabled={locked} onChange={e=>{onRevision(Number(e.target.value));}}>{revisions.map(v=><option key={v.revision} value={v.revision}>v{v.revision}{v.signal_timeframe?" · "+v.signal_timeframe:""}{v.parameters&&Object.keys(v.parameters).length?" · "+Object.entries(v.parameters).map(([k,p])=>k+"="+p.value).join("; "):""}</option>)}</select></label>}</div>
    {draft.kind==='visual'?<Builder key={strategyId+':'+version+':'+JSON.stringify(draft.definition.indicators.map(i=>[i.id,i.kind]))} definition={draft.definition} scenario={scenario} strategyId={strategyId} version={version} dirty={dirty} archived={archived} locked={locked} onLaunch={launch}/>:<PythonOptimizationBuilder key={strategyId+':'+version} draft={draft} scenario={scenario} strategyId={strategyId} version={version} dirty={dirty} archived={archived} locked={locked} available={pythonAvailable} parallelLimit={props.parallelLimit} hints={parameterHints} onLaunch={launch}/>}

    {actionError?.area==='builder'&&<p className="sw-error" role="alert">{actionError.message}</p>}
    <section className="sw-opt-history">
      <div className="sw-row"><h3>История оптимизаций</h3><div className="sw-row"><label className="sw-check"><input type="checkbox" checked={onlySelected} disabled={!strategyId} onChange={e=>setOnlySelected(e.target.checked)}/>Только выбранная стратегия</label><button className="secondary" onClick={()=>setRefresh(r=>r+1)}>↻</button></div></div>
      {listError&&<p className="sw-error" role="alert">{listError}</p>}
      <div className="sw-table-wrap sw-opt-history-table"><table><thead><tr><th>Стратегия</th><th>Инструмент</th><th>TF / параметры</th><th>Дата запуска (UTC)</th><th>Испытания</th><th>Статус</th><th>Сравнение</th></tr></thead><tbody>
        {jobs.map(j=><tr key={j.id} className={selectedId===j.id?'sw-opt-selected':''}><td><button type="button" className="secondary" onClick={()=>{setActionError(null);if(j.id===selectedId)resultRef.current?.scrollIntoView({block:'start',behavior:'smooth'});else scrollToResult.current=true;setSelectedId(j.id);}}>{j.strategy_context?.name??strategyNames[j.strategy_id]??j.strategy_id.slice(0,8)} · v{j.revision}</button></td><td>{j.request.instrument.symbol}</td><td>{j.optimization_spec.axes.some(a=>a.scope==="scenario"&&a.field==="signal_timeframe")?j.optimization_spec.axes.find(a=>a.scope==="scenario"&&a.field==="signal_timeframe")!.values.map(v=>axisValueLabel({scope:"scenario",field:"signal_timeframe"},v)).join(" / "):j.strategy_context?.signal_timeframe??"—"}<small>{parameterText(j.strategy_context)}</small><small>{j.optimization_spec.axes.map(a=>a.field+"="+a.values.map(v=>axisValueLabel(a,v)).join("/")).join("; ")}</small></td><td>{when(j.created_at)}</td><td>{j.processed_trials}/{j.total_trials??'…'}</td><td className={'sw-status '+j.status}>{stateLabels[j.status]??j.status}</td><td><button className="secondary" disabled={locked||j.status!=="completed"} onClick={()=>void action(async()=>{const r=await api<OptimizationReport>("/optimizations/"+j.id+"/report");if(mounted.current)setBaseline({job:j,report:r});})}>{baseline?.job.id===j.id?"Выбрано":"Сравнить"}</button></td></tr>)}
      </tbody></table>{!jobs.length&&!listError&&<p className="sw-note">Нет сохранённых оптимизаций.</p>}</div>
      <div className="sw-row"><button className="secondary" disabled={!offset} onClick={()=>setOffset(x=>Math.max(0,x-30))}>←</button><span>{jobs.length?offset+1:0}–{jobs.length?offset+jobs.length:0}</span><button className="secondary" disabled={jobs.length<30} onClick={()=>setOffset(x=>x+30)}>→</button></div>
    </section>
    {baseline&&<div className="sw-row"><span className="sw-note">Для сравнения выбрана оптимизация {baseline.job.id.slice(0,8)}. Откройте другой завершённый расчёт.</span><button className="secondary" onClick={()=>setBaseline(null)}>Сбросить</button></div>}
    {jobError&&<p className="sw-error" role="alert">{jobError}</p>}
    {current&&<section ref={resultRef} className="sw-opt-result">
      <div className="sw-row"><h3>{report?.template.name??strategyNames[current.strategy_id]??current.strategy_id.slice(0,8)} · v{current.revision} · {current.request.instrument.symbol}</h3><span className={'sw-status '+current.status}>{stateLabels[current.status]??current.status}</span></div>
      {current.request.specification_origin&&<p className="sw-note">Спецификация: {current.request.specification_origin.mode==="manual_override"?"ручной override":"текущий снимок"} · {when(current.request.specification_origin.observed_at)} UTC (не историческое подтверждение).</p>}
      <p className="sw-note">{current.request.instrument.exchange.toUpperCase()} / {current.request.instrument.market} · {when(current.request.start)} — {when(current.request.end)} UTC · {methodLabels[current.optimization_spec.method]} · {metricLabels[current.optimization_spec.objective]}</p>
      <div className="sw-row"><span>{current.processed_trials} / {current.total_trials??'…'} испытаний{current.cancel_requested?' · отмена запрошена':current.pause_requested?' · пауза запрошена':''}</span>
        {current.resumable&&["queued","preparing","running"].includes(current.status)&&<button className="secondary" disabled={locked||current.cancel_requested||current.pause_requested} onClick={()=>control("pause")}>Приостановить</button>}
        {current.resumable&&current.status==="paused"&&<button disabled={locked||current.cancel_requested} onClick={()=>control("resume")}>Продолжить</button>}
        {(isActive(current)||current.status==="paused")&&<button className="secondary" disabled={locked||current.cancel_requested} onClick={()=>control("cancel")}>Отменить оптимизацию</button>}
      </div>
      {"kind" in current.optimization_spec&&current.optimization_spec.kind==="python"&&<p className="sw-note">Параллельность по плану: {current.optimization_spec.parallel_workers??1}; текущий лимит брокера: {props.parallelLimit}.</p>}
      {(isActive(current)||current.status==="paused")&&<progress max={current.total_trials??1} value={current.total_trials?current.processed_trials:undefined}/>}
      {current.resumable&&current.status!=="completed"&&<p className="sw-note">Завершённые испытания сохранены. Пауза дожидается текущей группы испытаний; при подготовке сначала сохраняется история. {current.eta_seconds!=null&&<>Оценка оставшихся вычислений: {Math.ceil(current.eta_seconds/60)} мин. (без очереди и пауз).</>}</p>}
      {current.status!=="completed"&&checkpoint?.id===current.id&&checkpoint.trials.length>0&&<section>
        <h3>Сохранённые испытания (последние {checkpoint.trials.length})</h3>
        <div className="sw-table-wrap"><table><thead><tr><th>Комбинация</th><th>Доходность, %</th><th>Просадка, %</th><th>Profit Factor</th><th>Сделок</th></tr></thead>
          <tbody>{checkpoint.trials.map(t=><tr key={t.index}><td>{t.values.map((v,i)=>current.optimization_spec.axes[i].field+"="+axisValueLabel(current.optimization_spec.axes[i],v)).join("; ")}</td><td>{format(t.return_pct)}</td><td>{format(t.max_drawdown_pct)}</td><td>{format(t.profit_factor)}</td><td>{format(t.trade_count)}</td></tr>)}</tbody>
        </table></div><p className="sw-note">Итоговый рейтинг и сохранение кандидата доступны после завершения всего исследования.</p>
      </section>}
      {current.error&&<p className="sw-error" role="alert">{current.error}</p>}{actionError?.area==='result'&&<p className="sw-error" role="alert">{actionError.message}</p>}
      {current.status==='completed'&&<><div className="sw-exports">{['report','input','trials-csv','trials-xlsx'].map(k=><a key={k} href={'/api/optimizations/'+current.id+'/export/'+k} download>{k==="trials-csv"?"Испытания CSV":k==="trials-xlsx"?"Испытания Excel":k+".json"}</a>)}</div>
        {!report&&!jobError&&<p>Загрузка результатов…</p>}
        {savedNotice&&<p className="sw-note" role="status">{savedNotice}</p>}
        {report&&baseline&&baseline.job.id!==current.id&&<OptimizationComparison current={{job:current,report}} baseline={baseline} onClear={()=>setBaseline(null)}/>}
        {report&&!canSave&&<p className="sw-note">Для сохранения выберите ту же стратегию без несохранённых изменений. Новая версия создаётся из исходной версии исследования.</p>}
        {report&&(report.walk_forward_result?<WalkForwardTable key={current.id} report={report} jobId={current.id} locked={locked} onSave={canSave?(window,index)=>saveCandidate(index,window):undefined} onCandidate={(window,index,segment)=>void action(async()=>{
          const run=await api<{id:string}>('/optimizations/'+current.id+'/trials/'+index+'/backtest?window='+window+'&segment='+segment,'POST');
          if(mounted.current)onBacktest(run.id);
        })}/>:<><div className="sw-opt-plan"><div><span>В рейтинге</span><strong>{report.ranking.length} / {report.trials.length}</strong></div><div><span>{metricLabels[report.spec.objective]} · {report.spec.pareto?"максимум":"лучший вариант"}</span><strong>{format(current.summary?.best?.score)}</strong></div><div><span>Недопустимых</span><strong>{report.trials.filter(t=>t.status==='invalid').length}</strong></div></div>
          {report.spec.pareto&&<p className="sw-note">Фронт Pareto: {report.pareto_front?.length??0} кандидатов. Среди проверенных нет другого допустимого кандидата с не меньшей доходностью и не большей просадкой, который лучше хотя бы по одной метрике. Единственного победителя нет; таблица упорядочена по доходности.</p>}
          {report.native_result&&<section><h3>Backtest.optimize() · {report.native_result.version}</h3>
            <p className="sw-note">Нативная оценка библиотеки включает прогрев; для чистой прибыли используется изменение equity, для просадки — отрицательная величина. Рейтинг ниже рассчитан независимыми Backtest платформы.</p>
            <div className="sw-table-wrap"><table><thead><tr><th>Комбинация</th><th>Оценка библиотеки</th><th>Выбор библиотеки</th><th>Backtest</th></tr></thead><tbody>
              {report.trials.map(t=><tr key={t.index}><td>{report.spec.axes.map((a,i)=>a.field+"="+t.values[i]).join("; ")}</td><td>{format(report.native_result!.scores[t.index])}</td><td>{report.native_result!.best_index===t.index?"Лучший":"—"}</td><td><button className="secondary" disabled={locked||!t.run_id} onClick={()=>void action(async()=>{const run=await api<{id:string}>('/optimizations/'+current.id+'/trials/'+t.index+'/backtest','POST');if(mounted.current)onBacktest(run.id);})}>Backtest</button></td></tr>)}
            </tbody></table></div></section>}
          {report.holdout&&<section><h3>Проверка вне выборки (Out-of-Sample)</h3>
            <p className="sw-note">In-Sample: {when(report.holdout.training_start)} — {when(report.holdout.start)} UTC. Out-of-Sample: {when(report.holdout.start)} — {when(report.holdout.end)} UTC.</p>
            {report.holdout.trial?<><div className="sw-table-wrap"><table><thead><tr><th>Метрика</th><th>In-Sample</th><th>Out-of-Sample</th></tr></thead><tbody>
              {metricColumns.map(k=><tr key={k}><td>{metricLabels[k]}</td><td>{format(report.trials.find(t=>t.index===report.holdout!.trial!.index)?.[k])}</td><td>{format(report.holdout!.trial![k])}</td></tr>)}
            </tbody></table></div><Reason trial={report.holdout.trial}/>
            <div className="sw-row"><span>{report.spec.axes.map((a,i)=>a.field+"="+axisValueLabel(a,report.holdout!.trial!.values[i])).join("; ")}</span>
            <button type="button" disabled={locked||!report.holdout.trial.run_id} onClick={()=>void action(async()=>{
              const run=await api<{id:string}>('/optimizations/'+current.id+'/trials/'+report.holdout!.trial!.index+'/backtest?segment=holdout','POST');
              if(mounted.current)onBacktest(run.id);
            })}>Backtest Out-of-Sample</button></div></>:<p className="sw-note">Проверка пропущена: нет подходящего кандидата по правилам IS.</p>}
            <p className="sw-note">Отбор: {report.spec.holdout_selection==="pareto_min_drawdown"?"минимум просадки на фронте Pareto":"основная метрика"}{report.spec.holdout_max_drawdown_pct!=null?", лимит просадки IS "+report.spec.holdout_max_drawdown_pct+"%":""}. OOS не использовался при подборе.</p>
          </section>}
          <TrialTable key={current.id} report={report} locked={locked} onSave={canSave?index=>saveCandidate(index):undefined} onCandidate={index=>void action(async()=>{
            const run=await api<{id:string}>('/optimizations/'+current.id+'/trials/'+index+'/backtest','POST');
            if(mounted.current)onBacktest(run.id);
          })}/>
          <p className="sw-note">Backtest кандидата выполняется на сохранённой истории и не меняет исходную стратегию. Рейтинг на этой истории не гарантирует будущую доходность.</p></>)}
      </>}
    </section>}
  </section>;
}
