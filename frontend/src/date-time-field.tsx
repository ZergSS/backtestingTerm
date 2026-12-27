import {useEffect,useRef,useState} from 'react';

type Props={value:string;onChange:(value:string)=>void;max?:string;required?:boolean;autoFocus?:boolean};
const pad=(n:number)=>String(n).padStart(2,'0');
const dateKey=(year:number,month:number,day:number)=>year+'-'+pad(month+1)+'-'+pad(day);

export function DateTimeField({value,onChange,max,required,autoFocus}:Props){
  const [open,setOpen]=useState(false);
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
  const offset=(new Date(year,m,1).getDay()+6)%7;
  const count=new Date(year,m+1,0).getDate();
  const selected=value.slice(0,10);
  function choose(day:number){
    const date=dateKey(year,m,day);
    let next=date+'T'+(value.slice(11,16)||'00:00');
    if(max&&next>max)next=max;
    onChange(next);setOpen(false);trigger.current?.focus();
  }
  return <span className="date-time-field" ref={root}>
    <input type="datetime-local" value={value} max={max} required={required} autoFocus={autoFocus}
      onChange={e=>onChange(e.target.value)} onDoubleClick={e=>{e.preventDefault();show();}}/>
    <button ref={trigger} type="button" className="secondary date-picker-trigger" aria-label="Открыть календарь" aria-expanded={open} onClick={()=>open?setOpen(false):show()}>▦</button>
    {open&&<span className="date-picker" role="dialog" aria-label="Выбор даты">
      <span className="date-picker-header">
        <button type="button" className="secondary" aria-label="Предыдущий месяц" onClick={()=>setMonth(new Date(year,m-1,1))}>‹</button>
        <strong>{month.toLocaleDateString('ru-RU',{month:'long',year:'numeric'})}</strong>
        <button type="button" className="secondary" aria-label="Следующий месяц" onClick={()=>setMonth(new Date(year,m+1,1))}>›</button>
      </span>
      <span className="date-picker-grid">
        {['Пн','Вт','Ср','Чт','Пт','Сб','Вс'].map(d=><span key={d}>{d}</span>)}
        {Array.from({length:offset},(_,i)=><span key={'empty'+i}/>)}
        {Array.from({length:count},(_,i)=>{const day=i+1,key=dateKey(year,m,day);return <button type="button" key={key} className={key===selected?'active':'secondary'} disabled={!!max&&key>max.slice(0,10)} aria-label={key} onClick={()=>choose(day)}>{day}</button>;})}
      </span>
    </span>}
  </span>;
}
