import {useEffect,useRef,useState, type RefObject} from 'react';
import {type ISeriesApi,type IPriceLine,LineStyle} from 'lightweight-charts';

type ProtectionMode='price'|'price_pct'|'margin_pct'|'pnl';
const modes:{value:ProtectionMode;label:string}[]=[{value:'price',label:'Цена USDT'},{value:'price_pct',label:'% от цены'},{value:'margin_pct',label:'% от маржи'},{value:'pnl',label:'PnL USDT'}];
function ProtectionInput({label,value,mode,onValue,onMode}:{label:string;value:string;mode:ProtectionMode;onValue:(v:string)=>void;onMode:(v:ProtectionMode)=>void}){
  return <label>{label}<select aria-label={label+' единицы'} value={mode} onChange={e=>{onMode(e.target.value as ProtectionMode);onValue('');}}>{modes.map(m=><option key={m.value} value={m.value}>{m.label}</option>)}</select><input type="number" min="0.000000000001" step="any" value={value} placeholder="Не установлен" onChange={e=>onValue(e.target.value)}/></label>;
}
function previewLevel(value:string,mode:ProtectionMode,entry:number,leverage:number,quantity:number,side:string,target:boolean){
  if(!value||!(entry>0)||!(quantity>0)||!(leverage>0))return null;
  const n=Number(value);
  if(!Number.isFinite(n)||n<=0)return null;
  const distance=mode==='price_pct'?entry*n/100:mode==='margin_pct'?entry*n/(100*leverage):n/quantity;
  return mode==='price'?n:entry+(side==='long'?1:-1)*(target?1:-1)*distance;
}
type Position={order_id:string;side:string;entry:string;quantity:string;margin:string;leverage:number;stop_loss:string|null;take_profit:string|null;liquidation_price:string;unrealized_pnl:string;close_pending:boolean};
type Order={id:string;status:string;reason:string;request:{side:string;kind:string;margin:string;leverage:number;price:string|null}};
type Trade={order_id:string;side:string;entry:string;exit:string;quantity:string;net_pnl:string;reason:string;closed_at:string};
type Account={cash:string;equity:string;available:string;reserved:string;mark:string|null;realized_pnl:string;unrealized_pnl:string;positions:Position[];pending_orders:Order[];orders:Order[];trades:Trade[];trade_count:number};
const fmt=(n:string|number|null|undefined,digits=4)=>n==null?'—':Number(n).toLocaleString('ru-RU',{maximumFractionDigits:digits});
type Props={session:string;prices:RefObject<ISeriesApi<'Candlestick'>|null>;playing:boolean;current:string;onActive:(active:boolean)=>void};
export function Trading({session,prices,playing,current,onActive}:Props){
  const [account,setAccount]=useState<Account|null>(null);
  const [balance,setBalance]=useState('1000');
  const [fee,setFee]=useState('0.055');
  const [maintenance,setMaintenance]=useState('0.5');
  const [slippage,setSlippage]=useState('0');
  const [funding,setFunding]=useState('0');
  const [qtyStep,setQtyStep]=useState('0.001');
  const [minQty,setMinQty]=useState('0.001');
  const [minNotional,setMinNotional]=useState('0');
  const [side,setSide]=useState('long');
  const [kind,setKind]=useState('market');
  const [margin,setMargin]=useState('10');
  const [leverage,setLeverage]=useState('15');
  const [price,setPrice]=useState('');
  const [sl,setSl]=useState('');
  const [tp,setTp]=useState('');
  const [slMode,setSlMode]=useState<ProtectionMode>('price');
  const [tpMode,setTpMode]=useState<ProtectionMode>('price');
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [tab,setTab]=useState('positions');
  const [fraction,setFraction]=useState('1');
  const [editing,setEditing]=useState<string|null>(null);
  const [editSL,setEditSL]=useState('');
  const [editTP,setEditTP]=useState('');
  const [editSLMode,setEditSLMode]=useState<ProtectionMode>('price');
  const [editTPMode,setEditTPMode]=useState<ProtectionMode>('price');
  const [expanded,setExpanded]=useState(true);
  const lines=useRef<IPriceLine[]>([]);
  const pending=useRef(false);
  const generation=useRef(0);
  const url='/api/replay/'+session+'/trading';
  async function request(path='',method='GET',body?:object,signal?:AbortSignal){
    const response=await fetch(url+path,{method,signal,headers:body?{'Content-Type':'application/json'}:undefined,body:body?JSON.stringify(body):undefined});
    const result=await response.json().catch(()=>null);
    if(!response.ok)throw Error(typeof result?.detail==='string'?result.detail:'HTTP '+response.status);
    return result;
  }
  async function action(path:string,method:string,body?:object,reset=false){
    if(pending.current)return;
    pending.current=true;generation.current++;setBusy(true);setError('');
    try{const result=await request(path,method,body);setAccount(reset?null:result);onActive(!reset);}
    catch(e){setError(String(e));}
    finally{pending.current=false;setBusy(false);}
  }
  useEffect(()=>{
    if(!account||pending.current)return;
    const controller=new AbortController(),g=generation.current;
    request('','GET',undefined,controller.signal).then(result=>{if(!controller.signal.aborted&&g===generation.current)setAccount(result);}).catch(e=>{if(!controller.signal.aborted&&g===generation.current)setError(String(e));});
    return()=>controller.abort();
  },[current,session,!!account]);
  useEffect(()=>{
    const series=prices.current;if(!series)return;
    const add=(price:string|null,title:string,color:string,style=LineStyle.Dashed)=>{
      if(price!=null&&Number(price)>0&&Number.isFinite(Number(price)))lines.current.push(series.createPriceLine({price:Number(price),title,color,lineWidth:1,lineStyle:style,axisLabelVisible:true}));
    };
    for(const p of account?.positions??[]){
      add(p.entry,p.side.toUpperCase()+' '+p.order_id.slice(0,4),'#90caf9',LineStyle.Solid);
      add(p.stop_loss,'SL','#ef5350');add(p.take_profit,'TP','#26a69a');add(p.liquidation_price,'LIQ','#f59e0b');
    }
    for(const o of account?.pending_orders??[])add(o.request.price,o.request.side.toUpperCase()+' '+o.request.kind,'#a78bfa');
    return()=>{for(const line of lines.current)series.removePriceLine(line);lines.current=[];};
  },[account,prices]);
  const notional=Number(margin)*Number(leverage);
  const reference=Number(kind==='market'?account?.mark:price);
  const qty=reference>0?notional/reference:0;
  const slPreview=previewLevel(sl,slMode,reference,Number(leverage),qty,side,false);
  const tpPreview=previewLevel(tp,tpMode,reference,Number(leverage),qty,side,true);
  return <section className="paper-panel">
    <div className="paper-heading"><h2>Торговый симулятор</h2><button className="secondary" onClick={()=>setExpanded(!expanded)}>{expanded?'−':'+'}</button></div>
    {expanded&&<>
      {!account?<form className="paper-form" onSubmit={e=>{e.preventDefault();void action('/account','POST',{balance,fee_rate:String(Number(fee)/100),maintenance_rate:String(Number(maintenance)/100),slippage_bps:slippage,funding_rate:String(Number(funding)/100),quantity_step:qtyStep,min_quantity:minQty,min_notional:minNotional});}}>
        <label>Депозит USDT<input required type="number" min="0.01" step="any" value={balance} onChange={e=>setBalance(e.target.value)}/></label>
        <label>Комиссия за сторону, %<input required type="number" min="0" max="1" step="any" value={fee} onChange={e=>setFee(e.target.value)}/></label>
        <label>Поддерживающая маржа, %<input required type="number" min="0" max="10" step="any" value={maintenance} onChange={e=>setMaintenance(e.target.value)}/></label>
        <label>Проскальзывание, bps<input required type="number" min="0" max="100" step="any" value={slippage} onChange={e=>setSlippage(e.target.value)}/></label>
        <label>Funding за 8 часов, % (сценарий)<input required type="number" min="-1" max="1" step="any" value={funding} onChange={e=>setFunding(e.target.value)}/></label>
        <label>Шаг количества<input required type="number" min="0.000000001" step="any" value={qtyStep} onChange={e=>setQtyStep(e.target.value)}/></label>
        <label>Мин. количество<input required type="number" min="0.000000001" step="any" value={minQty} onChange={e=>setMinQty(e.target.value)}/></label>
        <label>Мин. размер ордера USDT<input required type="number" min="0" step="any" value={minNotional} onChange={e=>setMinNotional(e.target.value)}/></label>
        <button disabled={busy}>Создать виртуальный счёт</button>
        <small>Параметры модели, не исторические тарифы биржи.</small>
      </form>:<>
        <dl className="paper-summary"><dt>Капитал</dt><dd>{fmt(account.equity)} USDT</dd><dt>Доступно</dt><dd>{fmt(account.available)}</dd><dt>Резерв заявок</dt><dd>{fmt(account.reserved)}</dd><dt>Реализ. PnL</dt><dd>{fmt(account.realized_pnl)}</dd><dt>Нереализ. PnL</dt><dd>{fmt(account.unrealized_pnl)}</dd><dt>Последняя цена</dt><dd>{fmt(account.mark,10)}</dd></dl>
        <form className="paper-form" onSubmit={e=>{e.preventDefault();void action('/orders','POST',{side,kind,margin,leverage:Number(leverage),price:kind==='market'?null:price,stop_loss:sl||null,take_profit:tp||null,sl_mode:slMode,tp_mode:tpMode});}}>
          <div className="paper-side"><button type="button" className={side==='long'?'paper-long':'secondary'} onClick={()=>setSide('long')}>LONG</button><button type="button" className={side==='short'?'paper-short':'secondary'} onClick={()=>setSide('short')}>SHORT</button></div>
          <label>Тип ордера<select value={kind} onChange={e=>setKind(e.target.value)}><option value="market">Market</option><option value="limit">Limit</option><option value="stop">Stop</option></select></label>
          {kind!=='market'&&<label>Цена<input required type="number" min="0.000000000001" step="any" value={price} onChange={e=>setPrice(e.target.value)}/></label>}
          <label>Маржа USDT<input required type="number" min="0.01" step="any" value={margin} onChange={e=>setMargin(e.target.value)}/></label>
          <label>Плечо<input required type="number" min="1" max="100" step="1" value={leverage} onChange={e=>setLeverage(e.target.value)}/></label>
          <div>Размер заявки: {fmt(notional)} USDT</div>
          <ProtectionInput label="Stop Loss" value={sl} mode={slMode} onValue={setSl} onMode={setSlMode}/>
          {slPreview!==null&&<small>SL ≈ {fmt(slPreview,10)} USDT</small>}
          <ProtectionInput label="Take Profit" value={tp} mode={tpMode} onValue={setTp} onMode={setTpMode}/>
          {tpPreview!==null&&<small>TP ≈ {fmt(tpPreview,10)} USDT</small>}
          <small>Проценты и PnL до комиссий, funding и проскальзывания. Итоговые уровни — от фактического входа.</small>
          <button disabled={busy||notional<=0}>Выставить ордер</button>
        </form>
        <div className="paper-tabs">{[['positions','Позиции'],['orders','Ордера'],['trades','Сделки']].map(([id,label])=><button key={id} className={tab===id?'active':'secondary'} onClick={()=>setTab(id)}>{label}</button>)}</div>
        {tab==='positions'&&<><label>Доля закрытия<select value={fraction} onChange={e=>setFraction(e.target.value)}><option value="1">100%</option><option value=".5">50%</option><option value=".25">25%</option></select></label>{account.positions.map(p=><article key={p.order_id} className="paper-item"><strong>{p.side.toUpperCase()} · {p.leverage}×</strong><span>Вход {fmt(p.entry,10)} · Кол-во {fmt(p.quantity,8)}</span><span>Маржа {fmt(p.margin)} · PnL {fmt(p.unrealized_pnl)}</span><span>SL {fmt(p.stop_loss,10)} · TP {fmt(p.take_profit,10)}</span><span>Ликвидация ≈ {fmt(p.liquidation_price,10)}</span><button className="secondary" disabled={busy||p.close_pending} onClick={()=>void action('/close','POST',{position_id:p.order_id,fraction})}>{p.close_pending?'Закрытие ожидается':'Закрыть'}</button><button className="secondary" disabled={busy||playing} onClick={()=>{setEditing(p.order_id);setEditSL(p.stop_loss??'');setEditTP(p.take_profit??'');setEditSLMode('price');setEditTPMode('price');}}>Изменить SL/TP</button>{editing===p.order_id&&<form className="paper-form" onSubmit={e=>{e.preventDefault();void action('/positions/'+p.order_id,'PATCH',{stop_loss:editSL||null,take_profit:editTP||null,sl_mode:editSLMode,tp_mode:editTPMode});setEditing(null);}}><ProtectionInput label="SL" value={editSL} mode={editSLMode} onValue={setEditSL} onMode={setEditSLMode}/><ProtectionInput label="TP" value={editTP} mode={editTPMode} onValue={setEditTP} onMode={setEditTPMode}/><small>От цены входа позиции, до расходов.</small><button>Применить</button></form>}</article>)}{!account.positions.length&&<small>Нет открытых позиций</small>}</>}
        {tab==='orders'&&<>{account.orders.slice().reverse().map(o=><article className="paper-item" key={o.id}><strong>{o.request.side.toUpperCase()} {o.request.kind}</strong><span>{o.status} · {fmt(o.request.price,10)} · {fmt(o.request.margin)} USDT</span>{o.reason&&<small>{o.reason}</small>}{o.status==='pending'&&<button className="secondary" disabled={busy} onClick={()=>void action('/orders/'+o.id,'DELETE')}>Отменить</button>}</article>)}</>}
        {tab==='trades'&&<><small>Сделок: {account.trade_count} · последние 100</small>{account.trades.slice().reverse().map((t,i)=><article className="paper-item" key={t.order_id+i}><strong>{t.side.toUpperCase()} · {fmt(t.net_pnl)} USDT</strong><span>{fmt(t.entry,10)} → {fmt(t.exit,10)}</span><span>{t.reason} · {t.closed_at}</span></article>)}</>}
        <button className="secondary" disabled={busy} onClick={()=>{if(window.confirm('Удалить виртуальный счёт и историю сделок?'))void action('/account','DELETE',undefined,true);}}>Сбросить счёт</button>
      </>}
      {error&&<small role="alert">{error}</small>}
    </>}
  </section>;
}
