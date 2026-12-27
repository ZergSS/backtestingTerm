import { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import {
  createChart, ColorType, CandlestickSeries, HistogramSeries, CrosshairMode,
  type IChartApi, type ISeriesApi, type UTCTimestamp,
} from 'lightweight-charts';
import './style.css';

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
const dateValue = (date: Date) => date.toISOString().slice(0,16);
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
  const [options, setOptions] = useState<Options>();
  const [exchange, setExchange] = useState('bybit');
  const [market, setMarket] = useState('linear');
  const [symbol, setSymbol] = useState('BTCUSDT');
  const [timeframe, setTimeframe] = useState('15m');
  const [instruments, setInstruments] = useState<Instrument[]>([]);
  const [start, setStart] = useState(() => dateValue(new Date(Date.now() - 86400000 * 2)));
  const [end, setEnd] = useState(() => dateValue(new Date()));
  const [status, setStatus] = useState('Выберите инструмент и период');
  const [catalogStatus, setCatalogStatus] = useState('Подключение…');
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState('');
  const [count, setCount] = useState(0);
  const [sidebarOpen, setSidebarOpen] = useState(true);

  useEffect(() => {
    const controller = new AbortController();
    get<Options>('/api/market/options', controller.signal).then(setOptions)
      .catch(error => { if (!controller.signal.aborted) setStatus(errorText(error)); });
    return () => controller.abort();
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    setInstruments([]);
    setCatalogStatus('Загрузка инструментов…');
    get<Instrument[]>('/api/market/' + exchange + '/instruments?market=' + market, controller.signal)
      .then(data => { if (!controller.signal.aborted) {setInstruments(data);setCatalogStatus('Инструментов: ' + data.length);} })
      .catch(error => { if (!controller.signal.aborted) setCatalogStatus('Справочник: ' + errorText(error)); });
    return () => controller.abort();
  }, [exchange, market]);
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
    return () => {pending.current?.abort();instance.remove();chart.current=null;prices.current=null;volumes.current=null;};
  }, []);

  function clearChart() {
    pending.current?.abort();
    pending.current = null;
    setBusy(false);setLoaded('');setCount(0);
    prices.current?.setData([]);volumes.current?.setData([]);
    setStatus('Параметры изменены. Загрузите историю.');
  }
  async function load(selectedTimeframe = timeframe) {
    const from = new Date(start + 'Z');
    const to = new Date(end + 'Z');
    if (!symbol.trim() || !Number.isFinite(+from) || !Number.isFinite(+to) || from >= to) {
      setStatus('Укажите инструмент и корректный период UTC.');return;
    }
    clearChart();
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);setStatus('Загрузка исторических данных…');
    const params = new URLSearchParams({market,symbol:symbol.trim().toUpperCase(),timeframe:selectedTimeframe,start:from.toISOString(),end:to.toISOString()});
    try {
      const rows = await get<Candle[]>('/api/market/' + exchange + '/candles?' + params, controller.signal);
      if (controller.signal.aborted) return;
      const data = rows.map(row => ({time: Math.floor(Date.parse(row.open_time)/1000) as UTCTimestamp,open:row.open,high:row.high,low:row.low,close:row.close}));
      const instrument = instruments.find(x => x.symbol === symbol.trim().toUpperCase());
      prices.current?.applyOptions({priceFormat:priceFormat(rows, instrument?.tick_size)});
      prices.current?.setData(data);
      volumes.current?.setData(rows.map((row,i)=>({time:data[i].time,value:row.volume,color:row.close>=row.open?'#26a69a88':'#ef535088'})));
      chart.current?.timeScale().fitContent();
      setCount(rows.length);
      setLoaded(exchange.toUpperCase()+' · '+market+' · '+symbol.trim().toUpperCase()+' · '+selectedTimeframe);
      setStatus(rows.length ? 'История загружена' : 'За выбранный период данных нет.');
    } catch (error) {
      if (!controller.signal.aborted) setStatus('Ошибка загрузки: '+errorText(error));
    } finally {
      if (pending.current === controller) {setBusy(false);pending.current=null;}
    }
  }

  return <main>
    <header><div><h1>backtestingTerm</h1><span className="subtitle">Исторический рынок / MVP</span></div><div className="header-actions"><span className="badge">История · UTC</span><button className="secondary" aria-expanded={sidebarOpen} aria-controls="settings-panel" onClick={()=>setSidebarOpen(x=>!x)}>{sidebarOpen ? "Скрыть настройки" : "Настройки"}</button></div></header>
    <div className={"workspace" + (sidebarOpen ? "" : " collapsed")}>
    <aside id="settings-panel" className="toolbar" hidden={!sidebarOpen}>
      <h2>Параметры</h2>
      <label>Биржа<select value={exchange} onChange={e=>{clearChart();const x=e.target.value;setExchange(x);setMarket(markets[x][0].value);setSymbol(x==='bybit'?'BTCUSDT':'SBER');}}>
        {(options?.exchanges ?? ['bybit','moex']).map(x=><option key={x} value={x}>{x.toUpperCase()}</option>)}
      </select></label>
      <label>Рынок<select value={market} onChange={e=>{clearChart();setMarket(e.target.value);setSymbol('');}}>
        {markets[exchange].map(x=><option key={x.value} value={x.value}>{x.label}</option>)}
      </select></label>
      <label>Инструмент<input list="symbols" placeholder="Тикер" value={symbol} onChange={e=>{clearChart();setSymbol(e.target.value);}}/>
        <datalist id="symbols">{instruments.map(x=><option key={x.symbol} value={x.symbol}>{x.base_currency} {x.quote_currency}</option>)}</datalist>
      </label>
      <label>Таймфрейм<select value={timeframe} onChange={e=>{const next = e.target.value;setTimeframe(next);void load(next);}}>
        {(options?.timeframes ?? ['1m','5m','15m','30m','1h','4h','1d','1w','1M']).map(x=><option key={x}>{x}</option>)}
      </select></label>
      <label>Начало (UTC)<input type="datetime-local" value={start} onChange={e=>{clearChart();setStart(e.target.value);}}/></label>
      <label>Конец (UTC)<input type="datetime-local" value={end} onChange={e=>{clearChart();setEnd(e.target.value);}}/></label>
      <button disabled={busy} onClick={()=>void load()}>{busy?'Загрузка…':'Загрузить историю'}</button>
      {busy && <button className="secondary" onClick={()=>{clearChart();setStatus('Загрузка отменена в интерфейсе.');}}>Отмена</button>}
      <div className="catalog-status">{catalogStatus}</div>
    </aside>
    <section className="panel"><div className="chart-title"><strong>{loaded || 'График OHLCV'}</strong><span>Свечей: {count}</span><button className="secondary" onClick={()=>chart.current?.timeScale().fitContent()}>Весь период</button></div>
      <div className="chart" ref={host}/><div className="status" role="status">{status}</div></section>
    </div>
    <footer>Исторические закрытые свечи · Объём торгов · Replay Player ещё не подключён</footer>
  </main>;
}
createRoot(document.getElementById('root')!).render(<App/>);
