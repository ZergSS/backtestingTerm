import {useEffect,useLayoutEffect,useRef,useState,useMemo,type RefObject} from 'react';
import {LineSeries,HistogramSeries,type IChartApi,type ISeriesApi,type UTCTimestamp} from 'lightweight-charts';

import {type IndicatorBar,type Entries,type IndicatorSnapshot,invalidated} from './indicator-history';
export type {IndicatorBar,Entries} from './indicator-history';
type Kind='sma'|'ema'|'wma'|'rma'|'rsi'|'atr'|'macd'|'dmi'|'bollinger'|'volume'|'vwap'|'rvol'|'volatility'|'delta_estimate'|'cvd_estimate';
type Field={key:string;label:string;value:number;min?:number;max?:number;step?:number};
type Line={key:string;label:string;color:string;histogram?:boolean;negativeColor?:string};
type Definition={label:string;pane:boolean;fields:Field[];lines:Line[]};
type Config={id:string;kind:Kind;params:Record<string,number>;styles:Record<string,{color:string;negativeColor?:string;width:1|2|3|4;visible:boolean}>;visible:boolean};
const period=(value:number,label='Период',key='period'):Field=>({key,label,value});
const scalar=(color:string):Line[]=>[{key:'value',label:'Линия',color}];
const defs:Record<Kind,Definition>={
  sma:{label:'SMA',pane:false,fields:[period(20)],lines:scalar('#f6c453')},
  ema:{label:'EMA',pane:false,fields:[period(20)],lines:scalar('#60a5fa')},
  wma:{label:'WMA',pane:false,fields:[period(20)],lines:scalar('#c084fc')},
  rma:{label:'RMA',pane:false,fields:[period(14)],lines:scalar('#fb923c')},
  bollinger:{label:'Bollinger Bands',pane:false,fields:[period(20),{key:'multiplier',label:'Множитель',value:2,min:0,max:20,step:0.1}],lines:[{key:'basis',label:'Средняя',color:'#f6c453'},{key:'upper',label:'Верхняя',color:'#60a5fa'},{key:'lower',label:'Нижняя',color:'#60a5fa'}]},
  vwap:{label:'VWAP',pane:false,fields:[],lines:scalar('#e879f9')},
  rsi:{label:'RSI',pane:true,fields:[period(14)],lines:scalar('#a78bfa')},
  atr:{label:'ATR',pane:true,fields:[period(14)],lines:scalar('#f6c453')},
  macd:{label:'MACD',pane:true,fields:[period(12,'Быстрый','fast'),period(26,'Медленный','slow'),period(9,'Сигнальный','signal')],lines:[{key:'macd',label:'MACD',color:'#60a5fa'},{key:'signal',label:'Signal',color:'#f6c453'},{key:'histogram',label:'Histogram',color:'#26a69a',histogram:true}]},
  dmi:{label:'ADX / DMI',pane:true,fields:[period(14,'Период DI'),period(14,'Период ADX','adx_period')],lines:[{key:'plus_di',label:'+DI',color:'#26a69a'},{key:'minus_di',label:'−DI',color:'#ef5350'},{key:'adx',label:'ADX',color:'#f6c453'}]},
  volume:{label:'Volume',pane:true,fields:[],lines:[{key:'value',label:'Объём',color:'#26a69a',histogram:true}]},
  delta_estimate:{label:'Delta (оценка)',pane:true,fields:[],lines:[{key:'value',label:'Дельта объёма',color:'#26a69a',negativeColor:'#ef5350',histogram:true}]},
  cvd_estimate:{label:'CVD (оценка)',pane:true,fields:[],lines:scalar('#60a5fa')},
  rvol:{label:'RVOL',pane:true,fields:[period(20)],lines:scalar('#60a5fa')},
  volatility:{label:'Volatility %',pane:true,fields:[period(20)],lines:scalar('#fb923c')},
};
const kinds=Object.keys(defs) as Kind[];
const maxPanes=3;
const maxConfigs=14;
function makeConfig(kind:Kind,id:string):Config{
  return {id,kind,params:Object.fromEntries(defs[kind].fields.map(f=>[f.key,f.value])),
    styles:Object.fromEntries(defs[kind].lines.map(l=>[l.key,{color:l.color,negativeColor:l.negativeColor,width:1,visible:true}])),visible:true};
}
function label(config:Config){
  const values=defs[config.kind].fields.map(f=>config.params[f.key]);
  return defs[config.kind].label+(values.length?' '+values.join('/'):'');
}
function validate(config:Config){
  if(config.kind==='macd'&&config.params.fast>=config.params.slow)return 'Быстрый период MACD должен быть меньше медленного.';
  for(const field of defs[config.kind].fields){
    const value=config.params[field.key];
    if(!Number.isFinite(value)||value<(field.min??1)||value>(field.max??500)||(!field.step&&!Number.isInteger(value)))return 'Проверьте параметры.';
  }
  return '';
}
export function useClosedIndicatorRows(rows:RefObject<Map<number,IndicatorBar>>,version:number,scope:string,asOf:string,replay:boolean){
  const cache=useRef<IndicatorSnapshot|null>(null);
  return useMemo(()=>{
    const cutoff=Date.parse(asOf);
    const entries=[...rows.current.entries()].filter(([,b])=>Date.parse(b.close_time)<=cutoff).sort((a,b)=>a[0]-b[0]).slice(-20000);
    // Closed history within one replay revision is immutable. Ignore partial-bar updates.
    const key=[scope,entries.length,entries[0]?.[0],entries.at(-1)?.[0],replay?'closed':version].join('|');
    if(cache.current?.key===key)return cache.current;
    const value={key,entries,visibleIndex:0,asOf:entries.at(-1)?.[1].close_time??asOf};
    cache.current=value;
    return value;
  },[rows,version,scope,asOf,replay]);
}
type Props={chart:RefObject<IChartApi|null>;prices:RefObject<ISeriesApi<'Candlestick'>|null>;snapshot:IndicatorSnapshot;scope:string;exchange:string;onIchimoku:()=>void;fib:()=>void;onActive:(active:boolean)=>void};
type Series=ISeriesApi<'Line'>|ISeriesApi<'Histogram'>;
type Result={bars:number;indicators:Record<string,{kind:Kind;lines:Record<string,(number|null)[]>}>};

export function TechnicalIndicators({chart,prices,snapshot,scope,exchange,onIchimoku,fib,onActive}:Props){
  const [configs,setConfigs]=useState<Config[]>([]);
  const [menu,setMenu]=useState(false);
  const [draft,setDraft]=useState<Config|null>(null);
  const [draftError,setDraftError]=useState('');
  const [error,setError]=useState('');
  const [loading,setLoading]=useState(false);
  const next=useRef(0);
  const rendered=useRef(new Map<string,Map<string,Series>>());
  const desired=useRef<{snapshot:Props['snapshot'];scope:string;exchange:string;visible:Config[]}|null>(null);
  const inFlight=useRef<AbortController|null>(null);
  const visible=useMemo(()=>configs.filter(c=>c.visible&&Object.values(c.styles).some(s=>s.visible)),[configs]);
  const panes=visible.filter(c=>defs[c.kind].pane).length;
  useEffect(()=>onActive(visible.length>0),[visible.length,onActive]);

  // Native series share the main time scale and use separate oscillator panes.
  useLayoutEffect(()=>{
    const api=chart.current;
    if(!api)return;
    const all:Series[]=[];
    const map=new Map<string,Map<string,Series>>();
    for(const config of visible){
      const def=defs[config.kind];
      const pane=def.pane?api.panes().length:0;
      const series=new Map<string,Series>();
      for(const line of def.lines){
        const style=config.styles[line.key];
        if(!style.visible)continue;
        const common={color:style.color,priceLineVisible:false,lastValueVisible:true,title:def.pane?(def.lines.length===1?def.label:line.label):''};
        const format=['volume','delta_estimate','cvd_estimate'].includes(config.kind)?{type:'volume' as const}:def.pane?{type:'price' as const,precision:4,minMove:0.0001}:prices.current?.options().priceFormat;
        const created=line.histogram
          ?api.addSeries(HistogramSeries,{...common,...(format?{priceFormat:format}:{})},pane)
          :api.addSeries(LineSeries,{...common,lineWidth:style.width,...(format?{priceFormat:format}:{})},pane);
        all.push(created);series.set(line.key,created);
      }
      map.set(config.id,series);
    }
    api.panes()[0]?.setStretchFactor?.(panes?3:1);
    rendered.current=map;
    return ()=>{
      rendered.current=new Map();
      for(const series of all.reverse()){
        // Parent chart may have already been disposed on unmount.
        if(chart.current===api)api.removeSeries(series);
      }
    };
  },[chart,prices,visible,panes]);

  // One request at a time: fast Replay updates coalesce instead of repeatedly
  // aborting a valid calculation. Rewinds/scope/config/leading-window changes
  // invalidate immediately, so no response can paint future or stale history.
  function runLatest(){
    const job=desired.current;
    if(inFlight.current||!job?.visible.length||!job.snapshot.entries.length)return;
    const controller=new AbortController();
    inFlight.current=controller;
    setLoading(true);setError('');
    const entries=job.snapshot.entries;
    void (async()=>{
      try{
        const response=await fetch('/api/indicators/calculate',{
          method:'POST',headers:{'Content-Type':'application/json'},signal:controller.signal,
          body:JSON.stringify({exchange:job.exchange,as_of:job.snapshot.asOf,bars:entries.map(([,b])=>b),
            indicators:job.visible.map(c=>({id:c.id,kind:c.kind,...c.params}))}),
        });
        if(!response.ok){
          const body=await response.json().catch(()=>null);
          throw new Error(typeof body?.detail==='string'?body.detail:'HTTP '+response.status);
        }
        const data:Result=await response.json();
        if(controller.signal.aborted)return;
        if(data.bars!==entries.length)throw new Error('Несогласованный ответ индикаторов');
        for(const config of job.visible){
          const calculated=data.indicators[config.id]?.lines;
          if(!calculated)throw new Error('Нет результата '+label(config));
          for(const [key,series] of rendered.current.get(config.id)??[]){
            const values=calculated[key];
            if(!values||values.length!==entries.length)throw new Error('Несогласованная линия '+key);
            series.setData(values.slice(job.snapshot.visibleIndex).map((value,i)=>{
              const [time,bar]=entries[i+job.snapshot.visibleIndex];
              if(value===null)return {time:time as UTCTimestamp};
              const histogram=defs[config.kind].lines.find(l=>l.key===key)?.histogram;
              const color=histogram&&(config.kind==='volume'?bar.close<bar.open:value<0)?(config.styles[key].negativeColor??'#ef5350'):undefined;
              return {time:time as UTCTimestamp,value,...(color?{color}:{})};
            }));
          }
        }
      }catch(e){if(!controller.signal.aborted)setError(e instanceof Error?e.message:String(e));}
      finally{
        if(inFlight.current===controller){
          inFlight.current=null;
          if(desired.current!==job)runLatest();
          else setLoading(false);
        }
      }
    })();
  }
  useLayoutEffect(()=>{
    const next={snapshot,scope,exchange,visible};
    const previous=desired.current;
    const invalid=!previous||previous.scope!==scope||previous.exchange!==exchange||previous.visible!==visible
      ||invalidated(previous.snapshot,snapshot);
    desired.current=next;
    if(invalid){
      inFlight.current?.abort();inFlight.current=null;
      for(const lines of rendered.current.values())for(const series of lines.values())series.setData([]);
      setLoading(false);setError('');
    }
    runLatest();
  },[snapshot,scope,exchange,visible]);
  useLayoutEffect(()=>()=>{desired.current=null;inFlight.current?.abort();inFlight.current=null;},[]);

  function begin(kind:Kind){
    setDraft(makeConfig(kind,'indicator-'+(++next.current)));
    setDraftError('');setMenu(false);
  }
  function save(){
    if(!draft)return;
    const existing=configs.some(c=>c.id===draft.id);
    const problem=validate(draft);
    const others=configs.filter(c=>c.id!==draft.id);
    if(problem){setDraftError(problem);return;}
    if(draft.visible&&defs[draft.kind].pane&&Object.values(draft.styles).some(s=>s.visible)&&others.filter(c=>c.visible&&defs[c.kind].pane&&Object.values(c.styles).some(s=>s.visible)).length>=maxPanes){
      setDraftError('Сначала скройте или удалите одну из трёх нижних панелей.');return;
    }
    if(!existing&&configs.length>=maxConfigs){setDraftError('Достигнут лимит индикаторов.');return;}
    setConfigs(prev=>existing?prev.map(c=>c.id===draft.id?draft:c):[...prev,draft]);
    setDraft(null);
  }
  function toggle(config:Config){
    if(!config.visible&&defs[config.kind].pane&&panes>=maxPanes){setError('Сначала скройте одну из трёх нижних панелей.');return;}
    setConfigs(prev=>prev.map(c=>c.id===config.id?{...c,visible:!c.visible}:c));
  }
  return <>
    <button className="secondary indicators-button" onClick={()=>setMenu(true)}>⌁ Индикаторы ⌄</button>
    {configs.length>0&&<div className="technical-legend">
      {configs.map(c=><div key={c.id} className={'indicator-legend'+(!c.visible?' indicator-muted':'')}>
        <span>{label(c)}</span><button className="secondary" title={'Настройки '+label(c)} onClick={()=>{setDraft(c);setDraftError('');}}>⚙</button>
        <button className="secondary" title={c.visible?'Скрыть':'Показать'} onClick={()=>toggle(c)}>{c.visible?'◉':'○'}</button>
        <button className="secondary" title={'Удалить '+label(c)} onClick={()=>setConfigs(prev=>prev.filter(x=>x.id!==c.id))}>✕</button>
      </div>)}
      {loading&&<small>Расчёт…</small>}{error&&<small role="alert">{error}</small>}{!loading&&!error&&visible.some(c=>{const p=c.params;const need=c.kind==="macd"?p.slow+p.signal-1:c.kind==="dmi"?p.period+p.adx_period:c.kind==="rsi"||c.kind==="volatility"?p.period+1:p.period??1;return snapshot.entries.length<need;})&&<small>Недостаточно закрытых свечей для части индикаторов: {snapshot.entries.length}.</small>}
    </div>}
    {menu&&<div className="replay-overlay" onClick={()=>setMenu(false)}>
      <div className="replay-dialog indicator-dialog" role="dialog" aria-modal="true" aria-label="Индикаторы" onClick={e=>e.stopPropagation()} onKeyDown={e=>{if(e.key==='Escape')setMenu(false);}}>
        <div className="replay-dialog-title"><strong>Индикаторы</strong><button className="secondary" onClick={()=>setMenu(false)}>✕</button></div>
        <span className="indicator-note">На графике</span>
        <div className="indicator-picker">{kinds.filter(k=>!defs[k].pane).map(k=><button key={k} className="secondary" disabled={configs.length>=maxConfigs} onClick={()=>begin(k)}>{defs[k].label}</button>)}
          <button className="secondary" onClick={()=>{setMenu(false);onIchimoku();}}>Ichimoku</button>
          <button className="secondary" onClick={()=>{setMenu(false);fib();}}>Фибоначчи</button>
        </div>
        <span className="indicator-note">Отдельные панели ({panes}/{maxPanes})</span>
        <div className="indicator-picker">{kinds.filter(k=>defs[k].pane).map(k=><button key={k} className="secondary" disabled={panes>=maxPanes||configs.length>=maxConfigs} onClick={()=>begin(k)}>{defs[k].label}</button>)}</div>
        <small className="indicator-note">Расчёт по закрытым свечам загруженной истории.</small>
      </div>
    </div>}
    {draft&&<div className="replay-overlay" onClick={()=>setDraft(null)}>
      <div className="replay-dialog indicator-dialog" role="dialog" aria-modal="true" aria-label={'Настройки '+defs[draft.kind].label} onClick={e=>e.stopPropagation()} onKeyDown={e=>{if(e.key==='Escape')setDraft(null);}}>
        <div className="replay-dialog-title"><strong>{defs[draft.kind].label}</strong><button className="secondary" onClick={()=>setDraft(null)}>✕</button></div>
        {(draft.kind==='delta_estimate'||draft.kind==='cvd_estimate')&&<small className="indicator-note">Оценка по OHLCV: объём × (закрытие − открытие) / (максимум − минимум). Не реальные объёмы агрессивных сделок. {draft.kind==='cvd_estimate'?'Накопление от первой загруженной свечи расчёта (включая прогрев). При смене окна якорь меняется.':''}</small>}
        {draft.kind==='vwap'&&<small className="indicator-note">Якорь — календарный день биржи (UTC / Москва), не расписание торговых сессий.</small>}
        <div className="indicator-fields">{defs[draft.kind].fields.map(field=><label key={field.key}>{field.label}<input type="number" min={field.min??1} max={field.max??500} step={field.step??1} value={Number.isFinite(draft.params[field.key])?draft.params[field.key]:''} onChange={e=>{const value=e.target.valueAsNumber;setDraft(c=>c&&({...c,params:{...c.params,[field.key]:value}}));}}/></label>)}</div>
        {defs[draft.kind].lines.map(line=><div className="indicator-style-row" key={line.key}>
          <label><input type="checkbox" checked={draft.styles[line.key].visible} onChange={e=>{const value=e.target.checked;setDraft(c=>c&&({...c,styles:{...c.styles,[line.key]:{...c.styles[line.key],visible:value}}}));}}/>{line.label}</label>
          <input type="color" aria-label={line.label+' цвет'} value={draft.styles[line.key].color} onChange={e=>{const value=e.target.value;setDraft(c=>c&&({...c,styles:{...c.styles,[line.key]:{...c.styles[line.key],color:value}}}));}}/>
          {line.negativeColor&&<label>Отриц. <input type="color" aria-label="Цвет отрицательной дельты" value={draft.styles[line.key].negativeColor??line.negativeColor} onChange={e=>{const negativeColor=e.target.value;setDraft(c=>c&&({...c,styles:{...c.styles,[line.key]:{...c.styles[line.key],negativeColor}}}));}}/></label>}
          {!line.histogram&&<select aria-label={line.label+' толщина'} value={draft.styles[line.key].width} onChange={e=>{const width=Number(e.target.value) as 1|2|3|4;setDraft(c=>c&&({...c,styles:{...c.styles,[line.key]:{...c.styles[line.key],width}}}));}}>{[1,2,3,4].map(n=><option key={n}>{n}</option>)}</select>}
        </div>)}
        {draftError&&<small role="alert">{draftError}</small>}
        <div className="replay-dialog-actions"><button className="secondary" onClick={()=>{setDraft(makeConfig(draft.kind,draft.id));setDraftError('');}}>Сбросить</button><button onClick={save}>Готово</button></div>
      </div>
    </div>}
  </>;
}
