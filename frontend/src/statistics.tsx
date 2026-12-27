import {useEffect,useState} from 'react';

type Value=string|number|null;
type Metrics=Record<string,Value>;
type Point={time:string;equity:Value;balance:Value;drawdown:Value;drawdown_pct:Value};
type Report={overall:Metrics;long:Metrics;short:Metrics;curve:Point[];sample_count:number;initial_balance:Value;final_equity:Value;return_pct:Value;max_drawdown:Value;max_drawdown_pct:Value;recovery_factor:Value;sharpe_ratio:Value;sortino_ratio:Value;daily_return_count:number;annual_periods:number};
const format=(v:Value|undefined,d=4)=>v==null?'—':Number(v).toLocaleString('ru-RU',{maximumFractionDigits:d});
const groups:[string,[string,string][]][]=[
  ['Доходность',[['net_profit','Чистая прибыль'],['gross_profit','Сумма прибыльных закрытий'],['gross_loss','Сумма убыточных закрытий'],['expectancy','Средний результат'],['profit_factor','Profit Factor'],['payoff_ratio','Payoff Ratio']]],
  ['Сделки',[['trade_count','Закрытий'],['wins','Прибыльных'],['losses','Убыточных'],['breakeven','Безубыточных'],['win_rate','Win Rate, %'],['average_win','Средняя прибыль'],['average_loss','Средний убыток'],['largest_win','Максимальная прибыль'],['largest_loss','Максимальный убыток'],['max_consecutive_wins','Серия выигрышей'],['max_consecutive_losses','Серия убытков'],['average_duration_seconds','Среднее удержание, сек.']]],
  ['Риски и расходы',[['average_mae','Средний MAE'],['average_mfe','Средний MFE'],['maximum_mae','Максимальный MAE'],['maximum_mfe','Максимальный MFE'],['excursion_count','Закрытий с MAE/MFE'],['commissions','Комиссии закрытых объёмов'],['funding','Funding закрытых объёмов']]]
];

function Curve({points,drawdown=false,currency}:{points:Point[];drawdown?:boolean;currency:string}){
  const [hover,setHover]=useState<number|null>(null);
  if(!points.length)return <p>Нет наблюдений.</p>;
  const w=900,h=190,left=90,right=18,top=15,bottom=28;
  const keys:('equity'|'balance'|'drawdown')[]=drawdown?['drawdown']:['equity','balance'];
  const values=points.flatMap(p=>keys.map(k=>Number(p[k]))).filter(Number.isFinite);
  const lo=drawdown?0:Math.min(...values),hi=Math.max(...values);
  const span=hi-lo||Math.max(Math.abs(hi)*.01,1);
  const first=Date.parse(points[0].time),last=Date.parse(points[points.length-1].time);
  const x=(p:Point)=>left+(Date.parse(p.time)-first)/(last-first||1)*(w-left-right);
  const y=(v:number)=>top+(drawdown?v-lo:hi-v)/span*(h-top-bottom);
  const colors=drawdown?['#ef5350']:['#26a69a','#90a4ae'];
  const index=hover===null?points.length-1:Math.min(hover,points.length-1);
  const selected=points[index];
  return <section className="stats-chart">
    <h3>{drawdown?'Просадка':'Капитал и баланс'} · {currency}</h3>
    <div className="stats-legend">{keys.map((k,i)=><span key={k} style={{color:colors[i]}}>{k==='equity'?'Equity':k==='balance'?'Balance':'Drawdown'}: {format(selected[k],8)}</span>)}<span>{new Date(selected.time).toISOString().slice(0,16).replace('T',' ')} UTC</span></div>
    <svg viewBox={`0 0 ${w} ${h}`} role="img" aria-label={drawdown?'График просадки':'График капитала и баланса'} onPointerLeave={()=>setHover(null)} onPointerMove={e=>{
      const rect=e.currentTarget.getBoundingClientRect();
      const xx=(e.clientX-rect.left)/rect.width*w;
      let a=0,b=points.length-1;
      while(a<b){const m=(a+b)>>1;if(x(points[m])<xx)a=m+1;else b=m;}
      setHover(a>0&&Math.abs(x(points[a-1])-xx)<Math.abs(x(points[a])-xx)?a-1:a);
    }}>
      {[0,.25,.5,.75,1].map(f=>{const v=drawdown?lo+span*f:hi-span*f,yy=top+f*(h-top-bottom);return <g key={f}><line x1={left} x2={w-right} y1={yy} y2={yy} stroke="#293548"/><text x={left-8} y={yy+4} textAnchor="end" fill="#9aa9bd" fontSize="11">{format(v,6)}</text></g>;})}
      {keys.map((k,i)=><g key={k}><polyline fill="none" stroke={colors[i]} strokeWidth="2" points={points.map(p=>`${x(p)},${y(Number(p[k]))}`).join(' ')}/><circle cx={x(selected)} cy={y(Number(selected[k]))} r="3" fill={colors[i]}/></g>)}
      <line x1={x(selected)} x2={x(selected)} y1={top} y2={h-bottom} stroke="#64748b" strokeDasharray="3 4"/>
      <text x={left} y={h-7} fill="#9aa9bd" fontSize="11">{points[0].time.slice(0,10)}</text><text x={w-right} y={h-7} textAnchor="end" fill="#9aa9bd" fontSize="11">{points[points.length-1].time.slice(0,10)}</text>
    </svg>
  </section>;
}

export function TradingStatistics({session,current,currency,spot}:{session:string;current:string;currency:string;spot:boolean}){
  const [data,setData]=useState<Report|null>(null),[error,setError]=useState(''),[loading,setLoading]=useState(false),[revision,setRevision]=useState(0);
  const [view,setView]=useState('overview');
  const [exporting,setExporting]=useState<string|null>(null);
  async function download(kind:string){
    setExporting(kind);setError('');
    try{
      const response=await fetch('/api/replay/'+session+'/trading/export/'+kind);
      if(!response.ok)throw Error('Экспорт: HTTP '+response.status);
      const url=URL.createObjectURL(await response.blob());
      const a=document.createElement('a');a.href=url;a.download=kind+'.csv';
      document.body.appendChild(a);a.click();a.remove();
      window.setTimeout(()=>URL.revokeObjectURL(url),1000);
    }catch(e){setError(String(e));}finally{setExporting(null);}
  }
  useEffect(()=>{
    const controller=new AbortController();
    setLoading(true);setError('');
    fetch('/api/replay/'+session+'/trading/statistics',{signal:controller.signal}).then(async r=>{
      if(!r.ok)throw Error('HTTP '+r.status);
      return await r.json() as Report;
    }).then(r=>{if(!controller.signal.aborted)setData(r);}).catch(e=>{if(!controller.signal.aborted)setError(String(e));}).finally(()=>{if(!controller.signal.aborted)setLoading(false);});
    return()=>controller.abort();
  },[session,revision]);
  return <section className="stats-panel">
    <div className="stats-toolbar"><strong>Результаты Replay · {currency}</strong><button className="secondary" disabled={loading} onClick={()=>setRevision(v=>v+1)}>Обновить</button><small>{loading?'Загрузка…':'Снимок статистики по запросу'}</small><small>Replay: {current}</small></div>
    <div className="paper-tabs">{[['overview','Обзор'],['metrics','Показатели'],['risk','Риски'],['export','Экспорт CSV']].map(([id,label])=><button key={id} className={view===id?'active':'secondary'} onClick={()=>setView(id)}>{label}</button>)}</div>
    {error&&<p role="alert">{error}</p>}
    {view==='export'&&<section className="stats-chart"><h3>Выгрузка полного отчёта</h3><p>Каждый файл содержит актуальный снимок Replay на момент запроса, включая инструмент, валюту и виртуальное время. История капитала выгружается без прореживания.</p><div className="stats-toolbar">{[['trades','Журнал сделок'],['equity','История капитала'],['statistics','Сводные показатели']].map(([kind,label])=><button key={kind} className="secondary" disabled={exporting!==null} onClick={()=>void download(kind)}>{exporting===kind?'Выгрузка…':label+' · CSV'}</button>)}</div><p className="stats-note">UTF-8 BOM, разделитель — запятая, десятичный знак — точка. В Excel при необходимости используйте импорт CSV.</p></section>}
    {data&&<>
      {view==='overview'&&<><div className="stats-kpis">{[['Чистая прибыль',data.overall.net_profit,currency],['Капитал',data.final_equity,currency],['Доходность',data.return_pct,'%'],['Max Drawdown',data.max_drawdown_pct,'%'],['Win Rate',data.overall.win_rate,'%'],['Profit Factor',data.overall.profit_factor,'']].map(([label,v,unit])=><article key={String(label)}><small>{label}</small><strong>{format(v)} {unit}</strong></article>)}</div><Curve points={data.curve} currency={currency}/><Curve points={data.curve} currency={currency} drawdown/></>}
      {view==='metrics'&&<div className="stats-table-wrap"><table className="stats-table"><thead><tr><th>Показатель</th><th>Все</th><th>{spot?'BUY':'LONG'}</th>{!spot&&<th>SHORT</th>}</tr></thead><tbody>{groups.map(([group,rows])=>rows.map(([key,label],i)=><tr key={key} className={i===0?'stats-group-start':''}><th>{i===0&&<small>{group} · </small>}{label}</th><td>{format(data.overall[key],8)}</td><td>{format(data.long[key],8)}</td>{!spot&&<td>{format(data.short[key],8)}</td>}</tr>))}</tbody></table></div>}
      {view==='risk'&&<><div className="stats-kpis">{[['Sharpe',data.sharpe_ratio],['Sortino',data.sortino_ratio],['Recovery Factor',data.recovery_factor],['Max Drawdown',data.max_drawdown],['Средний MAE',data.overall.average_mae],['Средний MFE',data.overall.average_mfe]].map(([label,v])=><article key={String(label)}><small>{label}</small><strong>{format(v,8)}</strong></article>)}</div><Curve points={data.curve} currency={currency} drawdown/><small>Дневных доходностей: {data.daily_return_count} · годовой множитель: {data.annual_periods} · Rf = 0.</small></>}
      <p className="stats-note">Закрытия включают частичные исполнения. Доходность учитывает открытые позиции; чистая прибыль — только закрытые объёмы. Просадка по базовым свечам, MAE/MFE — консервативная оценка. Точек истории: {data.sample_count}. «—» означает неопределённый показатель.</p>
    </>}
  </section>;
}
