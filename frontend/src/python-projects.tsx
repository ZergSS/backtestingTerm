import {useEffect,useState,useRef,useCallback} from 'react';
import {ProjectFiles} from './project-files';
import {ProjectEnvironmentInspector} from './project-environment-inspector';
import {ProjectChecks} from './project-checks';

type Project={name:string;python:string;dependencies:string[];dev_dependencies?:string[];lock_sha?:string;last_action?:{action:string;package:string;group:string};status:'installing'|'ready'|'failed'|'outdated';error:string|null;path:string;interpreter:string;service:string;pyproject:string;log:string;locked:boolean};
const labels={installing:'Установка зависимостей',ready:'Готово',failed:'Ошибка установки',outdated:'Требуется синхронизация'};
const presets={empty:'',standard:'numpy\npandas',technical:'numpy\npandas\nTA-Lib',backtesting:'numpy\npandas\nbacktesting>=0.6.5,<0.7\nTA-Lib'};
async function request<T>(path='',body?:unknown):Promise<T>{
  const r=await fetch('/api/python-projects'+path,body===undefined?undefined:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const data=await r.json();if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail??data));
  return data as T;
}
export function PythonProjects({onDirty,onConnect}:{onDirty:(value:boolean)=>void;onConnect:(id:string)=>void}){
  const dirty=useRef(false);
  const archiveInput=useRef<HTMLInputElement>(null);
  const [filesDirty,setFilesDirty]=useState(false);
  const setFileDirty=useCallback((value:boolean)=>{dirty.current=value;setFilesDirty(value);onDirty(value);},[onDirty]);
  const [view,setView]=useState<'files'|'environment'|'checks'>('files');
  function select(name:string){if(busy||name===selected)return;if(dirty.current&&!window.confirm('Переключить проект без сохранения файлов?'))return;setFileDirty(false);setSelected(name);setView('files');}
  const [rows,setRows]=useState<Project[]>([]);
  const [selected,setSelected]=useState('');
  const [name,setName]=useState('');
  const [python,setPython]=useState('3.12');
  const [dependencies,setDependencies]=useState(presets.technical);
  const [preset,setPreset]=useState('technical');
  const [pkg,setPkg]=useState('');
  const [group,setGroup]=useState<'runtime'|'dev'>('runtime');
  const [devDependencies,setDevDependencies]=useState('pytest');
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [available,setAvailable]=useState(false);
  const [copied,setCopied]=useState('');
  useEffect(()=>{
    let stop=false,timer:number|undefined;
    async function poll(){try{const data=await request<Project[]>();if(!stop){setRows(data);setAvailable(true);}}
      catch{if(!stop)setAvailable(false);}finally{if(!stop)timer=window.setTimeout(poll,1500);}}
    void poll();return()=>{stop=true;clearTimeout(timer);};
  },[]);
  const project=rows.find(p=>p.name===selected);
  const installing=busy||rows.some(p=>p.status==='installing');
  async function perform(fn:()=>Promise<Project>){setBusy(true);setError('');try{const p=await fn();setSelected(p.name);setRows(old=>[...old.filter(x=>x.name!==p.name),p].sort((a,b)=>a.name.localeCompare(b.name)));}catch(e){setError(e instanceof Error?e.message:String(e));}finally{setBusy(false);}}
  async function importZip(file:File){
    if(installing||filesDirty||!available)return;
    if(file.size>8*1024*1024){setError('ZIP превышает 8 МиБ.');return;}
    await perform(async()=>{
      const r=await fetch('/api/python-projects/import',{method:'POST',headers:{'Content-Type':'application/zip'},body:file});
      const data=await r.json();if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail??data));
      setView('files');return data as Project;
    });
  }
  async function downloadZip(){
    if(!project||installing||filesDirty||project.status!=='ready')return;
    setBusy(true);setError('');
    try{
      const r=await fetch('/api/python-projects/'+encodeURIComponent(project.name)+'/archive');
      if(!r.ok){const data=await r.json();throw Error(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail??data));}
      const url=URL.createObjectURL(await r.blob());
      const a=document.createElement('a');a.href=url;a.download=project.name+'.zip';document.body.appendChild(a);a.click();a.remove();
      window.setTimeout(()=>URL.revokeObjectURL(url),1000);
    }catch(e){setError(e instanceof Error?e.message:String(e));}finally{setBusy(false);}
  }
  function add(){if(!project||!pkg.trim()||installing||filesDirty)return;void perform(async()=>{const p=await request<Project>('/'+project.name+'/packages',{action:'add',package:pkg.trim(),group});setPkg('');return p;});}
  function change(action:'remove'|'sync'|'upgrade'|'upgrade_all',packageName='',targetGroup:'runtime'|'dev'='runtime'){
    if(!project||installing||filesDirty)return;
    const message=action==='remove'?'Удалить зависимость '+packageName+'?':action==='upgrade'?'Обновить '+packageName+' до максимальной совместимой версии?':action==='upgrade_all'?'Обновить все зависимости в пределах ограничений pyproject.toml?':null;
    if(message&&!window.confirm(message))return;
    void perform(()=>request<Project>('/'+project.name+'/packages',{action,package:packageName,group:targetGroup}));
  }
  async function copy(value:string){try{await navigator.clipboard.writeText(value);setCopied(value);window.setTimeout(()=>setCopied(''),1500);}catch{setError('Не удалось скопировать. Выделите путь вручную.');}}
  return <section className="sw-projects">
    <div className="sw-row sw-project-top"><h3>Python-проекты · uv</h3><div className="sw-row"><input ref={archiveInput} type="file" accept=".zip,application/zip" hidden onChange={e=>{const f=e.target.files?.[0];e.target.value='';if(f)void importZip(f);}}/><button className="secondary" disabled={!available||installing||filesDirty} onClick={()=>archiveInput.current?.click()}>Импорт ZIP</button><button onClick={()=>select('')}>+ Создать проект</button></div></div>
    {!available&&<p className="sw-error">Сервис Python-проектов недоступен. Проверьте docker compose ps python-projects.</p>}
    {error&&<p className="sw-error" role="alert">{error}</p>}
    <div className="sw-project-layout">
      <aside className="sw-project-list">
        {rows.length===0&&<p className="sw-note">Нет проектов</p>}
        {rows.map(p=><button key={p.name} className={p.name===selected?'active':'secondary'} onClick={()=>{select(p.name);setError('');}}>
          <strong>{p.name}</strong><small>Python {p.python} · {labels[p.status]}</small></button>)}
      </aside>
      <div className="sw-project-main">
      {!project?<form className="sw-env-job" onSubmit={e=>{e.preventDefault();void perform(()=>request<Project>('',{name,python,dependencies:dependencies.split(/\r?\n/).map(x=>x.trim()).filter(Boolean),dev_dependencies:devDependencies.split(/\r?\n/).map(x=>x.trim()).filter(Boolean)}));}}>
        <h3>Новый Python-проект</h3>
        <div className="sw-fields"><label>Имя проекта<input required pattern="[a-z0-9][a-z0-9-]{0,47}" placeholder="my-strategy" value={name} onChange={e=>setName(e.target.value)}/></label>
        <label>Версия Python<select value={python} onChange={e=>setPython(e.target.value)}>{['3.11','3.12','3.13','3.14'].map(v=><option key={v}>{v}</option>)}</select></label></div>
        <label>Набор библиотек<select value={preset} onChange={e=>{const key=e.target.value as keyof typeof presets;setPreset(key);if(key in presets)setDependencies(presets[key]);}}>
          <option value="empty">Пустой</option><option value="standard">NumPy, Pandas</option><option value="technical">Technical · TA-Lib</option><option value="backtesting">Backtesting.py + TA-Lib</option><option value="custom">Пользовательский</option></select></label>
        <label>Зависимости (по одной на строку)<textarea rows={5} value={dependencies} onChange={e=>{setDependencies(e.target.value);setPreset('custom');}} placeholder="numpy==2.2.6"/></label>
        <label>Зависимости разработки (dev, по одной на строку)<textarea rows={2} placeholder="pytest" value={devDependencies} onChange={e=>setDevDependencies(e.target.value)}/></label>
        <p className="sw-note">uv создаст lock-файл и виртуальное окружение внутри Docker. Выбирайте пакеты с готовыми wheels для указанной версии Python. Подключение проекта к Backtest — отдельный этап.</p>
        <button disabled={!available||installing}>Создать и установить</button>
      </form>:<>
        <div className="sw-row"><h3>{project.name}</h3><button className="secondary" disabled={!available||installing||filesDirty||project.status!=='ready'} onClick={()=>void downloadZip()}>Скачать ZIP</button><span className={'sw-status '+(project.status==='ready'?'completed':project.status==='failed'?'failed':'')}>Python {project.python} · {labels[project.status]}</span></div>
        {project.error&&<p className="sw-error">{project.error}</p>}
        <div className="sw-row"><button className={view==='files'?'active':'secondary'} onClick={()=>setView('files')}>Файлы проекта</button><button className={view==='environment'?'active':'secondary'} onClick={()=>setView('environment')}>Окружение и VS Code</button><button className={view==='checks'?'active':'secondary'} onClick={()=>setView('checks')}>Проверка и Backtest</button></div>
        <div hidden={view!=='files'}><ProjectFiles key={project.name} project={project.name} disabled={project.status==='installing'||!available} onDirty={setFileDirty}/></div>
        {view==='checks'&&<ProjectChecks key={project.name} name={project.name} disabled={filesDirty||project.status!=='ready'||!available} onConnect={onConnect}/>}
        <div hidden={view!=='environment'} className="sw-project-environment">
        <section className="sw-env-job"><h3>Зависимости</h3>{filesDirty&&<p className="sw-note">Сохраните файлы перед изменением зависимостей.</p>}
          <form className="sw-row sw-package-add" onSubmit={e=>{e.preventDefault();add();}}><input aria-label="Имя и версия пакета" placeholder="numpy>=2 или numpy==2.2.6" value={pkg} onChange={e=>setPkg(e.target.value)}/><select aria-label="Группа зависимостей" value={group} onChange={e=>setGroup(e.target.value as 'runtime'|'dev')}><option value="runtime">Runtime</option><option value="dev">Dev (тесты)</option></select><button disabled={installing||filesDirty||!available||!pkg.trim()}>+ Добавить / изменить</button></form>
          {(['runtime','dev'] as const).map(kind=><div key={kind}><h4>{kind==='runtime'?'Runtime · библиотеки стратегии':'Dev · тестирование и разработка'}</h4>
            <div className="sw-project-packages">{(kind==='runtime'?project.dependencies:project.dev_dependencies??[]).length===0&&<p className="sw-note">Нет прямых зависимостей</p>}{(kind==='runtime'?project.dependencies:project.dev_dependencies??[]).map(p=><div key={p} className="sw-row"><code>{p}</code><span className="sw-row"><button className="secondary" disabled={installing||filesDirty||!available} onClick={()=>{setPkg(p);setGroup(kind);}}>Изменить</button><button className="secondary" disabled={installing||filesDirty||!available} onClick={()=>change('upgrade',p,kind)}>Обновить</button><button className="secondary" disabled={installing||filesDirty||!available} onClick={()=>change('remove',p,kind)}>Удалить</button></span></div>)}</div>
          </div>)}
          <div className="sw-row"><button disabled={installing||filesDirty||!available} onClick={()=>change('sync')}>Синхронизировать uv</button><button className="secondary" disabled={installing||filesDirty||!available} onClick={()=>change('upgrade_all')}>Обновить все зависимости</button></div>
          <p className="sw-note">Обновление сохраняет ограничения версий в pyproject.toml. Для изменения закреплённой версии используйте «Изменить». Dev-пакеты устанавливаются в среду разработки, отдельно от runtime.</p>
        </section>
        {view==='environment'&&<ProjectEnvironmentInspector key={project.name} name={project.name} revision={project.status+':'+(project.lock_sha??'')+':'+project.pyproject} disabled={installing||!available}/>}
        <section className="sw-env-job"><h3>Разработка в VS Code</h3>
          <ol><li>Установите расширение Dev Containers в VS Code.</li><li>В корне репозитория выполните <code>docker compose ps python-projects</code>.</li><li>В VS Code: F1 → Dev Containers: Attach to Running Container… → контейнер сервиса <code>python-projects</code>.</li><li>File → Open Folder… → путь ниже.</li></ol>
          <label>Папка проекта<div className="sw-row"><input readOnly value={project.path}/><button className="secondary" onClick={()=>void copy(project.path)}>{copied===project.path?'Скопировано':'Копировать'}</button></div></label>
          <label>Python interpreter<div className="sw-row"><input readOnly value={project.interpreter}/><button className="secondary" onClick={()=>void copy(project.interpreter)}>{copied===project.interpreter?'Скопировано':'Копировать'}</button></div></label>
          <p className="sw-note">SDK для подсказок VS Code: /opt/zergs-sdk (python.analysis.extraPaths). Не подключайтесь к python-controller. Файлы сохраняются в Docker volume; после изменения зависимостей в VS Code нажмите «Синхронизировать uv». Не запускайте одновременно установку из терминала и браузера.</p>
        </section>
        <details open><summary>pyproject.toml · {project.locked?'uv.lock присутствует':'uv.lock ещё не создан'}</summary><pre className="sw-project-code">{project.pyproject}</pre></details>
        <details open={project.status==='failed'||project.status==='installing'}><summary>Журнал uv</summary><pre className="sw-project-code">{project.log||'Нет вывода'}</pre></details>
        </div>
      </>}
      </div>
    </div>
  </section>;
}
