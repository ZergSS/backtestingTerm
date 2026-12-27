import {useEffect,useMemo,useState} from 'react';

type Metrics={atr:number|null;atr_pct:number|null;rsi:number|null;rvol:number|null;volatility:number|null;ichimoku:string|null;sparkline:number[];bars:number;as_of:string|null;error?:string};
type Row={atr?:number|null;atr_pct?:number|null;rsi?:number|null;rvol?:number|null;volatility?:number|null;ichimoku?:string|null;symbol:string;name:string;price:number|null;change:number|null;change_pct:number|null;volume:number|null;turnover:number|null;high:number|null;low:number|null;open_interest:number|null;funding_pct:number|null;currency:string|null;quote_time:string|null};
type Snapshot={exchange:string;market:string;period:string;received_at:string;rows:Row[]};
type Props={exchange:string;market:string;symbol:string;onClose:()=>void;onSelect:(exchange:string,market:string,symbol:string)=>void};
const markets:Record<string,{id:string;label:string}[]>={bybit:[{id:'linear',label:'Линейные контракты'},{id:'spot',label:'Спот'},{id:'inverse',label:'Инверсные контракты'}],moex:[{id:'shares',label:'Акции TQBR'},{id:'futures',label:'Фьючерсы RFUD'}]};
const columns:{key:keyof Row;label:string;compact?:boolean}[]=[
  {key:'price',label:'Посл. цена'},{key:'change',label:'Изм.'},{key:'change_pct',label:'Изм., %'},
  {key:'volume',label:'Объём',compact:true},{key:'turnover',label:'Оборот',compact:true},
  {key:'high',label:'Макс.'},{key:'low',label:'Мин.'},{key:'open_interest',label:'Откр. интерес',compact:true},{key:'funding_pct',label:'Funding, %'}, {key:'atr',label:'ATR 14'},{key:'atr_pct',label:'ATR, %'},{key:'rsi',label:'RSI 14'},{key:'rvol',label:'RVOL 20'},{key:'volatility',label:'Волат., %'},{key:'ichimoku',label:'Ишимоку'}
];
const favoriteKey='backtestingTerm.screener.favorites.v1';
function readFavorites():string[]{try{const v=JSON.parse(localStorage.getItem(favoriteKey)||'[]');return Array.isArray(v)?v.filter(x=>typeof x==='string'):[];}catch{return [];}}
function fmt(v:number|null,compact=false){if(v==null)return '—';return v.toLocaleString('ru-RU',compact?{notation:'compact',maximumFractionDigits:2}:{maximumFractionDigits:10});}
const columnKey='backtestingTerm.screener.columns.v2';
function readColumns():string[]{try{const v=JSON.parse(localStorage.getItem(columnKey)||'null');if(Array.isArray(v))return v.filter(x=>typeof x==='string');}catch{}return [...columns.map(c=>c.key),'sparkline'];}
function Sparkline({values}:{values:number[]}){
  if(values.length<2)return <span>—</span>;
  const lo=Math.min(...values),hi=Math.max(...values),range=hi-lo;
  const points=values.map((v,i)=>(2+i*96/(values.length-1))+','+(range?26-(v-lo)/range*24:14)).join(' ');
  return <svg viewBox="0 0 100 28" width="100" height="28" aria-label="Последние закрытые свечи"><polyline points={points} fill="none" stroke={values[values.length-1]>=values[0]?'#26a69a':'#ef5350'} strokeWidth="1.5"/></svg>;
}
export function Screener({exchange,market,symbol,onClose,onSelect}:Props){
  const [venue,setVenue]=useState(exchange);
  const [category,setCategory]=useState(markets[exchange].some(m=>m.id===market)?market:markets[exchange][0].id);
  const [snapshot,setSnapshot]=useState<Snapshot|null>(null);
  const [query,setQuery]=useState('');
  const [favorites,setFavorites]=useState(readFavorites);
  const [onlyFavorites,setOnlyFavorites]=useState(false);
  const [direction,setDirection]=useState('all');
  const [minTurnover,setMinTurnover]=useState('');
  const [quote,setQuote]=useState('all');
  const [sort,setSort]=useState<{key:keyof Row;desc:boolean}>({key:'turnover',desc:true});
  const [loading,setLoading]=useState(false);
  const [error,setError]=useState('');
  const [refresh,setRefresh]=useState(0);
  const [auto,setAuto]=useState(false);
  const [visibleColumns,setVisibleColumns]=useState(readColumns);
  const [columnMenu,setColumnMenu]=useState(false);
  const [frame,setFrame]=useState('1h');
  const [metrics,setMetrics]=useState<Record<string,Metrics>>({});
  const [scanBusy,setScanBusy]=useState(false);
  const [scanError,setScanError]=useState('');
  const [scanAt,setScanAt]=useState('');
  const [minAtr,setMinAtr]=useState('');
  const [minRvol,setMinRvol]=useState('');
  const [cloud,setCloud]=useState('all');
  const [scanJob,setScanJob]=useState<{venue:string;category:string;frame:string;symbols:string[];id:number}|null>(null);
  useEffect(()=>{try{localStorage.setItem(columnKey,JSON.stringify(visibleColumns));}catch{}},[visibleColumns]);
  useEffect(()=>{setMetrics({});setScanAt('');setScanError('');setScanBusy(false);setScanJob(null);},[venue,category,frame]);
  useEffect(()=>{
    if(!scanJob||scanJob.venue!==venue||scanJob.category!==category||scanJob.frame!==frame)return;
    const controller=new AbortController();
    setScanBusy(true);setScanError('');
    fetch('/api/market/'+venue+'/screener/technical?market='+encodeURIComponent(category),{method:'POST',signal:controller.signal,headers:{'Content-Type':'application/json'},body:JSON.stringify({symbols:scanJob.symbols,timeframe:frame})})
      .then(async r=>{const data=await r.json();if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:'HTTP '+r.status);return data as {rows:Record<string,Metrics>;as_of:string};})
      .then(data=>{if(!controller.signal.aborted){setMetrics(data.rows);setScanAt(data.as_of);}})
      .catch(e=>{if(!controller.signal.aborted)setScanError(String(e));})
      .finally(()=>{if(!controller.signal.aborted)setScanBusy(false);});
    return()=>controller.abort();
  },[scanJob,venue,category,frame]);
  useEffect(()=>{
    const controller=new AbortController();
    setLoading(true);setError('');
    fetch('/api/market/'+venue+'/screener?market='+encodeURIComponent(category),{signal:controller.signal})
      .then(async r=>{const data=await r.json();if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:'HTTP '+r.status);return data as Snapshot;})
      .then(data=>{if(!controller.signal.aborted)setSnapshot(data);})
      .catch(e=>{if(!controller.signal.aborted)setError(String(e));})
      .finally(()=>{if(!controller.signal.aborted)setLoading(false);});
    return()=>controller.abort();
  },[venue,category,refresh]);
  useEffect(()=>{if(!auto)return;const id=window.setInterval(()=>{if(!loading)setRefresh(x=>x+1);},15000);return()=>window.clearInterval(id);},[auto,loading]);
  useEffect(()=>{try{localStorage.setItem(favoriteKey,JSON.stringify(favorites));}catch{}},[favorites]);
  useEffect(()=>{const close=(e:KeyboardEvent)=>{if(e.key==='Escape')onClose();};window.addEventListener('keydown',close);return()=>window.removeEventListener('keydown',close);},[onClose]);
  const active=snapshot?.exchange===venue&&snapshot.market===category?snapshot:null;
  const rows=useMemo(()=>{
    const term=query.trim().toUpperCase(),minimum=Number(minTurnover);
    return (active?.rows??[]).map(r=>({...r,...metrics[r.symbol]})).filter(r=>{
      if(term&&!((r.symbol+' '+r.name).toUpperCase().includes(term)))return false;
      if(onlyFavorites&&!favorites.includes(venue+'|'+category+'|'+r.symbol))return false;
      if(direction==='up'&&!(r.change_pct!==null&&r.change_pct>0))return false;
      if(direction==='down'&&!(r.change_pct!==null&&r.change_pct<0))return false;
      if(minTurnover&&(!Number.isFinite(minimum)||r.turnover===null||r.turnover<minimum))return false;
      if(quote!=='all'&&!r.symbol.endsWith(quote))return false;
      if(minAtr&&!(r.atr_pct!=null&&r.atr_pct>=Number(minAtr)))return false;
      if(minRvol&&!(r.rvol!=null&&r.rvol>=Number(minRvol)))return false;
      if(cloud!=='all'&&r.ichimoku!==cloud)return false;
      return true;
    }).sort((a,b)=>{
      const x=a[sort.key],y=b[sort.key];
      if(x==null)return y==null?0:1;if(y==null)return -1;
      const absolute=['change','change_pct','volume','turnover'].includes(sort.key);
      const result=typeof x==='number'&&typeof y==='number'?(absolute?Math.abs(x)-Math.abs(y):x-y):String(x).localeCompare(String(y));
      return (sort.desc?-result:result)||a.symbol.localeCompare(b.symbol);
    });
  },[active,query,onlyFavorites,favorites,venue,category,direction,minTurnover,quote,sort,metrics,minAtr,minRvol,cloud]);
  function toggleSort(key:keyof Row){setSort(s=>({key,desc:s.key===key?!s.desc:key!=='symbol'&&key!=='name'}));}
  function arrow(key:keyof Row){return sort.key===key?(['change','change_pct','volume','turnover'].includes(key)?' |x|':'')+(sort.desc?' ↓':' ↑'):'';}
  const shown=columns.filter(c=>visibleColumns.includes(c.key)).filter(c=>c.key!=='funding_pct'||venue==='bybit'&&category!=='spot').filter(c=>c.key!=='open_interest'||category==='linear'||category==='inverse'||category==='futures');
  return <div className="screen-overlay" onClick={onClose}><section className="screen-window" role="dialog" aria-modal="true" aria-label="Скринер инструментов" onClick={e=>e.stopPropagation()}>
    <div className="screen-heading"><div><strong>Скринер инструментов</strong><small>Текущий биржевой срез · не исторический Replay</small></div><button className="secondary" onClick={onClose}>✕</button></div>
    <div className="screen-filters">
      {['bybit','moex'].map(x=><button key={x} className={venue===x?'active':'secondary'} onClick={()=>{setVenue(x);setCategory(markets[x][0].id);setQuote('all');setSort({key:'turnover',desc:true});}}>{x==='moex'?'MOEX':'Bybit'}</button>)}
      <select aria-label="Рынок" value={category} onChange={e=>{setCategory(e.target.value);setQuote('all');}}>{markets[venue].map(m=><option key={m.id} value={m.id}>{m.label}</option>)}</select>
      <input autoFocus aria-label="Поиск тикера" placeholder="Тикер или название" value={query} onChange={e=>setQuery(e.target.value)}/>
      <select aria-label="Изменение цены" value={direction} onChange={e=>setDirection(e.target.value)}><option value="all">Все изменения</option><option value="up">Растущие</option><option value="down">Падающие</option></select>
      {venue==='bybit'&&<select aria-label="Валюта котировки" value={quote} onChange={e=>setQuote(e.target.value)}><option value="all">Все валюты</option><option>USDT</option><option>USDC</option><option>USD</option></select>}
      <input type="number" min="0" step="any" aria-label="Минимальный оборот" placeholder="Мин. оборот" value={minTurnover} onChange={e=>setMinTurnover(e.target.value)}/>
      <button className={onlyFavorites?'active':'secondary'} onClick={()=>setOnlyFavorites(x=>!x)}>★ Избранное</button>
      <button className="secondary" disabled={loading} onClick={()=>setRefresh(x=>x+1)}>Обновить</button>
      <label className="screen-auto"><input type="checkbox" checked={auto} onChange={e=>setAuto(e.target.checked)}/>15 сек.</label>
    </div>
    <div className="screen-filters screen-technical">
      <select aria-label="Таймфрейм анализа" value={frame} onChange={e=>setFrame(e.target.value)}>{['5m','15m','1h','4h','1d'].map(f=><option key={f}>{f}</option>)}</select>
      <button disabled={scanBusy||!rows.length} onClick={()=>setScanJob({venue,category,frame,symbols:rows.slice(0,30).map(r=>r.symbol),id:Date.now()})}>{scanBusy?'Расчёт…':'Рассчитать первые 30'}</button>
      {scanBusy&&<button className="secondary" onClick={()=>{setScanJob(null);setScanBusy(false);}}>Отмена</button>}
      <input type="number" min="0" step="any" placeholder="Мин. ATR %" aria-label="Мин. ATR %" value={minAtr} onChange={e=>setMinAtr(e.target.value)}/>
      <input type="number" min="0" step="any" placeholder="Мин. RVOL" aria-label="Мин. RVOL" value={minRvol} onChange={e=>setMinRvol(e.target.value)}/>
      <select aria-label="Облако Ишимоку" value={cloud} onChange={e=>setCloud(e.target.value)}><option value="all">Ишимоку: все</option><option value="above">Выше облака</option><option value="inside">В облаке</option><option value="below">Ниже облака</option></select>
      <button className="secondary" onClick={()=>{setMinAtr('');setMinRvol('');setCloud('all');}}>Сброс тех. фильтров</button>
      <button className="secondary" onClick={()=>setColumnMenu(x=>!x)}>⚙ Столбцы</button>
    </div>
    {columnMenu&&<div className="screen-columns">{[...columns,{key:'sparkline',label:'Мини-график'}].map(c=><label key={c.key}><input type="checkbox" checked={visibleColumns.includes(c.key)} onChange={()=>setVisibleColumns(old=>old.includes(c.key)?old.filter(x=>x!==c.key):[...old,c.key])}/>{c.label}</label>)}</div>}
    <div className="screen-status">Аналитика: {frame} · {Object.values(metrics).filter(m=>!m.error).length} рассчитано, {Object.values(metrics).filter(m=>m.error).length} ошибок · {scanAt?new Date(scanAt).toLocaleString('ru-RU'):'не рассчитана'} · RVOL — последняя свеча / средний объём предыдущих 20 · волатильность — σ лог-доходностей за 20 свечей, без годового пересчёта. {scanError}</div>
    <div className="screen-status">{loading?'Загрузка…':error?error:active?'Инструментов: '+rows.length+' / '+active.rows.length+' · Получено: '+new Date(active.received_at).toLocaleTimeString('ru-RU'):'Нет данных'}{error&&active?' · Показан предыдущий срез':''} · {venue==='moex'?'Торговая сессия; возможна задержка ISS':'24 часа; оборот в единицах котировки/контракта'}</div>
    <div className="screen-table-wrap"><table className="screen-table"><thead><tr><th>★</th><th><button onClick={()=>toggleSort('symbol')}>Инструмент{arrow('symbol')}</button></th>{visibleColumns.includes('sparkline')&&<th>График {frame}</th>}{shown.map(c=><th key={c.key}><button onClick={()=>toggleSort(c.key)}>{c.label}{arrow(c.key)}</button></th>)}</tr></thead><tbody>
      {rows.map(r=>{const id=venue+'|'+category+'|'+r.symbol,star=favorites.includes(id),selected=venue===exchange&&category===market&&r.symbol===symbol;return <tr key={id} className={selected?'screen-selected':''} onDoubleClick={()=>onSelect(venue,category,r.symbol)}><td><button className={'screen-star'+(star?' marked':'')} aria-label={star?'Убрать из избранного':'В избранное'} onClick={()=>setFavorites(old=>star?old.filter(x=>x!==id):[...old,id])}>{star?'★':'☆'}</button></td><td><button className="screen-symbol" onClick={()=>onSelect(venue,category,r.symbol)}><strong>{r.symbol}</strong>{r.name!==r.symbol&&<small>{r.name}</small>}</button></td>{visibleColumns.includes('sparkline')&&<td title={metrics[r.symbol]?.error||''}><Sparkline values={metrics[r.symbol]?.sparkline??[]}/></td>}{shown.map(c=>{const raw=r[c.key];const value=typeof raw==='number'?raw:null;return <td key={c.key} className={(c.key==='change'||c.key==='change_pct'||c.key==='funding_pct')&&value!==null?(value>0?'screen-up':value<0?'screen-down':''):''}>{c.key==='ichimoku'?(raw==='above'?'Выше':raw==='below'?'Ниже':raw==='inside'?'В облаке':'—'):fmt(value,!!c.compact)}{value!==null&&['change_pct','funding_pct','atr_pct','volatility'].includes(c.key)?'%':''}</td>;})}</tr>;})}
    </tbody></table>{!rows.length&&!loading&&<p className="screen-empty">Нет инструментов по выбранным условиям.</p>}</div>
    <div className="screen-footer">Нажмите тикер — откроется график 1h за последние 30 дней. Выбор нового инструмента завершает текущий Replay.</div>
  </section></div>;
}
