import {useEffect,useState} from 'react';
type Job={id:string;name:string;phase:'check'|'test';snapshot:string;module?:string;class_name?:string;engine?:'sdk'|'backtesting';status:'building'|'completed'|'failed';image_id:string|null;error:string|null;log?:string};
type Saved={id:string;name:string};
async function call<T>(name:string,route:string,body?:unknown):Promise<T>{
 const response=await fetch('/api/python-projects/'+encodeURIComponent(name)+'/'+route,body===undefined?undefined:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const data=await response.json();if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail??data));return data as T;
}
export function ProjectChecks({name,disabled,onConnect}:{name:string;disabled:boolean;onConnect:(id:string)=>void}){
 const [module,setModule]=useState('strategy'),[className,setClassName]=useState('MyStrategy'),[timeframe,setTimeframe]=useState('5m');
 const [engine,setEngine]=useState<'sdk'|'backtesting'>('sdk');
 const [job,setJob]=useState<Job|null>(null),[busy,setBusy]=useState(false),[error,setError]=useState(''),[available,setAvailable]=useState(false),[connected,setConnected]=useState<Saved|null>(null);
 useEffect(()=>{let stop=false,timer:number|undefined;async function poll(){try{const j=await call<Job|null>(name,'checks');if(!stop){setJob(j);setAvailable(true);}}catch{if(!stop)setAvailable(false);}finally{if(!stop)timer=window.setTimeout(poll,1500);}}void poll();return()=>{stop=true;clearTimeout(timer);};},[name]);
 const activeJob=job?.status==='building',blocked=disabled||busy||activeJob||!available;
 async function check(){setBusy(true);setError('');setConnected(null);try{const j=await call<Job>(name,'check',{module:module.trim(),class_name:className.trim(),engine});setJob(j);}catch(e){setError(e instanceof Error?e.message:String(e));}finally{setBusy(false);}}
 async function tests(){if(!job)return;setBusy(true);setError('');setConnected(null);try{setJob(await call<Job>(name,'test',{snapshot:job.snapshot}));}catch(e){setError(e instanceof Error?e.message:String(e));}finally{setBusy(false);}}
 async function connect(){if(!job||!window.confirm('Подключить проверенный снимок как новую стратегию выбранного движка? Текущие изменения файлов не войдут в эту версию.'))return;setBusy(true);setError('');try{const saved=await call<Saved>(name,'connect',{snapshot:job.snapshot,signal_timeframe:timeframe});setConnected(saved);}catch(e){setError(e instanceof Error?e.message:String(e));}finally{setBusy(false);}}
 return <section className="sw-env-job sw-project-checks">
  <h3>Проверка и подключение</h3>
  <div className="sw-fields"><label>Движок<select value={engine} disabled={blocked} onChange={e=>setEngine(e.target.value as typeof engine)}><option value="sdk">Zergs SDK</option><option value="backtesting">Backtesting.py</option></select></label><label>Модуль стратегии<input value={module} disabled={blocked} placeholder="strategy" onChange={e=>setModule(e.target.value)}/></label>
  <label>Класс стратегии<input value={className} disabled={blocked} placeholder="MyStrategy" onChange={e=>setClassName(e.target.value)}/></label>
  <label>Таймфрейм сигнала<select value={timeframe} onChange={e=>setTimeframe(e.target.value)}>{['1m','5m','15m','30m','1h','4h','1d','1w','1M'].map(t=><option key={t}>{t}</option>)}</select></label></div>
  <p className="sw-note">Для src/strategy.py укажите strategy и имя класса. {engine==='backtesting'?'Добавьте backtesting>=0.6.5,<0.7 в Runtime; класс наследуется от backtesting.Strategy.':'Класс наследуется от SignalStrategy из app.strategies.sdk.'} Добавьте pytest в Dev и тест в tests/. Проверка фиксирует движок и снимок; тесты и подключение используют именно его.</p>
  {!available&&<p className="sw-error">Управляющий Python-сервис недоступен.</p>}
  {disabled&&<p className="sw-note">Сохраните файлы и синхронизируйте окружение перед проверкой и подключением.</p>}
  {error&&<p className="sw-error" role="alert">{error}</p>}
  <div className="sw-row"><button disabled={blocked||!module.trim()||!className.trim()} onClick={()=>void check()}>Проверить проект</button><button disabled={blocked||!job||!(job.status==='completed'||job.phase==='test'&&job.status==='failed')} onClick={()=>void tests()}>Запустить тесты</button><button disabled={blocked||job?.phase!=='test'||job.status!=='completed'||!!connected} onClick={()=>void connect()}>Подключить стратегию</button></div>
  {job&&<section className="sw-env-job" role="status"><strong>{job.phase==='check'?'Проверка '+(job.engine==='backtesting'?'Backtesting.py':'SDK'):'pytest'} · {job.status==='building'?'Сборка/выполнение':job.status==='completed'?'Успешно':'Ошибка'}</strong>
    <p className="sw-note">Движок: {job.engine==='backtesting'?'Backtesting.py':'SDK'} · Проверенный вход: {job.module}.{job.class_name} · Снимок <code>{job.snapshot}</code></p>{job.error&&<p className="sw-error">{job.error}</p>}
    <details open={job.status!=='completed'}><summary>Журнал изолированного задания</summary><pre className="sw-project-code">{job.log||'Ожидание вывода…'}</pre></details>
    <p className="sw-note">Если файлы изменились после проверки, нажмите «Проверить проект» снова.</p></section>}
  {connected&&<div className="sw-row"><span className="sw-positive">Подключена {connected.name}</span><button onClick={()=>onConnect(connected.id)}>Открыть в конструкторе Backtest</button></div>}
 </section>;
}
