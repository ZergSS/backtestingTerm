export type DeltaValue={ask:number;bid:number;open:number;high:number;low:number;close:number};
export type DeltaPoint={open_time:string;delta:DeltaValue|null;reason?:string};
export type DeltaResponse={source:string;bars:DeltaPoint[];errors:string[];incomplete:number;limited:boolean;max_days:number};
export type DeltaSettings={positive:string;negative:string;mode:'columns'|'candles';compact:boolean;max:number;filter:boolean;min:number;upper:number;filterPositive:string;filterNegative:string;signal:boolean;name:boolean;values:boolean;markers:boolean;area:'pane'|'chart'};
export const deltaDefaults:DeltaSettings={positive:'#26a69a',negative:'#ef5350',mode:'columns',compact:false,max:0,filter:false,min:0,upper:0,filterPositive:'#60a5fa',filterNegative:'#f6c453',signal:false,name:true,values:true,markers:true,area:'pane'};

export function deltaMatches(value:number,settings:DeltaSettings){
  const magnitude=Math.abs(value);
  return settings.filter&&magnitude>=settings.min&&(settings.upper===0||magnitude<=settings.upper);
}
export function deltaColor(value:number,settings:DeltaSettings){
  return deltaMatches(value,settings)?value>=0?settings.filterPositive:settings.filterNegative:value>=0?settings.positive:settings.negative;
}
export function deltaDisplay(value:DeltaValue,settings:DeltaSettings){
  const color=deltaColor(value.close,settings);
  const close=settings.compact?Math.abs(value.close):value.close;
  // Compact mode shows magnitude only. Preserve excursions in the full signed
  // candle in normal mode. Color and legend always use the unmodified net delta.
  return {value:close,open:0,close,high:settings.compact?Math.max(value.high,-value.low):value.high,
    low:settings.compact?0:value.low,color};
}
export function deltaSettingsError(s:DeltaSettings){
  return [s.max,s.min,s.upper].some(v=>!Number.isFinite(v)||v<0)||s.upper!==0&&s.upper<s.min
    ?'Проверьте диапазоны: значения должны быть неотрицательными, максимум фильтра не ниже минимума.':'';
}

export type DeltaBarInput={open_time:string;close_time:string;volume:number};
export type DeltaCached={signature:string;point:DeltaPoint};
export const deltaSignature=(bar:DeltaBarInput)=>[Date.parse(bar.open_time),Date.parse(bar.close_time),bar.volume].join('|');
const DAY_MS=86400000;
export function pendingDeltaBatches(bars:DeltaBarInput[],cached:Map<number,DeltaCached>,now=Date.now(),retry=false){
  const today=Math.floor(now/DAY_MS)*DAY_MS;
  const last=[...bars].reverse().find(b=>Date.parse(b.close_time)<=today);
  if(!last)return [];
  const earliest=Math.floor((Date.parse(last.close_time)-1)/DAY_MS)*DAY_MS-6*DAY_MS;
  const groups=new Map<number,DeltaBarInput[]>();
  for(const bar of bars){
    const start=Date.parse(bar.open_time),end=Date.parse(bar.close_time);
    if(start<earliest||end>today)continue;
    const old=cached.get(start);
    if(old?.signature===deltaSignature(bar)&&(!retry||old.point.delta!==null))continue;
    const day=Math.floor((end-1)/DAY_MS)*DAY_MS;
    const group=groups.get(day)??[];
    group.push(bar);groups.set(day,group);
  }
  return [...groups].sort(([a],[b])=>b-a).map(([,group])=>group);
}
