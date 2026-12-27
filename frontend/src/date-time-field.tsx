import {useEffect,useRef,useState} from 'react';

type Props={value:string;onChange:(value:string)=>void;max?:string;required?:boolean;autoFocus?:boolean};
const pad=(n:number)=>String(n).padStart(2,'0');
const dateKey=(year:number,month:number,day:number)=>year+'-'+pad(month+1)+'-'+pad(day);

export function DateTimeField({value,onChange,max,required,autoFocus}:Props){
  const [open,setOpen]=useState(false);
  const [draft,setDraft]=useState(value.replace("T"," "));
  useEffect(()=>setDraft(value.replace("T"," ")),[value]);
  function validDateTime(raw:string){
    const normalized=raw.trim().replace(" ","T");
    if(!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(normalized))return null;
    const [y,m,d,h,min]=normalized.match(/\d+/g)!.map(Number);
    if(y<1000||m<1||m>12||d<1||d>new Date(y,m,0).getDate()||h>23||min>59)return null;
    if(max&&normalized>max)return null;
    return normalized;
  }
  const [month,setMonth]=useState(()=>new Date());
  const root=useRef<HTMLSpanElement>(null);
  const trigger=useRef<HTMLButtonElement>(null);
  function show(){
    const match=/^(\d{4})-(\d{2})/.exec(value);
    const d=match?new Date(Number(match[1]),Number(match[2])-1,1):new Date();
    setMonth(new Date(d.getFullYear(),d.getMonth(),1));setOpen(true);
  }
  useEffect(()=>{
    if(!open)return;
    const outside=(e:PointerEvent)=>{if(e.target instanceof Node&&!root.current?.contains(e.target))setOpen(false);};
    const escape=(e:KeyboardEvent)=>{if(e.key==='Escape'){e.stopPropagation();setOpen(false);trigger.current?.focus();}};
    document.addEventListener('pointerdown',outside,true);
    document.addEventListener('keydown',escape,true);
    return()=>{document.removeEventListener('pointerdown',outside,true);document.removeEventListener('keydown',escape,true);};
  },[open]);
  const year=month.getFullYear(),m=month.getMonth();
  const maxYear=max?Number(max.slice(0,4)):Math.max(new Date().getFullYear()+10,year);
  const minYear=Math.min(1990,year);
  const maxMonth=max&&year===maxYear?Number(max.slice(5,7))-1:11;
  function chooseYear(next:number){
    const limit=max&&next===maxYear?Number(max.slice(5,7))-1:11;
    setMonth(new Date(next,Math.min(m,limit),1));
  }
  const offset=(new Date(year,m,1).getDay()+6)%7;
  const count=new Date(year,m+1,0).getDate();
  const selected=value.slice(0,10);
  function choose(day:number){
    const date=dateKey(year,m,day);
    let next=date+'T'+(value.slice(11,16)||'00:00');
    if(max&&next>max)next=max;
    onChange(next);setDraft(next.replace("T"," "));setOpen(false);trigger.current?.focus();
  }
  return <span className="date-time-field" ref={root}>
    <input type="text" value={draft} required={required} autoFocus={autoFocus}
      placeholder="ГГГГ-ММ-ДД ЧЧ:ММ" aria-label="Дата и время" title="ГГГГ-ММ-ДД ЧЧ:ММ"
      onChange={e=>{const input=e.currentTarget;setDraft(input.value);const next=validDateTime(input.value);input.setCustomValidity(next||(!required&&!input.value)?'':'Введите корректную дату и время (ГГГГ-ММ-ДД ЧЧ:ММ)');if(next)onChange(next);}}
      onBlur={e=>{e.currentTarget.setCustomValidity('');setDraft(value.replace("T"," "));}}
      onDoubleClick={e=>{e.preventDefault();show();}}/>
    <button ref={trigger} type="button" className="secondary date-picker-trigger" aria-label="Открыть календарь" aria-expanded={open} onClick={()=>open?setOpen(false):show()}>▦</button>
    {open&&<span className="date-picker" role="dialog" aria-label="Выбор даты">
      <span className="date-picker-header">
        <button type="button" className="secondary" aria-label="Предыдущий месяц" onClick={()=>setMonth(new Date(year,m-1,1))}>‹</button>
        <select aria-label="Месяц" value={m} onChange={e=>setMonth(new Date(year,Number(e.target.value),1))}>
          {Array.from({length:12},(_,i)=><option key={i} value={i} disabled={i>maxMonth}>{new Date(2024,i,1).toLocaleDateString('ru-RU',{month:'long'})}</option>)}
        </select>
        <select aria-label="Год" value={year} onChange={e=>chooseYear(Number(e.target.value))}>
          {Array.from({length:maxYear-minYear+1},(_,i)=>maxYear-i).map(y=><option key={y} value={y}>{y}</option>)}
        </select>
        <button type="button" className="secondary" aria-label="Следующий месяц" disabled={!!max&&year===maxYear&&m>=maxMonth} onClick={()=>setMonth(new Date(year,m+1,1))}>›</button>
      </span>
      <span className="date-picker-grid">
        {['Пн','Вт','Ср','Чт','Пт','Сб','Вс'].map(d=><span key={d}>{d}</span>)}
        {Array.from({length:offset},(_,i)=><span key={'empty'+i}/>)}
        {Array.from({length:count},(_,i)=>{const day=i+1,key=dateKey(year,m,day);return <button type="button" key={key} className={key===selected?'active':'secondary'} disabled={!!max&&key>max.slice(0,10)} aria-label={key} onClick={()=>choose(day)}>{day}</button>;})}
      </span>
    </span>}
  </span>;
}
