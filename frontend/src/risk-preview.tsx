import {useEffect,useState} from 'react';

type Result={margin:string;actual_margin:string;quantity:string;nominal:string;entry:string;entry_fee:string;stop_loss:string;take_profit:string;liquidation_price:string|null;breakeven_price:string;loss:string;profit:string;risk_pct:string;reward_risk:string;required:string;available:string;equity:string;order:{side:string;margin:string;leverage:number;stop_loss:string;take_profit:string;sl_mode:string;tp_mode:string}};
const fmt=(v:unknown)=>v==null?'—':Number(v).toLocaleString('ru-RU',{maximumFractionDigits:10});

export function RiskPreview({session,symbol,market,exchange,paused,onApply}:{session:string;symbol:string;market:string;exchange:string;paused:boolean;onApply:(order:Result['order'])=>void}){
  const spot=market==='spot',futures=exchange==='moex'&&market==='futures',inverse=market==='inverse';
  const currency=exchange==='moex'?'RUB':inverse?symbol.toUpperCase().replace(/USD$/,''):'USDT';
  const [side,setSide]=useState('long'),[margin,setMargin]=useState(futures?'1':inverse?'0.001':exchange==='moex'?'10000':'10'),[leverage,setLeverage]=useState(spot||futures?'1':exchange==='moex'?'1':'15');
  const [sl,setSl]=useState('2'),[tp,setTp]=useState('4'),[risk,setRisk]=useState('');
  const [result,setResult]=useState<Result|null>(null),[error,setError]=useState(''),[busy,setBusy]=useState(false);
  useEffect(()=>{setResult(null);},[session,side,margin,leverage,sl,tp,risk,paused]);
  async function calculate(){
    setBusy(true);setResult(null);setError('');
    try{
      const response=await fetch('/api/replay/'+session+'/trading/risk-preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({side,margin,leverage:Number(leverage),stop_pct:sl,target_pct:tp,risk_pct:risk||null})});
      const data=await response.json();
      if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:'HTTP '+response.status);
      setResult(data);
    }catch(e){setError(String(e));}finally{setBusy(false);}
  }
  return <section className="paper-panel" style={{padding:16,overflow:'auto'}}>
    <h2>Расчёт по торговому счёту · {symbol}</h2>
    <p>{exchange.toUpperCase()} · {market}. Валюта счёта: {currency}. Цена и параметры счёта берутся из Replay. Расчёт не выставляет заявку.</p>
    {!paused&&<p>Поставьте Replay на паузу.</p>}
    <form className="paper-form" onSubmit={e=>{e.preventDefault();void calculate();}}>
      <fieldset disabled={busy||!paused} style={{display:'grid',gap:8,border:0,padding:0}}>
        <label>Направление<select value={side} onChange={e=>setSide(e.target.value)}><option value="long">{spot?"BUY":"LONG"}</option>{!spot&&<option value="short">SHORT</option>}</select></label>
        <label>{futures?"Максимум контрактов":(spot?"Максимальная сумма покупки ":"Максимальная маржа ")+currency}<input required type="number" min={futures?1:0.000001} step={futures?1:"any"} value={margin} onChange={e=>setMargin(e.target.value)}/></label>
        {!spot&&!futures&&<label>Плечо<input required type="number" min="1" max={exchange==='moex'?5:100} step="1" value={leverage} onChange={e=>setLeverage(e.target.value)}/></label>}
        <label>SL, % от цены<input required type="number" min="0.000001" max="99.999999" step="any" value={sl} onChange={e=>setSl(e.target.value)}/></label>
        <label>TP, % от цены<input required type="number" min="0.000001" max="99.999999" step="any" value={tp} onChange={e=>setTp(e.target.value)}/></label>
        <label>Лимит риска, % капитала (необязательно)<input type="number" min="0.000001" max="100" step="any" value={risk} onChange={e=>setRisk(e.target.value)} placeholder="Без подбора размера"/></label>
        <button disabled={busy||!paused}>Рассчитать</button>
      </fieldset>
    </form>
    {error&&<p role="alert">{error}</p>}
    {result&&<><dl className="paper-summary">{Object.entries({'Капитал':result.equity,'Доступно':result.available,'Цена входа':result.entry,'Номинал':result.nominal,'Количество':result.quantity,[futures?'ГО':spot?'Стоимость покупки':'Маржа']:result.actual_margin,'Комиссия входа':result.entry_fee,'Требуемые средства':result.required,'SL':result.stop_loss,'TP':result.take_profit,'Ликвидация':result.liquidation_price,'Безубыток':result.breakeven_price,'Убыток по SL':result.loss,'Прибыль по TP':result.profit,'Риск, %':result.risk_pct,'Reward/Risk':result.reward_risk}).map(([label,value])=><div key={label} style={{display:'contents'}}><dt>{label}</dt><dd>{fmt(value)}</dd></div>)}</dl>
    <button disabled={!paused||busy} onClick={()=>onApply(result.order)}>Перенести в форму заявки</button><p>Оценка по текущей цене. Риск относится к новой заявке, не ко всему портфелю. Гэп, будущий Funding и изменение цены исполнения могут увеличить риск.</p></>}
  </section>;
}
