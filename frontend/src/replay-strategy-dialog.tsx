import {useEffect,useState} from 'react';
import {api,errorText} from './strategy-api';
import {makeAttachRequest,replayScenario,type AttachRequest,type SelectedStrategy,type StrategyRevision,type StrategySummary} from './replay-strategy-model';

async function pages<T>(path:string,signal:AbortSignal){
  const rows:T[]=[];
  for(let offset=0;;offset+=100){
    const page=await api<T[]>(path+'?limit=100&offset='+offset,'GET',undefined,signal);
    rows.push(...page);
    if(page.length<100)return rows;
  }
}
const fields:[string,string][]=[
  ['balance','Начальный баланс'],['fee_rate','Комиссия (доля)'],['max_leverage','Макс. плечо'],
  ['quantity_step','Шаг количества'],['min_quantity','Мин. количество'],['price_step','Шаг цены'],
  ['slippage_bps','Проскальзывание, bps'],['min_notional','Мин. номинал'],
];
export function ReplayStrategyDialog({exchange,market,symbol,busy,onAttach,onClose,onOpenWorkbench,blocked}:{
  exchange:string;market:string;symbol:string;busy:boolean;blocked:string;
  onAttach:(body:AttachRequest)=>Promise<void>;onClose:()=>void;onOpenWorkbench:()=>void;
}){
  const [pythonEnabled,setPythonEnabled]=useState(false);
  const [strategies,setStrategies]=useState<StrategySummary[]>([]);
  const [strategyId,setStrategyId]=useState('');
  const [versions,setVersions]=useState<StrategyRevision[]>([]);
  const [revision,setRevision]=useState(0);
  const [selected,setSelected]=useState<SelectedStrategy|null>(null);
  const [catalogLoading,setCatalogLoading]=useState(true);
  const [revisionLoading,setRevisionLoading]=useState(false);
  const [definitionLoading,setDefinitionLoading]=useState(false);
  const [error,setError]=useState('');
  const [reload,setReload]=useState(0);
  const [warmup,setWarmup]=useState(1);
  const [config,setConfig]=useState(()=>replayScenario(exchange,market));
  useEffect(()=>{
    const c=new AbortController();
    setCatalogLoading(true);setError('');setStrategies([]);setStrategyId('');setVersions([]);setRevision(0);setSelected(null);
    Promise.all([pages<StrategySummary>('/strategies',c.signal),api<{python_replay_enabled:boolean}>('/strategies/capabilities','GET',undefined,c.signal)]).then(([rows,cap])=>{
      if(c.signal.aborted)return;
      setPythonEnabled(cap.python_replay_enabled);
      const available=rows.filter(s=>!s.archived);
      setStrategies(available);setStrategyId(available[0]?.id??'');
    }).catch(e=>{if(!c.signal.aborted)setError(errorText(e));}).finally(()=>{if(!c.signal.aborted)setCatalogLoading(false);});
    return()=>c.abort();
  },[reload]);
  useEffect(()=>{
    setVersions([]);setRevision(0);setSelected(null);
    if(!strategyId){setRevisionLoading(false);return;}
    const c=new AbortController();setRevisionLoading(true);
    pages<StrategyRevision>('/strategies/'+strategyId+'/revisions',c.signal).then(rows=>{
      if(c.signal.aborted)return;
      setVersions(rows);setRevision(rows[0]?.revision??0);
    }).catch(e=>{if(!c.signal.aborted)setError(errorText(e));}).finally(()=>{if(!c.signal.aborted)setRevisionLoading(false);});
    return()=>c.abort();
  },[strategyId]);
  useEffect(()=>{
    setSelected(null);
    if(!strategyId||!revision){setDefinitionLoading(false);return;}
    const c=new AbortController();setDefinitionLoading(true);
    api<SelectedStrategy>('/strategies/'+strategyId+'/revisions/'+revision,'GET',undefined,c.signal)
      .then(row=>{if(!c.signal.aborted)setSelected(row);})
      .catch(e=>{if(!c.signal.aborted)setError(errorText(e));}).finally(()=>{if(!c.signal.aborted)setDefinitionLoading(false);});
    return()=>c.abort();
  },[strategyId,revision]);
  const loading=catalogLoading||revisionLoading||definitionLoading;
  let request:AttachRequest|null=null,invalid='';
  // Match explicit selection even during a render before effects have run.
  if(selected?.id===strategyId&&selected.selected_revision===revision){
    try{request=makeAttachRequest(selected,market,config,warmup);if(selected.draft.kind==='python'&&!pythonEnabled){request=null;throw Error('Брокер Python Replay недоступен. Проверьте python-controller.');}}catch(e){invalid=errorText(e);}
  }
  const definition=selected?.draft.kind==='visual'?selected.draft.definition:null;
  const currency=exchange==='moex'?'RUB':market==='inverse'?symbol.toUpperCase().replace(/USD$/,''):'USDT';
  return <div className="replay-overlay replay-strategy-overlay" onClick={()=>{if(!busy)onClose();}}>
    <form className="replay-dialog replay-strategy-dialog" role="dialog" aria-modal="true" aria-label="Подключить стратегию" onClick={e=>e.stopPropagation()} onKeyDown={e=>{if(e.key==='Escape'&&!busy)onClose();}} onSubmit={async e=>{
      e.preventDefault();if(!request||loading||busy||blocked)return;setError('');
      try{await onAttach(request);}catch(e){setError(errorText(e));}
    }}>
      <div className="replay-dialog-title"><strong>Подключить стратегию</strong><button type="button" className="secondary" disabled={busy} onClick={onClose} aria-label="Закрыть">×</button></div>
      <span className="catalog-status">{exchange.toUpperCase()} · {symbol.toUpperCase()} · {market}</span>
      <fieldset disabled={busy} className="replay-strategy-fields">
        <div className="replay-strategy-select">
          <label>Сохранённая стратегия<select autoFocus value={strategyId} disabled={catalogLoading||!strategies.length} onChange={e=>{setError('');setStrategyId(e.target.value);setRevision(0);setSelected(null);}}>
            {!strategies.length&&<option value="">{catalogLoading?'Загрузка…':'Нет сохранённых стратегий'}</option>}
            {strategies.map(s=><option key={s.id} value={s.id}>{s.name} · {s.kind==='python'?'Python':'Visual'} · v{s.revision} · {s.id.slice(0,6)}</option>)}
          </select></label>
          <label>Версия<select value={revision||''} disabled={revisionLoading||!versions.length} onChange={e=>{setError('');setRevision(Number(e.target.value));setSelected(null);}}>
            {!versions.length&&<option value="">—</option>}{versions.map(r=><option key={r.revision} value={r.revision}>v{r.revision}</option>)}
          </select></label>
          <button type="button" className="secondary" onClick={()=>setReload(n=>n+1)} title="Обновить список" aria-label="Обновить список стратегий">↻</button>
        </div>
        {!catalogLoading&&!strategies.length&&<button type="button" className="secondary" onClick={onOpenWorkbench}>Открыть конструктор стратегий</button>}
        {definition&&<div className="replay-strategy-definition"><b>{definition.name} · v{revision}</b><span>Таймфрейм сигнала: {definition.signal_timeframe} · {definition.long_entry?'Long':''}{definition.long_entry&&definition.short_entry?' / ':''}{definition.short_entry?'Short':''}</span><span>{market==='futures'?'Контрактов':'Маржа'}: {definition.risk.margin} · плечо {definition.risk.leverage}×{definition.risk.stop_loss_pct? ' · SL '+definition.risk.stop_loss_pct+'%':''}{definition.risk.take_profit_pct?' · TP '+definition.risk.take_profit_pct+'%':''}</span></div>}
        <label>Прогрев, дней<select value={warmup} onChange={e=>setWarmup(Number(e.target.value))}>{[0,1,2].map(n=><option key={n}>{n}</option>)}</select></label>
        <small>Доступно до 2 дней базовых свечей. Длиннопериодным индикаторам может не хватить прогрева.</small>
        <h3>Сценарные условия исполнения</h3>
        <div className="replay-strategy-grid">{[...fields,...(market==='futures'?[['contract_margin','ГО на контракт'],['tick_value','Стоимость шага']]:[])].map(([key,label])=>
          <label key={key}>{label}{key==='balance'?' ('+currency+')':''}<input required type="number" step="any" min={['fee_rate','slippage_bps','min_notional'].includes(key)?'0':undefined} max={key==='fee_rate'?'0.01':key==='slippage_bps'?'100':undefined} value={config[key]??''} onChange={e=>setConfig(c=>({...c,[key]:e.target.value}))}/></label>
        )}</div>
        <small>Параметры как в Backtest: проверьте шаги инструмента и комиссию. Это сценарная модель, не историческая спецификация. Реальных ордеров нет.</small>
      </fieldset>
      {(error||invalid||blocked)&&<span role="alert">{error||invalid||blocked}</span>}
      <div className="replay-dialog-actions"><button type="button" className="secondary" disabled={busy} onClick={onClose}>Отмена</button><button type="submit" disabled={!request||loading||busy||!!blocked}>{busy?'Подключение…':'Подключить'}</button></div>
    </form>
  </div>;
}
