import {useEffect,useRef,useState} from 'react';
import * as monaco from 'monaco-editor/esm/vs/editor/editor.api';
import 'monaco-editor/esm/vs/editor/editor.all.js';
import 'monaco-editor/esm/vs/basic-languages/python/python.contribution.js';
import EditorWorker from 'monaco-editor/esm/vs/editor/editor.worker.js?worker';
import {MAX_PYTHON_SOURCE,pythonTemplates,sdkHints} from './python-sdk-assist';

(globalThis as typeof globalThis & {MonacoEnvironment?:{getWorker:()=>Worker}}).MonacoEnvironment={getWorker:()=>new EditorWorker()};

export type PythonEditorProps={value:string;disabled:boolean;onChange:(source:string)=>void;onSave:()=>void};
type Diagnostic={message:string;line:number;column:number;end_line:number;end_column:number};
type SyntaxResult={valid:boolean;diagnostics:Diagnostic[]};

function marker(model:monaco.editor.ITextModel,d:Diagnostic):monaco.editor.IMarkerData{
  const clamp=(n:number,min:number,max:number)=>Math.max(min,Math.min(max,n));
  const line=clamp(d.line,1,model.getLineCount());
  const endLine=clamp(d.end_line,line,model.getLineCount());
  const column=clamp(d.column,1,model.getLineMaxColumn(line));
  const endColumn=clamp(d.end_column,endLine===line?column:1,model.getLineMaxColumn(endLine));
  return {severity:monaco.MarkerSeverity.Error,message:d.message,startLineNumber:line,startColumn:column,
    endLineNumber:endLine,endColumn:endColumn};
}

export default function PythonMonaco(props:PythonEditorProps){
  const host=useRef<HTMLDivElement>(null);
  const instance=useRef<monaco.editor.IStandaloneCodeEditor|null>(null);
  const current=useRef(props);current.current=props;
  const syncing=useRef(false);
  const accepted=useRef(props.value);
  const [syntax,setSyntax]=useState('Проверка синтаксиса…');
  const [diagnostics,setDiagnostics]=useState<Diagnostic[]>([]);
  const [limit,setLimit]=useState(false);
  useEffect(()=>{
    if(!host.current)return;
    const model=monaco.editor.createModel(current.current.value,'python');
    const editor=monaco.editor.create(host.current,{
      model,theme:'vs-dark',automaticLayout:true,readOnly:current.current.disabled,
      ariaLabel:'Исходный код Python',fontSize:13,lineHeight:21,tabSize:4,insertSpaces:true,
      lineNumbers:'on',minimap:{enabled:false},scrollBeyondLastLine:false,wordWrap:'on',
      bracketPairColorization:{enabled:true},renderValidationDecorations:'on',
      suggest:{showWords:true},quickSuggestions:{other:true,comments:false,strings:false},
    });
    instance.current=editor;
    const provider=monaco.languages.registerCompletionItemProvider('python',{
      triggerCharacters:['.'],
      provideCompletionItems(candidate,position){
        if(candidate!==model)return {suggestions:[]};
        const word=model.getWordUntilPosition(position);
        const range=new monaco.Range(position.lineNumber,word.startColumn,position.lineNumber,word.endColumn);
        const before=model.getLineContent(position.lineNumber).slice(0,position.column-1);
        return {suggestions:sdkHints(before).map(h=>({label:h.label,detail:h.detail,
          insertText:h.insert??h.label,kind:h.snippet?monaco.languages.CompletionItemKind.Snippet:monaco.languages.CompletionItemKind.Field,
          insertTextRules:h.snippet?monaco.languages.CompletionItemInsertTextRule.InsertAsSnippet:undefined,range}))};
      },
    });
    const subscription=model.onDidChangeContent(()=>{
      if(syncing.current)return;
      const next=model.getValue();
      if(next.length>MAX_PYTHON_SOURCE){
        syncing.current=true;
        model.setValue(accepted.current);
        syncing.current=false;
        setLimit(true);return;
      }
      accepted.current=next;setLimit(false);current.current.onChange(next);
    });
    editor.addCommand(monaco.KeyMod.CtrlCmd|monaco.KeyCode.KeyS,()=>{
      if(!current.current.disabled)current.current.onSave();
    });
    return ()=>{
      subscription.dispose();provider.dispose();editor.dispose();model.dispose();instance.current=null;
    };
  },[]);
  useEffect(()=>{
    const model=instance.current?.getModel();
    if(model&&model.getValue()!==props.value){
      syncing.current=true;accepted.current=props.value;model.setValue(props.value);syncing.current=false;
    }
  },[props.value]);
  useEffect(()=>instance.current?.updateOptions({readOnly:props.disabled}),[props.disabled]);
  useEffect(()=>{
    const value=props.value,controller=new AbortController();
    const model=instance.current?.getModel();
    if(model)monaco.editor.setModelMarkers(model,'python-syntax',[]);
    setDiagnostics([]);setSyntax('Проверка синтаксиса…');
    const timer=window.setTimeout(async()=>{
      try{
        const response=await fetch('/api/strategies/python/validate',{method:'POST',
          headers:{'Content-Type':'application/json'},body:JSON.stringify({source:value}),signal:controller.signal});
        if(!response.ok)throw Error('HTTP '+response.status);
        const data:SyntaxResult=await response.json();
        if(controller.signal.aborted||!model||model.isDisposed()||model.getValue()!==value)return;
        setDiagnostics(data.diagnostics);
        setSyntax(data.valid?'Синтаксис корректен':'Ошибка синтаксиса');
        monaco.editor.setModelMarkers(model,'python-syntax',data.diagnostics.map(d=>marker(model,d)));
      }catch{
        if(!controller.signal.aborted)setSyntax('Проверка синтаксиса недоступна');
      }
    },600);
    return()=>{clearTimeout(timer);controller.abort();};
  },[props.value]);
  function applyTemplate(key:string){
    const source=pythonTemplates[key]?.source;
    if(!source||props.disabled||!window.confirm('Заменить текущий код выбранным шаблоном?'))return;
    const editor=instance.current,model=editor?.getModel();
    if(editor&&model){editor.pushUndoStop();editor.executeEdits('template',[{range:model.getFullModelRange(),text:source}]);editor.pushUndoStop();editor.focus();}
  }
  return <section className="sw-python">
    <div className="sw-row sw-python-tools">
      <strong>Python</strong>
      <select aria-label="Шаблон Python-стратегии" disabled={props.disabled} value="" onChange={e=>applyTemplate(e.target.value)}>
        <option value="">Вставить шаблон…</option>
        {Object.entries(pythonTemplates).map(([key,t])=><option key={key} value={key}>{t.title}</option>)}
      </select>
      <span className="sw-note">{props.value.length.toLocaleString('ru-RU')} / {MAX_PYTHON_SOURCE.toLocaleString('ru-RU')} симв.</span>
    </div>
    <div className="sw-monaco" ref={host} onKeyDown={e=>e.stopPropagation()}/>
    <div className="sw-row"><span role="status" className={diagnostics.length?'sw-error':'sw-note'}>{limit?'Достигнут лимит исходного кода.':syntax}</span>
      <span className="sw-note">Ctrl+Space — подсказки SDK · Ctrl+F — поиск · Ctrl+S — сохранить</span></div>
    {diagnostics.map((d,i)=><button type="button" className="secondary sw-diagnostic" key={i} onClick={()=>{
      const editor=instance.current,model=editor?.getModel();if(editor&&model){const m=marker(model,d);editor.setPosition({lineNumber:m.startLineNumber,column:m.startColumn});editor.revealLineInCenter(m.startLineNumber);editor.focus();}
    }}>Строка {d.line}, столбец {d.column}: {d.message}</button>)}
  </section>;
}
