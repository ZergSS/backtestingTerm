import { useEffect, useRef, useState, type RefObject } from 'react';
import { type IChartApi, type ISeriesApi, type UTCTimestamp } from 'lightweight-charts';

type Tool = 'cursor'|'horizontal'|'vertical'|'trend'|'ray'|'rectangle'|'measure';
type Anchor = {time:number;price:number};
type Drawing = {id:number;tool:Exclude<Tool,'cursor'>;a:Anchor;b?:Anchor;color:string;width:number;dash:boolean};
const tools: {id:Tool;icon:string;label:string}[] = [
  {id:'cursor',icon:'✛',label:'Курсор'},
  {id:'horizontal',icon:'─',label:'Горизонтальная линия'},
  {id:'vertical',icon:'│',label:'Вертикальная линия'},
  {id:'trend',icon:'╱',label:'Трендовая линия'},
  {id:'ray',icon:'↦',label:'Горизонтальный луч'},
  {id:'rectangle',icon:'▭',label:'Прямоугольник'},
  {id:'measure',icon:'↔',label:'Линейка'},
];
type XY={x:number;y:number};
type Props={
  chart:RefObject<IChartApi|null>;
  prices:RefObject<ISeriesApi<'Candlestick'>|null>;
  instrument:string;
  mode:string;
  picking:boolean;
  count:number;
};
const distance=(p:XY,a:XY,b:XY)=>{
  const dx=b.x-a.x,dy=b.y-a.y;
  const t=Math.max(0,Math.min(1,((p.x-a.x)*dx+(p.y-a.y)*dy)/(dx*dx+dy*dy||1)));
  return Math.hypot(p.x-a.x-t*dx,p.y-a.y-t*dy);
};

export function Drawings({chart,prices,instrument,mode,picking,count}:Props){
  const canvas=useRef<HTMLCanvasElement>(null);
  const [tool,setTool]=useState<Tool>('cursor');
  const [objects,setObjects]=useState<Drawing[]>([]);
  const [selected,setSelected]=useState<number|null>(null);
  const [draft,setDraft]=useState<Anchor|null>(null);
  const [preview,setPreview]=useState<Anchor|null>(null);
  const [color,setColor]=useState('#eab308');
  const [width,setWidth]=useState(2);
  const [dash,setDash]=useState(false);
  const [locked,setLocked]=useState(false);
  const sequence=useRef(0);
  const undo=useRef<Drawing[][]>([]);
  const scopes=useRef(new Map<string,Drawing[]>());
  const scope=instrument+'|'+mode;
  const currentScope=useRef(scope);
  const state=useRef({objects,selected,draft,preview,tool,color,width,dash,picking});
  state.current={objects,selected,draft,preview,tool,color,width,dash,picking};
  function commit(next:Drawing[]){
    undo.current.push(objects);if(undo.current.length>50)undo.current.shift();
    scopes.current.set(scope,next);setObjects(next);
  }
  useEffect(()=>{
    currentScope.current=scope;
    setObjects(scopes.current.get(scope)??[]);setSelected(null);setDraft(null);setPreview(null);
    setTool('cursor');undo.current=[];
  },[scope]);
  useEffect(()=>{if(picking){setTool('cursor');setDraft(null);setPreview(null);}},[picking]);
  function cancel(){setTool('cursor');setDraft(null);setPreview(null);}
  function remove(){if(selected!==null&&!locked){commit(objects.filter(x=>x.id!==selected));setSelected(null);}}
  function revert(){if(locked)return;const previous=undo.current.pop();if(previous){scopes.current.set(scope,previous);setObjects(previous);setSelected(null);}}
  function style(change:Partial<Pick<Drawing,'color'|'width'|'dash'>>){
    if(selected!==null&&!locked)commit(objects.map(x=>x.id===selected?{...x,...change}:x));
  }
  function project(a:Anchor):XY|null{
    const x=chart.current?.timeScale().timeToCoordinate(a.time as UTCTimestamp);
    const y=prices.current?.priceToCoordinate(a.price);
    return x==null||y==null?null:{x,y};
  }
  function anchor(x:number,y:number):Anchor|null{
    const time=chart.current?.timeScale().coordinateToTime(x);
    const price=prices.current?.coordinateToPrice(y);
    return typeof time==='number'&&price!=null&&Number.isFinite(price)?{time,price}:null;
  }
  function dimensions(){
    const node=canvas.current;
    return {w:chart.current?.timeScale().width()??node?.clientWidth??0,
            h:chart.current?.panes()[0]?.getHeight()??node?.clientHeight??0};
  }
  function segments(d:Drawing,w:number,h:number):[XY,XY][]{
    const a=project(d.a),b=d.b?project(d.b):null;
    if(d.tool==='horizontal'){
      const y=prices.current?.priceToCoordinate(d.a.price);
      return y==null?[]:[[{x:0,y},{x:w,y}]];
    }
    if(!a)return [];
    if(d.tool==='vertical')return [[{x:a.x,y:0},{x:a.x,y:h}]];
    if(d.tool==='ray')return [[a,{x:w,y:a.y}]];
    if(!b)return [];
    if(d.tool==='rectangle')return [[a,{x:b.x,y:a.y}],[{x:b.x,y:a.y},b],[b,{x:a.x,y:b.y}],[{x:a.x,y:b.y},a]];
    return [[a,b]];
  }
  // The overlay is redrawn from chart coordinates, not stored pixel positions.
  // A lightweight RAF loop also follows manual price scaling and pane resizing.
  useEffect(()=>{
    let frame=0;let previous='';
    function render(){
      const node=canvas.current,ctx=node?.getContext('2d');
      if(node&&ctx){
        const {w,h}=dimensions(),dpr=window.devicePixelRatio||1;
        const s=state.current;
        const list=[...s.objects];
        if(s.draft&&s.preview&&s.tool!=='cursor')list.push({id:-1,tool:s.tool,a:s.draft,b:s.preview,color:s.color,width:s.width,dash:true});
        const shapes=list.map(d=>({d,lines:segments(d,w,h)}));
        const signature=JSON.stringify([w,h,dpr,s.selected,shapes]);
        if(signature!==previous){
          previous=signature;
          node.width=Math.max(1,Math.round(w*dpr));node.height=Math.max(1,Math.round(h*dpr));
          node.style.width=w+'px';node.style.height=h+'px';
          ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);
          for(const {d,lines} of shapes){
            ctx.strokeStyle=d.color;ctx.fillStyle=d.color;ctx.lineWidth=d.width;
            ctx.setLineDash(d.dash?[6,4]:[]);
            if(d.tool==='rectangle'&&lines.length){
              ctx.globalAlpha=.12;const a=project(d.a),b=d.b&&project(d.b);
              if(a&&b)ctx.fillRect(a.x,a.y,b.x-a.x,b.y-a.y);
              ctx.globalAlpha=1;
            }
            ctx.beginPath();for(const [a,b] of lines){ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);}ctx.stroke();
            if(d.id===s.selected){
              ctx.setLineDash([]);for(const point of [project(d.a),d.b&&project(d.b)])if(point){ctx.beginPath();ctx.arc(point.x,point.y,4,0,Math.PI*2);ctx.fill();}
            }
            if(d.tool==='measure'&&d.b&&lines.length){
              const b=project(d.b);
              if(b){const change=d.b.price-d.a.price;const pct=d.a.price?change/d.a.price*100:0;
                ctx.font='12px system-ui';ctx.fillText(change.toPrecision(5)+' / '+pct.toFixed(2)+'% / '+Math.round(Math.abs(d.b.time-d.a.time)/60)+' мин',Math.max(4,Math.min(w-180,b.x+6)),Math.max(14,b.y-8));}
            }
          }
        }
      }
      frame=requestAnimationFrame(render);
    }
    frame=requestAnimationFrame(render);return()=>cancelAnimationFrame(frame);
  },[chart,prices]);
  function point(event:React.MouseEvent<HTMLCanvasElement>){
    const rect=event.currentTarget.getBoundingClientRect();
    return {x:event.clientX-rect.left,y:event.clientY-rect.top};
  }
  function click(event:React.MouseEvent<HTMLCanvasElement>){
    if(picking||locked||!count)return;
    const p=point(event);
    if(tool==='cursor'){
      const {w,h}=dimensions();
      const found=[...objects].reverse().find(d=>segments(d,w,h).some(([a,b])=>distance(p,a,b)<8));
      setSelected(found?.id??null);return;
    }
    const a=anchor(p.x,p.y);if(!a)return;
    if(tool==='trend'||tool==='rectangle'||tool==='measure'){
      if(!draft){setDraft(a);setPreview(a);return;}
    }
    const d:Drawing={id:++sequence.current,tool,a:draft??a,b:draft?a:undefined,color,width,dash};
    commit([...objects,d]);setSelected(d.id);cancel();
  }
  const active=objects.find(d=>d.id===selected);
  return <>
    <div className="drawing-toolbar" aria-label="Графические инструменты">
      {tools.map(t=><button key={t.id} title={t.label} aria-label={t.label} aria-pressed={tool===t.id} className={tool===t.id?'active':'secondary'} disabled={picking||!count||(locked&&t.id!=='cursor')} onClick={()=>{setTool(t.id);setDraft(null);setPreview(null);}}>{t.icon}</button>)}
      <button className="secondary" title="Отменить действие" disabled={locked||!undo.current.length} onClick={revert}>↶</button>
      <button className="secondary" title="Удалить выбранный объект" disabled={locked||selected===null} onClick={remove}>⌫</button>
      <button className="secondary" title="Удалить все объекты" disabled={locked||!objects.length} onClick={()=>{if(window.confirm('Удалить все графические объекты?')){commit([]);setSelected(null);cancel();}}}>⊗</button>
      <button className={locked?'active':'secondary'} title="Блокировка объектов" aria-pressed={locked} onClick={()=>{setLocked(!locked);cancel();}}>{locked?'🔒':'🔓'}</button>
    </div>
    <div className="drawing-layer">
      <canvas ref={canvas} className="drawing-canvas" style={{pointerEvents:!picking&&!locked&&tool!=='cursor'?'auto':'none'}} onClick={click} onMouseMove={e=>{if(draft){const p=point(e);setPreview(anchor(p.x,p.y));}}}/>
      {tool!=='cursor'&&<div className="drawing-hint">{tools.find(x=>x.id===tool)?.label} · {draft?'Выберите вторую точку':'Выберите точку'} <button className="secondary" onClick={cancel}>Отмена</button></div>}
      {active&&<div className="drawing-style">
        <span>{tools.find(x=>x.id===active.tool)?.label}</span>
        <input aria-label="Цвет линии" type="color" value={active.color} disabled={locked} onChange={e=>{setColor(e.target.value);style({color:e.target.value});}}/>
        <select aria-label="Толщина линии" value={active.width} disabled={locked} onChange={e=>{setWidth(+e.target.value);style({width:+e.target.value});}}>{[1,2,3,4].map(n=><option key={n}>{n}</option>)}</select>
        <button className="secondary" disabled={locked} onClick={()=>{setDash(!active.dash);style({dash:!active.dash});}}>{active.dash?'Пунктир':'Сплошная'}</button>
        <button className="secondary" onClick={()=>setSelected(null)}>✕</button>
      </div>}
      {!!objects.length&&<div className="drawing-list"><select aria-label="Выбрать графический объект" value={selected??''} onChange={e=>setSelected(e.target.value?+e.target.value:null)}><option value="">Объекты ({objects.length})</option>{objects.map(d=><option key={d.id} value={d.id}>{tools.find(x=>x.id===d.tool)?.label} #{d.id}</option>)}</select></div>}
    </div>
  </>;
}
