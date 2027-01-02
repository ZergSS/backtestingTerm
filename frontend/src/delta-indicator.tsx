import {useEffect,useLayoutEffect,useRef,useState,type RefObject} from 'react';
import {CandlestickSeries,HistogramSeries,type IChartApi,type ISeriesApi,type UTCTimestamp} from 'lightweight-charts';
import {type IndicatorSnapshot,invalidated} from './indicator-history';
import {deltaDefaults,deltaDisplay,deltaMatches,deltaSettingsError,deltaSignature,pendingDeltaBatches,type DeltaCached,type DeltaResponse,type DeltaSettings} from './delta-model';

type Props={chart:RefObject<IChartApi|null>;snapshot:IndicatorSnapshot;scope:string;exchange:string;market:string;symbol:string;replay:boolean;visible:boolean;canShow:boolean;onVisible:(v:boolean)=>void;onRemove:()=>void};
type Job=Pick<Props,'snapshot'|'scope'|'exchange'|'market'|'symbol'>;

export function DeltaIndicator({chart,snapshot,scope,exchange,market,symbol,replay,visible,canShow,onVisible,onRemove}:Props){
  const [settings,setSettings]=useState<DeltaSettings>(deltaDefaults);
  const [draft,setDraft]=useState<DeltaSettings|null>(null);
  const [response,setResponse]=useState<{scope:string;points:Map<number,DeltaCached>}|null>(null);
  const cache=useRef(new Map<number,DeltaCached>());
  const failed=useRef(new Map<number,string>());
  const retrySeen=useRef(0);
  const [error,setError]=useState('');
  const [loading,setLoading]=useState(false);
  const [progress,setProgress]=useState<{day:string;phase:string;bytes?:number;total?:number;rows?:number}[]>([]);
  const [retry,setRetry]=useState(0);
  const desired=useRef<Job|null>(null);
  const inFlight=useRef(new Map<string,AbortController>());
  const series=useRef<ISeriesApi<'Histogram'>|ISeriesApi<'Candlestick'>|null>(null);
  const previousSignal=useRef<{scope:string;time:number}|null>(null);
  const audio=useRef<AudioContext|null>(null);
  const supported=exchange==='bybit'&&market==='linear'&&/^[A-Z0-9]+USDT$/.test(symbol.toUpperCase());

  function runLatest(){
    const job=desired.current;
    if(!job?.snapshot.entries.length)return;
    const visibleBars=job.snapshot.entries.slice(job.snapshot.visibleIndex).map(([,b])=>({open_time:b.open_time,close_time:b.close_time,volume:b.volume}));
    // Confirmed values are immutable within a scope. Fetch only new intervals,
    // newest day first; a slow old archive must not stall every new candle.
    const dayOf=(bars:typeof visibleBars)=>new Date(Date.parse(bars[0].close_time)-1).toISOString().slice(0,10);
    const batches=pendingDeltaBatches(visibleBars,cache.current).filter(b=>!inFlight.current.has(dayOf(b)));
    if(!batches.length&&!inFlight.current.size){setLoading(false);return;}
    if(inFlight.current.size>=2)return;
    const bars=batches[0];
    if(!bars)return;
    const day=dayOf(bars),controller=new AbortController();
    inFlight.current.set(day,controller);setLoading(true);
    void (async()=>{
      try{
        const r=await fetch('/api/indicators/delta',{method:'POST',headers:{'Content-Type':'application/json'},signal:controller.signal,
          body:JSON.stringify({exchange:job.exchange,market:job.market,symbol:job.symbol.toUpperCase(),as_of:job.snapshot.asOf,bars})});
        const data:DeltaResponse=await r.json();
        if(!r.ok||data.source!=='bybit_public_trades')throw Error('HTTP '+r.status);
        if(controller.signal.aborted)return;
        const returned=new Map(data.bars.map(p=>[Date.parse(p.open_time),p]));
        for(const bar of bars){
          const key=Date.parse(bar.open_time);
          const point=returned.get(key)??{open_time:bar.open_time,delta:null,reason:'Нет ответа для интервала'};
          cache.current.set(key,{signature:deltaSignature(bar),point});
          if(!point.delta)failed.current.set(key,point.reason??(data.errors.join('; ')||'Нет данных'));
          else failed.current.delete(key);
        }
        setResponse({scope:job.scope,points:new Map(cache.current)});
        setError([...failed.current.entries()].sort(([a],[b])=>b-a)[0]?.[1]??'');
      }catch(e){
        if(!controller.signal.aborted){
          for(const bar of bars){
            const key=Date.parse(bar.open_time),reason=String(e);
            cache.current.set(key,{signature:deltaSignature(bar),point:{open_time:bar.open_time,delta:null,reason}});
            failed.current.set(key,reason);
          }
          setResponse({scope:job.scope,points:new Map(cache.current)});
          setError(String(e));
        }
      }finally{if(inFlight.current.get(day)===controller){inFlight.current.delete(day);runLatest();}}
    })();
    // Two distinct days can load concurrently. Never duplicate a day in flight.
    if(inFlight.current.size<2)runLatest();
  }
  useLayoutEffect(()=>{
    const next=visible&&supported?{snapshot,scope,exchange,market,symbol}:null;
    const previous=desired.current;
    desired.current=next;
    if(!next||!previous||previous.scope!==scope||invalidated(previous.snapshot,snapshot)){
      for(const controller of inFlight.current.values())controller.abort();inFlight.current.clear();cache.current.clear();failed.current.clear();setResponse(null);setError('');setLoading(false);previousSignal.current=null;
    }
    const keys=new Set(snapshot.entries.slice(snapshot.visibleIndex).map(([t])=>t*1000));
    for(const key of cache.current.keys())if(!keys.has(key)){cache.current.delete(key);failed.current.delete(key);}
    if(retrySeen.current!==retry){
      retrySeen.current=retry;
      for(const [key,value] of cache.current)if(!value.point.delta)cache.current.delete(key);
      failed.current.clear();setError('');
    }
    runLatest();
  },[snapshot,scope,exchange,market,symbol,visible,supported,retry]);
  useEffect(()=>{
    if(!loading||!visible||!supported){setProgress([]);return;}
    const controller=new AbortController();
    async function poll(){
      try{const r=await fetch('/api/indicators/delta/progress?'+new URLSearchParams({symbol:symbol.toUpperCase()}),{signal:controller.signal});
        if(r.ok&&!controller.signal.aborted)setProgress((await r.json()).days??[]);
      }catch{/* progress optional; result request still reports errors */}
    }
    void poll();const timer=window.setInterval(()=>void poll(),1000);
    return()=>{controller.abort();window.clearInterval(timer);};
  },[loading,visible,supported,symbol]);
  useLayoutEffect(()=>()=>{desired.current=null;for(const controller of inFlight.current.values())controller.abort();inFlight.current.clear();void audio.current?.close();},[]);

  useLayoutEffect(()=>{
    const api=chart.current;
    if(!api||!visible||!supported)return;
    const pane=settings.area==='pane'?api.panes().length:0;
    const priceScaleId=settings.area==='chart'?'delta-volume-overlay':'right';
    const common={priceScaleId,priceFormat:{type:'volume' as const},priceLineVisible:false,lastValueVisible:settings.markers,title:settings.name?'Delta':'',
      ...(settings.max>0?{autoscaleInfoProvider:()=>({priceRange:{minValue:settings.compact?0:-settings.max,maxValue:settings.max}})}:{})};
    const created=settings.mode==='columns'
      ?api.addSeries(HistogramSeries,{...common,base:0,color:settings.positive},pane)
      :api.addSeries(CandlestickSeries,{...common,upColor:settings.positive,downColor:settings.negative,borderVisible:false,wickVisible:true,wickUpColor:settings.positive,wickDownColor:settings.negative},pane);
    if(settings.area==='chart')created.priceScale().applyOptions({scaleMargins:{top:0.72,bottom:0.03}});
    else api.panes()[0]?.setStretchFactor?.(3);
    series.current=created;
    return()=>{series.current=null;if(chart.current===api)api.removeSeries(created);};
  },[chart,visible,supported,settings]);

  const result=response?.scope===scope?response.points:null;
  const points=snapshot.entries.slice(snapshot.visibleIndex).map(([time,bar])=>{const cached=result?.get(time*1000);return {time,value:cached?.signature===deltaSignature(bar)?cached.point.delta:null,reason:cached?.point.reason};});
  const missing=points.filter(p=>p.reason).length;
  const last=points.at(-1)?.value;
  const confirmed=points.filter(p=>p.value!==null);
  const latestConfirmed=confirmed.at(-1)?.time;
  useEffect(()=>{
    const target=series.current;
    if(!target)return;
    if(settings.mode==='columns'){
      (target as ISeriesApi<'Histogram'>).setData(points.map(p=>p.value?
        {time:p.time as UTCTimestamp,value:deltaDisplay(p.value,settings).value,color:deltaDisplay(p.value,settings).color}:{time:p.time as UTCTimestamp}));
    }else{
      (target as ISeriesApi<'Candlestick'>).setData(points.map(p=>{
        if(!p.value)return {time:p.time as UTCTimestamp};
        const {open,high,low,close,color}=deltaDisplay(p.value,settings);
        return {time:p.time as UTCTimestamp,open,high,low,close,color,borderColor:color,wickColor:color};
      }));
    }
  },[result,snapshot,settings,visible,supported]);

  useEffect(()=>{
    const delivered=points.filter(p=>p.value!==null);
    const current=delivered.at(-1);
    if(!current||!visible)return;
    const prior=previousSignal.current;
    previousSignal.current={scope,time:current.time};
    if(!prior||prior.scope!==scope||current.time<=prior.time||!replay||!settings.signal
      ||!delivered.some(p=>p.time>prior.time&&p.value&&deltaMatches(p.value.close,settings)))return;
    const ctx=audio.current;
    if(!ctx||ctx.state!=='running')return;
    const osc=ctx.createOscillator(),gain=ctx.createGain();
    osc.frequency.value=720;gain.gain.setValueAtTime(0.10,ctx.currentTime);gain.gain.exponentialRampToValueAtTime(0.001,ctx.currentTime+0.15);
    osc.connect(gain);gain.connect(ctx.destination);osc.start();osc.stop(ctx.currentTime+0.16);
  },[result,snapshot,scope,settings,visible,replay]);

  function update<K extends keyof DeltaSettings>(key:K,value:DeltaSettings[K]){
    setDraft(d=>d&&({...d,[key]:value}));
  }
  function save(){
    if(!draft||deltaSettingsError(draft))return;
    if(draft.signal){
      try{audio.current??=new AudioContext();void audio.current.resume().catch(()=>{});}catch{/* visual filter remains available */}
    }
    setSettings(draft);setDraft(null);
  }
  function number(key:'max'|'min'|'upper',label:string){return <label>{label}<input type="number" min="0" step="any" value={draft?.[key]??0} onChange={e=>update(key,e.target.valueAsNumber)}/></label>;}
  function color(key:'positive'|'negative'|'filterPositive'|'filterNegative',label:string){return <label>{label}<input type="color" value={draft?.[key]??'#ffffff'} onChange={e=>update(key,e.target.value)}/></label>;}
  function check(key:'compact'|'filter'|'signal'|'name'|'values'|'markers',label:string){return <label><input type="checkbox" checked={!!draft?.[key]} onChange={e=>update(key,e.target.checked)}/>{label}</label>;}
  return <>
    <div className="indicator-legend">
      {settings.name&&<span>Delta</span>}
      {settings.values&&last&&<span>Δ {last.close.toLocaleString('ru-RU',{maximumFractionDigits:4})} · Ask {last.ask.toLocaleString('ru-RU')} · Bid {last.bid.toLocaleString('ru-RU')}</span>}
      <button className="secondary" title="Настройки Delta" onClick={()=>setDraft({...settings})}>⚙</button>
      <button className="secondary" title={visible?'Скрыть Delta':'Показать Delta'} disabled={!visible&&!canShow} onClick={()=>onVisible(!visible)}>{visible?'◉':'○'}</button>
      <button className="secondary" title="Удалить Delta" onClick={onRemove}>✕</button>
      {visible&&!supported&&<small role="alert">Delta: нет источника сделок для этого рынка. Поддерживается Bybit USDT Linear.</small>}
      {visible&&supported&&loading&&<small>Delta: {progress.length?progress.map(p=>{
        const mb=p.bytes===undefined?'':(p.bytes/1048576).toFixed(1)+' МБ';
        const percent=p.total&&p.bytes!==undefined?' ('+Math.min(100,Math.floor(p.bytes/p.total*100))+'%)':'';
        return p.day+' '+(p.phase==='downloading'?'скачивание '+mb+percent:p.phase==='parsing'?'разбор '+(p.rows??0).toLocaleString('ru-RU')+' сделок'+percent:p.phase==='cache'?'проверка кеша':p.phase==='connecting'?'подключение':'в очереди');
      }).join(' · '):'загрузка очередной порции…'}</small>}
      {visible&&supported&&latestConfirmed!==undefined&&<small>Последняя подтверждённая свеча (UTC): {new Date(latestConfirmed*1000).toISOString().slice(0,16).replace("T"," ")}</small>}
      {visible&&error&&<small role="alert">{error}</small>}
      {visible&&missing>0&&<small role="alert">Пропуски: {missing} закрытых свечей. {points.at(-1)?.reason??''}</small>}
      {visible&&supported&&<small>Закрытые свечи · архив до 7 UTC-дней за загрузку</small>}
      {visible&&(error||missing>0)&&<button className="secondary" onClick={()=>setRetry(r=>r+1)}>Повторить</button>}
    </div>
    {draft&&<div className="replay-overlay" onClick={()=>setDraft(null)}>
      <div className="replay-dialog indicator-dialog delta-dialog" role="dialog" aria-modal="true" aria-label="Настройки Delta" onClick={e=>e.stopPropagation()} onKeyDown={e=>{if(e.key==='Escape')setDraft(null);}}>
        <div className="replay-dialog-title"><strong>Delta</strong><button className="secondary" onClick={()=>setDraft(null)}>✕</button></div>
        <small className="indicator-note">Ask − Bid по реальным сделкам. Неполные данные не отображаются.</small>
        <div className="indicator-fields">{color('positive','Delta +')}{color('negative','Delta −')}
          <label>Тип<select value={draft.mode} onChange={e=>update('mode',e.target.value as DeltaSettings['mode'])}><option value="columns">Колонки</option><option value="candles">Свечи</option></select></label>
          {number('max','Макс. дельта (0 — авто)')}{check('compact','Компактный режим')}
          <label>Область<select value={draft.area} onChange={e=>update('area',e.target.value as DeltaSettings['area'])}><option value="pane">Отдельная панель</option><option value="chart">На графике (отдельная шкала)</option></select></label>
        </div>
        <strong>Фильтр по модулю Delta</strong>
        <div className="indicator-fields">{check('filter','Включить фильтр')}{check('signal','Сигнал в Replay')}{number('min','Минимум')}{number('upper','Максимум (0 — без ограничения)')}{color('filterPositive','Цвет +')}{color('filterNegative','Цвет −')}</div>
        <strong>Отображение</strong><div className="indicator-fields">{check('name','Название')}{check('values','Значения')}{check('markers','Маркеры')}</div>
        {deltaSettingsError(draft)&&<small role="alert">{deltaSettingsError(draft)}</small>}
        <div className="replay-dialog-actions"><button className="secondary" onClick={()=>setDraft({...deltaDefaults})}>Сбросить</button><button disabled={!!deltaSettingsError(draft)} onClick={save}>Готово</button></div>
      </div>
    </div>}
  </>;
}
