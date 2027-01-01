import {historyDeadline} from './replay-period.ts';
export type Instrument={exchange:string;market:string;symbol:string;base_timeframe:'1m'};
export type Period={instrument:Instrument;start_day:string;end_day:string};
export const markets=(exchange:string)=>exchange==='moex'?['shares','futures']:['linear','spot','inverse'];
export const utcDay=(date=new Date())=>date.toISOString().slice(0,10);
export function validDay(value:string){const d=new Date(value+'T00:00:00Z');return /^\d{4}-\d{2}-\d{2}$/.test(value)&&Number.isFinite(+d)&&utcDay(d)===value;}
export function periodError(p:Period,today=utcDay()){
  const {exchange,market,symbol}=p.instrument;
  if(!['moex','bybit'].includes(exchange)||!markets(exchange).includes(market)||!symbol.trim()||symbol.length>128)return 'Проверьте биржу, рынок и тикер.';
  const suffix=market==='inverse'?'USD':'USDT';
  if(exchange==='bybit'&&(!symbol.toUpperCase().endsWith(suffix)||symbol.toUpperCase()===suffix))return 'Тикер Bybit должен иметь окончание '+suffix+'.';
  if(!validDay(p.start_day)||!validDay(p.end_day)||p.start_day>=p.end_day||p.end_day>today)return 'Укажите завершённые UTC-дни: начало раньше конца, конец не позднее сегодня.';
  if(p.end_day>utcDay(historyDeadline(new Date(p.start_day+'T00:00:00Z'))))return 'Не более 24 календарных месяцев.';
  return '';
}
export function parseSessions(text:string){
  const minute=(str:string,allowEnd:boolean)=>{
    if(allowEnd&&str==='24:00')return 1440;
    if(!/^([01]\d|2[0-3]):[0-5]\d$/.test(str))throw Error('Время должно быть в формате ЧЧ:ММ (UTC).');
    const [h,m]=str.split(':').map(Number);return h*60+m;
  };
  let previous=0;
  return text.split('\n').map(s=>s.trim()).filter(Boolean).map(line=>{
    const parts=line.split(/[-–—]/).map(s=>s.trim());
    if(parts.length!==2)throw Error('Одна сессия на строку: 07:00–15:50.');
    const start=minute(parts[0],false),end=minute(parts[1],true);
    if(start<previous||start>=end)throw Error('Сессии должны идти по порядку, без пересечений.');
    previous=end;return {start,end};
  });
}
