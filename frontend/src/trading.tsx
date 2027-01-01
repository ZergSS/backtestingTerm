import {useEffect,useRef,useState, type RefObject} from 'react';
import {createPortal} from 'react-dom';
import {TradingStatistics} from './statistics';
import {useReplayDiagnostics,StrategyJournal} from './replay-diagnostics';
import type {ReplayCandle} from './replay-data';
import {type IChartApi,type ISeriesApi,type IPriceLine,LineStyle} from 'lightweight-charts';

type ProtectionMode='price'|'price_pct'|'margin_pct'|'pnl';
const modes:{value:ProtectionMode;label:string}[]=[{value:'price',label:'Цена USDT'},{value:'price_pct',label:'% от цены'},{value:'margin_pct',label:'% от маржи'},{value:'pnl',label:'PnL USDT'}];
function ProtectionInput({label,value,mode,onValue,onMode,currency="USDT",priceCurrency="USDT"}:{currency?:string;priceCurrency?:string;label:string;value:string;mode:ProtectionMode;onValue:(v:string)=>void;onMode:(v:ProtectionMode)=>void}){
  return <label>{label}<select aria-label={label+' единицы'} value={mode} onChange={e=>{onMode(e.target.value as ProtectionMode);onValue('');}}>{modes.map(m=><option key={m.value} value={m.value}>{m.value==="pnl"?"PnL "+currency:m.value==="price"?"Цена "+priceCurrency:m.label}</option>)}</select><input type="number" min="0.000000000001" step="any" value={value} placeholder="Не установлен" onChange={e=>onValue(e.target.value)}/></label>;
}
function previewLevel(value:string,mode:ProtectionMode,entry:number,leverage:number,quantity:number,side:string,target:boolean,inverse=false){
  if(!value||!(entry>0)||!(quantity>0)||!(leverage>0))return null;
  const n=Number(value);
  if(!Number.isFinite(n)||n<=0)return null;
  if(inverse&&mode!=='price'&&mode!=='price_pct'){
    const sign=(side==='long'?1:-1)*(target?1:-1);
    const pnl=mode==='margin_pct'?quantity/entry/leverage*n/100:n;
    const denominator=1/entry-sign*pnl/quantity;
    return denominator>0?1/denominator:null;
  }
  const distance=mode==='price_pct'?entry*n/100:mode==='margin_pct'?entry*n/(100*leverage):n/quantity;
  return mode==='price'?n:entry+(side==='long'?1:-1)*(target?1:-1)*distance;
}
type Specification={min_price?:string|number|null;max_price?:string|number|null;contract_margin?:number;tick_value?:number;price_step:string|number;quantity_step:number;min_quantity:number;min_notional:number;max_quantity:number;max_market_quantity:number;max_leverage:number;leverage_step:number};
type Position={trailing_pct:string|null;trailing_stop:string|null;maintenance_rate:string|null;breakeven_price:string|null;order_id:string;side:string;entry:string;quantity:string;margin:string;leverage:number;stop_loss:string|null;take_profit:string|null;liquidation_price:string|null;unrealized_pnl:string;close_pending:boolean};
type Order={id:string;status:string;reason:string;request:{side:string;kind:string;margin:string;leverage:number;price:string|null}};
type Trade={opened_at:string;order_id:string;side:string;entry:string;exit:string;quantity:string;net_pnl:string;reason:string;closed_at:string};
type Account={guarantee_margin?:string;margin_shortfall?:string;variation_margin?:string;equity_usd?:string|null;margin_mode:'isolated'|'cross'|'spot'|'guarantee';base_balance?:string;base_available?:string;base_reserved?:string;average_entry?:string|null;maintenance_margin:string|null;mark_price?:string|null;cash:string;equity:string;available:string;reserved:string;mark:string|null;realized_pnl:string;unrealized_pnl:string;positions:Position[];pending_orders:Order[];orders:Order[];trades:Trade[];trade_count:number};
// Quantize chart-generated prices to the decimal precision of the exchange tick.
function tickPrice(value:number,tickValue:string|number|undefined){
  const tick=Number(tickValue);
  if(!Number.isFinite(tick)||tick<=0||!Number.isFinite(value))return String(value);
  const [mantissa,exponent='0']=String(tickValue).toLowerCase().split('e');
  const digits=Math.max(0,Math.min(100,(mantissa.split('.')[1]?.length??0)-Number(exponent)));
  return (Math.round(value/tick)*tick).toFixed(digits);
}
const fmt=(n:string|number|null|undefined,digits=4)=>n==null?'—':Number(n).toLocaleString('ru-RU',{maximumFractionDigits:digits});
type Props={journalRequest:number;rows:RefObject<Map<number,ReplayCandle>>;chartVersion:number;onLocate:(time:number)=>boolean;formatEventTime:(time:string)=>string;automatic?:boolean;offline?:boolean;locked?:boolean;processed?:number;riskDraft?:{session:string;side:string;margin:string;leverage:number;stop_loss:string;take_profit:string;sl_mode:string;tp_mode:string};futures?:boolean;moex?:boolean;spot?:boolean;inverse?:boolean;symbol?:string;session:string;host:RefObject<HTMLDivElement|null>;chart:RefObject<IChartApi|null>;bottom:RefObject<HTMLDivElement|null>;prices:RefObject<ISeriesApi<'Candlestick'>|null>;playing:boolean;current:string;onActive:(active:boolean)=>void};
export function Trading({journalRequest,rows,chartVersion,onLocate,formatEventTime,automatic=false,offline=false,locked=false,processed=0,riskDraft,futures=false,moex=false,spot=false,inverse=false,symbol="",session,host,chart,bottom,prices,playing,current,onActive}:Props){
  const paneHeight=()=>chart.current?.panes()[0]?.getHeight()??host.current?.clientHeight??0;
  const priceAtY=(y:number)=>y>=0&&y<paneHeight()?prices.current?.coordinateToPrice(y):null;
  const currency=moex?'RUB':inverse?symbol.toUpperCase().replace(/USD$/,''):'USDT';
  const priceCurrency=moex?'RUB':inverse?'USD':'USDT';
  const [portal,setPortal]=useState<HTMLDivElement|null>(null);
  useEffect(()=>{setPortal(bottom.current);},[bottom]);
  const [manualAccount,setAccount]=useState<Account|null>(null);
  const [strategyAccount,setStrategyAccount]=useState<Account|null>(null);
  const [strategyAccountError,setStrategyAccountError]=useState('');
  const account=automatic?strategyAccount:manualAccount;
  const diag=useReplayDiagnostics({enabled:automatic,session,current,locked,playing,spot,rows,chart,prices,version:chartVersion});
  const [locateNotice,setLocateNotice]=useState('');
  function locateTrade(time:string){
    const seconds=diag.data?.baseSeconds;
    if(seconds!==undefined)setLocateNotice(onLocate(Date.parse(time)/1000-seconds)?'':'Свеча вне загруженного участка. Попробуйте старший таймфрейм.');
  }
  const [balance,setBalance]=useState(moex?'100000':inverse?'0.01':'1000');
  const [fee,setFee]=useState(moex?'0.05':spot?'0.1':'0.055');
  const [makerFee,setMakerFee]=useState(moex?'0.05':spot?'0.1':'0.02');
  const [spec,setSpec]=useState<Specification|null>(null);
  const [specError,setSpecError]=useState('');
  const [specRetry,setSpecRetry]=useState(0);
  const [scenarioSpec,setScenarioSpec]=useState<Record<string,string>>({
    price_step:'',quantity_step:'',min_quantity:'',min_notional:'0',max_leverage:'1',...(futures?{contract_margin:'',tick_value:''}:{})
  });
  const scenarioFields:Record<string,string>={price_step:'Шаг цены',quantity_step:'Шаг количества (лот)',min_quantity:'Минимальное количество',min_notional:'Минимальный номинал',max_leverage:'Макс. плечо',contract_margin:'ГО за контракт',tick_value:'Стоимость шага цены'};
  const [maintenance,setMaintenance]=useState('0.5');
  const [marginMode,setMarginMode]=useState<'isolated'|'cross'>('isolated');
  const [useRiskTiers,setUseRiskTiers]=useState(false);
  const [slippage,setSlippage]=useState('0');
  const [funding,setFunding]=useState('0');
  const [historicalRisk,setHistoricalRisk]=useState(false);
  const [side,setSide]=useState('long');
  const [kind,setKind]=useState('market');
  const [margin,setMargin]=useState(futures?'1':moex?'10000':inverse?'0.001':'10');
  const [leverage,setLeverage]=useState(moex?'1':'15');
  const [price,setPrice]=useState('');
  const [sl,setSl]=useState('');
  const [tp,setTp]=useState('');
  const [slMode,setSlMode]=useState<ProtectionMode>('price_pct');
  const [tpMode,setTpMode]=useState<ProtectionMode>('price_pct');
  const [actionBusy,setBusy]=useState(false);
  const busy=actionBusy||locked;
  const [error,setError]=useState('');
  const [tab,setTab]=useState('positions');
  useEffect(()=>{if(automatic&&journalRequest>0)setTab('journal');},[journalRequest,automatic]);
  const [fraction,setFraction]=useState('1');
  const [editing,setEditing]=useState<string|null>(null);
  const [editSL,setEditSL]=useState('');
  const [editTP,setEditTP]=useState('');
  const [editSLMode,setEditSLMode]=useState<ProtectionMode>('price');
  const [editTPMode,setEditTPMode]=useState<ProtectionMode>('price');
  const [expanded,setExpanded]=useState(true);
  useEffect(()=>{
    if(automatic||!riskDraft||riskDraft.session!==session)return;
    setSide(riskDraft.side);setKind('market');setPrice('');
    setMargin(String(riskDraft.margin));setLeverage(String(riskDraft.leverage));
    setSl(String(riskDraft.stop_loss));setTp(String(riskDraft.take_profit));
    setSlMode('price_pct');setTpMode('price_pct');setExpanded(true);
  },[riskDraft,session,spot,inverse,futures,moex,automatic]);
  const lines=useRef<IPriceLine[]>([]);
  const pending=useRef(false);
  const generation=useRef(0);
  const url='/api/replay/'+session+'/trading';
  async function request(path='',method='GET',body?:object,signal?:AbortSignal){
    const response=await fetch(url+path,{method,signal,headers:body?{'Content-Type':'application/json'}:undefined,body:body?JSON.stringify(body):undefined});
    const result=await response.json().catch(()=>null);
    if(!response.ok)throw Error(typeof result?.detail==='string'?result.detail:Array.isArray(result?.detail)?result.detail.map((d:{loc?:string[];msg?:string})=>(d.loc?.join('.')??'')+': '+(d.msg??'Некорректное значение')).join('; '):'HTTP '+response.status);
    return result;
  }
  useEffect(()=>{
    const controller=new AbortController();
    setSpecError('');
    if(offline&&!manualAccount&&!automatic){setSpec(null);return;}
    request('/specification','GET',undefined,controller.signal).then(result=>{if(!controller.signal.aborted)setSpec(result);}).catch(e=>{if(!controller.signal.aborted)setSpecError(String(e));});
    return()=>controller.abort();
  },[session,specRetry,offline,automatic,!!manualAccount]);
  async function action(path:string,method:string,body?:object,reset=false){
    if(automatic||locked||pending.current)return;
    pending.current=true;generation.current++;setBusy(true);setError('');
    try{const result=await request(path,method,body);setAccount(reset?null:result);onActive(!reset);}
    catch(e){setError(String(e));}
    finally{pending.current=false;setBusy(false);}
  }
  useEffect(()=>{
    if(automatic||!manualAccount||pending.current)return;
    const controller=new AbortController(),g=generation.current;
    request('','GET',undefined,controller.signal).then(result=>{if(!controller.signal.aborted&&g===generation.current)setAccount(result);}).catch(e=>{if(!controller.signal.aborted&&g===generation.current)setError(String(e));});
    return()=>controller.abort();
  },[current,session,!!manualAccount,automatic]);
  // Automatic ownership comes from the Replay snapshot, not from a local
  // manual-account action. Poll sequentially to avoid starving slow responses.
  useEffect(()=>{
    if(!automatic){setStrategyAccount(null);setStrategyAccountError('');return;}
    if(locked)return;
    const controller=new AbortController();let timer:number|undefined;
    async function refresh(){
      try{
        const result=await request('','GET',undefined,controller.signal);
        if(!controller.signal.aborted){setStrategyAccount(result);setStrategyAccountError('');}
      }catch(e){if(!controller.signal.aborted)setStrategyAccountError(String(e));}
      finally{if(!controller.signal.aborted)timer=window.setTimeout(refresh,playing?500:1000);}
    }
    void refresh();
    return()=>{controller.abort();if(timer!==undefined)clearTimeout(timer);};
  },[automatic,session,playing,locked]);
  useEffect(()=>{
    if(automatic){setMenu(null);setEditing(null);dragRef.current=null;setDragged(null);}else if(tab==='journal')setTab('positions');
  },[automatic]);
  useEffect(()=>{
    const series=prices.current;if(!series)return;
    const add=(price:string|null,title:string,color:string,style=LineStyle.Dashed)=>{
      if(price!=null&&Number(price)>0&&Number.isFinite(Number(price)))lines.current.push(series.createPriceLine({price:Number(price),title,color,lineWidth:1,lineStyle:style,axisLabelVisible:true}));
    };
    for(const p of account?.positions??[]){
      add(p.entry,p.side.toUpperCase()+' '+p.order_id.slice(0,4),'#90caf9',LineStyle.Solid);
      add(p.stop_loss,'SL','#ef5350');add(p.trailing_stop,'TS','#eab308');add(p.take_profit,'TP','#26a69a');add(p.liquidation_price,'LIQ','#f59e0b');
    }
    for(const o of account?.pending_orders??[])add(o.request.price,o.request.side.toUpperCase()+' '+o.request.kind,'#a78bfa');
    return()=>{for(const line of lines.current)series.removePriceLine(line);lines.current=[];};
  },[account,prices]);
  type Handle={id:string;kind:'entry'|'sl'|'tp'|'order';price:number;position?:Position;label:string;color:string};
  const handles:Handle[]=[];
  for(const p of account?.positions??[]){
    handles.push({id:p.order_id,kind:'entry',price:Number(p.entry),position:p,label:p.side.toUpperCase(),color:'#90caf9'});
    if(p.stop_loss)handles.push({id:p.order_id,kind:'sl',price:Number(p.stop_loss),position:p,label:'SL',color:'#ef5350'});
    if(p.take_profit)handles.push({id:p.order_id,kind:'tp',price:Number(p.take_profit),position:p,label:'TP',color:'#26a69a'});
  }
  for(const o of account?.pending_orders??[])if(o.request.price)handles.push({id:o.id,kind:'order',price:Number(o.request.price),label:o.request.side.toUpperCase()+' '+o.request.kind,color:'#a78bfa'});
  const [dragged,setDragged]=useState<{key:string;price:number}|null>(null);
  const dragRef=useRef<{key:string;price:number;pointer:number}|null>(null);
  const [coords,setCoords]=useState<Record<string,number>>({});
  const [menu,setMenu]=useState<{x:number;y:number;price:number}|null>(null);
  const handleKey=(h:Handle)=>h.id+'|'+h.kind;
  const handleRef=useRef(handles);handleRef.current=handles;
  useEffect(()=>{
    let frame=0,previous='';
    function update(){
      const next:Record<string,number>={};
      const h=paneHeight();
      for(const item of handleRef.current){
        const key=handleKey(item),value=dragRef.current?.key===key?dragRef.current.price:item.price;
        const y=prices.current?.priceToCoordinate(value);
        if(y!=null&&Number.isFinite(y)&&(dragRef.current?.key===key|| (y>=0&&y<h)))next[key]=Math.max(12,Math.min(h-12,y));
      }
      const signature=JSON.stringify(next);
      if(signature!==previous){previous=signature;setCoords(next);}
      frame=requestAnimationFrame(update);
    }
    frame=requestAnimationFrame(update);return()=>cancelAnimationFrame(frame);
  },[host,prices,chart]);
  useEffect(()=>{
    const node=host.current;if(automatic||!node||!account)return;
    function context(e:MouseEvent){
      if(pending.current)return;
      const rect=node!.getBoundingClientRect();
      const p=priceAtY(e.clientY-rect.top);
      if(p==null||p<=0||!Number.isFinite(p))return;
      e.preventDefault();setMenu({x:Math.min(e.clientX-rect.left,Math.max(0,rect.width-220)),y:Math.min(e.clientY-rect.top,Math.max(0,rect.height-220)),price:p});
    }
    node.addEventListener('contextmenu',context);return()=>node.removeEventListener('contextmenu',context);
  },[host,prices,chart,!!account,playing,automatic]);

  function changeProtection(p:Position,kind:'sl'|'tp',value:string|null){
    return action('/positions/'+p.order_id,'PATCH',{stop_loss:kind==='sl'?value:p.stop_loss,take_profit:kind==='tp'?value:p.take_profit});
  }
  function finishHandle(h:Handle,cancel=false){
    const d=dragRef.current;dragRef.current=null;setDragged(null);
    if(automatic||cancel||!d||d.key!==handleKey(h)||d.price===h.price)return;
    const value=tickPrice(d.price,spec?.price_step);
    if(h.kind==='order')void action('/orders/'+h.id,'PATCH',{price:value});
    else if(h.position&&(h.kind==='sl'||h.kind==='tp'))void changeProtection(h.position,h.kind,value);
  }
  // Capture before the chart library or drawing canvas consumes the pointer.
  const dragHandlers=useRef({playing,busy,automatic,finishHandle});dragHandlers.current={playing,busy,automatic,finishHandle};
  useEffect(()=>{
    const node=host.current,workspace=node?.parentElement;
    if(!node||!workspace)return;
    const rect=()=>node.getBoundingClientRect();
    function hit(e:PointerEvent){
      const bounds=rect();
      if(e.clientX<bounds.left||e.clientX>bounds.right-65||e.clientY<bounds.top||e.clientY>=bounds.top+paneHeight())return undefined;
      const y=e.clientY-bounds.top;
      let best:Handle|undefined, distance=9;
      for(const h of handleRef.current){
        if(h.kind==='entry')continue;
        const cy=prices.current?.priceToCoordinate(h.price);
        if(cy!=null&&Math.abs(cy-y)<distance){best=h;distance=Math.abs(cy-y);}
      }
      return best;
    }
    function down(e:PointerEvent){
      if(e.button!==0||dragHandlers.current.busy||dragHandlers.current.automatic)return;
      const target=e.target;
      if(target instanceof Element&&target.closest('button,input,select,.drawing-style,.drawing-list,.drawing-hint,.paper-context'))return;
      const h=hit(e);if(!h)return;
      e.preventDefault();e.stopImmediatePropagation();
      dragRef.current={key:handleKey(h),price:h.price,pointer:e.pointerId};
      setDragged({key:handleKey(h),price:h.price});
      workspace!.setPointerCapture(e.pointerId);
      workspace!.style.cursor='ns-resize';
    }
    function move(e:PointerEvent){
      const d=dragRef.current;
      if(!d||d.pointer!==e.pointerId)return;
      e.preventDefault();e.stopImmediatePropagation();
      const p=priceAtY(e.clientY-rect().top);
      if(p!=null&&p>0&&Number.isFinite(p)){d.price=Number(p);setDragged({key:d.key,price:d.price});}
    }
    function end(e:PointerEvent){
      const d=dragRef.current;if(!d||d.pointer!==e.pointerId)return;
      e.preventDefault();e.stopImmediatePropagation();
      const h=handleRef.current.find(h=>handleKey(h)===d.key);
      if(h)dragHandlers.current.finishHandle(h,e.type!=='pointerup');
      else {dragRef.current=null;setDragged(null);}
      workspace!.style.cursor='';
      if(workspace!.hasPointerCapture(e.pointerId))workspace!.releasePointerCapture(e.pointerId);
    }
    workspace.addEventListener('pointerdown',down,true);
    window.addEventListener('pointermove',move,true);
    window.addEventListener('pointerup',end,true);
    window.addEventListener('pointercancel',end,true);
    return()=>{
      workspace.removeEventListener('pointerdown',down,true);
      window.removeEventListener('pointermove',move,true);
      window.removeEventListener('pointerup',end,true);
      window.removeEventListener('pointercancel',end,true);
      workspace.style.cursor='';
    };
  },[host,prices,chart]);
  function handleText(h:Handle){
    const p=h.position,value=dragged?.key===handleKey(h)?dragged.price:h.price;
    if(!p||h.kind==='entry')return h.label+' '+fmt(value,10);
    const change=(value-Number(p.entry))*(p.side==='long'?1:-1);
    const pnl=futures?change*Number(p.quantity)*Number(spec?.tick_value)/Number(spec?.price_step):inverse?Number(p.quantity)*(1/Number(p.entry)-1/value)*(p.side==='long'?1:-1):change*Number(p.quantity);
    return h.label+' '+fmt(value,10)+' | '+fmt(change/Number(p.entry)*100,2)+'% | '+fmt(pnl/Number(p.margin)*100,2)+'% M | '+fmt(pnl,inverse?10:4)+' '+currency;
  }
  const [chartLayer,setChartLayer]=useState<HTMLElement|null>(null);
  useEffect(()=>{setChartLayer(host.current?.parentElement??null);},[host]);
  const chartControls=account&&chartLayer?createPortal(<div className={'paper-chart-controls'+(automatic?' paper-chart-readonly':'')} onPointerDown={e=>e.stopPropagation()} onClick={e=>e.stopPropagation()}>
    {!automatic&&dragged&&coords[dragged.key]!==undefined&&<div className="paper-drag-preview" style={{top:coords[dragged.key]}}/>}
    {handles.map(h=>{
      const key=handleKey(h),y=coords[key];if(y===undefined)return null;
      return <div key={key} className="paper-chart-tag" style={{top:y,borderColor:h.color,color:h.color}}>
        {!automatic&&h.kind!=='entry'&&<div className="paper-level-drag" style={{borderColor:h.color}} title="Перетащите уровень" onPointerDown={e=>{if(e.button!==0||busy)return;e.preventDefault();e.stopPropagation();e.currentTarget.setPointerCapture(e.pointerId);dragRef.current={key,price:h.price,pointer:e.pointerId};setDragged({key,price:h.price});}} onPointerMove={e=>{const d=dragRef.current,rect=host.current?.getBoundingClientRect();if(!d||d.key!==key||d.pointer!==e.pointerId||!rect)return;const v=priceAtY(e.clientY-rect.top);if(v!=null&&v>0&&Number.isFinite(v)){d.price=v;setDragged({key,price:v});}}} onPointerUp={e=>{e.preventDefault();e.stopPropagation();finishHandle(h);}} onPointerCancel={()=>finishHandle(h,true)} onLostPointerCapture={()=>finishHandle(h,true)}/>}
        {automatic?<span className="paper-auto-tag">{h.label} {fmt(h.price,10)}</span>:<button type="button" className="paper-tag-grip" disabled={busy||h.kind==='entry'} title={h.kind==='entry'?'Цена входа':'Перетащите метку для изменения цены'}
          onPointerDown={e=>{if(e.button!==0||busy||h.kind==='entry')return;e.preventDefault();e.stopPropagation();e.currentTarget.setPointerCapture(e.pointerId);dragRef.current={key,price:h.price,pointer:e.pointerId};setDragged({key,price:h.price});}}
          onPointerMove={e=>{const d=dragRef.current,rect=host.current?.getBoundingClientRect();if(!d||d.pointer!==e.pointerId||!rect)return;const value=priceAtY(e.clientY-rect.top);if(value!=null&&value>0&&Number.isFinite(value)){d.price=value;setDragged({key,price:value});}}}
          onPointerUp={e=>{e.preventDefault();e.stopPropagation();finishHandle(h);}} onPointerCancel={()=>finishHandle(h,true)} onLostPointerCapture={()=>finishHandle(h,true)}>{handleText(h)}</button>}
        {!automatic&&h.kind==='entry'&&h.position&&<><button disabled={playing||busy} title="Расчётный безубыток с комиссиями, funding и проскальзыванием" onClick={()=>void action('/positions/'+h.id+'/breakeven','POST')}>BE</button><button disabled={busy||h.position.close_pending} title="Закрыть позицию" onClick={()=>{if(window.confirm('Закрыть позицию на следующей базовой свече?'))void action('/close','POST',{position_id:h.id,fraction:1});}}>×</button></>}
        {!automatic&&h.kind!=='entry'&&<button disabled={busy} title={h.kind==='order'?'Отменить заявку':'Удалить защитный уровень'} onClick={()=>{if(h.kind==='order')void action('/orders/'+h.id,'DELETE');else if(h.position&&(h.kind==='sl'||h.kind==='tp'))void changeProtection(h.position,h.kind,null);}}>×</button>}
      </div>;
    })}
    {!automatic&&menu&&<div className="paper-context" style={{left:menu.x,top:menu.y}}><strong>{fmt(menu.price,10)} {priceCurrency}</strong><button className="secondary" onClick={()=>setMenu(null)}>Закрыть меню</button>
      {(['long','short'] as const).map(s=><button key={s} onClick={()=>{setSide(s);setKind((s==='long'?menu.price<Number(account.mark):menu.price>Number(account.mark))?'limit':'stop');setPrice(tickPrice(menu.price,spec?.price_step));setExpanded(true);setMenu(null);}}>Подготовить {spot?(s==="long"?"BUY":"SELL"):s.toUpperCase()}</button>)}
      {account.positions.map(p=><button key={p.order_id} className="secondary" onClick={()=>{const k=(p.side==='long'?menu.price<Number(account.mark):menu.price>Number(account.mark))?'sl':'tp';void changeProtection(p,k,tickPrice(menu.price,spec?.price_step));setMenu(null);}}>{p.side.toUpperCase()} {p.order_id.slice(0,4)} · {(p.side==='long'?menu.price<Number(account.mark):menu.price>Number(account.mark))?'SL':'TP'}</button>)}
    </div>}
  </div>,chartLayer):null;
  const notional=futures?Number(margin)*Number(spec?.contract_margin??0):inverse?Number(margin)*Number(leverage)*Number(kind==='market'?account?.mark:price):spot?(side==='short'?Number(margin)*Number(kind==='market'?account?.mark:price):Number(margin)):Number(margin)*Number(leverage);
  const reference=Number(kind==='market'?account?.mark:price);
  const rawQty=reference>0?(inverse?notional:notional/reference):0;
  const qty=futures?Number(margin):moex&&spec?Math.floor(rawQty/Number(spec.quantity_step))*Number(spec.quantity_step):rawQty;
  function futuresPreview(v:string,m:ProtectionMode,target:boolean){
    if(!v||!spec||reference<=0||qty<=0)return null;
    const sign=(side==='long'?1:-1)*(target?1:-1),n=Number(v);
    if(m==='price')return n;
    const distance=m==='price_pct'?reference*n/100:(m==='margin_pct'?notional*n/100:n)/(qty*Number(spec.tick_value)/Number(spec.price_step));
    return reference+sign*distance;
  }
  const slPreview=futures?futuresPreview(sl,slMode,false):previewLevel(sl,slMode,reference,spot?1:Number(leverage),qty,side,false,inverse);
  const tpPreview=futures?futuresPreview(tp,tpMode,true):previewLevel(tp,tpMode,reference,spot?1:Number(leverage),qty,side,true,inverse);
  return <><section className="paper-panel">
    <div className="paper-heading"><h2>Торговый симулятор</h2><button className="secondary" onClick={()=>setExpanded(!expanded)}>{expanded?'−':'+'}</button></div>
    {expanded&&<>
      {automatic&&<div className="paper-auto-note"><b>Автоматический режим</b><small>Стратегия управляет заявками и защитными уровнями. Свечей обработано: {processed}.</small></div>}
      {automatic&&!account?<small>{strategyAccountError||'Получение виртуального счёта…'}</small>:!account?<form className="paper-form" onSubmit={e=>{e.preventDefault();void action('/account','POST',{balance,taker_fee:String(Number(fee)/100),maker_fee:String(Number(makerFee)/100),fee_rate:String(Number(fee)/100),margin_mode:marginMode,use_risk_tiers:useRiskTiers,maintenance_rate:String(Number(maintenance)/100),slippage_bps:slippage,historical_risk:historicalRisk,funding_rate:String(Number(funding)/100),...(offline?scenarioSpec:{})});}}>
        <label>Депозит {currency}<input required type="number" min={inverse?0.00000001:0.01} step="any" value={balance} onChange={e=>setBalance(e.target.value)}/></label>
        <label>Taker, %<input required type="number" min="0" max="1" step="any" value={fee} onChange={e=>setFee(e.target.value)}/></label>
        <label>Maker, %<input required type="number" min="0" max="1" step="any" value={makerFee} onChange={e=>setMakerFee(e.target.value)}/></label>
        {!spot&&!inverse&&!futures&&<><label>Режим маржи<select value={marginMode} onChange={e=>setMarginMode(e.target.value as 'isolated'|'cross')}><option value="isolated">Isolated Margin</option><option value="cross">Cross Margin</option></select></label>
        {marginMode==='cross'&&<small>Общий капитал всех позиций текущего инструмента. При недостатке поддерживающей маржи закрываются все позиции.</small>}
        {moex&&<small>Сценарная маржинальная торговля акциями: LONG/SHORT, плечо 1–5×. Не тариф и не лимит брокера.</small>}{!moex&&!offline&&<label className="check"><input type="checkbox" checked={useRiskTiers} onChange={e=>setUseRiskTiers(e.target.checked)}/>Актуальные Risk Limit Tiers Bybit</label>}
        {useRiskTiers?<small>Уровень определяется номиналом отдельной позиции при входе.</small>:<label>Поддерживающая маржа, %<input required type="number" min="0" max="10" step="any" value={maintenance} onChange={e=>setMaintenance(e.target.value)}/></label>}</>}
        {inverse&&<><small>Inverse · Isolated · без Funding и Risk Tiers</small><label>Поддерживающая маржа, %<input required type="number" min="0" max="10" step="any" value={maintenance} onChange={e=>setMaintenance(e.target.value)}/></label></>}
        <label>Проскальзывание, bps<input required type="number" min="0" max="100" step="any" value={slippage} onChange={e=>setSlippage(e.target.value)}/></label>
        {!moex&&!spot&&!inverse&&!futures&&<><label>Источник Funding и ликвидации<select value={historicalRisk?'history':'scenario'} onChange={e=>setHistoricalRisk(e.target.value==='history')}><option value="scenario">Сценарный</option><option value="history" disabled={offline}>Исторический (база 1m)</option></select></label>
        {historicalRisk?<small>Mark Price 1m и исторические ставки Bybit. Для базы 30s недоступно.</small>:<label>Funding за 8 часов, % (сценарий)<input required type="number" min="-1" max="1" step="any" value={funding} onChange={e=>setFunding(e.target.value)}/></label>}</>}
        {offline&&<><small>Offline: введите сценарную спецификацию. Это не исторические или актуальные параметры биржи.</small>{Object.entries(scenarioSpec).map(([key,value])=><label key={key}>{scenarioFields[key]}<input required type="number" step="any" min={key==='min_notional'?0:key==='max_leverage'?1:0.000000000001} value={value} onChange={e=>setScenarioSpec(prev=>({...prev,[key]:e.target.value}))}/></label>)}</>}
        {!offline&&(spec?<small>Текущая спецификация {moex?'MOEX':'Bybit'}: шаг цены {spec.price_step}, шаг количества {spec.quantity_step}, минимум {spec.min_quantity}, номинал от {spec.min_notional} {priceCurrency}{!spot&&!futures&&", плечо до "+spec.max_leverage+"×"}.</small>:<small>{specError||'Получение спецификации…'}</small>)}
        {futures&&spec&&<small>ГО: {fmt(spec.contract_margin)} RUB/контракт · стоимость шага: {fmt(spec.tick_value)} RUB. Сценарная фиксированная спецификация.</small>}
        {specError&&<button type="button" className="secondary" onClick={()=>setSpecRetry(v=>v+1)}>Повторить запрос</button>}
        <button disabled={busy||(!offline&&!spec)}>Создать виртуальный счёт</button>
        <small>Параметры модели, не исторические тарифы биржи.</small>
      </form>:<>
        <dl className="paper-summary"><dt>Режим маржи</dt><dd>{futures?"MOEX ГО":spot?"Spot":(moex?"MOEX · ":"")+(account.margin_mode==="cross"?"Cross":"Isolated")}</dd>{account.margin_mode==="cross"&&<><dt>Поддерж. маржа + комиссия</dt><dd>{fmt(account.maintenance_margin)}</dd></>}{spot&&<><dt>{moex?"Акции":"Актив"}</dt><dd>{fmt(account.base_balance,10)}</dd><dt>{moex?"Доступные акции":"Доступный актив"}</dt><dd>{fmt(account.base_available,10)}</dd><dt>{moex?"Резерв акций":"Резерв актива"}</dt><dd>{fmt(account.base_reserved,10)}</dd><dt>Средняя цена</dt><dd>{fmt(account.average_entry,10)}</dd></>}{futures&&<><dt>ГО позиций</dt><dd>{fmt(account.guarantee_margin)}</dd><dt>Дефицит ГО</dt><dd>{fmt(account.margin_shortfall)}</dd><dt>Расчётная переоценка</dt><dd>{fmt(account.variation_margin)}</dd></>}<dt>Капитал</dt><dd>{fmt(account.equity,inverse?10:4)} {currency}</dd>{inverse&&<><dt>Капитал USD</dt><dd>{fmt(account.equity_usd,2)}</dd></>}<dt>Доступно</dt><dd>{fmt(account.available,inverse?10:4)}</dd><dt>Резерв заявок</dt><dd>{fmt(account.reserved,inverse?10:4)}</dd><dt>Реализ. PnL</dt><dd>{fmt(account.realized_pnl,inverse?10:4)}</dd><dt>Нереализ. PnL</dt><dd>{fmt(account.unrealized_pnl,inverse?10:4)}</dd><dt>Последняя цена</dt><dd>{fmt(account.mark,10)}</dd>{account.mark_price!=null&&<><dt>Mark Price</dt><dd>{fmt(account.mark_price,10)}</dd></>}</dl>
        {!automatic&&<><form className="paper-form" onSubmit={e=>{e.preventDefault();void action('/orders','POST',{side,kind,margin,leverage:spot||futures?1:Number(leverage),price:kind==='market'?null:price,stop_loss:spot&&side==='short'?null:sl||null,take_profit:spot&&side==='short'?null:tp||null,sl_mode:slMode,tp_mode:tpMode});}}>
          <div className="paper-side"><button type="button" className={side==='long'?'paper-long':'secondary'} onClick={()=>setSide('long')}>{spot?'BUY':'LONG'}</button><button type="button" className={side==='short'?'paper-short':'secondary'} onClick={()=>setSide('short')}>{spot?'SELL':'SHORT'}</button></div>
          <label>Тип ордера<select value={kind} onChange={e=>setKind(e.target.value)}><option value="market">Market</option><option value="limit">Limit</option><option value="stop">Stop</option></select></label>
          {kind!=='market'&&<label>Цена<input required type="number" min={spec?.min_price??spec?.price_step??"0.000000000001"} max={spec?.max_price??undefined} step="any" value={price} onChange={e=>setPrice(e.target.value)}/><small>Шаг цены: {spec?.price_step??'—'}. <button type="button" className="secondary" disabled={!price||!spec} onClick={()=>setPrice(tickPrice(Number(price),spec?.price_step))}>Округлить к шагу</button></small></label>}
          <label>{futures?"Количество контрактов":spot?(side==="short"?"Количество актива":"Сумма покупки "+currency):"Маржа "+currency}<input required type="number" min={futures?1:spot&&side==="short"?Number(spec?.min_quantity??0.00000001):inverse?0.00000001:0.01} step={futures?1:"any"} value={margin} onChange={e=>setMargin(e.target.value)}/></label>
          {!spot&&!futures&&<label>Плечо<input required type="number" min="1" max={Math.min(100,Number(spec?.max_leverage??100))} step="1" value={leverage} onChange={e=>setLeverage(e.target.value)}/></label>}
          {moex&&!futures&&<small>Размер лота: {spec?.quantity_step??'—'} акций. {reference>0&&spec? 'Расчётное количество лотов: '+Math.floor(rawQty/Number(spec.quantity_step)):''}</small>}
          <div>{futures?"Требуемое ГО:":"Размер заявки:"} {fmt(notional)} {priceCurrency}</div>
          {(!spot||side!=="short")&&<><ProtectionInput currency={currency} priceCurrency={priceCurrency} label="Stop Loss" value={sl} mode={slMode} onValue={setSl} onMode={setSlMode}/>
          {slPreview!==null&&<small>SL ≈ {fmt(slPreview,10)} {priceCurrency}</small>}
          <ProtectionInput currency={currency} priceCurrency={priceCurrency} label="Take Profit" value={tp} mode={tpMode} onValue={setTp} onMode={setTpMode}/>
          {tpPreview!==null&&<small>TP ≈ {fmt(tpPreview,10)} {priceCurrency}</small>}
          <small>Проценты и PnL до комиссий, funding и проскальзывания. Итоговые уровни — от фактического входа.</small></>}
          <button disabled={busy||notional<=0}>Выставить ордер</button>
        </form>
        <button className="secondary" disabled={busy} onClick={()=>{if(window.confirm('Удалить виртуальный счёт и историю сделок?'))void action('/account','DELETE',undefined,true);}}>Сбросить счёт</button></>}
      </>}
      {(automatic?strategyAccountError:error)&&<small role="alert">{(automatic?strategyAccountError:error).replace(/^Error: /,'')}</small>}
    </>}
  </section>{chartControls}{automatic&&!account&&portal&&createPortal(<div className="paper-bottom-content"><span role="status">{strategyAccountError||'Получение виртуального счёта…'}</span></div>,portal)}{account&&portal&&createPortal(<div className="paper-bottom-content">        <div className="paper-tabs">{[['positions','Позиции'],['orders','Ордера'],['trades','Сделки'],['statistics','Статистика'],...(automatic?[['journal','Журнал стратегии']]:[])].map(([id,label])=><button key={id} className={tab===id?'active':'secondary'} onClick={()=>setTab(id)}>{label}</button>)}</div>
        {tab==='positions'&&<>{!automatic&&<label>Доля закрытия<select value={fraction} onChange={e=>setFraction(e.target.value)}><option value="1">100%</option><option value=".5">50%</option><option value=".25">25%</option></select></label>}{account.positions.map(p=><article key={p.order_id} className="paper-item"><strong>{spot?"BUY":futures?p.side.toUpperCase():p.side.toUpperCase()+" · "+p.leverage+"×"}</strong><span>Вход {fmt(p.entry,10)} · Кол-во {fmt(p.quantity,8)}</span><span>{spot?"Себестоимость":futures?"ГО":"Маржа"} {fmt(p.margin,inverse?10:4)} {currency} · PnL {fmt(p.unrealized_pnl,inverse?10:4)}</span><span>SL {fmt(p.stop_loss,10)} · TP {fmt(p.take_profit,10)}</span><span>{futures?"Сценарное ГО":spot?"Без ликвидации":account.margin_mode==="cross"?"Общая ликвидация":"Ликвидация ≈ "+fmt(p.liquidation_price,10)} · BE {fmt(p.breakeven_price,10)}</span><span>{!spot&&!futures&&<>MMR {fmt(Number(p.maintenance_rate)*100,4)}% · </>}TS {fmt(p.trailing_pct)}% / {fmt(p.trailing_stop,10)}</span>{!automatic&&<><button className="secondary" disabled={busy||playing} onClick={()=>{const v=window.prompt("Trailing Stop: расстояние в % от цены. Пустое поле — отключить.",p.trailing_pct??"1");if(v===null)return;const value=v.trim().replace(",",".");if(value&&(!Number.isFinite(Number(value))||Number(value)<=0||Number(value)>=100)){setError("Введите процент между 0 и 100");return;}void action("/positions/"+p.order_id+"/trailing","PATCH",{percent:value||null});}}>Trailing Stop</button><button className="secondary" disabled={busy||p.close_pending} onClick={()=>void action('/close','POST',{position_id:p.order_id,fraction})}>{p.close_pending?'Закрытие ожидается':'Закрыть'}</button><button className="secondary" disabled={busy} onClick={()=>{setEditing(p.order_id);setEditSL(p.stop_loss??'');setEditTP(p.take_profit??'');setEditSLMode('price');setEditTPMode('price');}}>Изменить SL/TP</button>{editing===p.order_id&&<form className="paper-form" onSubmit={e=>{e.preventDefault();void action('/positions/'+p.order_id,'PATCH',{stop_loss:editSL||null,take_profit:editTP||null,sl_mode:editSLMode,tp_mode:editTPMode});setEditing(null);}}><ProtectionInput currency={currency} priceCurrency={priceCurrency} label="SL" value={editSL} mode={editSLMode} onValue={setEditSL} onMode={setEditSLMode}/><ProtectionInput currency={currency} priceCurrency={priceCurrency} label="TP" value={editTP} mode={editTPMode} onValue={setEditTP} onMode={setEditTPMode}/><small>От цены входа позиции, до расходов.</small><button disabled={busy}>Применить</button></form>}</>}</article>)}{!account.positions.length&&<small>Нет открытых позиций</small>}</>}
        {tab==='orders'&&<>{!account.orders.length&&<small>Нет заявок</small>}{[...account.pending_orders,...account.orders.filter(o=>o.status!=='pending').slice().reverse()].map(o=><article className="paper-item" key={o.id}><strong>{spot?(o.request.side==="long"?"BUY":"SELL"):o.request.side.toUpperCase()} {o.request.kind}</strong><span>{o.status} · {fmt(o.request.price,10)} · {fmt(o.request.margin,8)} {futures?"контр.":spot&&o.request.side==="short"?"ед. актива":currency}</span>{o.reason&&<small>{o.reason}</small>}{!automatic&&o.status==='pending'&&<button className="secondary" disabled={busy} onClick={()=>void action('/orders/'+o.id,'DELETE')}>Отменить</button>}</article>)}</>}
        {(automatic?strategyAccountError:error)&&<small className="paper-action-error" role="alert">{automatic?strategyAccountError:error}</small>}
        {automatic&&tab==='journal'&&<StrategyJournal diag={diag} onLocate={onLocate} formatTime={formatEventTime} spot={spot} currency={currency}/>}
        {tab==='statistics'&&<TradingStatistics session={session} current={current} currency={currency} spot={spot}/>}
        {tab==='trades'&&<><small>Сделок: {account.trade_count} · последние 100</small>{account.trades.slice().reverse().map((t,i)=><article className="paper-item" key={t.order_id+i}><strong>{t.side.toUpperCase()} · {fmt(t.net_pnl,inverse?10:4)} {currency}</strong><span>{fmt(t.entry,10)} → {fmt(t.exit,10)}</span><span>{t.reason} · {formatEventTime(t.closed_at)}</span>{automatic&&<div className="journal-trade-links"><button className="secondary" disabled={!diag.data} onClick={()=>locateTrade(t.opened_at)}>Вход ↗</button><button className="secondary" disabled={!diag.data} onClick={()=>locateTrade(t.closed_at)}>Выход ↗</button></div>}</article>)}{locateNotice&&<small role="status">{locateNotice}</small>}</>}
</div>,portal)}</>;
}
