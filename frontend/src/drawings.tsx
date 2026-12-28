import { useEffect, useRef, useState, type RefObject, type PointerEvent as ReactPointerEvent } from 'react';
import { type IChartApi, type ISeriesApi, type UTCTimestamp } from 'lightweight-charts';

type Tool = 'cursor'|'horizontal'|'vertical'|'trend'|'ray'|'rectangle'|'measure'|'fib'|'channel'|'long'|'short';
type Anchor = {time:number;price:number};
type Drawing = {id:number;tool:Exclude<Tool,'cursor'>;a:Anchor;b?:Anchor;c?:Anchor;color:string;width:number;dash:boolean};
const tools: {id:Tool;icon:string;label:string}[] = [
  {id:'cursor',icon:'✛',label:'Курсор'},
  {id:'horizontal',icon:'─',label:'Горизонтальная линия'},
  {id:'vertical',icon:'│',label:'Вертикальная линия'},
  {id:'trend',icon:'╱',label:'Трендовая линия'},
  {id:'ray',icon:'↦',label:'Горизонтальный луч'},
  {id:'rectangle',icon:'▭',label:'Прямоугольник'},
  {id:'measure',icon:'↔',label:'Линейка'},
  {id:'fib',icon:'Fib',label:'Уровни Фибоначчи'},
  {id:'channel',icon:'∥',label:'Параллельный канал'},
  {id:'long',icon:'L↑',label:'Long Position'},
  {id:'short',icon:'S↓',label:'Short Position'},
];
type XY={x:number;y:number};
type Props={
  chart:RefObject<IChartApi|null>;
  prices:RefObject<ISeriesApi<'Candlestick'>|null>;
  instrument:string;
  mode:string;
  picking:boolean;
  count:number;
  timeframe:string;
  fibRequest:number;
  rows:RefObject<Map<number,{open:number;high:number;low:number;close:number}>>;
};
const isPosition=(tool:Tool)=>tool==='long'||tool==='short';
function validPosition(d:Drawing){
  if(!d.b||!d.c||d.a.price<=0||d.b.price<=0||d.c.price<=0||d.b.time===d.a.time)return false;
  return d.tool==='long'?d.b.price>d.a.price&&d.c.price<d.a.price:d.b.price<d.a.price&&d.c.price>d.a.price;
}
const distance=(p:XY,a:XY,b:XY)=>{
  const dx=b.x-a.x,dy=b.y-a.y;
  const t=Math.max(0,Math.min(1,((p.x-a.x)*dx+(p.y-a.y)*dy)/(dx*dx+dy*dy||1)));
  return Math.hypot(p.x-a.x-t*dx,p.y-a.y-t*dy);
};

export function Drawings({chart,prices,instrument,mode,picking,count,rows,fibRequest,timeframe}:Props){
  const canvas=useRef<HTMLCanvasElement>(null);
  const frameRef=useRef(timeframe);frameRef.current=timeframe;
  // Extrapolate time coordinates only; never append future candles.
  const intervals:Record<string,number>={'30s':30,'1m':60,'5m':300,'15m':900,'30m':1800,'1h':3600,'4h':14400,'1d':86400,'1w':604800,'1M':2592000};
  function edge(right:boolean){
    const scale=chart.current?.timeScale();
    if(!scale||!rows.current.size)return null;
    let time=right?-Infinity:Infinity;
    for(const t of rows.current.keys())time=right?Math.max(time,t):Math.min(time,t);
    const x=scale.timeToCoordinate(time as UTCTimestamp);
    const logical=x==null?null:scale.coordinateToLogical(x);
    return logical==null?null:{time,logical:Number(logical)};
  }
  function shiftTime(time:number,bars:number){
    if(frameRef.current==='1M'){
      const d=new Date(time*1000);d.setUTCMonth(d.getUTCMonth()+bars);
      return d.getTime()/1000;
    }
    return time+bars*(intervals[frameRef.current]??60);
  }
  function barDistance(time:number,base:number){
    if(frameRef.current==='1M'){
      const a=new Date(time*1000),b=new Date(base*1000);
      return (a.getUTCFullYear()-b.getUTCFullYear())*12+a.getUTCMonth()-b.getUTCMonth();
    }
    return (time-base)/(intervals[frameRef.current]??60);
  }
  function timeAt(x:number):number|null{
    const scale=chart.current?.timeScale();
    if(!scale)return null;
    const direct=scale.coordinateToTime(x);
    if(typeof direct==='number')return direct;
    const logical=scale.coordinateToLogical(x),last=edge(true),first=edge(false);
    if(logical==null||!last||!first)return null;
    const base=Number(logical)>last.logical?last:Number(logical)<first.logical?first:null;
    return base?shiftTime(base.time,Math.round(Number(logical)-base.logical)):null;
  }
  function coordinateAt(time:number):number|null{
    const scale=chart.current?.timeScale();
    if(!scale)return null;
    const direct=scale.timeToCoordinate(time as UTCTimestamp);
    if(direct!=null)return direct;
    const first=edge(false),last=edge(true);
    if(!first||!last)return null;
    if(time<first.time||time>last.time){
      const base=time>last.time?last:first;
      return scale.logicalToCoordinate((base.logical+barDistance(time,base.time)) as Parameters<typeof scale.logicalToCoordinate>[0]);
    }
    // A timeframe switch or a market closure can leave an anchor between bars.
    let before=first.time,after=last.time;
    for(const t of rows.current.keys()){
      if(t<=time&&t>before)before=t;
      if(t>=time&&t<after)after=t;
    }
    const a=scale.timeToCoordinate(before as UTCTimestamp),b=scale.timeToCoordinate(after as UTCTimestamp);
    return a==null||b==null?null:before===after?a:a+(b-a)*(time-before)/(after-before);
  }
  const [tool,setTool]=useState<Tool>('cursor');
  const [objects,setObjects]=useState<Drawing[]>([]);
  const [selected,setSelected]=useState<number|null>(null);
  const [draft,setDraft]=useState<Anchor|null>(null);
  const [second,setSecond]=useState<Anchor|null>(null);
  const [preview,setPreview]=useState<Anchor|null>(null);
  const [color,setColor]=useState('#eab308');
  const [width,setWidth]=useState(2);
  const [dash,setDash]=useState(false);
  const [locked,setLocked]=useState(false);
  const [magnet,setMagnet]=useState(false);
  const drag=useRef<{id:number;part:'a'|'b'|'c'|'body';origin:Anchor;before:Drawing[];original:Drawing;next:Drawing[];pointer:number}|null>(null);
  const sequence=useRef(0);
  const undo=useRef<Drawing[][]>([]);
  const scopes=useRef(new Map<string,Drawing[]>());
  const scope=instrument+'|'+mode;
  const currentScope=useRef(scope);
  const state=useRef({objects,selected,draft,second,preview,tool,color,width,dash,picking});
  state.current={objects,selected,draft,second,preview,tool,color,width,dash,picking};
  function commit(next:Drawing[]){
    undo.current.push(objects);if(undo.current.length>50)undo.current.shift();
    scopes.current.set(scope,next);setObjects(next);
  }
  useEffect(()=>{
    drag.current=null;
    currentScope.current=scope;
    setObjects(scopes.current.get(scope)??[]);setSelected(null);setDraft(null);setSecond(null);setPreview(null);
    setTool('cursor');undo.current=[];
  },[scope]);
  useEffect(()=>{if(picking){setTool('cursor');setDraft(null);setSecond(null);setPreview(null);}},[picking]);
  useEffect(()=>{if(fibRequest&&!picking&&!locked&&count){setTool('fib');setDraft(null);setSecond(null);setPreview(null);}},[fibRequest]);
  function cancel(){setTool('cursor');setDraft(null);setSecond(null);setPreview(null);}
  function remove(){if(selected!==null&&!locked){commit(objects.filter(x=>x.id!==selected));setSelected(null);}}
  function revert(){if(locked)return;const previous=undo.current.pop();if(previous){scopes.current.set(scope,previous);setObjects(previous);setSelected(null);}}
  function style(change:Partial<Pick<Drawing,'color'|'width'|'dash'>>){
    if(selected!==null&&!locked)commit(objects.map(x=>x.id===selected?{...x,...change}:x));
  }
  function project(a:Anchor):XY|null{
    const x=coordinateAt(a.time);
    const y=prices.current?.priceToCoordinate(a.price);
    return x==null||y==null?null:{x,y};
  }
  function anchor(x:number,y:number):Anchor|null{
    const {w,h}=dimensions();
    if(x<0||y<0||x>w||y>=h)return null;
    const time=timeAt(x);
    const rawPrice=prices.current?.coordinateToPrice(y);
    if(typeof time!=='number'||rawPrice==null||!Number.isFinite(rawPrice))return null;
    let price:number=Number(rawPrice);
    const candle=rows.current.get(time);
    if(magnet&&candle){
      let best=12;
      for(const value of [candle.open,candle.high,candle.low,candle.close]){
        const py=prices.current?.priceToCoordinate(value);
        if(py!=null&&Math.abs(py-y)<best){best=Math.abs(py-y);price=value;}
      }
    }
    return {time,price};
  }
  function dimensions(){
    const node=canvas.current;
    return {w:chart.current?.timeScale().width()??node?.clientWidth??0,
            h:chart.current?.panes()[0]?.getHeight()??node?.clientHeight??0};
  }
  const fibLevels=[0,.236,.382,.5,.618,.786,1];
  function channelPoints(d:Drawing){
    if(!d.b||!d.c||d.a.time===d.b.time)return null;
    const slope=(d.b.price-d.a.price)/(d.b.time-d.a.time);
    const offset=d.c.price-(d.a.price+slope*(d.c.time-d.a.time));
    const a=project(d.a),b=project(d.b);
    const c=project({...d.a,price:d.a.price+offset}),e=project({...d.b,price:d.b.price+offset});
    const m=project({...d.a,price:d.a.price+offset/2}),n=project({...d.b,price:d.b.price+offset/2});
    return a&&b&&c&&e&&m&&n?{a,b,c,e,m,n}:null;
  }
  function positionPoints(d:Drawing){
    if(!d.b||!d.c)return null;
    const a=project(d.a),b=project(d.b),c=project({...d.c,time:d.b.time});
    if(!a||!b||!c)return null;
    const left=Math.min(a.x,b.x),right=Math.max(a.x,b.x);
    return {a,b,c,left,right};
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
    if(isPosition(d.tool)){
      const p=positionPoints(d);
      if(!p)return [[a,b]];
      const {left,right}=p;
      return [p.a.y,p.b.y,p.c.y].map(y=>[{x:left,y},{x:right,y}] as [XY,XY]);
    }
    if(d.tool==='fib'&&d.b){
      return fibLevels.flatMap(level=>{
        const y=prices.current?.priceToCoordinate(d.a.price+(d.b!.price-d.a.price)*level);
        return y==null?[]:[[{x:Math.min(a.x,b.x),y},{x:Math.max(a.x,b.x),y}] as [XY,XY]];
      });
    }
    if(d.tool==='channel'){
      const p=channelPoints(d);
      return p?[[p.a,p.b],[p.c,p.e],[p.a,p.c],[p.b,p.e]]:[[a,b]];
    }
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
        if(s.draft&&s.preview&&s.tool!=='cursor')list.push({id:-1,tool:s.tool,a:s.draft,b:s.second??s.preview,c:s.second?(isPosition(s.tool)?{...s.preview,time:s.second.time}:s.preview):undefined,color:s.color,width:s.width,dash:true});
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
            if(isPosition(d.tool)&&d.b&&d.c){
              const p=positionPoints(d);
              if(p){
                ctx.save();
                const {a,b,c,left,right}=p;
                ctx.globalAlpha=.18;ctx.fillStyle='#26a69a';ctx.fillRect(left,Math.min(a.y,b.y),right-left,Math.abs(a.y-b.y));
                ctx.fillStyle='#ef5350';ctx.fillRect(left,Math.min(a.y,c.y),right-left,Math.abs(a.y-c.y));
                ctx.globalAlpha=1;ctx.setLineDash([]);
                for(const [y,color] of [[b.y,'#26a69a'],[c.y,'#ef5350']] as const){
                  ctx.strokeStyle=color;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();
                }
                const risk=Math.abs(d.a.price-d.c.price),reward=Math.abs(d.b.price-d.a.price);
                ctx.font='11px system-ui';
                const x=Math.max(4,Math.min(w-190,left+5));
                ctx.fillStyle='#26a69a';ctx.fillText('TP '+Number(d.b.price.toPrecision(8))+'  +'+(reward/d.a.price*100).toFixed(2)+'%',x,Math.max(12,b.y-5));
                ctx.fillStyle='#ef5350';ctx.fillText('SL '+Number(d.c.price.toPrecision(8))+'  −'+(risk/d.a.price*100).toFixed(2)+'%',x,Math.max(12,c.y-5));
                ctx.fillStyle='#e5e7eb';ctx.fillText((d.tool==='long'?'LONG':'SHORT')+'  '+Number(d.a.price.toPrecision(8))+'  R/R '+(risk? (reward/risk).toFixed(2):'—'),x,Math.max(12,a.y-5));
                ctx.restore();
              }
            }
            // Rectangle midpoint is anchored at the arithmetic mean price,
            // including when the chart uses a logarithmic price scale.
            if(d.tool==='rectangle'&&d.b&&lines.length){
              const a=project(d.a),b=project(d.b);
              const y=prices.current?.priceToCoordinate((d.a.price+d.b.price)/2);
              if(a&&b&&y!=null){
                ctx.save();
                ctx.globalAlpha=.55;
                ctx.lineWidth=Math.max(1,d.width*.75);
                ctx.setLineDash([5,4]);
                ctx.beginPath();ctx.moveTo(a.x,y);ctx.lineTo(b.x,y);ctx.stroke();
                ctx.restore();
              }
            }
            if(d.tool==='channel'){
              const p=channelPoints(d);
              if(p){
                ctx.save();ctx.globalAlpha=.10;ctx.beginPath();
                ctx.moveTo(p.a.x,p.a.y);ctx.lineTo(p.b.x,p.b.y);ctx.lineTo(p.e.x,p.e.y);ctx.lineTo(p.c.x,p.c.y);ctx.closePath();ctx.fill();
                ctx.globalAlpha=.55;ctx.lineWidth=Math.max(1,d.width*.75);ctx.setLineDash([5,4]);
                ctx.beginPath();ctx.moveTo(p.m.x,p.m.y);ctx.lineTo(p.n.x,p.n.y);ctx.stroke();ctx.restore();
              }
            }
            if(d.tool==='fib'&&d.b&&lines.length){
              ctx.save();ctx.font='11px system-ui';ctx.setLineDash([]);
              for(const level of fibLevels){
                const price=d.a.price+(d.b.price-d.a.price)*level;
                const y=prices.current?.priceToCoordinate(price);
                if(y!=null){ctx.globalAlpha=level===.5?.7:1;ctx.fillText((level*100).toFixed(1)+'%  '+Number(price.toPrecision(8)),Math.max(4,Math.min(w-120,lines[0][0].x+4)),y-4);}
              }
              ctx.restore();
            }
            if(d.id===s.selected){
              ctx.setLineDash([]);for(const point of [project(d.a),d.b&&project(d.b),d.c&&project(d.c)])if(point){ctx.beginPath();ctx.arc(point.x,point.y,4,0,Math.PI*2);ctx.fill();}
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
  function point(event:{clientX:number;clientY:number;currentTarget:HTMLCanvasElement}){
    const rect=event.currentTarget.getBoundingClientRect();
    return {x:event.clientX-rect.left,y:event.clientY-rect.top};
  }
  function hit(p:XY){
    const {w,h}=dimensions();
    if(p.x<0||p.y<0||p.x>w||p.y>=h)return null;
    const ordered=[...objects].reverse();
    const active=ordered.find(d=>d.id===selected);
    if(active){
      for(const part of ['a','b','c'] as const){
        const value=active[part],q=value&&project(value);
        if(q&&Math.hypot(p.x-q.x,p.y-q.y)<=9)return {d:active,part};
      }
    }
    for(const d of ordered){
      if(segments(d,w,h).some(([a,b])=>distance(p,a,b)<8))return {d,part:'body' as const};
    }
    return null;
  }
  function pointerDown(event:ReactPointerEvent<HTMLCanvasElement>){
    if(picking||locked||!count||event.button!==0)return;
    const p=point(event);
    if(tool==='cursor'){
      const found=hit(p);
      if(!found){setSelected(null);return;}
      setSelected(found.d.id);
      const origin=anchor(p.x,p.y);if(!origin)return;
      event.preventDefault();
      event.currentTarget.setPointerCapture(event.pointerId);
      drag.current={id:found.d.id,part:found.part,origin,before:objects,original:found.d,next:objects,pointer:event.pointerId};
      return;
    }
    const a=anchor(p.x,p.y);if(!a)return;
    if((tool==='trend'||tool==='rectangle'||tool==='measure'||tool==='fib'||tool==='channel'||isPosition(tool))&&!draft){setDraft(a);setPreview(a);return;}
    if((tool==='channel'||isPosition(tool))&&draft&&!second){
      if(a.time===draft.time)return;
      if(isPosition(tool)&&(a.price<=0||draft.price<=0||(tool==='long'?a.price<=draft.price:a.price>=draft.price)))return;
      setSecond(a);setPreview(a);return;
    }
    const d:Drawing={id:++sequence.current,tool,a:draft??a,b:second??(draft?a:undefined),c:second?(isPosition(tool)?{...a,time:second.time}:a):undefined,color,width,dash};
    if(isPosition(tool)&&!validPosition(d))return;
    commit([...objects,d]);setSelected(d.id);cancel();
  }
  function pointerMove(event:ReactPointerEvent<HTMLCanvasElement>){
    const p=point(event),a=anchor(p.x,p.y),d=drag.current;
    if(d&&d.pointer===event.pointerId&&a){
      const original=d.original;
      const dt=a.time-d.origin.time,dp=a.price-d.origin.price;
      const shift=(v:Anchor):Anchor=>({time:original.tool==='horizontal'?v.time:v.time+dt,price:original.tool==='vertical'?v.price:v.price+dp});
      let next=d.part==='body'?{...original,a:shift(original.a),b:original.b?shift(original.b):undefined,c:original.c?shift(original.c):undefined}:{...original,[d.part]:a};
      if(isPosition(original.tool)&&next.b&&next.c){
        if(d.part==='c'||d.part==='b')next={...next,c:{...next.c,time:next.b.time}};
        if(!validPosition(next))return;
      }
      d.next=d.before.map(x=>x.id===d.id?next:x);setObjects(d.next);
    }else if(draft)setPreview(a);
  }
  function finishDrag(cancelled=false){
    const d=drag.current;if(!d)return;
    drag.current=null;
    if(cancelled){setObjects(d.before);return;}
    if(d.next!==d.before){undo.current.push(d.before);if(undo.current.length>50)undo.current.shift();scopes.current.set(scope,d.next);setObjects(d.next);}
  }
  // In cursor mode the overlay only intercepts pointers near drawings.
  // Empty chart space remains available for regular pan and zoom.
  useEffect(()=>{
    const layer=canvas.current;
    if(!layer)return;
    const parent=layer.closest('.drawing-workspace');
    if(!parent)return;
    function move(e:Event){
      if(drag.current||tool!=='cursor'||picking||locked)return;
      const ev=e as PointerEvent,rect=layer!.getBoundingClientRect();
      const p={x:ev.clientX-rect.left,y:ev.clientY-rect.top};
      const found=p.x>=0&&p.y>=0&&p.x<=rect.width&&p.y<=rect.height&&hit(p);
      layer!.style.pointerEvents=found?'auto':'none';
      layer!.style.cursor=found?'move':'crosshair';
    }
    parent.addEventListener('pointermove',move,true);
    return()=>parent.removeEventListener('pointermove',move,true);
  },[objects,selected,tool,picking,locked,count]);
  useEffect(()=>{
    function key(e:KeyboardEvent){
      if(e.target instanceof HTMLElement&&['INPUT','SELECT','TEXTAREA'].includes(e.target.tagName))return;
      if(e.key==='Escape'){finishDrag(true);cancel();setSelected(null);}
      if((e.key==='Delete'||e.key==='Backspace')&&selected!==null&&!locked){e.preventDefault();remove();}
    }
    window.addEventListener('keydown',key);return()=>window.removeEventListener('keydown',key);
  },[objects,selected,locked,scope]);
  const active=objects.find(d=>d.id===selected);
  return <>
    <div className="drawing-toolbar" aria-label="Графические инструменты">
      {tools.filter(t=>t.id!=='fib').map(t=><button key={t.id} title={t.label} aria-label={t.label} aria-pressed={tool===t.id} className={tool===t.id?'active':'secondary'} disabled={picking||!count||(locked&&t.id!=='cursor')} onClick={()=>{setTool(t.id);setDraft(null);setSecond(null);setPreview(null);}}>{t.icon}</button>)}
      <button className={magnet?'active':'secondary'} title="Магнитная привязка к OHLC" aria-pressed={magnet} onClick={()=>setMagnet(!magnet)}>🧲</button>
      <button className="secondary" title="Отменить действие" disabled={locked||!undo.current.length} onClick={revert}>↶</button>
      <button className="secondary" title="Удалить выбранный объект" disabled={locked||selected===null} onClick={remove}>⌫</button>
      <button className="secondary" title="Удалить все объекты" disabled={locked||!objects.length} onClick={()=>{if(window.confirm('Удалить все графические объекты?')){commit([]);setSelected(null);cancel();}}}>⊗</button>
      <button className={locked?'active':'secondary'} title="Блокировка объектов" aria-pressed={locked} onClick={()=>{setLocked(!locked);cancel();}}>{locked?'🔒':'🔓'}</button>
    </div>
    <div className="drawing-layer">
      <canvas ref={canvas} className="drawing-canvas" style={{pointerEvents:!picking&&!locked&&tool!=='cursor'?'auto':'none'}} onPointerDown={pointerDown} onPointerMove={pointerMove} onPointerUp={()=>finishDrag()} onPointerCancel={()=>finishDrag(true)} onLostPointerCapture={()=>finishDrag()}/>
      {tool!=='cursor'&&<div className="drawing-hint">{tools.find(x=>x.id===tool)?.label} · {isPosition(tool)?second?'Укажите Stop Loss':draft?'Укажите Take Profit и ширину':'Укажите цену входа':second?'Выберите ширину канала':draft?'Выберите вторую точку':'Выберите точку'} <button className="secondary" onClick={cancel}>Отмена</button></div>}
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
