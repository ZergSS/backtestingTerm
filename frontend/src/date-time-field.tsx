import {useEffect,useRef,useState} from 'react';

type Props={dateOnly?:boolean;value:string;onChange:(value:string)=>void;max?:string;required?:boolean;autoFocus?:boolean;retainInvalidText?:boolean;ariaLabel?:string;normalizeText?:(raw:string)=>string|null};
const pad=(n:number)=>String(n).padStart(2,'0');
const dateKey=(year:number,month:number,day:number)=>year+'-'+pad(month+1)+'-'+pad(day);

export function DateTimeField({value,onChange,max,required,autoFocus,retainInvalidText,ariaLabel,normalizeText,dateOnly=false}:Props){
  const [open,setOpen]=useState(false);
  const [draft,setDraft]=useState(value.replace("T"," "));
  useEffect(()=>setDraft(value.replace("T"," ")),[value]);
  function validDateTime(raw:string){
    const normalized=raw.trim().replace(" ","T");
    if(dateOnly){
      const d=new Date(normalized+"T00:00:00Z");
      return /^\d{4}-\d{2}-\d{2}$/.test(normalized)&&Number.isFinite(+d)&&d.toISOString().slice(0,10)===normalized&&(!max||normalized<=max)?normalized:null;
    }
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
    const monthValue=match?Number(match[2]):0;
    let d=match&&monthValue>=1&&monthValue<=12?new Date(Number(match[1]),monthValue-1,1):new Date();
    if(max&&dateKey(d.getFullYear(),d.getMonth(),1)>max.slice(0,10))d=new Date(Number(max.slice(0,4)),Number(max.slice(5,7))-1,1);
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
    const time=value.slice(11,16);
    let next=dateOnly?date:date+'T'+(/^([01]\d|2[0-3]):[0-5]\d$/.test(time)?time:'00:00');
    if(max&&next>max)next=max;
    onChange(next);setDraft(next.replace("T"," "));setOpen(false);trigger.current?.focus();
  }
  return <span className="date-time-field" ref={root}>
    <input type="text" value={draft} required={required} autoFocus={autoFocus}
      placeholder={dateOnly?"ГГГГ-ММ-ДД":"ГГГГ-ММ-ДД ЧЧ:ММ"} aria-label={ariaLabel??"Дата и время"} title={dateOnly?"ГГГГ-ММ-ДД":retainInvalidText?"ГГГГ-ММ-ДД или ГГГГ-ММ-ДД ЧЧ:ММ":"ГГГГ-ММ-ДД ЧЧ:ММ"}
      onChange={e=>{const input=e.currentTarget;setDraft(input.value);const next=validDateTime(retainInvalidText?(normalizeText?.(input.value)??input.value):input.value);input.setCustomValidity(next||(!required&&!input.value)?'':'Введите корректную дату и время (ГГГГ-ММ-ДД ЧЧ:ММ)');if(retainInvalidText)onChange(input.value);else if(next)onChange(next);}}
      onBlur={e=>{
        e.currentTarget.setCustomValidity('');
        if(retainInvalidText){
          const raw=e.currentTarget.value.trim();
          const next=normalizeText?.(raw)??raw;
          onChange(next);setDraft(next.replace('T',' '));
        }else setDraft(value.replace("T"," "));
      }}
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
        {Array.from({length:count},(_,i)=>{const day=i+1,key=dateKey(year,m,day);return <button type="button" key={key} className={key===selected?'active':'secondary'} disabled={!!max&&key>max.slice(0,10)} aria-label={key} onClick={e=>{if(!dateOnly||e.detail===0)choose(day);}} onDoubleClick={()=>{if(dateOnly)choose(day);}}>{day}</button>;})}
      </span>
    </span>}
  </span>;
}
