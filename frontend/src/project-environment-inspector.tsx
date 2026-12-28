import {useEffect,useRef,useState} from 'react';
type Row={name:string;version:string|null;locked_versions:string[];requirements:Partial<Record<'runtime'|'dev',string>>;status:'installed'|'missing'|'unlocked'|'mismatch'};
type Inspection={python_version:string|null;venv_available:boolean;lock_sha:string|null;project_status:string;packages:Row[];consistent:boolean};
const statusLabels={installed:'Установлен',missing:'Не установлен',unlocked:'Нет в lock',mismatch:'Версия отличается'};
async function get<T>(name:string,endpoint:string,signal?:AbortSignal):Promise<T>{
  const response=await fetch('/api/python-projects/'+encodeURIComponent(name)+'/'+endpoint,{signal});
  const data=await response.json();if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail??data));
  return data as T;
}
export function ProjectEnvironmentInspector({name,revision,disabled}:{name:string;revision:string;disabled:boolean}){
 const generation=useRef(0);
 const [inventory,setInventory]=useState<Inspection|null>(null),[error,setError]=useState(''),[treeError,setTreeError]=useState('');
 const [tree,setTree]=useState<string|null>(null),[treeLoading,setTreeLoading]=useState(false),[loading,setLoading]=useState(false);
 const [refresh,setRefresh]=useState(0),[filter,setFilter]=useState(''),[directOnly,setDirectOnly]=useState(false);
 useEffect(()=>{
   generation.current++;setTreeLoading(false);setTree(null);setTreeError('');
   if(disabled){setInventory(null);setLoading(false);return;}
   const c=new AbortController();setLoading(true);setError('');setInventory(null);
   get<Inspection>(name,'environment',c.signal).then(data=>{if(!c.signal.aborted)setInventory(data);})
    .catch(e=>{if(!c.signal.aborted)setError(e instanceof Error?e.message:String(e));}).finally(()=>{if(!c.signal.aborted)setLoading(false);});
   return()=>c.abort();
 },[name,revision,disabled,refresh]);
 async function loadTree(){const token=generation.current;setTreeLoading(true);setTreeError('');try{const data=await get<{tree:string}>(name,'dependency-tree');if(token===generation.current)setTree(data.tree||'Нет зависимостей');}catch(e){if(token===generation.current)setTreeError(e instanceof Error?e.message:String(e));}finally{if(token===generation.current)setTreeLoading(false);}}
 const rows=(inventory?.packages??[]).filter(row=>(!directOnly||Object.keys(row.requirements).length>0)&&row.name.toLowerCase().includes(filter.toLowerCase()));
 return <section className="sw-env-job">
  <div className="sw-row"><h3>Установленные пакеты</h3><button className="secondary" disabled={disabled||loading} onClick={()=>setRefresh(x=>x+1)}>↻ Обновить список</button></div>
  {disabled?<p className="sw-note">Дождитесь окончания установки uv.</p>:loading?<p className="sw-note">Чтение метаданных окружения…</p>:error?<p role="alert" className="sw-error">{error}</p>:inventory&&<>
    <div className="sw-row"><span>Python: {inventory.python_version??'Не определён'}</span><span>{inventory.packages.filter(p=>p.version).length} установлено</span></div>
    {!inventory.venv_available?<p className="sw-error">Виртуальное окружение не найдено. Выполните синхронизацию.</p>:!inventory.consistent?<p className="sw-error">Обнаружены расхождения или незавершённая синхронизация. Проверьте версии и uv.lock.</p>:<p className="sw-positive">Версии найденных пакетов и прямых зависимостей соответствуют uv.lock.</p>}
    <div className="sw-row"><input aria-label="Поиск пакета" placeholder="Поиск пакета…" value={filter} onChange={e=>setFilter(e.target.value)}/><label className="sw-inspector-checkbox"><input type="checkbox" checked={directOnly} onChange={e=>setDirectOnly(e.target.checked)}/> Только прямые</label></div>
    <div className="sw-table-wrap sw-inspector-table"><table><thead><tr><th>Пакет</th><th>Установленная версия</th><th>Версии в uv.lock</th><th>Тип</th><th>Статус</th></tr></thead><tbody>
      {rows.map(p=><tr key={p.name}><td>{p.name}</td><td>{p.version??'—'}</td><td>{p.locked_versions.join(', ')||'—'}</td><td>{p.requirements.runtime&&p.requirements.dev?'Runtime + Dev':p.requirements.runtime?'Runtime':p.requirements.dev?'Dev':'Транзитивная'}</td><td className={p.status==='installed'?'sw-positive':'sw-error'}>{statusLabels[p.status]}</td></tr>)}
    </tbody></table>{!rows.length&&<p className="sw-note">Нет пакетов по выбранному фильтру.</p>}</div>
    {inventory.lock_sha&&<details><summary>SHA256 uv.lock</summary><code className="sw-lock-hash">{inventory.lock_sha}</code></details>}
    <div className="sw-row"><button className="secondary" disabled={disabled||treeLoading||!inventory.lock_sha} onClick={()=>void loadTree()}>{treeLoading?'Чтение…':'Показать дерево uv'}</button><span className="sw-note">uv tree --locked --offline</span></div>
    {treeError&&<p className="sw-error">{treeError}</p>}{tree!==null&&<pre className="sw-project-code">{tree}</pre>}
  </>}
 </section>;
}
