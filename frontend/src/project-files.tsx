import {Component,lazy,Suspense,useEffect,useRef,useState,type ReactNode} from 'react';
import type {ProjectEditorProps} from './project-monaco';
const Monaco=lazy(()=>import('./project-monaco'));
type Entry={path:string;kind:'file'|'directory';read_only:boolean;size?:number};
type FileData={path:string;content:string;revision:string;read_only:boolean};
type Buffer=FileData&{draft:string};
type Tree={entries:Entry[];truncated:boolean};
const dirty=(f:Buffer)=>f.draft!==f.content;
const within=(path:string,root:string)=>path===root||path.startsWith(root+'/');
const base=(path:string)=>path.split('/').at(-1)??path;
const parent=(path:string)=>path.split('/').slice(0,-1).join('/');
const MAX=256*1024;
async function request<T>(project:string,path:string,method='GET',body?:unknown):Promise<T>{
 const r=await fetch('/api/python-projects/'+encodeURIComponent(project)+path,{method,headers:body?{'Content-Type':'application/json'}:undefined,body:body?JSON.stringify(body):undefined});
 const data=await r.json();if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:JSON.stringify(data.detail??data));return data as T;
}
class Boundary extends Component<{fallback:ReactNode;children:ReactNode},{failed:boolean}>{
 state={failed:false};static getDerivedStateFromError(){return {failed:true};}
 render(){return this.state.failed?this.props.fallback:this.props.children;}
}
export function ProjectFiles({project,disabled,onDirty}:{project:string;disabled:boolean;onDirty:(value:boolean)=>void}){
 const [entries,setEntries]=useState<Entry[]>([]),[truncated,setTruncated]=useState(false);
 const [tabs,setTabs]=useState<Buffer[]>([]),[active,setActive]=useState(''),[selected,setSelected]=useState('');
 const [collapsed,setCollapsed]=useState<string[]>([]),[busy,setBusy]=useState(false),[error,setError]=useState(''),[status,setStatus]=useState('');
 const [expanded,setExpanded]=useState(false);
 const lock=useRef(false);
 const current=tabs.find(t=>t.path===active),anyDirty=tabs.some(dirty);
 useEffect(()=>{onDirty(anyDirty);},[anyDirty,onDirty]);
 useEffect(()=>()=>onDirty(false),[onDirty]);
 useEffect(()=>{if(!anyDirty)return;const fn=(e:BeforeUnloadEvent)=>{e.preventDefault();e.returnValue='';};window.addEventListener('beforeunload',fn);return()=>window.removeEventListener('beforeunload',fn);},[anyDirty]);
 async function refresh(){const tree=await request<Tree>(project,'/tree');setEntries(tree.entries);setTruncated(tree.truncated);}
 useEffect(()=>{let mounted=true;request<Tree>(project,'/tree').then(t=>{if(mounted){setEntries(t.entries);setTruncated(t.truncated);}}).catch(e=>{if(mounted)setError(String(e));});return()=>{mounted=false;};},[project]);
 async function run(fn:()=>Promise<void>){if(lock.current)return;lock.current=true;setBusy(true);setError('');setStatus('');try{await fn();}catch(e){setError(e instanceof Error?e.message:String(e));}finally{lock.current=false;setBusy(false);}}
 async function read(path:string){return request<FileData>(project,'/file?path='+encodeURIComponent(path));}
 function open(path:string){setSelected(path);if(tabs.some(t=>t.path===path)){setActive(path);return;}void run(async()=>{if(tabs.length>=24)throw Error('Закройте одну из 24 вкладок.');const data=await read(path);setTabs(old=>[...old,{...data,draft:data.content}]);setActive(path);});}
 function close(path:string){if(busy)return;const tab=tabs.find(t=>t.path===path);if(tab&&dirty(tab)&&!window.confirm('Закрыть файл без сохранения?'))return;const next=tabs.filter(t=>t.path!==path);setTabs(next);if(active===path)setActive(next.at(-1)?.path??'');}
 async function saveOne(tab:Buffer){if(tab.read_only||!dirty(tab))return;const bytes=new TextEncoder().encode(tab.draft).length;if(bytes>MAX)throw Error('Файл превышает 256 КиБ.');
  const saved=await request<FileData>(project,'/file','PUT',{path:tab.path,content:tab.draft,revision:tab.revision});
  setTabs(old=>old.map(t=>t.path===saved.path?{...saved,draft:t.draft}:t));}
 function save(all=false){if(disabled||busy)return;void run(async()=>{for(const t of all?tabs:current?[current]:[])await saveOne(t);setStatus('Сохранено');await refresh();});}
 function reload(){if(!current||busy)return;if(dirty(current)&&!window.confirm('Заменить несохранённый текст версией с диска?'))return;void run(async()=>{const data=await read(current.path);setTabs(old=>old.map(t=>t.path===data.path?{...data,draft:data.content}:t));setStatus('Загружена версия с диска');await refresh();});}
 function create(kind:'create'|'mkdir'){if(disabled||busy)return;const chosen=entries.find(e=>e.path===selected);const folder=chosen?.kind==='directory'?chosen.path:chosen?parent(chosen.path):'';
  const input=window.prompt(kind==='create'?'Путь нового файла относительно проекта':'Путь новой папки относительно проекта',folder?folder+'/':'');if(!input?.trim())return;
  const path=input.trim();void run(async()=>{await request(project,'/files','POST',{action:kind,path});await refresh();setCollapsed(old=>old.filter(c=>!within(path,c)));setSelected(path);
    if(kind==='create'&&tabs.length<24){const data=await read(path);setTabs(old=>[...old,{...data,draft:data.content}]);setActive(path);}});}
 function modify(action:'rename'|'delete'){
  if(disabled||busy)return;const entry=entries.find(e=>e.path===selected);if(!entry)return;
  if(tabs.some(t=>within(t.path,entry.path)&&dirty(t))){setError('Сначала сохраните или закройте изменённые файлы.');return;}
  if(action==='delete'&&!window.confirm('Удалить '+entry.path+'? Папка должна быть пустой.'))return;
  const target=action==='rename'?window.prompt('Новый путь относительно проекта',entry.path):null;if(action==='rename'&&(!target?.trim()||target.trim()===entry.path))return;
  void run(async()=>{const revision=entry.kind==='file'?(tabs.find(t=>t.path===entry.path)?.revision??(await read(entry.path)).revision):undefined;await request(project,'/files','POST',{action,path:entry.path,target:target?.trim(),revision});
    setTabs(old=>old.filter(t=>!within(t.path,entry.path)));if(within(active,entry.path))setActive('');setSelected(target?.trim()??'');await refresh();});}
 const protectedEntry=['pyproject.toml','uv.lock','.python-version'].includes(selected);
 const props:ProjectEditorProps|undefined=current?{path:current.path,openPaths:tabs.map(t=>t.path),value:current.draft,readOnly:disabled||busy||current.read_only,onChange:value=>setTabs(old=>old.map(t=>t.path===active?{...t,draft:value}:t)),onSave:()=>save()}:undefined;
 const fallback=props?<textarea className="sw-project-textarea" value={props.value} readOnly={props.readOnly} onChange={e=>props.onChange(e.target.value)} onKeyDown={e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='s'){e.preventDefault();props.onSave();}e.stopPropagation();}}/>:null;
 const entryKinds=new Map(entries.map(e=>[e.path,e.kind]));
 const sorted=[...entries].sort((a,b)=>{const ap=a.path.split('/'),bp=b.path.split('/');for(let i=0;i<Math.min(ap.length,bp.length);i++){if(ap[i]!==bp[i]){const aa=ap.slice(0,i+1).join('/'),bb=bp.slice(0,i+1).join('/');const ad=entryKinds.get(aa)==='directory',bd=entryKinds.get(bb)==='directory';return ad!==bd?(ad?-1:1):ap[i].localeCompare(bp[i]);}}return ap.length-bp.length;});
 return <section className={'sw-project-ide'+(expanded?' sw-project-ide-expanded':'')} onKeyDown={e=>{if(expanded&&e.key==='Escape'){e.stopPropagation();setExpanded(false);}}}>
  <div className="sw-row sw-project-toolbar"><strong>Файлы проекта</strong><button className="secondary" disabled={busy} onClick={()=>void run(refresh)}>↻ Обновить дерево</button><button disabled={disabled||busy||!current||!dirty(current)} onClick={()=>save()}>Сохранить</button><button className="secondary" disabled={disabled||busy||!anyDirty} onClick={()=>save(true)}>Сохранить всё</button><button className="secondary" onClick={()=>setExpanded(v=>!v)}>{expanded?'Свернуть':'⛶ Развернуть'}</button></div>
  {error&&<p className="sw-error" role="alert">{error}</p>}{truncated&&<p className="sw-note">Дерево ограничено 1500 записями / 12 уровнями.</p>}
  <div className="sw-project-ide-grid">
   <aside className="sw-project-tree"><div className="sw-row"><button disabled={disabled||busy} title="Новый файл" onClick={()=>create('create')}>+ Файл</button><button disabled={disabled||busy} title="Новая папка" onClick={()=>create('mkdir')}>+ Папка</button></div>
    <div className="sw-row"><button className="secondary" disabled={disabled||busy||!selected||protectedEntry} onClick={()=>modify('rename')}>Переименовать</button><button className="secondary sw-delete" disabled={disabled||busy||!selected||protectedEntry} onClick={()=>modify('delete')}>Удалить</button></div>
    <div className="sw-project-tree-items">{sorted.filter(e=>!collapsed.some(c=>e.path.startsWith(c+'/'))).map(e=><button key={e.path} title={e.path} className={selected===e.path?'active':'secondary'} style={{paddingLeft:8+12*(e.path.split('/').length-1)}} onClick={()=>{if(e.kind==='directory'){setSelected(e.path);setCollapsed(old=>old.includes(e.path)?old.filter(x=>x!==e.path):[...old,e.path]);}else if(!busy)open(e.path);}}>{e.kind==='directory'?(collapsed.includes(e.path)?'▸ ':'▾ '):'· '}{base(e.path)}{tabs.some(t=>t.path===e.path&&dirty(t))?' *':''}</button>)}</div>
   </aside>
   <div className="sw-project-editor-area"><div className="sw-project-tabs">{tabs.map(t=><div key={t.path} className={active===t.path?'active':''}><button className="secondary" title={t.path} disabled={busy} onClick={()=>{setActive(t.path);setSelected(t.path);}}>{base(t.path)}{dirty(t)?' ●':''}</button><button className="secondary" aria-label={'Закрыть '+t.path} disabled={busy} onClick={()=>close(t.path)}>×</button></div>)}</div>
    {props?<><div className="sw-row sw-project-filebar"><code>{active}</code><button className="secondary" disabled={busy} onClick={reload}>Загрузить с диска</button>{current?.read_only&&<span className="sw-note">Только чтение</span>}</div><Boundary fallback={fallback}><Suspense fallback={fallback}><Monaco {...props}/></Suspense></Boundary></>:<div className="sw-project-empty">Выберите файл в дереве или создайте новый.</div>}
    <div className="sw-row"><span className="sw-note">{status||'Ctrl+S — сохранить · Ctrl+F — поиск'}</span>{current&&<span className="sw-note">{new TextEncoder().encode(current.draft).length.toLocaleString('ru-RU')} / 262 144 Б</span>}</div>
   </div>
  </div>
 </section>;
}
