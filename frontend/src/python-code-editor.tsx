import {Component,lazy,Suspense,useState,type ReactNode} from 'react';
import type {PythonEditorProps} from './python-monaco';
const Monaco=lazy(()=>import('./python-monaco'));

function Fallback(props:PythonEditorProps){
  return <label>Python<textarea className="sw-code" spellCheck={false} rows={25} maxLength={65536}
    readOnly={props.disabled} value={props.value} onChange={e=>props.onChange(e.target.value)}/></label>;
}
class EditorBoundary extends Component<{fallback:ReactNode;children:ReactNode},{failed:boolean}>{
  state={failed:false};
  static getDerivedStateFromError(){return {failed:true};}
  render(){return this.state.failed?<><p className="sw-note">Расширенный редактор недоступен. Используется обычное текстовое поле.</p>{this.props.fallback}</>:this.props.children;}
}
export function PythonCodeEditor(props:PythonEditorProps&{documentKey:string}){
  const [expanded,setExpanded]=useState(false);
  const fallback=<Fallback {...props}/>;
  const title=expanded?'Свернуть редактор':'Развернуть редактор';
  return <div className={'sw-code-frame'+(expanded?' is-expanded':'')} onKeyDown={e=>{
    if(expanded&&e.key==='Escape'){e.preventDefault();e.stopPropagation();setExpanded(false);}
  }}>
    <button type="button" className="secondary sw-code-expand" title={title} aria-label={title} aria-pressed={expanded}
      onClick={()=>setExpanded(v=>!v)}>
      <svg width="17" height="17" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        {expanded?<path d="M3 7h4V3m10 4h-4V3M3 13h4v4m10-4h-4v4"/>:<path d="M3 7V3h4m10 4V3h-4M3 13v4h4m10-4v4h-4"/>}
      </svg>
    </button>
    <EditorBoundary key={props.documentKey} fallback={fallback}><Suspense fallback={fallback}><Monaco {...props}/></Suspense></EditorBoundary>
  </div>;
}
