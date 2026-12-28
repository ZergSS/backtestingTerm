import {useEffect,useRef} from 'react';
import * as monaco from 'monaco-editor/esm/vs/editor/editor.api';
import 'monaco-editor/esm/vs/editor/editor.all.js';
import 'monaco-editor/esm/vs/basic-languages/python/python.contribution.js';
import 'monaco-editor/esm/vs/basic-languages/markdown/markdown.contribution.js';
import 'monaco-editor/esm/vs/basic-languages/yaml/yaml.contribution.js';
import 'monaco-editor/esm/vs/basic-languages/ini/ini.contribution.js';
import EditorWorker from 'monaco-editor/esm/vs/editor/editor.worker.js?worker';

(globalThis as typeof globalThis & {MonacoEnvironment?:{getWorker:()=>Worker}}).MonacoEnvironment={getWorker:()=>new EditorWorker()};
export type ProjectEditorProps={path:string;openPaths:string[];value:string;readOnly:boolean;onChange:(value:string)=>void;onSave:()=>void};
function language(path:string){return path.endsWith('.py')||path.endsWith('.pyi')?'python':path.endsWith('.md')?'markdown':/\.ya?ml$/.test(path)?'yaml':/\.(toml|ini|cfg|lock)$/.test(path)?'ini':'plaintext';}

export default function ProjectMonaco(props:ProjectEditorProps){
 const host=useRef<HTMLDivElement>(null),editor=useRef<monaco.editor.IStandaloneCodeEditor|null>(null);
 const models=useRef(new Map<string,monaco.editor.ITextModel>()),view=useRef(new Map<string,monaco.editor.ICodeEditorViewState|null>());
 const current=useRef(props);current.current=props;
 const switching=useRef(false),active=useRef('');
 useEffect(()=>{
  if(!host.current)return;
  const e=monaco.editor.create(host.current,{theme:'vs-dark',model:null,automaticLayout:true,fontSize:13,lineHeight:21,tabSize:4,insertSpaces:true,minimap:{enabled:false},scrollBeyondLastLine:false,wordWrap:'on'});
  editor.current=e;active.current='';
  const sub=e.onDidChangeModelContent(()=>{if(!switching.current)current.current.onChange(e.getValue());});
  e.addCommand(monaco.KeyMod.CtrlCmd|monaco.KeyCode.KeyS,()=>current.current.onSave());
  return()=>{sub.dispose();e.dispose();models.current.forEach(m=>m.dispose());models.current.clear();view.current.clear();active.current='';editor.current=null;};
 },[]);
 useEffect(()=>{
  const e=editor.current;if(!e)return;
  switching.current=true;
  if(active.current!==props.path){
   if(active.current)view.current.set(active.current,e.saveViewState());
   let m=models.current.get(props.path);
   if(!m){m=monaco.editor.createModel(props.value,language(props.path));models.current.set(props.path,m);}
   if(m.getValue()!==props.value)m.setValue(props.value);
   e.setModel(m);const previous=view.current.get(props.path);if(previous)e.restoreViewState(previous);
   active.current=props.path;
  }else if(e.getValue()!==props.value)e.setValue(props.value);
  e.updateOptions({readOnly:props.readOnly});
  switching.current=false;
 },[props.path,props.value,props.readOnly]);
 useEffect(()=>{const paths=new Set(props.openPaths);for(const [path,m] of models.current){if(!paths.has(path)&&editor.current?.getModel()!==m){m.dispose();models.current.delete(path);view.current.delete(path);}}},[props.openPaths]);
 return <div className="sw-project-monaco" ref={host} onKeyDown={e=>e.stopPropagation()}/>;
}
