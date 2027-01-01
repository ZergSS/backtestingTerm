import {useEffect,useRef,useState} from 'react';
import {api,errorText} from './strategy-api';
import type {ArchiveDataset} from './archive-datasets';
import {DateTimeField} from './date-time-field';
import {Instrument,Period,markets,parseSessions,periodError,utcDay,validDay} from './historical-data-model';
import './historical-data-manager.css';

const root='/market/archive';
const num=(v:number|null|undefined)=>v==null?'—':v.toLocaleString('ru-RU',{maximumFractionDigits:2});
const size=(n:number)=>n>=1024**3?num(n/1024**3)+' ГБ':n>=1024**2?num(n/1024**2)+' МБ':num(n/1024)+' КБ';
const exchangeName=(s:string)=>s==='moex'?'MOEX':'Bybit';
const labels:Record<string,string>={queued:'В очереди',running:'Загрузка',completed:'Готово',cancelled:'Отменено',failed:'Ошибка',fetched:'Получено',reused:'Из архива',empty:'Нет свечей',verified:'Проверен',absent:'Нет блока',corrupt:'Повреждён',operator_confirmed:'Подтверждён',nominal_continuous:'Номинальный 24/7',unknown:'Неизвестен',expected_missing:'Ожидались свечи',scheduled_closed:'Вне сессий',outside_schedule:'Свечи вне сессии',missing:'Отсутствуют',refresh:'Обновление',unverified:'Не проверено'};
const label=(s:string)=>labels[s]??s;
type Job={id:string;exchange:string;market:string;symbol:string;start_day:string;end_day:string;next_day:string;mode:string;status:string;cancel_requested:boolean;error:string|null;processed_days:number;total_days:number;fetched_days:number;reused_days:number;empty_days:number;observed_candles:number};
type JobDay={day:string;outcome:string;row_count:number;duplicate_count:number|null;block_id:string|null};
type Totals={versions:number;file_bytes:number;stored_rows:number};
type Group=Totals & {exchange:string;market:string;symbol:string;timeframe:string;days:number;first_day:string;last_day:string};
type Inventory={summary:Totals;disk:{total:number;free:number};instruments:Group[]};
type Block={id:string;day:string;row_count:number;file_bytes:number;source:string;published_at:string;references:number;dataset_references:number};
type QualityDay={day:string;block_id:string|null;archive_status:string;calendar_basis:string;calendar_id:string|null;calendar_source:string|null;calendar_label:string|null;observed_candles:number|null;expected_missing_minutes:number;scheduled_closed_minutes:number;unknown_minutes:number;outside_schedule_minutes:number;calendar_conflict:boolean;scheduled_coverage_pct:number|null;last_observation:JobDay|null;intervals?:{start:number;end:number;kind:string}[]};
type Quality={total_days:number;next_offset:number|null;page_summary:Record<string,number>;days:QualityDay[]};
type Tab='jobs'|'archive'|'quality'|'calendar'|'datasets';
const tabs:Record<Tab,string>={jobs:'Загрузки',archive:'Архив',quality:'Качество',calendar:'Календарь',datasets:'Наборы Offline'};
const active=(j:Job)=>j.status==='queued'||j.status==='running';
const clock=(m:number)=>String(Math.floor(m/60)).padStart(2,'0')+':'+String(m%60).padStart(2,'0');

function Pager({offset,step,more,onChange}:{offset:number;step:number;more:boolean;onChange:(n:number)=>void}){
  return <div className="hd-pager"><button className="secondary" disabled={!offset} onClick={()=>onChange(Math.max(0,offset-step))}>‹ Назад</button><span>Страница {Math.floor(offset/step)+1}</span><button className="secondary" disabled={!more} onClick={()=>onChange(offset+step)}>Далее ›</button></div>;
}
export function HistoricalDataManager({exchange,market,symbol,onClose,onUseDataset}:{exchange:string;market:string;symbol:string;onClose:()=>void;onUseDataset:(dataset:ArchiveDataset)=>void}){
  const today=utcDay(), yesterday=utcDay(new Date(Date.now()-86400000));
  const [draft,setDraft]=useState<Period>(()=>({instrument:{exchange,market,symbol,base_timeframe:'1m'},start_day:yesterday,end_day:today}));
  const [filter,setFilter]=useState(draft);
  const [tab,setTab]=useState<Tab>('jobs');
  const [tick,setTick]=useState(0);
  const [jobs,setJobs]=useState<Job[]>([]);
  const [datasets,setDatasets]=useState<ArchiveDataset[]>([]);
  const [datasetOffset,setDatasetOffset]=useState(0);
  const [zipFile,setZipFile]=useState<File|null>(null);
  const zipInput=useRef<HTMLInputElement>(null);
  const [jobOffset,setJobOffset]=useState(0);
  const [selectedJob,setSelectedJob]=useState<string|null>(null);
  const [jobDays,setJobDays]=useState<JobDay[]>([]);
  const [dayOffset,setDayOffset]=useState(0);
  const [inventory,setInventory]=useState<Inventory|null>(null);
  const [groupOffset,setGroupOffset]=useState(0);
  const [blocks,setBlocks]=useState<Block[]>([]);
  const [blockOffset,setBlockOffset]=useState(0);
  const [quality,setQuality]=useState<Quality|null>(null);
  const [qualityOffset,setQualityOffset]=useState(0);
  const [qualityDay,setQualityDay]=useState<string|null>(null);
  const [inspectedId,setInspectedId]=useState<string|null>(null);
  const [inspected,setInspected]=useState<QualityDay|null>(null);
  const [calendarDay,setCalendarDay]=useState(yesterday);
  const [sessions,setSessions]=useState('');
  const [source,setSource]=useState('');
  const [confirmed,setConfirmed]=useState(false);
  const [calendarLabel,setCalendarLabel]=useState('');
  const [busy,setBusy]=useState(false);
  const busyRef=useRef(false);
  const [error,setError]=useState('');
  const [loadError,setLoadError]=useState('');
  const [notice,setNotice]=useState('');
  const [loading,setLoading]=useState(false);
  const refresh=()=>setTick(v=>v+1);
  const changeTab=(value:Tab)=>{setTab(value);setInspectedId(null);setError('');setLoadError('');setNotice('');};
  const patchInstrument=(p:Partial<Instrument>)=>{setDraft(s=>({...s,instrument:{...s.instrument,...p}}));setConfirmed(false);};
  const apply=(p:Period=draft)=>{
    const err=periodError(p);
    if(err){setError(err);return false;}
    const next={...p,instrument:{...p.instrument,symbol:p.instrument.symbol.trim().toUpperCase()}};
    setFilter(next);setInspectedId(null);setBlockOffset(0);setQualityOffset(0);setQualityDay(null);setError('');refresh();return true;
  };
  async function mutate(fn:()=>Promise<string|void>){
    if(busyRef.current)return;
    busyRef.current=true;setBusy(true);setError('');setNotice('');
    try{const msg=await fn();if(msg)setNotice(msg);refresh();}
    catch(e){setNotice('');setError(errorText(e));}
    finally{busyRef.current=false;setBusy(false);}
  }
  useEffect(()=>{
    if(tab!=='jobs')return;
    const controller=new AbortController();let timer:ReturnType<typeof setTimeout>;
    async function poll(){
      try{
        const result=await api<Job[]>(root+'/jobs?limit=50&offset='+jobOffset,'GET',undefined,controller.signal);
        if(!controller.signal.aborted){setJobs(result);setLoadError('');}
        if(selectedJob){
          const rows=await api<JobDay[]>(root+'/jobs/'+selectedJob+'/days?offset='+dayOffset,'GET',undefined,controller.signal);
          if(!controller.signal.aborted)setJobDays(rows);
        }
      }catch(e){if(!controller.signal.aborted)setLoadError(errorText(e));}
      finally{if(!controller.signal.aborted)timer=setTimeout(poll,2000);}
    }
    void poll();return()=>{controller.abort();clearTimeout(timer);};
  },[tab,jobOffset,selectedJob,dayOffset,tick]);
  useEffect(()=>{
    if(tab!=='archive'&&tab!=='quality')return;
    const controller=new AbortController();
    setLoading(true);setLoadError('');setBlocks([]);setQuality(null);setInventory(null);
    async function load(){
      try{
        if(tab==='archive'){
          const {exchange,market,symbol}=filter.instrument;
          const query=new URLSearchParams({exchange,market,symbol,start_day:filter.start_day,end_day:filter.end_day,offset:String(blockOffset)});
          const [inv,rows]=await Promise.all([api<Inventory>(root+'/inventory?offset='+groupOffset,'GET',undefined,controller.signal),api<Block[]>(root+'/blocks?'+query,'GET',undefined,controller.signal)]);
          if(!controller.signal.aborted){setInventory(inv);setBlocks(rows);}
        }else{
          const report=await api<Quality>(root+'/quality','POST',{...filter,offset:qualityOffset,limit:31,include_intervals:true},controller.signal);
          if(!controller.signal.aborted)setQuality(report);
        }
      }catch(e){if(!controller.signal.aborted)setLoadError(errorText(e));}
      finally{if(!controller.signal.aborted)setLoading(false);}
    }
    void load();return()=>controller.abort();
  },[tab,tick,filter,blockOffset,groupOffset,qualityOffset]);
  useEffect(()=>{
    setInspected(null);
    if(tab!=='archive'||!inspectedId)return;
    const controller=new AbortController();
    api<QualityDay>(root+'/quality/blocks/'+inspectedId,'GET',undefined,controller.signal)
      .then(result=>{if(!controller.signal.aborted)setInspected(result);})
      .catch(e=>{if(!controller.signal.aborted)setLoadError(errorText(e));});
    return()=>controller.abort();
  },[tab,inspectedId,tick]);
  const editCalendar=(d:QualityDay)=>{
    void mutate(async()=>{
      const saved=d.calendar_id?await api<{sessions:{start:number;end:number}[];source:string;label:string}>(root+'/calendars/'+d.calendar_id):null;
      setDraft(filter);setCalendarDay(d.day);setConfirmed(false);
      setSessions(saved?saved.sessions.map(x=>clock(x.start)+'–'+clock(x.end)).join('\n'):'');
      setSource(saved?.source??'');setCalendarLabel(saved?.label??'');changeTab('calendar');
    });
  };
  useEffect(()=>{
    if(tab!=='datasets')return;
    const c=new AbortController();setLoading(true);setLoadError('');
    api<ArchiveDataset[]>(root+'/datasets?offset='+datasetOffset,'GET',undefined,c.signal)
      .then(rows=>{if(!c.signal.aborted)setDatasets(rows);})
      .catch(e=>{if(!c.signal.aborted)setLoadError(errorText(e));})
      .finally(()=>{if(!c.signal.aborted)setLoading(false);});
    return()=>c.abort();
  },[tab,tick,datasetOffset]);
  const importDataset=()=>{
    if(!zipFile)return;
    const file=zipFile;
    if(file.size>512*1024**2){setError('Архив превышает 512 МиБ.');return;}
    if(!window.confirm('Импортировать архив из доверенного источника? Проверка SHA-256 не подтверждает подлинность данных биржи.'))return;
    void mutate(async()=>{
      setNotice('Загрузка и проверка ZIP…');
      const response=await fetch('/api'+root+'/datasets/import',{method:'POST',headers:{'Content-Type':'application/zip'},body:file});
      const result=await response.json().catch(()=>null);
      if(!response.ok)throw Error(typeof result?.detail==='string'?result.detail:'HTTP '+response.status);
      setZipFile(null);if(zipInput.current)zipInput.current.value='';
      setDatasetOffset(0);
      return (result.dataset_created?'Набор импортирован: ':'Набор уже существует: ')+result.id+
        '. Блоков добавлено: '+result.added_blocks+', переиспользовано: '+result.reused_blocks+
        '. Календарей добавлено: '+result.added_calendars+', переиспользовано: '+result.reused_calendars+'.';
    });
  };
  const freezeDataset=()=>{
    if(!apply())return;
    if(!window.confirm('Зафиксировать текущие версии дней в набор? Блоки будут защищены от удаления. Неполные наблюдаемые дни не становятся подтверждённым покрытием.'))return;
    void mutate(async()=>{
      const result=await api<{id:string}>(root+'/datasets','POST',{...draft,instrument:{...draft.instrument,symbol:draft.instrument.symbol.trim().toUpperCase()}});
      setDatasetOffset(0);return 'Набор сохранён: '+result.id;
    });
  };
  const startJob=(mode:'missing'|'refresh')=>{
    if(!apply())return;
    if(mode==='refresh'&&!window.confirm('Повторно запросить все дни? Прежние версии останутся в архиве.'))return;
    void mutate(async()=>{await api(root+'/jobs','POST',{...draft,instrument:{...draft.instrument,symbol:draft.instrument.symbol.trim().toUpperCase()},mode});setJobOffset(0);return 'Задание добавлено в очередь.';});
  };
  const publishCalendar=()=>{
    if(!confirmed||!source.trim()||!validDay(calendarDay)||calendarDay>=today){setError('Укажите завершённый день, источник и подтвердите полный календарь.');return;}
    const p={instrument:draft.instrument,start_day:calendarDay,end_day:utcDay(new Date(+new Date(calendarDay+'T00:00:00Z')+86400000))};
    const err=periodError(p);if(err){setError(err);return;}
    void mutate(async()=>{
      const periods=parseSessions(sessions);
      if(!periods.length&&!window.confirm('Подтвердить, что весь UTC-день торгов полностью закрыт?'))return;
      const result=await api<{calendar_ids:string[]}>(root+'/calendars','POST',{entries:[{key:{instrument:draft.instrument,day:calendarDay},sessions:periods,source:source.trim(),label:calendarLabel.trim(),confirmed:true}]});
      setConfirmed(false);return 'Версия календаря сохранена: '+result.calendar_ids[0];
    });
  };
  return <div className="hd-overlay"><section className="hd-window" role="dialog" aria-modal="true" aria-label="Исторические данные">
    <div className="hd-header"><h2>Исторические данные</h2><nav>{(Object.keys(tabs) as Tab[]).map(t=><button key={t} className={t===tab?'active':'secondary'} disabled={busy} onClick={()=>changeTab(t)}>{tabs[t]}</button>)}</nav><button className="secondary" onClick={onClose}>Закрыть ×</button></div>
    <div className="hd-content">
      <div className="hd-filters">
        <label>Биржа<select value={draft.instrument.exchange} onChange={e=>{const ex=e.target.value;patchInstrument({exchange:ex,market:markets(ex)[0],symbol:ex==='moex'?'SBER':'BTCUSDT'});}}><option value="bybit">Bybit</option><option value="moex">MOEX</option></select></label>
        <label>Рынок<select value={draft.instrument.market} onChange={e=>patchInstrument({market:e.target.value})}>{markets(draft.instrument.exchange).map(m=><option key={m}>{m}</option>)}</select></label>
        <label>Тикер<input value={draft.instrument.symbol} maxLength={128} onChange={e=>patchInstrument({symbol:e.target.value.toUpperCase()})}/></label>
        {tab!=='calendar'&&<><label>Начало (UTC)<DateTimeField dateOnly value={draft.start_day} max={today} onChange={v=>setDraft(p=>({...p,start_day:v}))}/></label><label>Конец (UTC, не включается)<DateTimeField dateOnly value={draft.end_day} max={today} onChange={v=>setDraft(p=>({...p,end_day:v}))}/></label><button className="secondary" disabled={busy} onClick={()=>apply()}>Применить / обновить</button></>}
      </div>
      <p className="hd-muted">Дневные блоки свечей 1m · до 24 месяцев за запрос · календарь UTC. Дважды щёлкните день для выбора даты.</p>
      {error&&<div role="alert" className="hd-error">{error}</div>}{loadError&&<div role="alert" className="hd-error">{loadError}</div>}{notice&&<div role="status" className="hd-notice">{notice}</div>}
      {tab==='jobs'&&<>
        <div className="hd-actions"><button disabled={busy} onClick={()=>startJob('missing')}>Загрузить отсутствующие дни</button><button className="secondary" disabled={busy} onClick={()=>startJob('refresh')}>Обновить историю</button></div>
        <div className="hd-table"><table><thead><tr><th>Инструмент / период UTC</th><th>Режим</th><th>Статус</th><th>Прогресс</th><th>Получено / архив / пусто</th><th>Свечей</th><th>Действия</th></tr></thead><tbody>{jobs.map(j=><tr key={j.id}><td><button className="secondary" onClick={()=>{setJobDays([]);setSelectedJob(j.id);setDayOffset(0);}}>{exchangeName(j.exchange)} / {j.symbol}</button><small>{j.market} · {j.start_day} — {j.end_day}</small>{j.error&&<small className="hd-error">{j.error}</small>}{j.status!=="completed"&&<small>Следующий день UTC: {j.next_day}</small>}</td><td>{label(j.mode)}</td><td>{label(j.status)}{active(j)&&j.cancel_requested?' · отмена…':''}</td><td><progress max={j.total_days} value={j.processed_days}/><small>{j.processed_days}/{j.total_days}</small></td><td>{j.fetched_days} / {j.reused_days} / {j.empty_days}</td><td>{num(j.observed_candles)}</td><td><div className="hd-actions">{active(j)?<button className="secondary" disabled={busy||j.cancel_requested} onClick={()=>void mutate(async()=>{await api(root+'/jobs/'+j.id+'/cancel','POST');})}>Отменить</button>:<>{j.status!=='completed'&&<button className="secondary" disabled={busy} onClick={()=>void mutate(async()=>{await api(root+'/jobs/'+j.id+'/resume','POST');return "Задание продолжено с сохранённого дня; готовые дни не загружаются заново.";} )}>{j.status==="failed"?"Повторить с места сбоя":"Продолжить"}</button>}<button className="secondary hd-danger" disabled={busy} onClick={()=>{if(window.confirm('Удалить историю задания и наблюдения о днях? Файлы свечей останутся.'))void mutate(async()=>{await api(root+'/jobs/'+j.id,'DELETE');if(selectedJob===j.id)setSelectedJob(null);});}}>Удалить историю</button></>}</div></td></tr>)}</tbody></table>{!jobs.length&&<p>Нет заданий на этой странице.</p>}</div>
        <Pager offset={jobOffset} step={50} more={jobs.length===50} onChange={setJobOffset}/>
        {selectedJob&&<><div className="hd-section"><h3>Результаты по дням</h3><button className="secondary" onClick={()=>setSelectedJob(null)}>Скрыть</button></div><div className="hd-table"><table><thead><tr><th>День UTC</th><th>Результат</th><th>Свечей</th><th>Дубликаты</th><th>Блок</th></tr></thead><tbody>{jobDays.map(d=><tr key={d.day}><td>{d.day}</td><td>{label(d.outcome)}</td><td>{d.row_count}</td><td>{num(d.duplicate_count)}</td><td title={d.block_id??''}>{d.block_id?.slice(0,12)??'—'}</td></tr>)}</tbody></table></div><Pager offset={dayOffset} step={100} more={jobDays.length===100} onChange={setDayOffset}/></>}
      </>}
      {tab==='archive'&&<>
        {inventory&&<><div className="hd-metrics"><div>Версий блоков<strong>{num(inventory.summary.versions)}</strong></div><div>Объём по каталогу<strong>{size(inventory.summary.file_bytes)}</strong></div><div>Свободно на диске<strong>{size(inventory.disk.free)}</strong></div><div>Свечей во всех версиях<strong>{num(inventory.summary.stored_rows)}</strong></div></div><h3>Инструменты архива</h3><div className="hd-table"><table><thead><tr><th>Биржа</th><th>Рынок</th><th>Тикер</th><th>Дней / версий</th><th>Первый / последний день</th><th>Объём</th></tr></thead><tbody>{inventory.instruments.map(g=><tr key={[g.exchange,g.market,g.symbol].join('/')}><td>{exchangeName(g.exchange)}</td><td>{g.market}</td><td><button className="secondary" onClick={()=>{const p={...draft,instrument:{exchange:g.exchange,market:g.market,symbol:g.symbol,base_timeframe:'1m' as const}};setDraft(p);apply(p);}}>{g.symbol}</button></td><td>{g.days} / {g.versions}</td><td>{g.first_day} / {g.last_day}</td><td>{size(g.file_bytes)}</td></tr>)}</tbody></table></div><Pager offset={groupOffset} step={50} more={inventory.instruments.length===50} onChange={setGroupOffset}/></>}
        <h3>Блоки: {filter.instrument.symbol} · {filter.start_day} — {filter.end_day}</h3>
        <p className="hd-muted">Удаление отдельной версии необратимо. Блоки, связанные с заданиями, защищены. Сначала можно отдельно удалить историю завершённого задания (включая его наблюдения).</p>
        <div className="hd-table"><table><thead><tr><th>День UTC</th><th>Версия (ID)</th><th>Свечей</th><th>Объём</th><th>Источник</th><th>Заданий / наборов</th><th>Действия</th></tr></thead><tbody>{blocks.map(b=><tr key={b.id}><td>{b.day}</td><td title={b.id}>{b.id.slice(0,12)}<small>{b.published_at.slice(0,19).replace('T',' ')}</small></td><td>{b.row_count}</td><td>{size(b.file_bytes)}</td><td>{b.source}</td><td>{b.references} / {b.dataset_references}</td><td><div className="hd-actions"><button className="secondary" disabled={busy} onClick={()=>setInspectedId(b.id)}>Качество</button><button className="secondary hd-danger" disabled={busy||b.references>0||b.dataset_references>0} onClick={()=>{if(window.confirm('Удалить версию '+b.id+' за '+b.day+'?'))void mutate(async()=>{const r=await api<{file_removed:boolean}>(root+'/blocks/'+b.id,'DELETE');if(inspectedId===b.id)setInspectedId(null);return r.file_removed?'Версия удалена.':'Каталог очищен, файл остался на диске.';});}}>Удалить</button></div></td></tr>)}</tbody></table>{!loading&&!blocks.length&&<p>Нет блоков за выбранный период.</p>}</div>
        <Pager offset={blockOffset} step={100} more={blocks.length===100} onChange={n=>{setInspectedId(null);setBlockOffset(n);}}/>
        {inspectedId&&<div className="hd-detail"><div className="hd-section"><h3>Качество версии {inspectedId.slice(0,12)}</h3><button className="secondary" onClick={()=>setInspectedId(null)}>Скрыть</button></div>{inspected?<><p>{inspected.day} · {label(inspected.archive_status)} · {label(inspected.calendar_basis)} · свечей: {num(inspected.observed_candles)} · пропущено: {num(inspected.expected_missing_minutes)} · покрытие сессий: {num(inspected.scheduled_coverage_pct)} %</p><p>Календарь: {inspected.calendar_id??'—'}</p><div className="hd-intervals">{inspected.intervals?.map(x=><span key={x.start}>{clock(x.start)}–{clock(x.end)} · {label(x.kind)}</span>)}</div></>:<p>{loadError?'Не удалось проверить версию.':'Проверка версии…'}</p>}</div>}
      </>}
      {tab==='quality'&&<><h3>{filter.instrument.symbol} · {filter.start_day} — {filter.end_day}</h3><p className="hd-muted">Отсутствующие свечи не означают ошибку биржи: для MOEX без подтверждённых сессий минуты остаются неизвестными. Покрытие 24/7 Bybit номинальное.</p>
        {quality&&<><div className="hd-metrics">{[['observed_candles','Свечей'],['expected_missing_minutes','Ожидаемых пропущено'],['scheduled_closed_minutes','Вне сессий, мин'],['unknown_minutes','Неизвестно, мин'],['corrupt_days','Повреждённых дней']].map(([key,title])=><div key={key}>{title} (страница)<strong>{num(quality.page_summary[key])}</strong></div>)}</div>
        <div className="hd-table"><table><thead><tr><th>День UTC</th><th>Архив</th><th>Календарь</th><th>Свечей</th><th>Пропущено</th><th>Закрыто</th><th>Неизвестно</th><th>Вне графика</th><th>Покрытие сессий %</th><th>Дубликаты</th></tr></thead><tbody>{quality.days.map(d=><tr key={d.day}><td><button className="secondary" onClick={()=>setQualityDay(v=>v===d.day?null:d.day)}>{d.day}</button></td><td>{label(d.archive_status)}</td><td title={d.calendar_source??''}>{label(d.calendar_basis)}</td><td>{num(d.observed_candles)}</td><td>{num(d.expected_missing_minutes)}</td><td>{num(d.scheduled_closed_minutes)}</td><td>{num(d.unknown_minutes)}</td><td>{num(d.outside_schedule_minutes)}</td><td>{num(d.scheduled_coverage_pct)}</td><td>{num(d.last_observation?.duplicate_count)}</td></tr>)}</tbody></table></div><Pager offset={qualityOffset} step={31} more={quality.next_offset!==null} onChange={n=>{setQualityDay(null);setQualityOffset(n);}}/>
        {quality.days.filter(d=>d.day===qualityDay).map(d=><div className="hd-detail" key={d.day}><h3>{d.day} · интервалы UTC</h3><p>Блок: {d.block_id??'—'}<br/>Календарь: {d.calendar_id??label(d.calendar_basis)} {d.calendar_label??''}<br/>Источник: {d.calendar_source??'—'}</p><div className="hd-segments">{d.intervals?.map(x=><span key={x.start} className={'hd-segment hd-'+x.kind} style={{left:x.start/14.4+'%',width:(x.end-x.start)/14.4+'%'}} title={clock(x.start)+'–'+clock(x.end)+' '+label(x.kind)}/>)}</div><div className="hd-intervals">{d.intervals?.map(x=><span key={x.start}>{clock(x.start)}–{clock(x.end)} · {label(x.kind)}</span>)}{!d.intervals?.length&&'Нет отклонений в сетке.'}</div><button className="secondary" disabled={busy} onClick={()=>editCalendar(d)}>{d.calendar_id?'Редактировать календарь дня':'Указать календарь дня'}</button></div> )}
        </>}
      </>}
      {tab==='datasets'&&<><h3>Неизменяемые наборы данных</h3><p className="hd-muted">Набор фиксирует конкретные версии 1m блоков. Дни без блока требуют подтверждённого полностью закрытого календаря. Частичные дни сохраняют реальные пропуски; полнота торговых сессий не гарантируется. Наборы пока не удаляются, закреплённые версии защищены.</p>
        <div className="hd-actions"><button disabled={busy} onClick={freezeDataset}>Создать набор из выбранного периода</button></div>
        <div className="hd-transfer"><label>Импорт набора ZIP (до 512 МиБ)<input ref={zipInput} type="file" accept=".zip,application/zip" disabled={busy} onChange={e=>setZipFile(e.target.files?.[0]??null)}/></label><button disabled={busy||!zipFile} onClick={importDataset}>Импортировать ZIP</button><small>{zipFile&&<>Выбран: {zipFile.name} · {size(zipFile.size)}<br/></>}Только доверенные архивы. Импорт не обращается к бирже и не заменяет существующие блоки.</small></div>
        <div className="hd-table"><table><thead><tr><th>Инструмент</th><th>Период UTC</th><th>ID набора</th><th>Дней с блоками</th><th>Частичных / закрытых</th><th>Свечей</th><th>Действие</th></tr></thead><tbody>{datasets.map(d=><tr key={d.id}><td>{exchangeName(d.instrument.exchange)} / {d.instrument.symbol}</td><td>{d.start_day} — {d.end_day}</td><td><input aria-label="ID набора" readOnly value={d.id} onClick={e=>e.currentTarget.select()} style={{width:140}}/></td><td>{d.block_days}</td><td>{d.partial_days} / {d.closed_days}</td><td>{num(d.row_count)}</td><td><div className="hd-actions"><button className="secondary" disabled={busy} onClick={()=>onUseDataset(d)}>На график / Replay</button><button className="secondary" disabled={busy} onClick={()=>window.open('/api'+root+'/datasets/'+d.id+'/export','_blank','noopener')}>Скачать ZIP</button></div></td></tr>)}</tbody></table>{!datasets.length&&!loading&&<p>Нет наборов.</p>}</div><Pager offset={datasetOffset} step={50} more={datasets.length===50} onChange={setDatasetOffset}/>
      </>}
      {tab==='calendar'&&<div className="hd-calendar"><h3>Подтверждённый оператором календарь</h3><p>Укажите все торговые сессии выбранного UTC-дня. Пустое поле сессий означает полностью закрытый день. Не сохраняйте неполные или неизвестные расписания.</p><label>День UTC<DateTimeField dateOnly value={calendarDay} max={yesterday} onChange={v=>{setCalendarDay(v);setConfirmed(false);}}/></label><label>Сессии (по одной на строку, например 07:00–15:50)<textarea rows={5} value={sessions} onChange={e=>{setSessions(e.target.value);setConfirmed(false);}}/></label><label>Источник расписания<input maxLength={500} value={source} onChange={e=>{setSource(e.target.value);setConfirmed(false);}} placeholder="Документ, ссылка или описание источника"/></label><label>Примечание<input maxLength={100} value={calendarLabel} onChange={e=>{setCalendarLabel(e.target.value);setConfirmed(false);}}/></label><label className="hd-check"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)}/> Подтверждаю полноту расписания для данного инструмента и дня</label><button disabled={busy||!confirmed} onClick={publishCalendar}>Сохранить версию календаря</button></div>}
      {loading&&(tab==='archive'||tab==='quality'||tab==='datasets')&&<p role="status">Загрузка данных архива…</p>}
    </div>
  </section></div>;
}
