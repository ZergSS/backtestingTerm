import type {Draft,ParameterHint,Scenario} from "./strategy-model.ts";
import type {Axis,PythonAxis} from "./optimization-model.ts";

const frameMinutes:Record<string,number>={"1m":1,"5m":5,"15m":15,"30m":30,"1h":60,"4h":240,"1d":1440,"1w":10080,"1M":44640};
const periodName=/^(?:period|lookback|length|window|fast|slow|signal|adx_period|(?:[A-Za-z0-9_]+_)(?:period|lookback|length|window))$/i;
const valid=(v:unknown)=>Number.isFinite(Number(v))&&Number(v)>0?Number(v):0;

/** Advisory estimate, not proof of sufficient history. Unknown custom code is explicit. */
export function warmupAdvice(draft:Draft,scenario:Scenario,axes:(Axis|PythonAxis)[]=[],hints:ParameterHint[]=[]){
  const base=draft.kind==="visual"?draft.definition:draft;
  let frame=frameMinutes[base.signal_timeframe]??0,period=0;
  for(const a of axes)if(a.scope==="scenario"&&a.field==="signal_timeframe")frame=Math.max(frame,...a.values.map(valid));
  if(draft.kind==="visual"){
    for(const indicator of draft.definition.indicators){
      const params={...indicator};
      for(const a of axes)if(a.scope!=="scenario"&&a.indicator_id===indicator.id)params[a.field]=Math.max(...a.values.map(valid));
      let n=Math.max(...Object.entries(params).filter(([k])=>periodName.test(k)||["tenkan","kijun","span_b","displacement"].includes(k)).map(([,v])=>valid(v)),0);
      if(indicator.kind==="macd")n=Math.max(n,valid(params.slow)+valid(params.signal));
      if(indicator.kind==="dmi")n=Math.max(n,valid(params.period)+valid(params.adx_period));
      if(indicator.kind==="ichimoku")n=Math.max(n,valid(params.span_b)+valid(params.displacement));
      period=Math.max(period,n);
    }
  }else{
    for(const hint of hints)if(periodName.test(hint.name))period=Math.max(period,valid(hint.value));
    for(const [name,param] of Object.entries(draft.parameters??{}))if(periodName.test(name))period=Math.max(period,valid(param.value));
    for(const a of axes)if(a.scope!=="scenario"&&periodName.test(a.field))period=Math.max(period,...a.values.map(valid));
  }
  if(!period||!frame)return null;
  const signalBars=Math.ceil(period*3);
  // Conservative rough calendar heuristic: MOEX ~8h on 5 days/week,
  // not a verified historical exchange session schedule.
  const effective=scenario.exchange==="moex"?480*5/7:1440;
  const days=Math.max(1,Math.ceil(signalBars*(scenario.exchange==="moex"&&frame>=1440?frame/1440*480:frame)/effective));
  return {period,signalBars,days,frameMinutes:frame,insufficient:scenario.warmupDays<days};
}
