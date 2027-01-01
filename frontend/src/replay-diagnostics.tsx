import {useEffect,useMemo,useRef,useState,type RefObject} from 'react';
import {createSeriesMarkers,LineSeries,LineType,type IChartApi,type ISeriesApi,type ISeriesMarkersPluginApi,type Time,type UTCTimestamp} from 'lightweight-charts';
import type {ReplayCandle} from './replay-data';
import {indicatorLabel,indicatorLines,markerRows,mergeRows,priceIndicator,unix,type Diagnostics,type EventRow,type Sample,type IndicatorSpec,type ChartRow} from './replay-diagnostics-model';

type Props={enabled:boolean;session:string;current:string;locked:boolean;playing:boolean;spot:boolean;chart:RefObject<IChartApi|null>;prices:RefObject<ISeriesApi<'Candlestick'>|null>;rows:RefObject<Map<number,ReplayCandle>>;version:number};
type State={id:string;kind:'visual'|'python';signalTimeframe:string;baseSeconds:number;events:EventRow[];samples:Sample[];specs:IndicatorSpec[];truncated:boolean;error:string|null};
const palette=['#f6c453','#60a5fa','#c084fc','#26a69a','#fb923c','#f87171','#e879f9'];
export function useReplayDiagnostics({enabled,session,current,locked,playing,spot,chart,prices,rows,version}:Props){
  const [data,setData]=useState<State|null>(null);
  const [error,setError]=useState('');
  const [markersOn,setMarkersOn]=useState(true);
  const [selection,setSelection]=useState<string|null>(null); // null = first declared indicator
  const cursor=useRef<{id:string;events:number;samples:number}|null>(null);
  const latest=useRef(current);latest.current=current;
  useEffect(()=>{
    if(!enabled){cursor.current=null;setData(null);setError('');setSelection(null);return;}
    if(locked)return;
    const controller=new AbortController();let timer:number|undefined;
    async function refresh(){
      let more=false;
      try{
        const q=new URLSearchParams({as_of:latest.current,limit:'500'});
        if(cursor.current){q.set('after_events',String(cursor.current.events));q.set('after_samples',String(cursor.current.samples));}
        const response=await fetch('/api/replay/'+session+'/strategy/diagnostics?'+q,{signal:controller.signal});
        if(!response.ok)throw Error('HTTP '+response.status);
        const result:Diagnostics=await response.json();
        if(controller.signal.aborted)return;
        if(cursor.current&&cursor.current.id!==result.id){cursor.current=null;setData(null);more=true;return;}
        cursor.current={id:result.id,events:result.events.next,samples:result.samples.next};
        more=result.events.more||result.samples.more;
        setData(old=>{
          const prev=old?.id===result.id?old:null;
          return {id:result.id,kind:result.kind,signalTimeframe:result.signal_timeframe,baseSeconds:result.base_seconds,specs:prev?.specs??result.indicators,
                  events:mergeRows(prev?.events??[],result.events),samples:mergeRows(prev?.samples??[],result.samples),
                  truncated:!!prev?.truncated||result.events.truncated||result.samples.truncated
                    ||(prev?.events.length??0)+result.events.rows.length>10000||(prev?.samples.length??0)+result.samples.rows.length>10000,
                  error:result.strategy_error??result.diagnostics_error??null};
        });
        setError('');
      }catch(e){if(!controller.signal.aborted)setError(String(e));}
      finally{if(!controller.signal.aborted)timer=window.setTimeout(refresh,more?50:playing?750:1500);}
    }
    void refresh();
    return()=>{controller.abort();if(timer!==undefined)clearTimeout(timer);};
  },[enabled,session,locked,playing]);
  // OHLC updates inside the same displayed bar do not change event mapping.
  const chartRowsCache=useRef<ChartRow[]>([]);
  const chartRows=useMemo(()=>{
    const next=[...rows.current.entries()].sort((a,b)=>a[0]-b[0]),old=chartRowsCache.current;
    if(next.length===old.length&&next.every(([time,bar],i)=>time===old[i][0]&&bar.close_time===old[i][1].close_time))return old;
    chartRowsCache.current=next;return next;
  },[rows,version]);
  // The endpoint is already filtered by the chart watermark. Recompute on
  // a backwards scope transition only (normally impossible with an account).
  const finalObservation=Math.max(unix(data?.events.at(-1)?.time??'')||0,unix(data?.samples.at(-1)?.time??'')||0);
  const cutoff=unix(current)<finalObservation?current:'9999-12-31T23:59:59Z';
  const plugin=useRef<ISeriesMarkersPluginApi<Time>|null>(null);
  useEffect(()=>{
    const series=prices.current;
    if(!enabled||!series)return;
    const created=createSeriesMarkers(series,[],{autoScale:false});
    plugin.current=created;
    return()=>{plugin.current=null;if(prices.current===series)created.detach();};
  },[enabled,session,prices]);
  useEffect(()=>{
    plugin.current?.setMarkers(enabled&&markersOn?markerRows(data?.events??[],chartRows,cutoff,spot).map(m=>({...m,time:m.time as UTCTimestamp})):[]);
  },[data?.events,chartRows,cutoff,spot,enabled,markersOn]);

  const selectedId=selection??(data?.specs.some(s=>priceIndicator(s.kind))?'@price':data?.specs[0]?.id??'');
  const selected=useMemo(()=>!enabled?[]:selectedId==='@price'?(data?.specs.filter(s=>priceIndicator(s.kind))??[]):(data?.specs.filter(s=>s.id===selectedId)??[]),[enabled,selectedId,data?.specs]);
  const values=useMemo(()=>{
    const combined=new Map<string,{time:number;value?:number}[]>();
    for(const spec of selected)for(const [line,points] of indicatorLines(data?.samples??[],chartRows,cutoff,spec.id))
      combined.set(JSON.stringify([spec.id,line]),points);
    return combined;
  },[data?.samples,chartRows,cutoff,selected]);
  const lines=useRef(new Map<string,ISeriesApi<'Line'>>());
  // Overlay price indicators together, or select a single oscillator with
  // its own scale/pane. Manual indicators are independently managed.
  const signature=JSON.stringify([...values.keys()]);
  useEffect(()=>{
    const api=chart.current;
    if(!api||!selected.length||!enabled)return;
    const pane=priceIndicator(selected[0].kind)?0:api.panes().length;
    const created=new Map<string,ISeriesApi<'Line'>>();
    (JSON.parse(signature) as string[]).forEach((key,i)=>{
      const [id,line]=JSON.parse(key) as [string,string];
      const spec=selected.find(s=>s.id===id)!;
      created.set(key,api.addSeries(LineSeries,{title:id+' '+spec.kind.toUpperCase()+' '+line,color:palette[i%palette.length],
        lineWidth:1,lineType:LineType.WithSteps,priceLineVisible:false,lastValueVisible:true,
        priceFormat:priceIndicator(spec.kind)?prices.current?.options().priceFormat:{type:'price',precision:4,minMove:0.0001}},pane));
    });
    lines.current=created;
    return()=>{lines.current=new Map();if(chart.current===api)for(const series of [...created.values()].reverse())api.removeSeries(series);};
  },[chart,prices,selected,signature,enabled]);
  useEffect(()=>{
    for(const [key,series] of lines.current)series.setData((values.get(key)??[]).map(p=>({...p,time:p.time as UTCTimestamp})));
  },[values,signature,selected]);
  const visibleEvents=useMemo(()=>enabled?(data?.events??[]).filter(e=>unix(e.time)<=unix(cutoff)):[],[data?.events,cutoff,enabled]);
  return {data,error,markersOn,setMarkersOn,selection:selectedId,setSelection,events:visibleEvents};
}

const actionLabels:Record<string,string>={Submit:'Выставление заявки',Close:'Закрытие позиции',Cancel:'Отмена заявки',Amend:'Изменение заявки',SetProtection:'Изменение SL/TP',SetTrailing:'Trailing Stop',SetBreakeven:'Безубыток',Execution:'Ошибка исполнения'};
const reasonLabels:Record<string,string>={stop_loss:'Stop Loss',take_profit:'Take Profit',trailing_stop:'Trailing Stop',liquidation:'Ликвидация',cross_liquidation:'Cross-ликвидация',manual:'Закрытие по команде',sell:'Продажа'};
export function StrategyJournal({diag,onLocate,formatTime,spot,currency}:{diag:ReturnType<typeof useReplayDiagnostics>;onLocate:(time:number)=>boolean;formatTime:(time:string)=>string;spot:boolean;currency:string}){
  const [page,setPage]=useState(0);
  const [filter,setFilter]=useState('all');
  const [notice,setNotice]=useState('');
  const events=useMemo(()=>diag.events.filter(e=>filter==='all'||filter==='fills'&&['entry','exit'].includes(e.kind)||filter==='commands'&&e.kind==='command'||filter==='errors'&&(e.kind==='error'||e.kind==='rejected'||e.accepted===false)).slice().reverse(),[diag.events,filter]);
  const maxPage=Math.max(0,Math.ceil(events.length/100)-1),actualPage=Math.min(page,maxPage);
  const samplesByTime=useMemo(()=>new Map((diag.data?.samples??[]).map(sample=>[sample.time,sample])),[diag.data?.samples]);
  return <section className="strategy-journal">
    <div className="strategy-journal-toolbar">
      <label><input type="checkbox" checked={diag.markersOn} onChange={e=>diag.setMarkersOn(e.target.checked)}/> Сигналы и сделки на графике</label>
      {!!diag.data?.specs.length&&<label>Индикатор стратегии <select value={diag.selection} onChange={e=>diag.setSelection(e.target.value)}><option value="">Не отображать</option>{diag.data.specs.some(s=>priceIndicator(s.kind))&&<option value="@price">Все ценовые индикаторы</option>}{diag.data.specs.map(spec=><option key={spec.id} value={spec.id}>{indicatorLabel(spec)}</option>)}</select></label>}
      <label>События <select value={filter} onChange={e=>{setFilter(e.target.value);setPage(0);}}><option value="all">Все</option><option value="fills">Исполнения</option><option value="commands">Команды</option><option value="errors">Отказы и ошибки</option></select></label>
    </div>
    {!!diag.data?.specs.length&&<small>Сигнальный TF: {diag.data?.signalTimeframe}. Значения на закрытых сигнальных свечах, привязаны к моменту получения сигнала. Ichimoku — значения линий без проекции.</small>}
    {diag.data&&!diag.data.specs.length&&<small>{diag.data.kind==='python'?'Команды и исполнения Python доступны; внутренние индикаторы произвольного Python-кода не извлекаются.':'В стратегии нет технических индикаторов.'}</small>}
    <div className="strategy-journal-toolbar"><span>Событий: {events.length}</span>{diag.data?.truncated&&<small>Показана доступная часть журнала.</small>}<button className="secondary" disabled={actualPage===0} onClick={()=>setPage(actualPage-1)}>←</button><span>{actualPage+1}/{maxPage+1}</span><button className="secondary" disabled={actualPage===maxPage} onClick={()=>setPage(actualPage+1)}>→</button></div>
    {(notice||diag.error||diag.data?.error)&&<p role="status">{notice||diag.error||diag.data?.error}</p>}
    {!events.length&&<small>{diag.data?'Нет событий по выбранному фильтру.':'Загрузка журнала…'}</small>}
    <div className="strategy-journal-table"><table><thead><tr><th>Время</th><th>Событие</th><th>Результат</th><th>Цена / PnL</th><th>Причина / ID</th></tr></thead><tbody>
    {events.slice(actualPage*100,actualPage*100+100).map(e=>{
      const side=e.side?(spot?(e.side==='long'?'BUY':'SELL'):e.side.toUpperCase()):'';
      const action=e.kind==='entry'?'Вход '+side:e.kind==='exit'?(spot?'Выход SELL':'Выход '+side):e.kind==='cancelled'?'Автоматическая отмена':e.kind==='rejected'?'Отказ исполнения '+side:(actionLabels[e.action]??e.action)+(side?' '+side:'');
      return <tr key={e.seq}><td><button className="secondary" title="Показать свечу события, не перематывая Replay" onClick={()=>setNotice(onLocate(unix(e.bar_open))?'':'Свеча вне загруженного участка. Попробуйте старший таймфрейм.')}>{formatTime(e.time)}</button></td><td>{action}</td><td className={e.kind==='error'||e.accepted===false?'journal-bad':e.kind==='entry'||e.kind==='exit'?'journal-ok':''}>{e.kind==='entry'||e.kind==='exit'?'Исполнено':e.kind==='error'?'Ошибка':e.kind==='cancelled'?'Отменено':e.accepted===false?'Отклонено':'Принято'}</td><td>{e.price??'—'}{e.pnl!==undefined&&<><br/>{Number(e.pnl).toLocaleString('ru-RU',{maximumFractionDigits:8})} {currency}</>}</td><td>{e.reason&&(reasonLabels[e.reason]??e.reason)}{e.target_id&&<small title={e.target_id}> #{e.target_id.slice(-8)}</small>}{e.parameters&&<details><summary>Параметры</summary><pre>{JSON.stringify(e.parameters,null,2)}</pre></details>}{e.kind==='command'&&samplesByTime.has(e.time)&&diag.data?.specs.length!==0&&<details><summary>Значения индикаторов</summary><pre>{JSON.stringify(samplesByTime.get(e.time)?.values,null,2)}</pre></details>}</td></tr>;
    })}
    </tbody></table></div>
  </section>;
}
