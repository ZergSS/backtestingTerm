import {Component,lazy,Suspense,type ReactNode} from 'react';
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
export function PythonCodeEditor(props:PythonEditorProps){
  const fallback=<Fallback {...props}/>;
  return <EditorBoundary fallback={fallback}><Suspense fallback={fallback}><Monaco {...props}/></Suspense></EditorBoundary>;
}
