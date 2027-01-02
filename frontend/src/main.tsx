import type {ArchiveDataset} from './archive-datasets';
import { lazy, Suspense, useEffect, useRef, useState, type CSSProperties } from 'react';
import { createRoot } from 'react-dom/client';
import {
  createChart, ColorType, CandlestickSeries, HistogramSeries, CrosshairMode,
  type IChartApi, type ISeriesApi, type UTCTimestamp, type Time, TickMarkType, PriceScaleMode,
} from 'lightweight-charts';
import './style.css';
import { Drawings } from './drawings';
import { Indicators } from './indicators';
import { Trading } from './trading';
import { RiskPreview } from './risk-preview';
import { Screener } from './screener';
import { DateTimeField } from './date-time-field';
import { replayEnd } from './replay-period';
import { prepareReplayPatch } from './replay-data';
import {locateBar} from './replay-diagnostics-model';
import { ReplayStrategyDialog } from './replay-strategy-dialog';
import { attachBlockReason,supportedReplayStrategy,type AttachRequest,type StrategyState } from './replay-strategy-model';
const HistoricalDataManager = lazy(()=>import('./historical-data-manager').then(m=>({default:m.HistoricalDataManager})));
const StrategyWorkbench = lazy(()=>import('./strategy-workbench').then(m=>({default:m.StrategyWorkbench})));

type ReplayState = StrategyState & {clock:{start:string;end:string;current:string;speed:number;state:string};timeframe:string;bars:{candle:Candle;closed:boolean;available_at:string}[];processed_minutes:number;buffered_until:string;skip_gaps:boolean;skipped_seconds:number;revision:number;waiting_for_candle?:boolean;buffer_loading?:boolean;buffer_stalled?:boolean;buffer_error?:string|null};
class ReplayHttpError extends Error{constructor(public status:number,message:string){super(message);}}
async function replayRequest<T>(url:string, signal:AbortSignal, body?:object, method=body?'POST':'GET'):Promise<T>{
  const response=await fetch(url,{signal,method,headers:body?{'Content-Type':'application/json'}:undefined,body:body?JSON.stringify(body):undefined});
  if(!response.ok){const error=await response.json().catch(()=>null);throw new ReplayHttpError(response.status,typeof error?.detail==='string'?error.detail:Array.isArray(error?.detail)?error.detail.map((d:{loc?:unknown[];msg?:string})=>[d.loc?.join('.'),d.msg].filter(Boolean).join(': ')).join('; '):'HTTP '+response.status);}
  return response.json();
}
type Options = { exchanges: string[]; timeframes: string[] };
type Instrument = { symbol: string; base_currency: string; quote_currency: string; tick_size?: number | null };
type Candle = { open_time: string; close_time: string; open: number; high: number; low: number; close: number; volume: number };
const markets: Record<string, {value:string; label:string}[]> = {
  bybit: [{value:'linear',label:'USDT / USDC контракты'},{value:'spot',label:'Спот'},{value:'inverse',label:'Инверсные контракты'}],
  moex: [{value:'shares',label:'Акции / фонды TQBR'},{value:'futures',label:'Фьючерсы RFUD'}],
};
function decimals(value: number): number {
  const [mantissa, exponent = '0'] = String(value).toLowerCase().split('e');
  return Math.max(0, (mantissa.split('.')[1]?.length ?? 0) - Number(exponent));
}
function priceFormat(rows: Candle[], tick?: number | null) {
  let precision = 2;
  for (const row of rows) {
    for (const value of [row.open, row.high, row.low, row.close]) {
      if (Number.isFinite(value)) precision = Math.max(precision, decimals(value));
    }
  }
  const validTick = typeof tick === 'number' && Number.isFinite(tick) && tick > 0;
  if (validTick) precision = Math.max(precision, decimals(tick));
  precision = Math.min(12, precision);
  return {type:'price' as const, precision, minMove: validTick ? tick : 10 ** -precision};
}
type Zone = 'exchange' | 'utc' | 'msk' | 'local';
const frames = ['30s','1m','5m','15m','30m','1h','4h','1d','1w','1M'];
const replaySpeeds = [1,5,15,30,60,120,180,300,900,1800,3600];
const storageKey = 'backtestingTerm.settings.v1';
function readSettings(): Record<string, unknown> {
  try { return JSON.parse(localStorage.getItem(storageKey) || '{}') || {}; }
  catch { return {}; }
}
const saved = readSettings();
const savedExchange = saved.exchange === 'moex' ? 'moex' : 'bybit';
const savedMarket = savedExchange==='moex'?'shares':'linear';
const savedZone: Zone = ['exchange','utc','msk','local'].includes(String(saved.zone)) ? saved.zone as Zone : 'exchange';
function zoneOffset(zone: Zone, exchange: string) {
  return zone === 'local' ? null : zone === 'msk' || (zone === 'exchange' && exchange === 'moex') ? 180 : 0;
}
function dateValue(date: Date, zone: Zone, exchange: string) {
  if (!Number.isFinite(+date)) return '';
  const offset = zoneOffset(zone, exchange) ?? -date.getTimezoneOffset();
  return new Date(+date + offset * 60000).toISOString().slice(0,16);
}
function parseDate(value: string, zone: Zone, exchange: string) {
  const offset = zoneOffset(zone, exchange);
  return offset === null ? new Date(value) : new Date(+new Date(value + 'Z') - offset * 60000);
}
function timeDate(time: Time) {
  if (typeof time === 'number') return new Date(time * 1000);
  if (typeof time === 'string') return new Date(time + 'T00:00:00Z');
  return new Date(Date.UTC(time.year,time.month-1,time.day));
}
function formatTime(time: Time, zone: Zone, exchange: string, kind?: TickMarkType) {
  const timeZone = zoneOffset(zone,exchange) === null ? undefined : zoneOffset(zone,exchange) === 180 ? 'Europe/Moscow' : 'UTC';
  const date = timeDate(time);
  let options: Intl.DateTimeFormatOptions;
  switch(kind) {
    case TickMarkType.Year: options={year:'numeric'};break;
    case TickMarkType.Month: options={month:'short'};break;
    case TickMarkType.DayOfMonth: options={day:'numeric',month:'short'};break;
    case TickMarkType.Time: options={hour:'2-digit',minute:'2-digit',hourCycle:'h23'};break;
    case TickMarkType.TimeWithSeconds: options={hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'};break;
    default: options={year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'};
  }
  return new Intl.DateTimeFormat('ru-RU',{...options,timeZone}).format(date);
}
async function get<T>(url: string, signal: AbortSignal): Promise<T> {
  const response = await fetch(url, {signal});
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(typeof body?.detail === 'string' ? body.detail : 'HTTP ' + response.status);
  }
  return response.json();
}
const errorText = (error: unknown) => error instanceof Error ? error.message : String(error);

function App() {
  const host = useRef<HTMLDivElement>(null);
  const chart = useRef<IChartApi | null>(null);
  const prices = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const volumes = useRef<ISeriesApi<'Histogram'> | null>(null);
  const pending = useRef<AbortController | null>(null);
  const history = useRef<{from:number; cursor:number; end:number; span:number; exchange:string; market:string; symbol:string; timeframe:string; datasetId?:string; tick?:number|null} | null>(null);
  const earlier = useRef<()=>void>(()=>{});
  const replayId=useRef<string|null>(null);
  const replayPending=useRef<AbortController|null>(null);
  const polling=useRef(false);
  const replayRetryAt=useRef(0);
  const replayBase30s=useRef(false);
  const replayCursor=useRef<{revision:number;last:string}|null>(null);
  const [tradingActive,setTradingActive]=useState(false);
  const [replay,setReplay]=useState<ReplayState|null>(null);
  const [replayStrategyDialog,setReplayStrategyDialog]=useState(false);
  const [replayStrategyError,setReplayStrategyError]=useState('');
  const [journalRequest,setJournalRequest]=useState(0);
  const automatic=!!replay?.strategy_active;
  const hasTrading=tradingActive||automatic;
  const [replayBusy,setReplayBusy]=useState(false);
  const [replaySpeed,setReplaySpeed]=useState(60);
  const [skipGaps,setSkipGaps]=useState(false);
  const [replayDialog,setReplayDialog]=useState(false);
  const [replayDate,setReplayDate]=useState('');
  const [replayError,setReplayError]=useState('');
  const [picking,setPicking]=useState(false);
  const pickHandler=useRef<(time:Time)=>void>(()=>{});
  const pickingRef=useRef(false);
  const [followReplay,setFollowReplay]=useState(true);
  pickHandler.current=(time)=>{
    if(!pickingRef.current || typeof time!=='number' || !rowsByTime.current.has(time))return;
    pickingRef.current=false;setPicking(false);
    setReplayDate(dateValue(new Date(time*1000),zone,exchange));
    setReplayError('');setReplayDialog(true);
  };
  function cancelPick(){
    pickingRef.current=false;setPicking(false);
  }
  function beginPick(){
    setReplayDialog(false);pickingRef.current=true;setPicking(true);
    setStatus('Выберите свечу на графике — симуляция начнётся с её открытия.');
  }
  function openReplayDialog(){
    cancelPick();
    setReplayDate(replay?dateValue(new Date(replay.clock.current),zone,exchange):start);
    setReplayError('');setReplayDialog(true);
  }
  const replayTick=useRef<number|null|undefined>(null);
  const [hasEarlier,setHasEarlier] = useState(false);
  const [elapsed,setElapsed] = useState(0);
  const [coverage,setCoverage] = useState(0);
  const prefetch = useRef<{key:string; controller:AbortController; promise:Promise<Candle[]>} | null>(null);
  const autoPaused = useRef(false);
  const [options, setOptions] = useState<Options>();
  const [exchange, setExchange] = useState(savedExchange);
  const [market, setMarket] = useState(savedMarket);
  const [symbol, setSymbol] = useState(savedExchange === 'moex' ? 'SBER' : 'BTCUSDT');
  const [archiveDataset,setArchiveDataset]=useState<ArchiveDataset|null>(null);
  const supports30s=!archiveDataset&&exchange==='bybit'&&market==='linear'&&symbol.trim().toUpperCase().endsWith('USDT');
  const [timeframe, setTimeframe] = useState('1h');
  const [instruments, setInstruments] = useState<Instrument[]>([]);
  const [zone, setZone] = useState<Zone>(savedZone);
  const [start, setStart] = useState(() => dateValue(new Date(Date.now() - 86400000 * 30), savedZone, savedExchange));
  const [end, setEnd] = useState(() => dateValue(new Date(), savedZone, savedExchange));
  const [status, setStatus] = useState('Выберите инструмент и период');
  const [catalogStatus, setCatalogStatus] = useState('Подключение…');
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState('');
  const [count, setCount] = useState(0);
  const [indicatorVersion,bumpIndicatorVersion]=useState(0);
  const [fibRequest,setFibRequest]=useState(0);
  const [riskOpen,setRiskOpen]=useState(false);
  const [riskTab,setRiskTab]=useState<'standalone'|'integrated'>('standalone');
  const [riskDraft,setRiskDraft]=useState<{session:string;side:string;margin:string;leverage:number;stop_loss:string;take_profit:string;sl_mode:string;tp_mode:string}|null>(null);
  const [screenerOpen,setScreenerOpen]=useState(false);
  const [strategyOpen,setStrategyOpen]=useState(false);
  const [historyOpen,setHistoryOpen]=useState(false);
  const bottomRef=useRef<HTMLDivElement>(null);
  const [bottomOpen,setBottomOpen]=useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(saved.sidebarOpen !== false);
  const [sidebarWidth,setSidebarWidth]=useState(()=>Number.isFinite(Number(saved.sidebarWidth))&&Number(saved.sidebarWidth)>=230?Math.min(900,Number(saved.sidebarWidth)):230);
  const workspaceRef=useRef<HTMLDivElement>(null);
  const resizeDrag=useRef<{pointer:number;startX:number;startWidth:number}|null>(null);
  const [resizing,setResizing]=useState(false);
  function clampSidebar(value:number){
    const available=workspaceRef.current?.clientWidth??window.innerWidth;
    return Math.round(Math.max(230,Math.min(900,available-368,value)));
  }
  const [showVolume, setShowVolume] = useState(saved.showVolume !== false);
  const [showGrid, setShowGrid] = useState(saved.showGrid !== false);
  const [logScale, setLogScale] = useState(saved.logScale === true);
  const [hover, setHover] = useState<Candle | null>(null);
  const latest = useRef<Candle | null>(null);
  const rowsByTime = useRef(new Map<number,Candle>());
  const precision = useRef(2);
  const zoneLabel = zoneOffset(zone,exchange) === null ? 'Local' : zoneOffset(zone,exchange) === 180 ? 'MSK' : 'UTC';
  function changeZone(next: Zone, nextExchange = exchange) {
    setStart(dateValue(parseDate(start,zone,exchange),next,nextExchange));
    setEnd(dateValue(parseDate(end,zone,exchange),next,nextExchange));
    setZone(next);
  }
  useEffect(()=>{
    try {
      const from = parseDate(start,zone,exchange), to = parseDate(end,zone,exchange);
      localStorage.setItem(storageKey,JSON.stringify({exchange,market,symbol,timeframe,zone,sidebarOpen,sidebarWidth,showVolume,showGrid,logScale,startUtc:Number.isFinite(+from)?from.toISOString():null,endUtc:Number.isFinite(+to)?to.toISOString():null}));
    } catch { /* storage may be disabled */ }
  },[exchange,market,symbol,timeframe,zone,sidebarOpen,sidebarWidth,showVolume,showGrid,logScale,start,end]);

  useEffect(() => {
    const controller = new AbortController();
    get<Options>('/api/market/options', controller.signal).then(setOptions)
      .catch(error => { if (!controller.signal.aborted) setStatus(errorText(error)); });
    return () => controller.abort();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setInstruments([]);
    if(archiveDataset){setCatalogStatus('Offline · '+archiveDataset.id.slice(0,12));return;}
    setCatalogStatus('Загрузка инструментов…');
    get<Instrument[]>('/api/market/' + exchange + '/instruments?market=' + market, controller.signal)
      .then(data => { if (!controller.signal.aborted) {setInstruments(data);setCatalogStatus('Инструментов: ' + data.length);} })
      .catch(error => { if (!controller.signal.aborted) setCatalogStatus('Справочник: ' + errorText(error)); });
    return () => controller.abort();
  }, [exchange, market, archiveDataset]);
  useEffect(() => {
    if (!host.current) return;
    const instance = createChart(host.current, {
      autoSize: true,
      layout: {background:{type:ColorType.Solid,color:'#111827'},textColor:'#b9c4d5'},
      grid:{vertLines:{color:'#202b3d'},horzLines:{color:'#202b3d'}},
      crosshair:{mode:CrosshairMode.Normal},
      timeScale:{timeVisible:true,secondsVisible:false,borderColor:'#374151'},
      rightPriceScale:{borderColor:'#374151',scaleMargins:{top:0.08,bottom:0.25}},
    });
    chart.current = instance;
    prices.current = instance.addSeries(CandlestickSeries, {
      upColor:'#26a69a',downColor:'#ef5350',borderVisible:false,
      wickUpColor:'#26a69a',wickDownColor:'#ef5350',
    });
    volumes.current = instance.addSeries(HistogramSeries, {
      priceFormat:{type:'volume'},priceScaleId:'volume',lastValueVisible:false,priceLineVisible:false,
    });
    instance.priceScale('volume').applyOptions({scaleMargins:{top:0.82,bottom:0}});
    instance.subscribeClick(param=>{if((param.paneIndex??0)===0&&param.time!==undefined)pickHandler.current(param.time);});
    instance.subscribeCrosshairMove(param=>{
      setHover(typeof param.time === 'number' ? rowsByTime.current.get(param.time) ?? latest.current : latest.current);
    });
    instance.timeScale().subscribeVisibleLogicalRangeChange(range=>{
      if (range && range.from < 100 && rowsByTime.current.size > 0 && !autoPaused.current) earlier.current();
    });
    return () => {pending.current?.abort();prefetch.current?.controller.abort();replayPending.current?.abort();if(replayId.current)void fetch('/api/replay/'+replayId.current,{method:'DELETE',keepalive:true}).catch(()=>{});instance.remove();chart.current=null;prices.current=null;volumes.current=null;};
  }, []);

  useEffect(()=>{
    chart.current?.applyOptions({
      localization:{timeFormatter:(time:Time)=>formatTime(time,zone,exchange)},
      timeScale:{secondsVisible:timeframe==='30s',tickMarkFormatter:(time:Time,kind:TickMarkType)=>formatTime(time,zone,exchange,kind)},
      grid:{vertLines:{visible:showGrid},horzLines:{visible:showGrid}},
      rightPriceScale:{mode:logScale?PriceScaleMode.Logarithmic:PriceScaleMode.Normal,scaleMargins:{top:0.08,bottom:showVolume?0.25:0.08}},
    });
    volumes.current?.applyOptions({visible:showVolume});
  },[zone,exchange,showGrid,showVolume,logScale,timeframe]);

  useEffect(()=>{
    if (!busy) return;
    const began=performance.now();
    setElapsed(0);
    const timer=window.setInterval(()=>setElapsed(Math.floor((performance.now()-began)/1000)),250);
    return ()=>window.clearInterval(timer);
  },[busy]);

  function stopPrefetch() {
    prefetch.current?.controller.abort();
    prefetch.current=null;
  }
  function pageRange(session: NonNullable<typeof history.current>) {
    const finish=session.cursor;
    const offset=session.exchange==='moex'?10800000:0;
    const boundary=new Date(finish-session.span+offset);
    boundary.setUTCHours(0,0,0,0);
    if(session.timeframe==='1M') boundary.setUTCDate(1);
    else if(session.timeframe==='1w') boundary.setUTCDate(boundary.getUTCDate()-(boundary.getUTCDay()+6)%7);
    const begin=Math.max(session.from,+boundary-offset);
    const params=new URLSearchParams({market:session.market,symbol:session.symbol,timeframe:session.timeframe,start:new Date(begin).toISOString(),end:new Date(finish).toISOString()});
    if(session.datasetId)params.set('archive_dataset_id',session.datasetId);
    return {begin,url:'/api/market/'+session.exchange+'/candles?'+params};
  }
  function prepareNext(session: NonNullable<typeof history.current>) {
    stopPrefetch();
    if (history.current!==session || session.cursor<=session.from || autoPaused.current) return;
    const {url}=pageRange(session);
    const controller=new AbortController();
    const promise=get<Candle[]>(url,controller.signal);
    // Speculative failure must not become an unhandled rejection.
    void promise.catch(()=>{});
    prefetch.current={key:url,controller,promise};
  }
  function clearChart() {
    cancelPick();closeReplay();
    stopPrefetch();autoPaused.current=false;setCoverage(0);
    pending.current?.abort();
    pending.current = null;
    history.current = null;setHasEarlier(false);
    setBusy(false);setLoaded('');setCount(0);
    rowsByTime.current.clear();bumpIndicatorVersion(v=>v+1);latest.current=null;setHover(null);
    prices.current?.setData([]);volumes.current?.setData([]);
    setStatus('Параметры изменены. Загрузите историю.');
  }
  async function loadPage(initial = false) {
    const session = history.current;
    if (!session || pending.current || session.cursor <= session.from) return;
    const controller = new AbortController();
    pending.current = controller;
    autoPaused.current=false;
    const initialCursor=session.cursor;
    setBusy(true);setStatus(initial?'Загрузка первой порции…':'Подгрузка более ранних свечей…');
    try {
      // Bound empty-window scans so a long suspension does not monopolize the API.
      for (let attempt=0;attempt<4 && session.cursor>session.from;attempt++) {
        const {begin,url}=pageRange(session);
        let rows: Candle[];
        const prepared=prefetch.current;
        if(prepared?.key===url){
          const abort=()=>prepared.controller.abort();
          controller.signal.addEventListener('abort',abort,{once:true});
          try { rows=await prepared.promise; }
          catch(error) {
            if(controller.signal.aborted) throw error;
            rows=await get<Candle[]>(url,controller.signal);
          } finally {
            controller.signal.removeEventListener('abort',abort);
            if(prefetch.current===prepared) prefetch.current=null;
          }
        } else {
          stopPrefetch();
          rows=await get<Candle[]>(url,controller.signal);
        }
        if (controller.signal.aborted || history.current!==session) return;
        const oldRange=chart.current?.timeScale().getVisibleLogicalRange();
        const oldSize=rowsByTime.current.size;
        for (const row of rows) rowsByTime.current.set(Math.floor(Date.parse(row.open_time)/1000),row);
        const merged=[...rowsByTime.current.entries()].sort((a,b)=>a[0]-b[0]);
        const format=priceFormat(merged.map(x=>x[1]),session.tick);
        precision.current=format.precision;
        prices.current?.applyOptions({priceFormat:format});
        prices.current?.setData(merged.map(([time,row])=>({time:time as UTCTimestamp,open:row.open,high:row.high,low:row.low,close:row.close})));
        volumes.current?.setData(merged.map(([time,row])=>({time:time as UTCTimestamp,value:row.volume,color:row.close>=row.open?'#26a69a88':'#ef535088'})));
        latest.current=merged[merged.length-1]?.[1]??null;
        setHover(latest.current);setCount(merged.length);bumpIndicatorVersion(v=>v+1);
        session.cursor=begin;
        setCoverage(Math.min(100,Math.round((session.end-begin)/(session.end-session.from)*100)));
        setHasEarlier(begin>session.from);
        if (oldSize===0 && merged.length) chart.current?.timeScale().fitContent();
        else if (oldRange && merged.length>oldSize) {
          const delta=merged.length-oldSize;
          chart.current?.timeScale().setVisibleLogicalRange({from:oldRange.from+delta,to:oldRange.to+delta});
        }
        if (rows.length) break;
      }
      setLoaded(session.exchange.toUpperCase()+' · '+session.market+' · '+session.symbol+' · '+session.timeframe);
      if(session.cursor<initialCursor) prepareNext(session);
      setStatus(session.cursor<=session.from?'Достигнуто начало периода.':rowsByTime.current.size?'История загружена частично. Прокрутите влево для подгрузки.':'В проверенных интервалах нет свечей. Нажмите «Ранее».');
    } catch(error) {
      if (!controller.signal.aborted) setStatus('Ошибка загрузки: '+errorText(error)+' — можно повторить.');
    } finally {
      if(pending.current===controller){pending.current=null;setBusy(false);}
    }
  }
  earlier.current=()=>{void loadPage();};
  async function load(selectedTimeframe = timeframe, selection = {exchange,market,symbol,start,end}, dataset=archiveDataset) {
    const {exchange:targetExchange,market:targetMarket,symbol:targetSymbol,start:targetStart,end:targetEnd}=selection;
    const from=parseDate(targetStart,zone,targetExchange), to=parseDate(targetEnd,zone,targetExchange);
    if(!targetSymbol.trim() || !Number.isFinite(+from) || !Number.isFinite(+to) || from>=to){
      setStatus('Укажите инструмент и корректный период.');return;
    }
    if(dataset&&(targetExchange!==dataset.instrument.exchange||targetMarket!==dataset.instrument.market||targetSymbol.trim().toUpperCase()!==dataset.instrument.symbol||+from<Date.parse(dataset.start_day+'T00:00:00Z')||+to>Date.parse(dataset.end_day+'T00:00:00Z'))){
      setStatus('Offline: диапазон или инструмент вне выбранного набора.');return;
    }
    clearChart();
    const minutes:Record<string,number>={'30s':0.5,'1m':1,'5m':5,'15m':15,'30m':30,'1h':60,'4h':240,'1d':1440,'1w':10080,'1M':43200};
    const interval=minutes[selectedTimeframe]??15;
    // Use whole UTC days (MOEX midnight is UTC+3) to avoid splitting candles.
    // Weekly/monthly windows are handled by snapping page starts to calendar boundaries.
    const cursor=Math.min(+to,selectedTimeframe==='30s'?Math.floor(Date.now()/86400000)*86400000:Date.now());
    if(cursor<=+from){setStatus(selectedTimeframe==='30s'?'30s: доступны только завершённые UTC-дни с архивом сделок.':'Нет истории в будущем периоде.');return;}
    const span=Math.max(86400000,interval*60000*1000);
    history.current={from:+from,cursor,end:cursor,span,exchange:targetExchange,market:targetMarket,symbol:targetSymbol.trim().toUpperCase(),timeframe:selectedTimeframe,datasetId:dataset?.id,tick:targetExchange===exchange&&targetMarket===market?instruments.find(x=>x.symbol===targetSymbol.trim().toUpperCase())?.tick_size:undefined};
    setHasEarlier(true);
    chart.current?.priceScale('right').applyOptions({autoScale:true});
    await loadPage(true);
  }

  useEffect(()=>{
    void load('1h');
  },[]);

  function useArchiveDataset(dataset:ArchiveDataset){
    if(replayId.current&&!window.confirm('Завершить текущий Replay и открыть набор Offline?'))return;
    const {exchange:ex,market:mk,symbol:sy}=dataset.instrument;
    const from=dateValue(new Date(dataset.start_day+'T00:00:00Z'),zone,ex);
    const to=dateValue(new Date(dataset.end_day+'T00:00:00Z'),zone,ex);
    setArchiveDataset(dataset);setScreenerOpen(false);setHistoryOpen(false);setExchange(ex);setMarket(mk);setSymbol(sy);setTimeframe('1h');setStart(from);setEnd(to);
    void load('1h',{exchange:ex,market:mk,symbol:sy,start:from,end:to},dataset);
  }
  function exitOffline(){
    if(replayId.current&&!window.confirm('Завершить Offline Replay?'))return;
    setArchiveDataset(null);clearChart();setStatus('Режим Авто: загрузите историю.');
  }
  function switchExchange(next:string){
    if(next===exchange)return;
    const nextMarket=next==='moex'?'shares':'linear',nextSymbol=next==='moex'?'SBER':'BTCUSDT';
    const now=new Date(),from=dateValue(new Date(+now-30*86400000),zone,next),to=dateValue(now,zone,next);
    setExchange(next);setMarket(nextMarket);setSymbol(nextSymbol);setTimeframe('1h');setStart(from);setEnd(to);
    void load('1h',{exchange:next,market:nextMarket,symbol:nextSymbol,start:from,end:to});
  }

  function selectScreenerInstrument(next:string,nextMarket:string,nextSymbol:string){
    if(replayId.current&&!window.confirm('Завершить текущий Replay и открыть выбранный инструмент? Виртуальный счёт и сделки будут удалены.'))return;
    const now=new Date(),from=dateValue(new Date(+now-30*86400000),zone,next),to=dateValue(now,zone,next);
    setScreenerOpen(false);setExchange(next);setMarket(nextMarket);setSymbol(nextSymbol);setTimeframe('1h');setStart(from);setEnd(to);
    void load('1h',{exchange:next,market:nextMarket,symbol:nextSymbol,start:from,end:to});
  }

  function closeReplay(){
    replayPending.current?.abort();replayPending.current=null;
    const id=replayId.current;replayId.current=null;
    if(id)void fetch('/api/replay/'+id,{method:'DELETE'}).catch(()=>{});
    replayCursor.current=null;replayRetryAt.current=0;
    setTradingActive(false);setReplayStrategyDialog(false);setReplayStrategyError('');setJournalRequest(0);setBottomOpen(false);setRiskDraft(null);
    polling.current=false;setReplay(null);setReplayBusy(false);
  }
  function locateReplayEvent(time:number){
    const entries=[...rowsByTime.current.entries()].sort((a,b)=>a[0]-b[0]);
    const target=locateBar(entries,time);
    const api=chart.current;
    if(target===null||!api)return false;
    const index=entries.findIndex(([t])=>t===target);
    setFollowReplay(false);
    const from=entries[Math.max(0,index-28)][0] as UTCTimestamp;
    const to=entries[Math.min(entries.length-1,index+28)][0] as UTCTimestamp;
    if(to>from)api.timeScale().setVisibleRange({from,to});
    else api.timeScale().fitContent();
    return true;
  }
  function showReplay(state:ReplayState, reset=false, delta=false){
    const rows=state.bars.map(x=>x.candle);
    const oldSize=rowsByTime.current.size;
    if(delta&&replayCursor.current?.revision!==state.revision)throw Error('Несогласованная версия Replay');
    const patch=prepareReplayPatch(rowsByTime.current,rows,delta);
    const candlePoint=(row:Candle)=>({time:Math.floor(Date.parse(row.open_time)/1000) as UTCTimestamp,open:row.open,high:row.high,low:row.low,close:row.close});
    const volumePoint=(row:Candle)=>({time:Math.floor(Date.parse(row.open_time)/1000) as UTCTimestamp,value:row.volume,color:row.close>=row.open?'#26a69a88':'#ef535088'});
    const format=priceFormat(patch.changed,replayTick.current);
    const precisionChanged=format.precision>precision.current;
    if(!delta||precisionChanged){
      precision.current=format.precision;
      prices.current?.applyOptions({priceFormat:format});
    }
    const rebuild=()=>{
      const visible=[...patch.rows.values()];
      prices.current?.setData(visible.map(candlePoint));
      volumes.current?.setData(visible.map(volumePoint));
    };
    if(patch.rebuild)rebuild();
    else if(patch.changed.length){
      try{
        for(const row of patch.changed){
          prices.current?.update(candlePoint(row));
          volumes.current?.update(volumePoint(row));
        }
      }catch{
        // Recover a stale native chart series without restarting the account.
        rebuild();
      }
    }
    // Acknowledge the cursor only AFTER both native series have been updated.
    rowsByTime.current=patch.rows;
    if(rows.length){
      latest.current=rows[rows.length-1];
      replayCursor.current={revision:state.revision,last:latest.current.open_time};
    }else if(!delta){
      latest.current=null;replayCursor.current=null;
    }
    if(patch.changed.length||!delta){
      setHover(latest.current);setCount(patch.rows.size);bumpIndicatorVersion(v=>v+1);
    }
    setReplay({...state,bars:[]});
    setReplaySpeed(state.clock.speed);setSkipGaps(state.skip_gaps);setTimeframe(state.timeframe);
    if(reset || (!oldSize && rows.length)){
      chart.current?.priceScale('right').applyOptions({autoScale:true});
      chart.current?.timeScale().fitContent();
    }
    if(followReplay && rows.length && (patch.added||reset))chart.current?.timeScale().scrollToRealTime();
    const waiting=state.buffer_stalled?' · Ожидание загрузки истории':state.waiting_for_candle?' · Нет торговых свечей в текущем интервале':state.buffer_loading?' · Подгрузка истории…':'';
    const failure=state.buffer_error?' · Ошибка загрузки, повтор: '+state.buffer_error:'';
    setStatus('Replay · '+state.clock.state+' · базовых свечей: '+state.processed_minutes+' · буфер до '+formatTime(Math.floor(Date.parse(state.buffered_until)/1000) as UTCTimestamp,zone,exchange)+' · пропущено: '+Math.floor(state.skipped_seconds/60)+' мин.'+waiting+failure);
  }
  async function startReplay(){
    cancelPick();setFollowReplay(true);
    const from=parseDate(replayDate,zone,exchange);
    const to=archiveDataset?new Date(Math.min(+replayEnd(from,timeframe),Date.parse(archiveDataset.end_day+"T00:00:00Z"))):replayEnd(from,timeframe);
    if(!symbol.trim()||!Number.isFinite(+from)||!Number.isFinite(+to)||from>=to||+to>Date.now()){
      setReplayError('Выберите инструмент и дату в прошлом.');return;
    }
    if(archiveDataset&&+from<Date.parse(archiveDataset.start_day+'T00:00:00Z')){setReplayError('Начало вне набора Offline.');return;}
    setReplayDialog(false);
    clearChart();
    const controller=new AbortController();replayPending.current=controller;setReplayBusy(true);
    replayTick.current=instruments.find(x=>x.symbol===symbol.trim().toUpperCase())?.tick_size;
    setStatus('Подготовка базовых свечей и предыстории Replay…');
    try{
      const result=await replayRequest<{id:string;state:ReplayState}>('/api/replay',controller.signal,{exchange,market,symbol:symbol.trim().toUpperCase(),timeframe,start:from.toISOString(),end:to.toISOString(),speed:replaySpeed,skip_gaps:skipGaps,...(archiveDataset?{archive_dataset_id:archiveDataset.id}:{})});
      if(controller.signal.aborted){void fetch('/api/replay/'+result.id,{method:'DELETE'}).catch(()=>{});return;}
      replayBase30s.current=timeframe==='30s';replayId.current=result.id;setLoaded('Replay · '+symbol.toUpperCase());showReplay(result.state,true);
    }catch(error){if(!controller.signal.aborted)setStatus('Replay: '+errorText(error));}
    finally{if(replayPending.current===controller){replayPending.current=null;setReplayBusy(false);}}
  }
  async function replayCommand(body?:object){
    const id=replayId.current;
    if(!id||(!body&&performance.now()<replayRetryAt.current))return;
    if(replayPending.current){
      if(!body||!polling.current)return;
      replayPending.current.abort();
    }
    polling.current=!body;
    const controller=new AbortController();replayPending.current=controller;
    let timedOut=false,reconcile=false;
    const timeout=!body?window.setTimeout(()=>{timedOut=true;controller.abort();},12000):undefined;
    if(body){setReplayBusy(true);if('timeframe' in body)setStatus('Подготовка истории выбранного таймфрейма…');}
    try{
      const url='/api/replay/'+id;
      if(body){
        const state=await replayRequest<ReplayState>(url+'/command',controller.signal,body);
        if(!controller.signal.aborted&&replayId.current===id)showReplay(state,'timeframe' in body||'position' in body);
      }else{
        const cursor=replayCursor.current;
        const query=cursor?'?'+new URLSearchParams({revision:String(cursor.revision),last_open:cursor.last}):'';
        const result=await replayRequest<{state:ReplayState;reset:boolean}>(url+query,controller.signal);
        if(!controller.signal.aborted&&replayId.current===id)showReplay(result.state,false,!result.reset);
      }
      if(replayPending.current===controller&&!controller.signal.aborted)replayRetryAt.current=0;
    }catch(error){
      if(replayPending.current===controller&&replayId.current===id&&(!controller.signal.aborted||timedOut)){
        replayCursor.current=null; // recover by fetching a complete snapshot
        const expired=error instanceof ReplayHttpError&&error.status===404;
        if(expired){
          setStatus('Replay: сессия завершена или истекла.');
          setReplay(prev=>prev?{...prev,clock:{...prev.clock,state:'paused'}}:prev);
        }else{
          setStatus('Replay: '+(timedOut?'ожидание ответа сервера':errorText(error))+' · повторная синхронизация…');
          // Keep the server clock state on transient failures; a network or
          // chart error is not an explicit pause command.
          replayRetryAt.current=performance.now()+1000;
          reconcile=!!body;
        }
      }
    }finally{
      if(timeout!==undefined)clearTimeout(timeout);
      if(replayPending.current===controller){
        replayPending.current=null;polling.current=false;setReplayBusy(false);
        if(reconcile)window.setTimeout(()=>{if(replayId.current===id)void pollReplay.current();},1100);
      }
    }
  }
  // Use the same single-flight controller as playback commands. Never abort a
  // strategy attachment/reset to run a new chart or player command.
  async function changeReplayStrategy(body?:AttachRequest){
    const id=replayId.current;
    if(!id)throw Error('Сессия Replay завершена.');
    if(replayPending.current){
      if(!polling.current)throw Error('Дождитесь завершения операции.');
      replayPending.current.abort();
    }
    polling.current=false;
    const controller=new AbortController();replayPending.current=controller;
    setReplayBusy(true);setReplayStrategyError('');
    let reconcile=false;
    const timeout=window.setTimeout(()=>controller.abort(),body?120000:30000);
    try{
      const path='/api/replay/'+id;
      if(body){
        const result=await replayRequest<{state:ReplayState}>(path+'/strategy',controller.signal,body);
        if(!controller.signal.aborted&&replayId.current===id){
          showReplay(result.state);
          setReplayStrategyDialog(false);setRiskDraft(null);
        }
      }else{
        await replayRequest(path+'/trading/account',controller.signal,undefined,'DELETE');
        const result=await replayRequest<{state:ReplayState;reset:boolean}>(path,controller.signal);
        if(!controller.signal.aborted&&replayId.current===id){showReplay(result.state);setTradingActive(false);setJournalRequest(0);setBottomOpen(false);}
      }
      if(controller.signal.aborted&&replayId.current===id)throw Error('Не получен ответ сервера. Проверяем состояние Replay.');
      replayRetryAt.current=0;
    }catch(error){
      if(replayId.current===id){
        reconcile=true;replayCursor.current=null;replayRetryAt.current=0;
        setReplayStrategyError(controller.signal.aborted?'Не получен ответ сервера. Проверяем состояние Replay.':errorText(error));
      }
      throw error;
    }finally{
      clearTimeout(timeout);
      if(replayPending.current===controller){
        replayPending.current=null;polling.current=false;setReplayBusy(false);
        if(reconcile)window.setTimeout(()=>{if(replayId.current===id)void pollReplay.current();},200);
      }
    }
  }
  useEffect(()=>{
    // Recover a successful attachment if its original response was lost.
    if(automatic)setReplayStrategyDialog(false);
  },[automatic]);
  useEffect(()=>{
    if(!picking)return;
    const escape=(event:KeyboardEvent)=>{if(event.key==='Escape'){cancelPick();setStatus('Выбор свечи отменён.');}};
    window.addEventListener('keydown',escape);return ()=>window.removeEventListener('keydown',escape);
  },[picking]);
  const pollReplay=useRef(replayCommand);pollReplay.current=replayCommand;
  useEffect(()=>{
    if(replay?.clock.state!=='playing')return;
    const timer=window.setInterval(()=>void pollReplay.current(),500);
    return ()=>window.clearInterval(timer);
  },[replay?.clock.state]);
  function chooseFrame(frame:string){
    if(frame==='30s'&&(!supports30s||(replayId.current&&!replayBase30s.current)))return;
    if(replayId.current){void replayCommand({action:'timeframe',timeframe:frame});}
    else if(!replayPending.current){setTimeframe(frame);void load(frame);}
  }

  const strategySupported=supportedReplayStrategy(exchange,market,symbol);
  const strategyBlocked=replay?attachBlockReason(replay.clock,hasTrading,replayBusy):'Сначала запустите Replay.';
  const replayLimit=replayDialog?new Date(Math.min(+replayEnd(parseDate(replayDate,zone,exchange),timeframe),archiveDataset?Date.parse(archiveDataset.end_day+"T00:00:00Z"):Infinity)):new Date(NaN);
  return <main>
    <header><div><h1>ZergsTraidingView</h1><span className="subtitle">Исторический рынок / MVP</span></div><div className="header-actions"><span className="badge">{archiveDataset?"Offline · ":""}{replay?"Симулятор":"История"} · {zoneLabel}</span><button className={replay?"active":"secondary"} disabled={replayBusy} onClick={openReplayDialog}>⏪ Симулятор рынка</button><button className={strategyOpen?"active":"secondary"} aria-expanded={strategyOpen} onClick={()=>setStrategyOpen(true)}>Стратегии</button><button className={historyOpen?"active":"secondary"} aria-expanded={historyOpen} onClick={()=>{setStrategyOpen(false);setHistoryOpen(true);}}>Исторические данные</button>{archiveDataset&&<button className="secondary" onClick={exitOffline}>Выйти из Offline</button>}<button disabled={!!archiveDataset} className={screenerOpen?"active":"secondary"} aria-expanded={screenerOpen} onClick={()=>setScreenerOpen(x=>!x)}>Скринер</button><button className={riskOpen?"active":"secondary"} aria-expanded={riskOpen} onClick={()=>setRiskOpen(x=>!x)}>Калькулятор риска</button><button className="secondary" aria-expanded={sidebarOpen} aria-controls="settings-panel" onClick={()=>setSidebarOpen(x=>!x)}>Параметры</button></div></header>
    <div ref={workspaceRef} className={"workspace" + (sidebarOpen ? "" : " collapsed")+(resizing?" resizing":"")} style={{'--sidebar-width':sidebarWidth+'px'} as CSSProperties}>
    {sidebarOpen&&<div className="workspace-splitter" role="separator" aria-label="Ширина правой панели" aria-controls="settings-panel" aria-orientation="vertical" aria-valuemin={230} aria-valuemax={900} aria-valuenow={sidebarWidth} tabIndex={0} title="Перетащите для изменения ширины; двойной клик — сброс"
      onPointerDown={e=>{if(e.button!==0)return;e.preventDefault();e.currentTarget.setPointerCapture(e.pointerId);resizeDrag.current={pointer:e.pointerId,startX:e.clientX,startWidth:document.getElementById('settings-panel')?.getBoundingClientRect().width??sidebarWidth};setResizing(true);}}
      onPointerMove={e=>{const drag=resizeDrag.current;if(drag&&drag.pointer===e.pointerId)setSidebarWidth(clampSidebar(drag.startWidth+drag.startX-e.clientX));}}
      onPointerUp={()=>{resizeDrag.current=null;setResizing(false);}}
      onPointerCancel={()=>{resizeDrag.current=null;setResizing(false);}}
      onLostPointerCapture={()=>{resizeDrag.current=null;setResizing(false);}}
      onDoubleClick={()=>setSidebarWidth(230)}
      onKeyDown={e=>{if(e.key==='ArrowLeft'||e.key==='ArrowRight'||e.key==='Home'){e.preventDefault();setSidebarWidth(e.key==='Home'?230:clampSidebar(sidebarWidth+(e.key==='ArrowLeft'?20:-20)));}}}/>}
    <aside id="settings-panel" className="toolbar" hidden={!sidebarOpen}>
      <h2>Параметры</h2>
      <label>Биржа<select disabled={!!archiveDataset} value={exchange} onChange={e=>switchExchange(e.target.value)}>
        {(options?.exchanges ?? ['bybit','moex']).map(x=><option key={x} value={x}>{x.toUpperCase()}</option>)}
      </select></label>
      <label>Рынок<select disabled={!!archiveDataset} value={market} onChange={e=>{clearChart();setMarket(e.target.value);if(timeframe==='30s')setTimeframe('1m');setSymbol('');}}>
        {markets[exchange].map(x=><option key={x.value} value={x.value}>{x.label}</option>)}
      </select></label>
      <label>Инструмент<input disabled={!!archiveDataset} list="symbols" placeholder="Тикер" value={symbol} onChange={e=>{clearChart();setSymbol(e.target.value);if(timeframe==='30s'&&!e.target.value.trim().toUpperCase().endsWith('USDT'))setTimeframe('1m');}}/>
        <datalist id="symbols">{instruments.map(x=><option key={x.symbol} value={x.symbol}>{x.base_currency} {x.quote_currency}</option>)}</datalist>
      </label>
      <label>Таймфрейм<select disabled={replayBusy} value={timeframe} onChange={e=>chooseFrame(e.target.value)}>
        {(options?.timeframes ?? frames).map(x=><option key={x} disabled={x==='30s'&&(!supports30s||!!replay&&!replayBase30s.current)}>{x}</option>)}
      </select></label>
      <label>Часовой пояс<select value={zone} onChange={e=>changeZone(e.target.value as Zone)}>
        <option value="exchange">Биржа (Exchange)</option><option value="utc">UTC</option><option value="msk">Москва (UTC+3)</option><option value="local">Локальный</option>
      </select></label>
      <label>Начало ({zoneLabel})<DateTimeField value={start} onChange={value=>{clearChart();setStart(value);}}/></label>
      <label>Конец ({zoneLabel})<DateTimeField value={end} onChange={value=>{clearChart();setEnd(value);}}/></label>
      <button disabled={busy||replayBusy} onClick={()=>void load()}>{busy?'Загрузка…':'Загрузить историю'}</button>
      {busy && <button className="secondary" onClick={()=>{autoPaused.current=true;stopPrefetch();pending.current?.abort();pending.current=null;setBusy(false);setStatus('Загрузка отменена. Можно продолжить кнопкой «Ранее».');}}>Отмена</button>}
      <div className="catalog-status">{catalogStatus}</div>
      {(busy || count>0) && <div className="catalog-status">
        {busy && <div>Загрузка: {elapsed} сек.</div>}
        <div>Проверено по времени: {coverage}% · Свечей: {count}</div>
        <progress value={coverage} max={100} style={{width:'100%'}}/>
      </div>}
      <h2 className="settings-heading">График</h2>
      <label className="check"><input type="checkbox" checked={showVolume} onChange={e=>setShowVolume(e.target.checked)}/>Объёмы</label>
      <label className="check"><input type="checkbox" checked={showGrid} onChange={e=>setShowGrid(e.target.checked)}/>Сетка</label>
      <label className="check"><input type="checkbox" checked={logScale} onChange={e=>setLogScale(e.target.checked)}/>Логарифмическая шкала</label>
      <button className="secondary" onClick={()=>chart.current?.priceScale('right').applyOptions({autoScale:true})}>Автомасштаб цены</button>
      {replay&&replayId.current&&strategySupported&&<Trading journalRequest={journalRequest} rows={rowsByTime} chartVersion={indicatorVersion} onLocate={locateReplayEvent} formatEventTime={value=>formatTime(Math.floor(Date.parse(value)/1000) as UTCTimestamp,zone,exchange)} automatic={automatic} offline={!!archiveDataset} processed={replay.strategy_processed_bars??0} locked={replayBusy} riskDraft={!automatic&&riskDraft?.session===replayId.current?riskDraft:undefined} futures={exchange==='moex'&&market==='futures'} moex={exchange==='moex'} spot={market==='spot'} inverse={market==='inverse'} symbol={symbol.trim()} key={replayId.current} session={replayId.current} host={host} chart={chart} bottom={bottomRef} prices={prices} playing={replay.clock.state==='playing'} current={replay.clock.current} onActive={setTradingActive}/>}
    </aside>
    <section className="panel"><div className="chart-title"><strong>{loaded || 'График OHLCV'}</strong><span>Свечей: {count}</span><button className="secondary" onClick={()=>chart.current?.timeScale().fitContent()}>Весь загруженный участок</button>{hasEarlier && <button className="secondary" disabled={busy} onClick={()=>void loadPage()}>Ранее</button>}</div>
      <div className="frame-buttons">{frames.map(frame=><button key={frame} disabled={replayBusy||frame==='30s'&&(!supports30s||!!replay&&!replayBase30s.current)} title={frame==='30s'?'Архив сделок Bybit USDT Linear. Для Replay выберите 30s до запуска.':undefined} className={frame===timeframe?"active":"secondary"} onClick={()=>{if(frame!==timeframe)chooseFrame(frame);}}>{frame}</button>)}<Indicators host={host} chart={chart} prices={prices} rows={rowsByTime} version={indicatorVersion} scope={exchange+'|'+market+'|'+symbol+'|'+timeframe+'|'+(archiveDataset?.id??'auto')+'|'+(replay?replayId.current+'|'+replay.revision:'history')} exchange={exchange} market={market} symbol={symbol} timeframe={timeframe} datasetId={archiveDataset?.id} replay={!!replay} asOf={replay?.clock.current??new Date(history.current?.end??Date.now()).toISOString()} fib={()=>setFibRequest(v=>v+1)}/></div>
      <div className="ohlcv">{hover ? <><span>{formatTime(Math.floor(Date.parse(hover.open_time)/1000) as UTCTimestamp,zone,exchange)}</span>{(["open","high","low","close"] as const).map((key,i)=><span key={key}>{["O","H","L","C"][i]} <b>{hover[key].toFixed(precision.current)}</b></span>)}<span>V <b>{hover.volume.toLocaleString("ru-RU",{maximumFractionDigits:8})}</b></span></> : "OHLCV —"}</div>
      {picking&&<div className="pick-banner">Выберите свечу на графике <button className="secondary" onClick={()=>{cancelPick();setStatus("Выбор свечи отменён.");}}>Отмена</button></div>}
      <div className="drawing-workspace"><Drawings timeframe={timeframe} chart={chart} prices={prices} instrument={exchange+"|"+market+"|"+symbol.trim().toUpperCase()} mode={replay?"replay":"history"} picking={picking||replayBusy} count={count} rows={rowsByTime} fibRequest={fibRequest}/><div className={"chart"+(picking?" picking":"")} ref={host}/></div>
      {replay&&automatic&&<div className="replay-strategy-status">
        <b>Автоматический режим</b>
        <span className="replay-strategy-name">{replay.strategy_attachment?.name??'Стратегия'}{replay.strategy_attachment?' · v'+replay.strategy_attachment.revision+(replay.strategy_attachment.kind==='python'?' · Python SDK':' · Visual'):''}</span>
        {replay.strategy_attachment&&<span>TF сигнала: {replay.strategy_attachment.signal_timeframe} · прогрев: {replay.strategy_attachment.warmup_bars} свечей</span>}
        <span>Обработано: {replay.strategy_processed_bars??0}</span>
        <button className="secondary" onClick={()=>setBottomOpen(true)}>Сделки и статистика</button>
        <button className="secondary" onClick={()=>{setBottomOpen(true);setJournalRequest(v=>v+1);}}>Журнал стратегии</button>
        <button className="secondary" disabled={replayBusy} onClick={()=>{if(window.confirm('Отключить стратегию? Виртуальный счёт, позиции и история сделок будут удалены. Сначала экспортируйте статистику при необходимости.'))void changeReplayStrategy().catch(()=>{});}}>Отключить стратегию</button>
        {replay.strategy_error&&<span role="alert">Ошибка исполнения стратегии. Отключите её и начните Replay заново. {replay.strategy_error}</span>}
      </div>}
      {replay&&replayStrategyError&&<div className="replay-strategy-status" role="alert">{replayStrategyError}<button className="secondary" onClick={()=>{setReplayStrategyError('');void replayCommand();}}>Обновить состояние</button></div>}
      {(replay||replayBusy)&&<div className="replay-controls">
        {!replay ? <span>Подготовка Replay…</span> : <>
          <button className="secondary" disabled={replayBusy} onClick={openReplayDialog}>Выбрать дату</button>
          <button disabled={replayBusy||!!replay.strategy_error||replay.clock.state==='playing'} onClick={()=>void replayCommand({action:'play'})}>▶</button>
          <button disabled={replayBusy||replay.clock.state!=='playing'} onClick={()=>void replayCommand({action:'pause'})}>Ⅱ</button>
          <button disabled={replayBusy||hasTrading} title={hasTrading?"Сначала сбросьте торговый счёт":undefined} onClick={()=>void replayCommand({action:'stop'})}>■</button>
          <button disabled={replayBusy||!!replay.strategy_error||replay.clock.state==='playing'} onClick={()=>void replayCommand({action:'step_bar'})}>Шаг {replay.timeframe}</button>
          <select aria-label="Скорость Replay" value={replaySpeed} disabled={replayBusy} onChange={e=>void replayCommand({action:'speed',speed:Number(e.target.value)})}>{replaySpeeds.map(x=><option key={x} value={x}>{x}×</option>)}</select>
          <span>{formatTime(Math.floor(Date.parse(replay.clock.current)/1000) as UTCTimestamp,zone,exchange)}</span>
          <input aria-label="Перемотка в пределах загруженной истории" type="range" min={0} max={1000} value={Math.round(1000*(Date.parse(replay.clock.current)-Date.parse(replay.clock.start))/(Date.parse(replay.buffered_until)-Date.parse(replay.clock.start)))} disabled={replayBusy||hasTrading||replay.clock.state==='playing'} onChange={e=>void replayCommand({action:'seek',position:new Date(Date.parse(replay.clock.start)+Number(e.target.value)/1000*(Date.parse(replay.buffered_until)-Date.parse(replay.clock.start))).toISOString()})}/>
          <label className="replay-follow" title="Пропуск интервалов от 5 минут без свечей в загруженной истории"><input type="checkbox" checked={replay.skip_gaps} disabled={replayBusy} onChange={e=>void replayCommand({action:'skip_gaps',enabled:e.target.checked})}/>Пропускать паузы</label>
          <label className="replay-follow"><input type="checkbox" checked={followReplay} onChange={e=>{setFollowReplay(e.target.checked);if(e.target.checked){chart.current?.priceScale('right').applyOptions({autoScale:true});chart.current?.timeScale().scrollToRealTime();}}}/>Следить</label>
          {strategySupported&&!automatic&&<button className="secondary" disabled={!!strategyBlocked} title={strategyBlocked||'Подключить сохранённую визуальную или Python SDK стратегию'} onClick={()=>{setReplayStrategyError('');setReplayStrategyDialog(true);}}>Подключить стратегию</button>}
          <button className="secondary" title="Выйти из симулятора"  aria-label="Выйти из симулятора" onClick={()=>void load()}>✕</button>
        </>}
        {!replay&&replayBusy&&<button className="secondary" onClick={()=>{clearChart();setStatus('Подготовка Replay отменена.');}}>Отмена</button>}
      </div>}<div className="status" role="status">{status}</div></section>
    </div>
    <div className="paper-bottom" hidden={!hasTrading}>
      <div className="paper-bottom-heading"><strong>Торговая панель</strong><button className="secondary" onClick={()=>setBottomOpen(true)}>Открыть</button></div>
    </div>
    <div className="trade-modal" hidden={!hasTrading||!bottomOpen} onClick={()=>setBottomOpen(false)}>
      <section className="trade-modal-window" role="dialog" aria-modal="true" aria-label="Торговая панель" onClick={e=>e.stopPropagation()} onKeyDown={e=>{if(e.key==='Escape')setBottomOpen(false);}}>
        <div className="paper-bottom-heading"><strong>Торговая панель</strong><button className="secondary" onClick={()=>setBottomOpen(false)}>Закрыть ×</button></div>
        <div ref={bottomRef} className="paper-bottom-host"/>
      </section>
    </div>
    {historyOpen&&<Suspense fallback={<div className="status">Загрузка менеджера данных…</div>}><HistoricalDataManager exchange={exchange} market={market} symbol={symbol} onClose={()=>setHistoryOpen(false)} onUseDataset={useArchiveDataset}/></Suspense>}
    {strategyOpen&&<Suspense fallback={<div className="status">Загрузка конструктора стратегий…</div>}><StrategyWorkbench exchange={exchange} market={market} symbol={symbol} onClose={()=>setStrategyOpen(false)}/></Suspense>}
    {screenerOpen&&<Screener exchange={exchange} market={market} symbol={symbol} onClose={()=>setScreenerOpen(false)} onSelect={selectScreenerInstrument}/>}
    <div className="risk-overlay" hidden={!riskOpen} onClick={()=>setRiskOpen(false)}><section className="risk-window" role="dialog" aria-modal={riskOpen?true:undefined} aria-label="Калькулятор риска" onClick={e=>e.stopPropagation()}><div className="risk-heading"><strong>Калькулятор риска · CalcMarj</strong><button className="secondary" onClick={()=>setRiskOpen(false)}>✕</button></div><div className="paper-tabs"><button className={riskTab==='standalone'?'active':'secondary'} onClick={()=>setRiskTab('standalone')}>Автономный CalcMarj</button><button className={riskTab==='integrated'?'active':'secondary'} onClick={()=>setRiskTab('integrated')}>По счёту Replay</button></div><iframe hidden={riskTab!=='standalone'} title="CalcMarj" src="/risk/index.html" sandbox="allow-scripts"/>{riskTab==='integrated'&&riskOpen&&(replay&&replayId.current&&tradingActive&&!automatic?<RiskPreview exchange={exchange} market={market} key={replayId.current+'|'+replay.clock.current} session={replayId.current} symbol={symbol} paused={replay.clock.state==='paused'} onApply={order=>{setRiskDraft({...order,session:replayId.current!});setRiskOpen(false);}}/>:<p style={{padding:16}}>{automatic?'Стратегия управляет счётом. Ручная подготовка ордеров отключена.':'Создайте виртуальный торговый счёт в Replay.'}</p>)}</section></div>
    <footer>Исторические свечи · Replay по закрытым минутам</footer>
    {replayStrategyDialog&&replay&&replayId.current&&!automatic&&<ReplayStrategyDialog key={replayId.current} exchange={exchange} market={market} symbol={symbol} busy={replayBusy} blocked={strategyBlocked} onAttach={changeReplayStrategy} onClose={()=>setReplayStrategyDialog(false)} onOpenWorkbench={()=>{setReplayStrategyDialog(false);setStrategyOpen(true);}}/>}
    {replayDialog && <div className="replay-overlay" onClick={()=>setReplayDialog(false)}>
      <form className="replay-dialog" role="dialog" aria-modal="true" aria-label="Выбрать дату" onClick={e=>e.stopPropagation()} onSubmit={e=>{e.preventDefault();void startReplay();}} onKeyDown={e=>{if(e.key==='Escape')setReplayDialog(false);}}>
        <div className="replay-dialog-title"><strong>Выбрать дату</strong><button type="button" className="secondary" aria-label="Закрыть" onClick={()=>setReplayDialog(false)}>×</button></div>
        <label>Дата и время ({zoneLabel})<DateTimeField autoFocus required value={replayDate} max={dateValue(new Date(),zone,exchange)} onChange={value=>{setReplayDate(value);setReplayError('');}}/></label>
        <label>Скорость<select value={replaySpeed} onChange={e=>setReplaySpeed(Number(e.target.value))}>{replaySpeeds.map(x=><option key={x} value={x}>{x}×</option>)}</select></label>
        <label className="replay-follow"><input type="checkbox" checked={skipGaps} onChange={e=>setSkipGaps(e.target.checked)}/>Пропускать интервалы без свечей</label>
        {archiveDataset&&<span className="catalog-status">Offline · набор {archiveDataset.id.slice(0,12)} · {archiveDataset.start_day} — {archiveDataset.end_day} UTC</span>}<span className="catalog-status">До 2 лет (24 календарных месяцев) от выбранной даты, не позднее доступной истории. Свечи подгружаются по мере воспроизведения.</span>
        {Number.isFinite(+replayLimit)&&<span className="catalog-status">Конец Replay ({zoneLabel}): {dateValue(replayLimit,zone,exchange).replace('T',' ')}</span>}
        {replayError&&<span role="alert">{replayError}</span>}
        {!replay&&count>0&&<button type="button" className="secondary" onClick={beginPick}>Выбрать свечу на графике</button>}
        <div className="replay-dialog-actions"><button type="button" className="secondary" onClick={()=>setReplayDialog(false)}>Отмена</button><button type="submit">Выбрать</button></div>
      </form>
    </div>}
  </main>;
}
createRoot(document.getElementById('root')!).render(<App/>);
