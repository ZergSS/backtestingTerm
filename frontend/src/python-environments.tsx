import {useEffect,useState} from 'react';
import {type PythonEnvironment} from './strategy-model';

type Job={id:string;name:string;status:'building'|'completed'|'failed';image_id:string|null;error:string|null};
type State={available:boolean;job:Job|null};
const labels={building:'Сборка и проверка',completed:'Готово',failed:'Ошибка'};

export function PythonEnvironments({profiles}:{profiles:PythonEnvironment[]}){
  const [name,setName]=useState('technical');
  const [preset,setPreset]=useState('technical');
  const [requirements,setRequirements]=useState('numpy==2.2.6\npandas==2.2.3\nTA-Lib==0.6.8');
  const [modules,setModules]=useState('numpy, pandas, talib');
  const [status,setStatus]=useState<State>({available:false,job:null});
  const [sending,setSending]=useState(false);
  const [error,setError]=useState('');
  useEffect(()=>{
    let stop=false,timer:number|undefined;const controller=new AbortController();
    async function poll(){
      try{
        const r=await fetch('/api/strategies/environments/build',{signal:controller.signal});
        if(!r.ok)throw Error('HTTP '+r.status);
        const data:State=await r.json();if(!stop)setStatus(data);
      }catch{if(!stop)setStatus({available:false,job:null});}
      finally{if(!stop)timer=window.setTimeout(poll,1500);}
    }
    void poll();return()=>{stop=true;controller.abort();clearTimeout(timer);};
  },[]);
  const building=sending||status.job?.status==='building';
  async function build(){
    if(!status.available||building)return;
    if(!/^[a-z0-9][a-z0-9-]{0,47}$/.test(name)){setError('Имя: строчные латинские буквы, цифры и дефис, до 48 символов.');return;}
    if(!window.confirm('Собрать новое Python-окружение? Пакеты будут загружены из PyPI в отдельный Docker-образ.'))return;
    setSending(true);setError('');
    try{
      const payload=preset==='custom'?{name,preset:null,requirements:requirements.split(/\r?\n/).filter(Boolean),
        imports:modules.split(',').map(x=>x.trim()).filter(Boolean)}:{name,preset};
      const response=await fetch('/api/strategies/environments/build',{method:'POST',
        headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
      const data=await response.json();
      if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:Array.isArray(data.detail)?data.detail.map((d:{msg?:string})=>d.msg).join('; '):'HTTP '+response.status);
      setStatus({available:true,job:data.job});
    }catch(e){setError(e instanceof Error?e.message:String(e));}
    finally{setSending(false);}
  }
  return <section className="sw-environment-manager">
    <h3>Создать Python-окружение</h3>
    <div className="sw-fields">
      <label>Имя<input value={name} disabled={building} onChange={e=>setName(e.target.value)} maxLength={48}/></label>
      <label>Набор библиотек<select value={preset} disabled={building} onChange={e=>{setPreset(e.target.value);if(e.target.value!=='custom')setName(e.target.value);}}>
        <option value="standard">Standard — NumPy, Pandas</option>
        <option value="technical">Technical — NumPy, Pandas, TA-Lib</option>
        <option value="custom">Пользовательский</option>
      </select></label>
    </div>
    {preset==='custom'&&<><label>requirements.txt<textarea rows={6} disabled={building} value={requirements}
      onChange={e=>setRequirements(e.target.value)} placeholder="package==version"/></label>
      <label>Модули для проверки импорта (через запятую)<input disabled={building} value={modules} onChange={e=>setModules(e.target.value)}/></label></>}
    <p className="sw-note">Установка — из PyPI в отдельный образ. Backtest выполняется без сети; новый образ доступен только после проверки импорта. Старые версии сохраняются.</p>
    <div className="sw-row"><button type="button" disabled={!status.available||building} onClick={()=>void build()}>{building?'Окружение собирается…':'Собрать окружение'}</button>
      {!status.available&&<span className="sw-error">Управляющий сервис недоступен</span>}</div>
    {error&&<p className="sw-error" role="alert">{error}</p>}
    {status.job&&<section className="sw-env-job" role="status"><strong>{status.job.name} · {labels[status.job.status]??status.job.status}</strong>
      {status.job.status==='building'&&<p className="sw-note">Загрузка, сборка образа и проверка в sandbox. Можно перейти в другую вкладку.</p>}
      {status.job.error&&<p className="sw-error">{status.job.error}</p>}
      {status.job.image_id&&<p className="sw-note">{status.job.image_id}</p>}</section>}
    <h3>Установленные окружения</h3>
    <div className="sw-env-profiles"><section className="sw-env-job"><strong>Базовый SDK</strong><p className="sw-note">Встроенные индикаторы и торговый SDK без дополнительных пакетов.</p></section>
      {profiles.map(p=><section className="sw-env-job" key={p.image_id}><strong>{p.name} · {p.image_id.slice(7,19)}</strong>
        <p>{p.project_sha?'Подключённый Python-проект · '+p.python_version+' · '+p.project_sha.slice(0,12):p.requirements.join(' · ')}</p><small className="sw-note">{p.created_at.slice(0,16).replace('T',' ')} UTC</small>
        <details><summary>Все установленные зависимости</summary><div className="sw-note sw-env-dependencies">{Object.entries(p.packages).sort().map(([pkg,ver])=><span key={pkg}>{pkg}=={ver}</span>)}</div></details>
      </section>)}</div>
  </section>;
}
