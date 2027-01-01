import {indicatorKinds,makeRun,parseUtcMinute,type Definition,type Draft,type Scenario,type StrategyContext,type SpecificationOrigin} from './strategy-model.ts';

export const MAX_AXES=8, MAX_AXIS_VALUES=64, MAX_TRIALS=128, MAX_BAR_EVALUATIONS=20_000_000;
export const objectives=['return_pct','net_profit','profit_factor','sharpe_ratio','max_drawdown_pct'] as const;
export type Objective=typeof objectives[number];
export type Method='grid'|'random'|'tpe';
export type AxisScope="strategy"|"scenario";
export type Target={scope?:AxisScope;indicator_id:string|null;field:string;label:string;current:string|null;integer:boolean;min:number;max:number;exclusiveMin?:boolean;exclusiveMax?:boolean};
export type AxisInput={target:string;mode:'list'|'range';values:string;from:string;to:string;step:string};
export type Axis={scope?:AxisScope;indicator_id:string|null;field:string;values:string[]};
export type WalkForwardSpec={train_minutes:number;test_minutes:number;mode:"rolling"|"expanding"};
export type WalkForwardForm={trainHours:string;testHours:string;mode:"rolling"|"expanding"};
export type OptimizationSpec={method:Method;tpe?:{version:"4.6.0";algorithm:"1";startup_trials:number};pareto?:boolean;holdout_selection?:"primary"|"pareto_min_drawdown";holdout_max_drawdown_pct?:string;objective:Objective;axes:Axis[];max_trials:number;seed:number;min_trades:number;holdout_start?:string;walk_forward?:WalkForwardSpec};
export type OptimizationForm={method:Method;tpeStartup?:string;pareto?:boolean;holdoutSelection?:"primary"|"pareto_min_drawdown";holdoutMaxDrawdown?:string;objective:Objective;axes:AxisInput[];maxTrials:string;seed:string;minTrades:string;holdoutStart?:string;walkForward?:WalkForwardForm};
export type CandidateScenario={input_id:string;signal_timeframe:string;config:Record<string,unknown>};
export type Trial={sampling?:{proposal_number:number;duplicate_attempts:number;fallback:boolean}|null;scenario?:CandidateScenario|null;index:number;values:string[];status:'completed'|'invalid'|'unranked';score:string|null;run_id:string|null;trade_count:number|null;final_equity:string|null;return_pct:string|null;net_profit:string|null;profit_factor:string|null;sharpe_ratio:string|null;max_drawdown_pct:string|null;reason:string|null};
export type PythonAxis=Axis&{indicator_id:null;value_type:"int"|"float"};
export type PythonResearchBudget={bar_evaluations:number;time_limit_seconds:number};
export type PythonOptimizationSpec=OptimizationSpec&{kind:"python";axes:PythonAxis[];optimizer?:"platform"|"native";research_budget?:PythonResearchBudget|null;parallel_workers?:number};
export type PythonTemplate=Extract<Draft,{kind:"python"}>;
export type HoldoutResult={full_input_id:string;input_id:string;training_start:string;start:string;end:string;warmup_start:string;trial:Trial|null};
export type NativeOptimizationSummary={version:string;scores:(string|null)[];best_index:number|null};
export type WalkForwardWindow={index:number;input_id:string;training_warmup_start:string;trials:Trial[];ranking:number[];pareto_front?:number[];holdout:HoldoutResult;native_result?:NativeOptimizationSummary|null};
export type WalkForwardPoint={window_index:number;time:string;equity_index:string;drawdown_pct:string};
// Keep gaps between independent windows; deduplicate within a window only.
export function walkForwardSeries(points:WalkForwardPoint[],kind:"equity_index"|"drawdown_pct"){
  const groups=new Map<number,Map<number,{time:number;value:number}>>();
  for(const p of points){
    const time=Date.parse(p.time)/1000,value=Number(p[kind]);
    if(!Number.isFinite(time)||!Number.isFinite(value))continue;
    let group=groups.get(p.window_index);
    if(!group){group=new Map();groups.set(p.window_index,group);}
    group.set(time,{time,value});
  }
  return [...groups.entries()].sort(([a],[b])=>a-b).map(([window,group])=>({
    window,data:[...group.values()].sort((a,b)=>a.time-b.time)
  }));
}
export type WalkForwardAnalytics={
  version:"1";curve_status:"complete"|"partial"|"nonpositive_equity"|"no_evaluated_windows";
  curve:WalkForwardPoint[];observed_points:number;final_index:string|null;compounded_return_pct:string|null;max_drawdown_pct:string|null;
  profitable_windows:number;losing_windows:number;flat_windows:number;profitable_share_pct:string|null;total_trades:number;
  mean_is_return_pct:string|null;mean_oos_return_pct:string|null;median_oos_return_pct:string|null;best_oos_return_pct:string|null;
  worst_oos_return_pct:string|null;worst_window_drawdown_pct:string|null;is_daily_return_pct:string|null;oos_daily_return_pct:string|null;wfe_pct:string|null;
  adjacent_comparisons:number;parameter_changes:number;
  parameters:{axis_index:number;distinct_values:number;minimum:string;maximum:string;dominant_share_pct:string;frequencies:{value:string;count:number}[]}[];
  combinations:{values:string[];count:number}[];
};
export type WalkForwardResult={windows:WalkForwardWindow[];evaluated_windows:number;skipped_windows:number;unused_tail_minutes:number;analytics?:WalkForwardAnalytics|null};
export type OptimizationReport={kind?:"python";format_version:'1';input_id:string;template:Definition|PythonTemplate;spec:OptimizationSpec|PythonOptimizationSpec;trials:Trial[];ranking:number[];pareto_front?:number[];holdout?:HoldoutResult|null;native_result?:NativeOptimizationSummary|null;walk_forward_result?:WalkForwardResult|null};
export type OptimizationJob={strategy_context?:StrategyContext;id:string;strategy_id:string;revision:number;status:string;processed_trials:number;total_trials:number|null;error:string|null;cancel_requested:boolean;resumable?:boolean;pause_requested?:boolean;research_elapsed_ms?:number;eta_seconds?:number|null;created_at:string;request:{specification_origin?:SpecificationOrigin|null;instrument:{exchange:string;market:string;symbol:string};start:string;end:string;config?:Record<string,unknown>};optimization_spec:OptimizationSpec|PythonOptimizationSpec;summary?:{input_id:string;objective:Objective;trial_count:number;ranked_count:number;pareto_count?:number;invalid_count:number;best:Trial|null}|null};

const names:Record<string,string>={period:'Период',fast:'Быстрый период',slow:'Медленный период',signal:'Сигнал',adx_period:'ADX',multiplier:'Множитель',tenkan:'Tenkan',kijun:'Kijun',span_b:'Span B',displacement:'Сдвиг',margin:'Маржа',leverage:'Плечо',stop_loss_pct:'SL, % цены',take_profit_pct:'TP, % цены'};
export const targetKey=(target:Pick<Target,'indicator_id'|'field'|'scope'>)=>JSON.stringify(target.scope==="scenario"?["scenario",target.field]:[target.indicator_id,target.field]);
const signalFrames:Record<string,string>={"1":"1m","5":"5m","15":"15m","30":"30m","60":"1h","240":"4h","1440":"1d","10080":"1w"};
const frameMinutes=Object.fromEntries(Object.entries(signalFrames).map(([m,tf])=>[tf,m]));
const scenarioNames:Record<string,string>={signal_timeframe:"Таймфрейм сигнала",max_leverage:"Макс. плечо счёта",fee_rate:"Комиссия (доля)",slippage_bps:"Проскальзывание, bps"};
export function axisValueLabel(axis:Pick<Axis,"scope"|"field">,value:string){return axis.scope==="scenario"&&axis.field==="signal_timeframe"?signalFrames[String(Number(value))]??value:value;}
export function scenarioTargets(timeframe:string,scenario?:Scenario,nativeEngine=false):Target[]{
  const list:Target[]=[
    {scope:"scenario",indicator_id:null,field:"signal_timeframe",label:scenarioNames.signal_timeframe,current:frameMinutes[timeframe]??"5",integer:true,min:1,max:10080},
    {scope:"scenario",indicator_id:null,field:"fee_rate",label:scenarioNames.fee_rate,current:scenario?.config.fee_rate??"0.00055",integer:false,min:0,max:0.01}
  ];
  if(!nativeEngine){
    list.push({scope:"scenario",indicator_id:null,field:"slippage_bps",label:scenarioNames.slippage_bps,current:scenario?.config.slippage_bps??"0",integer:false,min:0,max:100});
    if(!scenario||!["spot","futures"].includes(scenario.market))list.push({scope:"scenario",indicator_id:null,field:"max_leverage",label:scenarioNames.max_leverage,current:scenario?.config.max_leverage??"1",integer:true,min:1,max:100});
  }
  return list;
}

export function availableTargets(definition:Definition,scenario?:Scenario):Target[]{
  const targets:Target[]=definition.indicators.flatMap(indicator=>Object.entries(indicatorKinds[indicator.kind]?.params??{}).map(([field,base])=>({
    indicator_id:indicator.id,field,label:indicator.id+' · '+indicator.kind.toUpperCase()+' · '+(names[field]??field),
    current:String(indicator[field]??base),integer:field!=='multiplier',min:field==='multiplier'?0:1,max:field==='multiplier'?20:500,
  })));
  const risk=definition.risk;
  targets.push(
    {indicator_id:null,field:'margin',label:'Риск · Маржа',current:risk.margin,integer:false,min:0,max:1_000_000_000,exclusiveMin:true},
    {indicator_id:null,field:'leverage',label:'Риск · Плечо',current:String(risk.leverage),integer:true,min:1,max:100},
    {indicator_id:null,field:'stop_loss_pct',label:'Риск · SL, % цены',current:risk.stop_loss_pct,integer:false,min:0,max:100,exclusiveMin:true,exclusiveMax:true},
    {indicator_id:null,field:'take_profit_pct',label:'Риск · TP, % цены',current:risk.take_profit_pct,integer:false,min:0,max:definition.short_entry?100:1000,exclusiveMin:true,exclusiveMax:!!definition.short_entry},
  );
  return [...targets,...scenarioTargets(definition.signal_timeframe,scenario)];
}
export function newAxis(target:Target):AxisInput{
  const current=target.current??(target.field==='take_profit_pct'?'2':'1');
  const initial=/e/i.test(current)?Number(current).toFixed(12).replace(/0+$/,'').replace(/\.$/,''):current;
  return {target:targetKey(target),mode:'list',values:initial,from:initial,to:initial,step:target.integer?'1':'0.1'};
}
export function newForm(definition:Definition|null):OptimizationForm{
  const target=definition?availableTargets(definition)[0]:null;
  return {method:'grid',objective:'return_pct',axes:target?[newAxis(target)]:[],maxTrials:'32',seed:'42',minTrades:'1'};
}
// Store fixed-point decimals exactly (12 fractional digits); no binary rounding in a range.
const SCALE=1_000_000_000_000n;
function scaled(raw:string):bigint{
  const match=/^([+-]?)(\d{1,18})(?:\.(\d{1,12}))?$/.exec(raw.trim());
  if(!match)throw Error('Введите число с точкой, максимум 12 знаков после точки (без экспоненты).');
  return (match[1]==='-'?-1n:1n)*(BigInt(match[2])*SCALE+BigInt((match[3]??'').padEnd(12,'0')));
}
function decimal(n:bigint):string{
  const negative=n<0n;const abs=negative?-n:n;
  const fraction=(abs%SCALE).toString().padStart(12,'0').replace(/0+$/,'');
  return (negative?'-':'')+(abs/SCALE).toString()+(fraction?'.'+fraction:'');
}
function axisValues(axis:AxisInput,target:Target):string[]{
  let numbers:bigint[];
  const isFrame=target.scope==='scenario'&&target.field==='signal_timeframe';
  if(isFrame&&axis.mode==='range')throw Error('Для таймфрейма используйте список: 5m; 15m; 1h.');
  if(axis.mode==='range'){
    const from=scaled(axis.from),to=scaled(axis.to),step=scaled(axis.step);
    if(step<=0n||from>to)throw Error('Для диапазона нужны начало ≤ конец и шаг > 0.');
    const count=(to-from)/step+1n;
    if(count>BigInt(MAX_AXIS_VALUES))throw Error('Не более 64 значений на параметр.');
    numbers=Array.from({length:Number(count)},(_,i)=>from+BigInt(i)*step);
  }else{
    const tokens=axis.values.trim().split(/[\s,;]+/).filter(Boolean);
    if(!tokens.length||tokens.length>MAX_AXIS_VALUES)throw Error('Укажите от 1 до 64 значений.');
    numbers=tokens.map(t=>scaled(isFrame?frameMinutes[t]??t:t));
  }
  if(new Set(numbers).size!==numbers.length)throw Error('Значения не должны повторяться.');
  const min=scaled(String(target.min)),max=scaled(String(target.max));
  for(const n of numbers){
    if(target.integer&&n%SCALE!==0n)throw Error('Требуются целые значения.');
    if(n<min||n>max||(target.exclusiveMin&&n===min)||(target.exclusiveMax&&n===max))
      throw Error('Значения вне допустимых границ '+(target.exclusiveMin?'(':'[')+target.min+'; '+target.max+(target.exclusiveMax?')':']')+'.');
  }
  if(isFrame&&numbers.some(n=>!signalFrames[decimal(n)]))throw Error("Допустимые таймфреймы: 1m, 5m, 15m, 30m, 1h, 4h, 1d, 1w.");
  return numbers.map(decimal);
}
function integer(raw:string,label:string,min:number,max:number):number{
  if(!/^\d+$/.test(raw.trim()))throw Error(label+': требуется целое число.');
  const n=Number(raw);
  if(!Number.isSafeInteger(n)||n<min||n>max)throw Error(label+': от '+min+' до '+max+'.');
  return n;
}
function adaptiveOptions(form:OptimizationForm|PythonOptimizationForm){
  if(form.pareto&&form.objective!=="return_pct")throw Error("Для Pareto основной порядок — доходность.");
  const validate=!!(form.holdoutStart?.trim()||form.walkForward);
  const selection=validate&&form.pareto&&form.holdoutSelection==="pareto_min_drawdown"?"pareto_min_drawdown" as const:undefined;
  const max=validate&&form.holdoutMaxDrawdown?.trim()?scaled(form.holdoutMaxDrawdown):undefined;
  if(max!==undefined&&(max<0n||max>100n*SCALE))throw Error("Просадка IS должна быть от 0 до 100%.");
  return {...(selection?{holdout_selection:selection}:{}),...(max!==undefined?{holdout_max_drawdown_pct:decimal(max)}:{}),...(form.method==="tpe"?{tpe:{version:"4.6.0" as const,algorithm:"1" as const,startup_trials:integer(form.tpeStartup??"10","Стартовых испытаний TPE",1,100)}}:{}),...(form.pareto?{pareto:true}:{})};
}
export function compileOptimization(definition:Definition,form:OptimizationForm,scenario?:Scenario){
  const max_trials=integer(form.maxTrials,'Лимит испытаний',1,MAX_TRIALS);
  const seed=integer(form.seed,'Seed',0,2**32-1);
  const min_trades=integer(form.minTrades,'Минимум сделок',0,1_000_000);
  if(form.axes.length<1||form.axes.length>MAX_AXES)throw Error('Выберите от 1 до 8 параметров.');
  if(new Set(form.axes.map(a=>a.target)).size!==form.axes.length)throw Error('Один параметр нельзя выбирать дважды.');
  const targets=availableTargets(definition,scenario);
  const axes=form.axes.map(axis=>{
    const target=targets.find(t=>targetKey(t)===axis.target);
    if(!target)throw Error('Параметр отсутствует в выбранной версии.');
    try{return {indicator_id:target.indicator_id,field:target.field,values:axisValues(axis,target),...(target.scope==="scenario"?{scope:"scenario" as const}:{})};}
    catch(e){throw Error(target.label+': '+(e instanceof Error?e.message:String(e)));}
  });
  const cardinality=axes.reduce((count,axis)=>count*axis.values.length,1);
  if(form.method==='grid'&&cardinality>max_trials)throw Error('Полный перебор: '+cardinality.toLocaleString('ru-RU')+' комбинаций, лимит '+max_trials+'. Увеличьте лимит, сократите диапазоны или выберите случайный поиск.');
  const trialCount=Math.min(cardinality,max_trials);
  return {spec:{method:form.method,objective:form.objective,axes,max_trials,seed,min_trades,...adaptiveOptions(form)} satisfies OptimizationSpec,cardinality,trialCount};
}
export function holdoutBoundary(start:string,end:string,raw?:string):string|undefined{
  if(!raw?.trim())return undefined;
  const split=parseUtcMinute(raw);
  if(!split||+split<=Date.parse(start)||+split>=Date.parse(end))
    throw Error("Начало Out-of-Sample должно находиться строго между началом и концом периода (UTC).");
  return split.toISOString();
}
export function defaultHoldout(scenario:Scenario):string{
  const start=parseUtcMinute(scenario.start),end=parseUtcMinute(scenario.end);
  if(!start||!end||+end-+start<120000)return "";
  return new Date(Math.floor((+start+(+end-+start)*0.7)/60000)*60000).toISOString().slice(0,16).replace("T"," ");
}
export function autoWalkForward(scenario:Scenario):WalkForwardForm{
  const start=parseUtcMinute(scenario.start),end=parseUtcMinute(scenario.end);
  const hours=start&&end?Math.floor((+end-+start)/3600000):0;
  if(hours<3)return {trainHours:"1",testHours:"1",mode:"rolling"};
  const test=Math.max(1,Math.floor(hours/8));
  const train=Math.max(1,hours-4*test);
  return {trainHours:String(train),testHours:String(test),mode:"rolling"};
}
function evaluations(run:ReturnType<typeof makeRun>,trialCount:number,split?:string){
  const start=Date.parse(run.start),warm=Date.parse(run.warmup_start),end=Date.parse(run.end);
  if(!split)return Math.round((end-warm)/60000)*trialCount;
  const boundary=Date.parse(split);
  return Math.round((boundary-warm)/60000)*trialCount+
    Math.round((end-Math.max(warm,boundary-(start-warm)))/60000);
}
function walkForwardPlan(run:ReturnType<typeof makeRun>,form:OptimizationForm|PythonOptimizationForm,trialCount:number,python=false,native=false){
  if(!form.walkForward)return undefined;
  if(form.holdoutStart?.trim())throw Error("Выберите либо один Out-of-Sample, либо Walk-Forward.");
  const train_minutes=integer(form.walkForward.trainHours,"Обучение, часов",1,17544)*60;
  const test_minutes=integer(form.walkForward.testHours,"Проверка, часов",1,17544)*60;
  const mode=form.walkForward.mode;
  const minutes=(Date.parse(run.end)-Date.parse(run.start))/60000;
  const windows=Math.floor((minutes-train_minutes)/test_minutes);
  if(windows<2||windows>16)throw Error("Walk-Forward: требуется от 2 до 16 полных окон проверки.");
  const factor=native?2*trialCount+1:trialCount;
  if(windows*(factor+1)>(python?("extendedBudget" in form&&form.extendedBudget?MAX_EXTENDED_PYTHON_TRIALS:128):512))throw Error("Walk-Forward: превышен общий лимит запусков.");
  const warm=(Date.parse(run.start)-Date.parse(run.warmup_start))/60000;
  let maximumBars=0;
  for(let i=0;i<windows;i++)maximumBars+=(train_minutes+(mode==="expanding"?i*test_minutes:0)+warm)*factor+test_minutes+warm;
  return {spec:{train_minutes,test_minutes,mode} satisfies WalkForwardSpec,windows,maximumBars,unusedTail:minutes-train_minutes-windows*test_minutes};
}
export function makeOptimizationRequest(id:string,revision:number,scenario:Scenario,definition:Definition,form:OptimizationForm){
  if(definition.signal_timeframe==='30s')throw Error('30s требует базовую историю 30s.');
  if(scenario.market==='spot'&&definition.short_entry)throw Error('Спот: только Long.');
  // Leverage is a candidate parameter, so the template risk itself must not
  // block an otherwise valid sweep. Backend validates each candidate.
  const run=makeRun(id,revision,scenario);
  const {spec,cardinality,trialCount}=compileOptimization(definition,form,scenario);
  const holdout_start=holdoutBoundary(run.start,run.end,form.holdoutStart);
  const wf=walkForwardPlan(run,form,trialCount);
  const maximumBars=wf?.maximumBars??evaluations(run,trialCount,holdout_start);
  return {body:{run,spec:{...spec,holdout_start,walk_forward:wf?.spec}},cardinality,trialCount:trialCount*(wf?.windows??1),maximumBars,windowCount:wf?.windows,unusedTail:wf?.unusedTail};
}
export const isActive=(job:OptimizationJob)=>['queued','preparing','running','reporting'].includes(job.status);
export function rankedTrials(report:OptimizationReport):Trial[]{
  const rank=new Map(report.ranking.map((index,i)=>[index,i]));
  return [...report.trials].sort((a,b)=>(rank.get(a.index)??Infinity)-(rank.get(b.index)??Infinity)||a.index-b.index);
}
export function axisLabel(definition:Definition|PythonTemplate,axis:Axis):string{
  if(axis.scope==="scenario")return scenarioNames[axis.field]??axis.field;
  if("kind" in definition)return axis.field;
  return availableTargets(definition).find(t=>targetKey(t)===targetKey(axis))?.label??[axis.indicator_id,axis.field].filter(Boolean).join(' · ');
}


export type PythonAxisInput=AxisInput&{scope?:AxisScope;valueType:"int"|"float"};
export type PythonOptimizationForm=Omit<OptimizationForm,"axes">&{axes:PythonAxisInput[];optimizer:"platform"|"native";extendedBudget?:boolean;barBudget?:string;timeMinutes?:string;parallelWorkers?:string};
export const MAX_PYTHON_TRIALS=32;
export const MAX_PYTHON_BAR_EVALUATIONS=2_000_000;
export const MAX_EXTENDED_PYTHON_TRIALS=10_000;
export const MAX_EXTENDED_PYTHON_BAR_EVALUATIONS=20_000_000_000;
export const MAX_EXTENDED_PYTHON_MINUTES=43_200;
const RESERVED=new Set(["environment","self","init","next","data","orders","trades","position",
  "equity","closed_trades","buy","sell","I"]);
export function newPythonAxis():PythonAxisInput{
  return {target:"",valueType:"int",mode:"list",values:"",from:"",to:"",step:"1"};
}
export function newPythonForm():PythonOptimizationForm{
  return {optimizer:"platform",method:"grid",objective:"return_pct",maxTrials:"16",seed:"42",minTrades:"1",axes:[newPythonAxis()]};
}
export function makePythonOptimizationRequest(id:string,revision:number,scenario:Scenario,draft:PythonTemplate,form:PythonOptimizationForm){
  if(draft.signal_timeframe==="30s")throw Error("30s требует базовую историю 30s.");
  if(draft.engine==="backtesting"&&(!["shares","linear"].includes(scenario.market)||Number(scenario.config.max_leverage)!==1||Number(scenario.config.slippage_bps)!==0))
    throw Error("Backtesting.py: MOEX shares или Bybit linear, плечо 1, нулевое проскальзывание.");
  const run=makeRun(id,revision,scenario);
  if(form.extendedBudget&&form.optimizer!=="platform")throw Error("Расширенный бюджет доступен в платформенном режиме.");
  const research_budget:PythonResearchBudget|undefined=form.extendedBudget?{
    bar_evaluations:integer(form.barBudget??"","Бюджет свечей × испытаний",1,MAX_EXTENDED_PYTHON_BAR_EVALUATIONS),
    time_limit_seconds:integer(form.timeMinutes??"","Общее время, минут",0,MAX_EXTENDED_PYTHON_MINUTES)*60
  }:undefined;
  const max_trials=integer(form.maxTrials,"Лимит испытаний",1,research_budget?MAX_EXTENDED_PYTHON_TRIALS:MAX_PYTHON_TRIALS);
  const seed=integer(form.seed,"Seed",0,2**32-1),min_trades=integer(form.minTrades,"Минимум сделок",0,1_000_000);
  if(form.axes.length<1||form.axes.length>MAX_AXES)throw Error("Выберите от 1 до 8 параметров.");
  if(new Set(form.axes.map(a=>(a.scope??"strategy")+":"+a.target.trim())).size!==form.axes.length)throw Error("Один параметр нельзя выбирать дважды.");
  const axes:PythonAxis[]=form.axes.map(a=>{
    const name=a.target.trim();
    if(a.scope==="scenario"){
      const target=scenarioTargets(draft.signal_timeframe,scenario,draft.engine==="backtesting").find(t=>t.field===name);
      if(!target)throw Error("Недоступная ось сценария.");
      return {scope:"scenario",indicator_id:null,field:name,value_type:target.integer?"int":"float",values:axisValues(a,target)};
    }
    if(!/^[A-Za-z][A-Za-z0-9_]{0,63}$/.test(name)||RESERVED.has(name))throw Error("Введите допустимое имя Python-параметра (без зарезервированных имён).");
    const values=axisValues(a,{indicator_id:null,field:name,label:name,current:null,integer:a.valueType==="int",min:-1e12,max:1e12});
    if(a.valueType==="float"&&new Set(values.map(Number)).size!==values.length)throw Error(name+": значения совпадают после преобразования в float.");
    return {indicator_id:null,field:name,value_type:a.valueType,values};
  });
  const names=new Set([...Object.keys(draft.parameters??{}),...axes.filter(a=>a.scope!=="scenario").map(a=>a.field)]);
  if(names.size>8)throw Error("До 8 фиксированных и оптимизируемых Python-параметров суммарно.");
  const cardinality=axes.reduce((n,a)=>n*a.values.length,1);
  if(form.method==="grid"&&cardinality>max_trials)throw Error("Полный перебор превышает лимит испытаний.");
  if(form.optimizer==="native"){
    if(draft.engine!=="backtesting")throw Error("Backtest.optimize доступен только для Backtesting.py.");
    if(form.pareto||form.method!=="grid"||cardinality>32)throw Error("Backtest.optimize: только полный перебор до 32 комбинаций.");
    if([...names].some(a=>["method","maximize","return_heatmap","random_state","constraint","max_tries","return_optimization"].includes(a)))throw Error("Имя параметра конфликтует с Backtest.optimize.");
  }
  const trialCount=Math.min(cardinality,max_trials);
  const holdout_start=holdoutBoundary(run.start,run.end,form.holdoutStart);
  const wf=walkForwardPlan(run,form,trialCount,true,form.optimizer==="native");
  if(axes.some(a=>a.scope==="scenario")&&form.optimizer==="native")throw Error("Оси сценария доступны только в платформенном режиме.");
  const maximumBars=wf?.maximumBars??evaluations(run,form.optimizer==="native"?2*trialCount+1:trialCount,holdout_start);
  const parallel_workers=integer(form.parallelWorkers??"1","Параллельные испытания",1,8);
  if(parallel_workers>1&&form.optimizer!=="platform")throw Error("Параллельные испытания доступны только в платформенном режиме.");
  const spec:PythonOptimizationSpec={kind:"python",optimizer:form.optimizer,method:form.method,objective:form.objective,axes,max_trials,seed,min_trades,...adaptiveOptions(form),holdout_start,walk_forward:wf?.spec,...(research_budget?{research_budget}:{}),...(parallel_workers>1?{parallel_workers}:{})};
  return {body:{run,spec},cardinality,trialCount:trialCount*(wf?.windows??1),maximumBars,windowCount:wf?.windows,unusedTail:wf?.unusedTail};
}
