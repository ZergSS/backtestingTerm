import {HoldoutSelectionFields} from "./holdout-selection-fields";
import {WalkForwardFields} from "./walk-forward-fields";
import {useState} from 'react';
import {metricLabels} from './metric-labels';
import {errorText} from './strategy-api';
import {autoWalkForward,defaultHoldout,scenarioTargets,makePythonOptimizationRequest,MAX_AXES,MAX_PYTHON_BAR_EVALUATIONS,MAX_PYTHON_TRIALS,MAX_EXTENDED_PYTHON_TRIALS,MAX_EXTENDED_PYTHON_BAR_EVALUATIONS,MAX_EXTENDED_PYTHON_MINUTES,newPythonAxis,newPythonForm,objectives,type Method,type Objective,type PythonAxisInput,type PythonOptimizationForm,type PythonTemplate} from './optimization-model';
import {warmupAdvice} from "./warmup-advice";
import type {Scenario,ParameterHint} from './strategy-model';

type Plan=ReturnType<typeof makePythonOptimizationRequest>;
export function PythonOptimizationBuilder({draft,scenario,strategyId,version,dirty,archived,locked,available,parallelLimit,hints,onLaunch}:{
  draft:PythonTemplate;scenario:Scenario;strategyId:string;version?:number;dirty:boolean;archived:boolean;locked:boolean;
  available:boolean;parallelLimit:number;hints:ParameterHint[];onLaunch:(plan:Plan)=>void;
}){
  const [form,setForm]=useState<PythonOptimizationForm>(newPythonForm);
  const scenarioOptions=scenarioTargets(draft.signal_timeframe,scenario,draft.engine==="backtesting");
  const patch=(part:Partial<PythonOptimizationForm>)=>setForm(f=>({...f,...part}));
  const change=(index:number,part:Partial<PythonAxisInput>)=>setForm(f=>({...f,axes:f.axes.map((a,i)=>i===index?{...a,...part}:a)}));
  let plan:Plan|null=null,problem="";
  if(!strategyId||!version||dirty)problem="Сохраните стратегию перед запуском оптимизации.";
  else if(archived)problem="Восстановите стратегию из архива.";
  else if(!available)problem="Python-брокер или выбранное окружение недоступны.";
  else try{if(Number(form.parallelWorkers??1)>parallelLimit)throw Error("Число испытаний превышает лимит брокера.");plan=makePythonOptimizationRequest(strategyId,version,scenario,draft,form);}catch(e){problem=errorText(e);}
  const advice=warmupAdvice(draft,scenario,plan?.body.spec.axes??[],hints);
  return <form className="sw-opt-builder" onSubmit={e=>{e.preventDefault();if(!locked&&plan)onLaunch(plan);}}>
    <p className="sw-note">{draft.engine==="backtesting"?"Backtesting.py: имя числового параметра класса Strategy (например, period = 20).":"Python SDK: имя аргумента конструктора __init__(self, environment, period=20)."} Каждая комбинация выполняется в новом изолированном контейнере; исходный проект не изменяется.</p>
    <fieldset className="sw-opt-fieldset" disabled={locked||archived}>
      <div className="sw-fields">
        {draft.engine==="backtesting"&&<label>Оптимизатор<select value={form.optimizer} onChange={e=>patch({optimizer:e.target.value as PythonOptimizationForm["optimizer"],method:"grid",extendedBudget:false,maxTrials:"16",parallelWorkers:"1",pareto:false})}><option value="platform">ZergsTraidingView</option><option value="native">Backtest.optimize() · 0.6.6</option></select></label>}
        <label>Метод<select value={form.method} onChange={e=>patch({method:e.target.value as Method})}><option value="grid">Полный перебор (Grid Search)</option>{form.optimizer!=="native"&&<><option value="random">Случайный поиск (Random Search)</option><option value="tpe">Optuna TPE</option></>}</select></label>
        <label>Целевая метрика<select value={form.objective} disabled={form.pareto} onChange={e=>patch({objective:e.target.value as Objective})}>{objectives.map(k=><option key={k} value={k}>{metricLabels[k]}</option>)}</select></label>
        <label>Лимит испытаний<input type="number" min={1} max={form.extendedBudget?MAX_EXTENDED_PYTHON_TRIALS:MAX_PYTHON_TRIALS} step={1} value={form.maxTrials} onChange={e=>patch({maxTrials:e.target.value})}/></label>
        <label>Мин. закрытых сделок<input type="number" min={0} max={1_000_000} step={1} value={form.minTrades} onChange={e=>patch({minTrades:e.target.value})}/></label>
        {form.method!=="grid"&&<label>Случайное зерно (Seed)<input type="number" min={0} max={2**32-1} step={1} value={form.seed} onChange={e=>patch({seed:e.target.value})}/></label>}
      </div>
      {form.optimizer==="platform"&&<div className="sw-fields">
        <label>Одновременных испытаний<select value={form.parallelWorkers??"1"} onChange={e=>patch({parallelWorkers:e.target.value})}>{Array.from({length:parallelLimit},(_,i)=><option key={i+1} value={i+1}>{i+1}</option>)}</select></label>
        <p className="sw-note">Лимит брокера: {parallelLimit}. До {Number(form.parallelWorkers??1)} CPU и {256*Number(form.parallelWorkers??1)} МиБ RAM для sandbox; память backend и Docker отдельно.</p>
      </div>}
      {form.optimizer==="platform"&&<div className="sw-fields">
        <label className="sw-check"><input type="checkbox" checked={!!form.extendedBudget} onChange={e=>patch(e.target.checked?{extendedBudget:true,barBudget:form.barBudget??"20000000",timeMinutes:form.timeMinutes??"60"}:{extendedBudget:false,maxTrials:String(Math.min(Number(form.maxTrials)||16,MAX_PYTHON_TRIALS))})}/> Расширенный бюджет исследования</label>
        {form.extendedBudget&&<><label>Бюджет свечей × испытаний<input type="number" step={1} min={1} max={MAX_EXTENDED_PYTHON_BAR_EVALUATIONS} value={form.barBudget??""} onChange={e=>patch({barBudget:e.target.value})}/></label>
        <label>Общее время, мин. (0 — без общего лимита)<input type="number" step={1} min={0} max={MAX_EXTENDED_PYTHON_MINUTES} value={form.timeMinutes??""} onChange={e=>patch({timeMinutes:e.target.value})}/></label></>}
      </div>}
      {form.method==="tpe"&&<div className="sw-fields"><label>Стартовых испытаний TPE<input type="number" min={1} max={100} value={form.tpeStartup??"10"} onChange={e=>patch({tpeStartup:e.target.value})}/></label><p className="sw-note">Optuna 4.6.0: адаптивный поиск фиксированными группами; число workers влияет на последовательность, скорость завершения контейнеров — нет.</p></div>}
      {form.optimizer==="platform"&&<label className="sw-check"><input type="checkbox" checked={!!form.pareto} onChange={e=>patch(e.target.checked?{pareto:true,objective:"return_pct"}:{pareto:false})}/>Pareto: максимум доходности, минимум просадки</label>}
            <WalkForwardFields onAuto={()=>patch({walkForward:autoWalkForward(scenario),holdoutStart:""})} value={form.walkForward} onChange={walkForward=>patch({walkForward,holdoutStart:""})}/>
      {!form.walkForward&&<>      <div className="sw-fields">
        <label>Начало Out-of-Sample (UTC, необязательно)<input value={form.holdoutStart??""} onChange={e=>patch({holdoutStart:e.target.value})} placeholder="ГГГГ-ММ-ДД ЧЧ:ММ"/></label>
        <button type="button" className="secondary" onClick={()=>patch({holdoutStart:defaultHoldout(scenario)})}>Разделить 70 / 30</button>
        <button type="button" className="secondary" disabled={!form.holdoutStart} onClick={()=>patch({holdoutStart:""})}>Только In-Sample</button>
      </div>
      {form.holdoutStart&&<p className="sw-note">Подбор до указанной даты. После неё — независимая проверка только кандидата, выбранного на IS, с новым счётом.</p>}
</>}
      <HoldoutSelectionFields form={form} onChange={patch}/>
      <div className="sw-row"><h3>Параметры стратегии и сценария</h3><button type="button" className="secondary" disabled={form.axes.length>=MAX_AXES} onClick={()=>patch({axes:[...form.axes,newPythonAxis()]})}>+ Параметр</button></div>
      {hints.length>0?<p className="sw-note">Подсказки из сохранённых параметров и числовых литералов конструктора: {hints.map(h=>h.name+"="+h.value).join("; ")}. Они не подтверждают сигнатуру при выполнении.</p>:<p className="sw-note">В снимке проекта или коде нет известных числовых параметров; задайте имя вручную по исходному коду.</p>}
      <datalist id="sw-python-param-hints">{hints.map(h=><option key={h.name} value={h.name}>{h.value_type} · {h.value}</option>)}</datalist>
      {form.axes.map((axis,i)=><div className="sw-opt-axis" key={i}>
        <div className="sw-fields"><label>Область<select value={axis.scope??"strategy"} onChange={e=>change(i,e.target.value==="scenario"?{scope:"scenario",target:"signal_timeframe",valueType:"int",mode:"list",values:"5m;15m;1h"}:{...newPythonAxis(),scope:"strategy"})}><option value="strategy">Python-параметр</option><option value="scenario">Сценарий исполнения</option></select></label>
          {axis.scope==="scenario"?<label>Параметр<select value={axis.target} onChange={e=>{const t=scenarioOptions.find(t=>t.field===e.target.value)!;change(i,{target:t.field,valueType:t.integer?"int":"float",mode:"list",values:t.field==="signal_timeframe"?"5m;15m;1h":t.current??""});}}>{scenarioOptions.map(t=><option key={t.field} value={t.field}>{t.label}</option>)}</select></label>:<>
          <label>Имя параметра<input aria-label={"Имя параметра "+(i+1)} value={axis.target} placeholder="period" list="sw-python-param-hints" onChange={e=>{const h=hints.find(x=>x.name===e.target.value);change(i,h?{target:h.name,valueType:h.value_type,values:h.value,from:h.value,to:h.value}:{target:e.target.value});}}/></label>
          <label>Тип<select value={axis.valueType} onChange={e=>change(i,{valueType:e.target.value as PythonAxisInput["valueType"]})}><option value="int">Целое (int)</option><option value="float">Дробное (float)</option></select></label></>}
          <label>Способ задания<select value={axis.mode} onChange={e=>change(i,{mode:e.target.value as PythonAxisInput["mode"]})}><option value="list">Список</option><option value="range" disabled={axis.scope==="scenario"&&axis.target==="signal_timeframe"}>Диапазон</option></select></label>
          <button type="button" className="secondary" disabled={form.axes.length<=1} onClick={()=>patch({axes:form.axes.filter((_,j)=>i!==j)})} aria-label={"Удалить параметр "+(i+1)}>×</button></div>
        {axis.mode==="range"?<div className="sw-fields">{([["from","От"],["to","До"],["step","Шаг"]] as const).map(([k,label])=><label key={k}>{label}<input inputMode="decimal" value={axis[k]} onChange={e=>change(i,{[k]:e.target.value})}/></label>)}</div>:<label>Значения<input value={axis.values} placeholder={axis.scope==="scenario"&&axis.target==="signal_timeframe"?"5m; 15m; 1h":"5; 10; 20"} onChange={e=>change(i,{values:e.target.value})}/></label>}
      </div>)}
      {form.axes.some(a=>a.scope==="scenario")&&<p className="sw-note">Оси сценария применяются к IS и к выбранному кандидату OOS. Макс. плечо счёта — только ограничение; фактическое плечо, маржа, SL и TP задаются Python-кодом. Комиссию и проскальзывание исследуйте как сценарии чувствительности.</p>}
      {form.optimizer==="native"&&<p className="sw-note">Нативный Grid Search без multiprocessing, затем независимая проверка всех кандидатов. Метрики библиотеки (с прогревом) и рейтинг платформы могут отличаться. Требуется backtesting==0.6.6 и заново подключённый проект.</p>}
      <p className="sw-note">{form.extendedBudget?"До 10 000 испытаний. Общий бюджет настраивается; каждый sandbox по-прежнему ограничен 15 минутами. Параллелизм ограничен настройкой брокера.":"До 32 испытаний, 2 млн базовых свечей × испытаний, до 15 минут на исследование."} В платформенном режиме без OOS/Walk-Forward завершённые испытания сохраняются. Имена и типы должны соответствовать коду стратегии. Ошибки исполнения останавливают исследование; используйте точку для дробных значений.</p>
    </fieldset>
    {advice&&<p className={advice.insufficient?"sw-error":"sw-note"}>Прогрев для максимального периода/TF сетки: ориентир {advice.days} кал. дней ({advice.signalBars} сигнальных свечей). Настройка справа: {scenario.warmupDays} дн. Для произвольного кода проверьте вручную.</p>}
    {problem&&<p className="sw-error" role="alert">{problem}</p>}
    {plan&&<div className="sw-opt-plan"><div><span>Всего комбинаций</span><strong>{plan.cardinality.toLocaleString("ru-RU")}</strong></div><div><span>Будет проверено</span><strong>{plan.trialCount}</strong></div><div><span>Свечей × испытаний (макс.)</span><strong>{plan.maximumBars.toLocaleString("ru-RU")}</strong></div></div>}
    {plan?.windowCount&&<p className="sw-note">Окон: {plan.windowCount}. Дополнительно до одной OOS-проверки на окно. Неиспользованный хвост: {plan.unusedTail} мин.</p>}
    {plan&&plan.maximumBars>(plan.body.spec.research_budget?.bar_evaluations??MAX_PYTHON_BAR_EVALUATIONS)&&<p className="sw-note">Оценка превышает выбранный бюджет свечей; сервер проверит фактическую историю.</p>}
    <div className="sw-row"><p className="sw-note">Подбор на истории (in-sample). Условия исполнения — справа.</p><button type="submit" disabled={locked||!plan}>Запустить оптимизацию</button></div>
  </form>;
}
