import {useEffect,useRef,useState} from "react";
import {api,errorText} from "./strategy-api";
import {applySpecification,specificationForRun,type Scenario,type SpecificationSnapshot} from "./strategy-model";

export function InstrumentSpecification({scenario,onChange}:{scenario:Scenario;onChange:(s:Scenario)=>void}){
  const key=[scenario.exchange,scenario.market,scenario.symbol.trim().toUpperCase()].join("/");
  const [snapshot,setSnapshot]=useState<SpecificationSnapshot|null>(null);
  const [pending,setPending]=useState(false),[error,setError]=useState("");
  const ref=useRef<AbortController|null>(null);
  const current=useRef(key);current.current=key;
  useEffect(()=>{setSnapshot(null);setError("");setPending(false);return()=>ref.current?.abort();},[key]);
  const load=async()=>{
    ref.current?.abort();const controller=new AbortController();ref.current=controller;
    setPending(true);setError("");setSnapshot(null);
    const query=new URLSearchParams({exchange:scenario.exchange,market:scenario.market,symbol:scenario.symbol});
    try{
      const data=await api<SpecificationSnapshot>("/market/instrument-specification?"+query,"GET",undefined,controller.signal);
      if(!controller.signal.aborted&&key===current.current)setSnapshot(data);
    }catch(e){if(!controller.signal.aborted&&key===current.current)setError(errorText(e));}
    finally{if(!controller.signal.aborted&&key===current.current)setPending(false);}
  };
  const origin=specificationForRun(scenario);
  return <section className="sw-opt-axis">
    <div className="sw-row"><strong>Спецификация инструмента</strong><button type="button" className="secondary" disabled={pending||!scenario.symbol.trim()} onClick={()=>void load()}>{pending?"Загрузка…":"Получить с биржи"}</button></div>
    <p className="sw-note">{origin?(origin.mode==="manual_override"?"Ручной исторический override. Исходный снимок: ":"Текущий снимок биржи: ")+origin.observed_at.slice(0,19).replace("T"," ")+" UTC":"Ручные сценарные значения. Биржевая спецификация не подтверждена."}</p>
    {error&&<p role="alert" className="sw-error">{error}. Можно продолжить с ручными параметрами.</p>}
    {snapshot&&<><div className="sw-fields">
      <span>Шаг количества: {snapshot.fields.quantity_step}</span><span>Мин. количество: {snapshot.fields.min_quantity}</span>
      <span>Шаг цены: {snapshot.fields.price_step}</span><span>Лимит плеча: {snapshot.fields.max_leverage}</span>
      {snapshot.fields.contract_margin&&<span>ГО: {snapshot.fields.contract_margin}</span>}
      {snapshot.fields.tick_value&&<span>Стоимость шага: {snapshot.fields.tick_value}</span>}
      <span>Мин. номинал: {snapshot.fields.min_notional??"—"}</span>
    </div><button type="button" className="secondary" onClick={()=>{try{onChange(applySpecification(scenario,snapshot));setSnapshot(null);}catch(e){setError(errorText(e));}}}>Применить как сценарий</button>
    <p className="sw-note">Получены текущие, а не исторические условия. Плечо, баланс и комиссия остаются заданными вами. Все поля можно изменить вручную. Необязательные границы цены, количества и шаг плеча можно очистить.</p></>}
  </section>;
}
