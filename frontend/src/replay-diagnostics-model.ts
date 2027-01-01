import type {ReplayCandle} from './replay-data.ts';

export type EventRow={seq:number;time:string;bar_open:string;kind:'entry'|'exit'|'command'|'rejected'|'cancelled'|'error';action:string;side?:string|null;target_id?:string|null;price?:string;quantity?:string;pnl?:string;reason?:string|null;accepted?:boolean;parameters?:Record<string,unknown>};
export type Sample={seq:number;time:string;bar_open:string;signal_close:string;values:Record<string,Record<string,number|null>>};
export type Page<T>={rows:T[];next:number;reset:boolean;truncated:boolean;more:boolean};
export type IndicatorSpec={id:string;kind:string;[key:string]:unknown};
export type Diagnostics={id:string;kind:'visual'|'python';signal_timeframe:string;base_seconds:number;indicators:IndicatorSpec[];events:Page<EventRow>;samples:Page<Sample>;strategy_error?:string|null;diagnostics_error?:string|null};
export type ChartRow=[number,ReplayCandle];
export const unix=(value:string)=>Date.parse(value)/1000;

export function mergeRows<T extends {seq:number}>(previous:T[],page:Page<T>,limit=10000):T[]{
  if(!page.reset&&!page.rows.length)return previous;
  const bySeq=new Map((page.reset?[]:previous).map(row=>[row.seq,row]));
  for(const row of page.rows)bySeq.set(row.seq,row);
  return [...bySeq.values()].sort((a,b)=>a.seq-b.seq).slice(-limit);
}

// Locate the actual displayed candle, never the nearest candle across a gap.
// Every observed event is timestamped on the base candle, not the higher TF
// signal candle's opening time.
export function locateBar(rows:ChartRow[],time:number):number|null{
  if(!Number.isFinite(time))return null;
  let left=0,right=rows.length;
  while(left<right){
    const mid=(left+right)>>>1;
    if(rows[mid][0]<=time)left=mid+1;else right=mid;
  }
  if(left===0)return null;
  const [start,bar]=rows[left-1];
  return time<unix(bar.close_time)?start:null;
}

export function markerRows(events:EventRow[],rows:ChartRow[],asOf:string,spot=false){
  const cutoff=unix(asOf),grouped=new Map<string,{time:number;position:'aboveBar'|'belowBar';shape:'arrowUp'|'arrowDown'|'circle'|'square';color:string;text:string;count:number}>();
  for(const event of events){
    if(unix(event.time)>cutoff)continue;
    const time=locateBar(rows,unix(event.bar_open));
    if(time===null)continue;
    const long=event.side!=='short',side=spot?(long?'BUY':'SELL'):(long?'LONG':'SHORT');
    let marker:{position:'aboveBar'|'belowBar';shape:'arrowUp'|'arrowDown'|'circle'|'square';color:string;text:string}|null=null;
    if(event.kind==='entry')marker={position:long?'belowBar':'aboveBar',shape:long?'arrowUp':'arrowDown',color:long?'#26a69a':'#ef5350',text:side};
    else if(event.kind==='exit')marker={position:long?'aboveBar':'belowBar',shape:'square',color:'#f59e0b',text:event.reason==='stop_loss'?'SL':event.reason==='take_profit'?'TP':event.reason==='trailing_stop'?'TS':'Выход'};
    else if(event.kind==='command'&&event.accepted&&event.action==='Submit')marker={position:long?'belowBar':'aboveBar',shape:'circle',color:'#60a5fa',text:'Сигнал '+side};
    else if(event.kind==='command'&&event.accepted&&event.action==='Close')marker={position:'aboveBar',shape:'circle',color:'#a78bfa',text:'Сигнал выхода'};
    else if(event.kind==='rejected'||event.kind==='command'&&!event.accepted)marker={position:'aboveBar',shape:'square',color:'#9ca3af',text:'Отказ'};
    if(!marker)continue;
    const k=time+'|'+marker.position+'|'+marker.text;
    const prev=grouped.get(k);
    if(prev)prev.count++;else grouped.set(k,{time,...marker,count:1});
  }
  return [...grouped.values()].sort((a,b)=>a.time-b.time).map(({count,...m})=>({...m,text:count>1?m.text+' ×'+count:m.text}));
}

export function indicatorLines(samples:Sample[],rows:ChartRow[],asOf:string,id:string){
  const cutoff=unix(asOf),series=new Map<string,Map<number,number|null>>();
  for(const sample of samples){
    if(unix(sample.time)>cutoff)continue;
    const time=locateBar(rows,unix(sample.bar_open));
    if(time===null)continue;
    for(const [line,value] of Object.entries(sample.values[id]??{})){
      if(!series.has(line))series.set(line,new Map());
      series.get(line)!.set(time,value);
    }
  }
  return new Map([...series].map(([key,points])=>[key,[...points].sort((a,b)=>a[0]-b[0]).map(([time,value])=>value===null?{time}:{time,value})]));
}

export const priceIndicator=(kind:string)=>['sma','ema','wma','rma','bollinger','vwap','ichimoku'].includes(kind);
export function indicatorLabel(spec:IndicatorSpec){
  const params=Object.entries(spec).filter(([k,v])=>k!=='id'&&k!=='kind'&&v!==null).map(([k,v])=>k+'='+v);
  return spec.id+' · '+spec.kind.toUpperCase()+(params.length?' ('+params.join(', ')+')':'');
}
