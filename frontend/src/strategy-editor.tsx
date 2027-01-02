import {type Dispatch,type SetStateAction} from 'react';
import {PythonCodeEditor} from './python-code-editor';
import {type Definition,type Draft,type PythonEnvironment,type Operand,type Indicator,type Condition,type Group,type RuleKey,condition,frames,indicatorKinds,availableIndicatorKinds,indicatorLabel,indicatorOperand,operators,priceFields,references,rules,changeIndicatorKind} from './strategy-model';

const paramLabels:Record<string,string>={period:'Период',fast:'Быстрый',slow:'Медленный',signal:'Сигнал',adx_period:'ADX',multiplier:'Множитель',tenkan:'Tenkan',kijun:'Kijun',span_b:'Span B',displacement:'Сдвиг'};
function OperandEditor({value,indicators,onChange}:{value:Operand;indicators:Indicator[];onChange:(o:Operand)=>void}){
  const found=value.kind==='indicator'?indicators.find(i=>i.id===value.indicator_id):undefined;
  return <div className="sw-operand"><select aria-label="Тип операнда" value={value.kind} onChange={e=>onChange(e.target.value==='price'?{kind:'price',field:'close'}:e.target.value==='constant'?{kind:'constant',value:0}:indicatorOperand(indicators[0]))}>
    <option value="price">Цена / объём</option><option value="constant">Число</option><option value="indicator" disabled={!indicators.length}>Индикатор</option>
  </select>{value.kind==='price'?<select aria-label="Поле свечи" value={value.field} onChange={e=>onChange({...value,field:e.target.value})}>{priceFields.map(f=><option key={f}>{f}</option>)}</select>:value.kind==='constant'?<input aria-label="Значение" type="number" step="any" value={value.value} onChange={e=>onChange({...value,value:Number(e.target.value)})}/>:<>
    <select aria-label="Индикатор" value={value.indicator_id} onChange={e=>{const i=indicators.find(x=>x.id===e.target.value);if(i)onChange(indicatorOperand(i));}}>{!found&&<option value={value.indicator_id}>Нет: {value.indicator_id}</option>}{indicators.map(i=><option key={i.id} value={i.id}>{i.id} · {indicatorLabel(i.kind)}</option>)}</select>
    <select aria-label="Линия" value={value.line} onChange={e=>onChange({...value,line:e.target.value})}>{(found?indicatorKinds[found.kind]?.lines:[])?.map(l=><option key={l}>{l}</option>)}</select></>}
  </div>;
}
function GroupEditor({title,group,disabled,indicators,onChange}:{title:string;group:Group|null;disabled?:boolean;indicators:Indicator[];onChange:(g:Group|null)=>void}){
  const patch=(i:number,partial:Partial<Condition>)=>group&&onChange({...group,conditions:group.conditions.map((c,j)=>i===j?{...c,...partial}:c)});
  return <section className="sw-rule"><div className="sw-row"><strong>{title}</strong><label className="sw-check"><input type="checkbox" checked={!!group} disabled={disabled} onChange={e=>onChange(e.target.checked?{match:'all',conditions:[condition()]}:null)}/> Использовать</label></div>
    {group&&<><select aria-label={title+' логика'} value={group.match} onChange={e=>onChange({...group,match:e.target.value as Group['match']})}><option value="all">Все условия (AND)</option><option value="any">Любое условие (OR)</option></select>
    {group.conditions.map((c,i)=><div className="sw-condition" key={i}><OperandEditor value={c.left} indicators={indicators} onChange={left=>patch(i,{left})}/><select aria-label="Оператор" value={c.operator} onChange={e=>patch(i,{operator:e.target.value})}>{operators.map(([o,l])=><option key={o} value={o}>{l}</option>)}</select><OperandEditor value={c.right} indicators={indicators} onChange={right=>patch(i,{right})}/><button type="button" className="secondary" aria-label="Удалить условие" disabled={group.conditions.length===1} onClick={()=>onChange({...group,conditions:group.conditions.filter((_,j)=>i!==j)})}>×</button></div>)}
    <button type="button" className="secondary" disabled={group.conditions.length>=20} onClick={()=>onChange({...group,conditions:[...group.conditions,condition()]})}>+ Условие</button></>}
  </section>;
}
export function StrategyEditor({draft,setDraft,disabled,documentKey,onSave,environments}:{draft:Draft;setDraft:Dispatch<SetStateAction<Draft>>;disabled:boolean;documentKey:string;onSave:()=>void;environments:PythonEnvironment[]}){
  const base=draft.kind==='visual'?draft.definition:draft;
  function setBase(patch:Partial<typeof base>){setDraft(d=>d.kind==='visual'?{...d,definition:{...d.definition,...patch}}:{...d,...patch});}
  const def=draft.kind==='visual'?draft.definition:null;
  function update(patch:Partial<Definition>){setDraft(d=>d.kind==='visual'?{...d,definition:{...d.definition,...patch}}:d);}
  function setGroup(key:RuleKey,group:Group|null){const patch:Partial<Definition>={[key]:group};if(!group&&key==='long_entry')patch.long_exit=null;if(!group&&key==='short_entry')patch.short_exit=null;update(patch);}
  return <fieldset className="sw-editor" disabled={disabled&&draft.kind==='visual'}>
    <div className="sw-fields"><label>Название<input disabled={disabled} maxLength={100} value={base.name} onChange={e=>setBase({name:e.target.value})}/></label>
    <label>Таймфрейм сигнала<select disabled={disabled} value={base.signal_timeframe} onChange={e=>setBase({signal_timeframe:e.target.value})}>{!frames.includes(base.signal_timeframe)&&<option>{base.signal_timeframe}</option>}{frames.map(f=><option key={f}>{f}</option>)}</select></label></div>
    <label>Описание<textarea disabled={disabled} rows={2} maxLength={2000} value={base.description} onChange={e=>setBase({description:e.target.value})}/></label>
    <label className="sw-check"><input type="checkbox" disabled={disabled} checked={base.require_full_coverage} onChange={e=>setBase({require_full_coverage:e.target.checked})}/> Только полностью покрытые свечи сигнала</label>
    {draft.kind==='python'?<><label>Python-окружение<select disabled={disabled||!!draft.project_snapshot} value={draft.environment_image??''} onChange={e=>{
      const image=e.target.value||null;setDraft(d=>d.kind==='python'?{...d,environment_image:image}:d);
    }}><option value="">Базовый SDK (без дополнительных библиотек)</option>
      {draft.environment_image&&!environments.some(p=>p.image_id===draft.environment_image)&&<option value={draft.environment_image}>Недоступно · {draft.environment_image.slice(7,19)}</option>}
      {environments.filter(p=>!p.project_sha||p.image_id===draft.environment_image).map(p=><option key={p.image_id} value={p.image_id}>{p.name} · {p.image_id.slice(7,19)}</option>)}
    </select></label>
    {environments.find(p=>p.image_id===draft.environment_image)&&<p className="sw-note">{environments.find(p=>p.image_id===draft.environment_image)?.requirements.join(' · ')}</p>}
    {draft.parameters&&Object.keys(draft.parameters).length>0&&<div className="sw-row"><span>Параметры версии: {Object.entries(draft.parameters).map(([k,v])=>k+"="+v.value+" ("+v.value_type+")").join("; ")}</span><button type="button" className="secondary" disabled={disabled} onClick={()=>setDraft(d=>d.kind==="python"?{...d,parameters:{}}:d)}>Сбросить параметры</button></div>}{draft.project_snapshot?<p className="sw-note">Движок: {draft.engine==='backtesting'?'Backtesting.py':'Zergs SDK'}. Подключён неизменяемый снимок {draft.project_snapshot}. Изменения кода — в Python-проекте, затем повторная проверка и подключение.</p>:<p className="sw-note">Python SDK: код выполняется через локальный изолированный брокер. Сохраняйте версию перед запуском.</p>}<PythonCodeEditor documentKey={documentKey} value={draft.source} disabled={disabled||!!draft.project_snapshot} onSave={onSave} onChange={source=>setDraft(d=>d.kind==='python'?{...d,source}:d)}/></>:def&&<>
      <div className="sw-row"><h3>Индикаторы</h3><button type="button" className="secondary" disabled={def.indicators.length>=14} onClick={()=>{let n=1;while(def.indicators.some(i=>i.id==='i'+n))n++;update({indicators:[...def.indicators,{id:'i'+n,kind:'ema',period:20}]});}}>+ Индикатор</button></div>
      {def.indicators.map(i=><div className="sw-indicator" key={i.id}><b>{i.id}</b><select aria-label={i.id+' тип'} value={i.kind} title="При смене типа ссылки в условиях сохраняются. Недоступные линии заменяются первой линией нового индикатора." onChange={e=>{const kind=e.target.value;setDraft(d=>d.kind==='visual'?{...d,definition:changeIndicatorKind(d.definition,i.id,kind)}:d);}}>{[...availableIndicatorKinds,...(availableIndicatorKinds.includes(i.kind)?[]:[i.kind])].map(k=><option key={k} value={k}>{indicatorLabel(k)}</option>)}</select>
        {Object.entries(indicatorKinds[i.kind]?.params??{}).map(([k,v])=><label key={k}>{paramLabels[k]??k}<input type="number" min={k==='multiplier'?0:1} max={k==='multiplier'?20:500} step={k==='multiplier'?'any':1} value={i[k]??v} onChange={e=>update({indicators:def.indicators.map(x=>x.id===i.id?{...x,[k]:Number(e.target.value)}:x)})}/></label>)}
        <button type="button" className="secondary" aria-label={'Удалить '+i.id} disabled={references(def,i.id)} title={references(def,i.id)?'Сначала удалите ссылки из условий':'Удалить индикатор'} onClick={()=>update({indicators:def.indicators.filter(x=>x.id!==i.id)})}>×</button></div>)}
      {def.indicators.some(i=>references(def,i.id))&&<p className="sw-note">При смене типа индикатора условия сохраняются. Если прежней линии нет, будет выбрана первая линия нового индикатора — проверьте условия перед сохранением.</p>}
      {def.indicators.some(i=>i.kind==="delta_estimate"||i.kind==="cvd_estimate")&&<p className="sw-note">Сохранённая прежняя оценка OHLCV. Это не фактическая Delta; новые стратегии не предлагают этот тип.</p>}
      <h3>Правила входа и выхода</h3>
      {rules.map(([key,title])=><GroupEditor key={key} title={title} group={def[key]} disabled={key==='long_exit'&&!def.long_entry||key==='short_exit'&&!def.short_entry} indicators={def.indicators} onChange={g=>setGroup(key,g)}/>)}
      <h3>Размер позиции и защита</h3><div className="sw-fields">{([['margin','Маржа'],['leverage','Плечо'],['stop_loss_pct','SL, % цены'],['take_profit_pct','TP, % цены']] as const).map(([key,title])=><label key={key}>{title}<input type="number" step={key==='leverage'?1:'any'} min={key==='leverage'?1:0} value={def.risk[key]??''} placeholder={key.endsWith('_pct')?'Не задано':''} onChange={e=>update({risk:{...def.risk,[key]:key==='leverage'?Number(e.target.value):e.target.value||null}})}/></label>)}</div>
    </>}
  </fieldset>;
}
