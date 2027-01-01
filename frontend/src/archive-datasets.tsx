import {useEffect,useState} from 'react';
import {api,errorText} from './strategy-api';

export type ArchiveDataset={id:string;instrument:{exchange:string;market:string;symbol:string;base_timeframe:'1m'};start_day:string;end_day:string;block_days:number;closed_days:number;partial_days:number;row_count:number};
export function DatasetPicker({exchange,market,symbol,value,onChange}:{exchange:string;market:string;symbol:string;value:string;onChange:(id:string)=>void}){
  const [rows,setRows]=useState<ArchiveDataset[]>([]);
  const [error,setError]=useState('');
  useEffect(()=>{
    const c=new AbortController();
    api<ArchiveDataset[]>('/market/archive/datasets?limit=100','GET',undefined,c.signal)
      .then(result=>{if(!c.signal.aborted){setRows(result);setError('');}})
      .catch(e=>{if(!c.signal.aborted)setError(errorText(e));});
    return()=>c.abort();
  },[]);
  const choices=rows.filter(d=>d.instrument.exchange===exchange&&d.instrument.market===market&&d.instrument.symbol===symbol.trim().toUpperCase());
  return <div><label>Источник истории<select value={value} onChange={e=>onChange(e.target.value)}>
    <option value="">Авто: архив + биржа</option>
    {value&&!choices.some(d=>d.id===value)&&<option value={value}>Offline · {value.slice(0,12)}</option>}
    {choices.map(d=><option value={d.id} key={d.id}>Offline · {d.start_day} — {d.end_day} · {d.id.slice(0,8)}</option>)}
  </select></label>
  <label>Или ID набора (SHA-256)<input maxLength={64} value={value} onChange={e=>onChange(e.target.value.trim().toLowerCase())} placeholder="Пусто — автоматический режим"/></label>
  {value&&<small>Только выбранный набор. Прогрев и торговый период должны помещаться в его границы.</small>}
  {!value&&choices.length===0&&<small>Создайте набор в разделе «Исторические данные».</small>}
  {error&&<small>Наборы недоступны: {error}</small>}
  </div>;
}
