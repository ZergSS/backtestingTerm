import { useEffect, useRef, useState, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { type IChartApi, type ISeriesApi, type UTCTimestamp } from 'lightweight-charts';

import {TechnicalIndicators,useClosedIndicatorRows,type IndicatorBar} from './technical-indicators';
type Key='tenkan'|'kijun'|'span_a'|'span_b'|'chikou';
type Point={index:number;value:number;source:number};
type Result=Record<Key,Point[]>;
const keys:Key[]=['tenkan','kijun','span_a','span_b','chikou'];
const names:Record<Key,string>={tenkan:'Tenkan-sen',kijun:'Kijun-sen',span_a:'Senkou Span A',span_b:'Senkou Span B',chikou:'Chikou Span'};
const defaults={tenkan:9,kijun:26,span_b:52,displacement:26};
const defaultStyles=()=>Object.fromEntries(keys.map((key,i)=>[key,{color:['#2962ff','#ef5350','#26a69a','#ef5350','#ab47bc'][i],width:1,visible:true}])) as Record<Key,{color:string;width:number;visible:boolean}>;
type Props={host:RefObject<HTMLDivElement|null>;chart:RefObject<IChartApi|null>;prices:RefObject<ISeriesApi<'Candlestick'>|null>;rows:RefObject<Map<number,IndicatorBar>>;version:number;scope:string;exchange:string;asOf:string;replay:boolean;fib:()=>void};

export function Indicators({host,chart,prices,rows,version,scope,exchange,asOf,replay,fib}:Props){
  const snapshot=useClosedIndicatorRows(rows,version,scope,asOf,replay);
  const [dialog,setDialog]=useState(false);
  const [settings,setSettings]=useState(false);
  const [enabled,setEnabled]=useState(false);
  const [visible,setVisible]=useState(true);
  const [periods,setPeriods]=useState(defaults);
  const [styles,setStyles]=useState(defaultStyles);
  const [cloud,setCloud]=useState(true);
  const [opacity,setOpacity]=useState(18);
  const [error,setError]=useState('');
  const [loading,setLoading]=useState(false);
  const canvas=useRef<HTMLCanvasElement>(null);
  const [target,setTarget]=useState<HTMLDivElement|null>(null);
  useEffect(()=>{setTarget(host.current);},[host]);
  const data=useRef<{times:number[];result:Result;scope:string;version:string}|null>(null);
  const display=useRef({enabled,visible,styles,cloud,opacity,scope,version:snapshot.key});
  display.current={enabled,visible,styles,cloud,opacity,scope,version:snapshot.key};
  useEffect(()=>{
    data.current=null;
    setError('');
    if(!enabled||!visible){setLoading(false);return;}
    const entries=snapshot.entries;
    if(!entries.length){setLoading(false);return;}
    const controller=new AbortController();
    const timer=window.setTimeout(async()=>{
      setLoading(true);
      try{
        const response=await fetch('/api/indicators/ichimoku',{method:'POST',headers:{'Content-Type':'application/json'},signal:controller.signal,body:JSON.stringify({...periods,bars:entries.map(([,bar])=>({high:bar.high,low:bar.low,close:bar.close}))})});
        if(!response.ok)throw new Error('HTTP '+response.status);
        const result:Result=await response.json();
        if(!controller.signal.aborted)data.current={times:entries.map(([time])=>time),result,scope,version:snapshot.key};
      }catch(e){if(!controller.signal.aborted)setError(String(e));}
      finally{if(!controller.signal.aborted)setLoading(false);}
    },80);
    return()=>{clearTimeout(timer);controller.abort();};
  },[enabled,visible,periods,snapshot,scope]);
  useEffect(()=>{
    let frame=0,previous='';
    function render(){
      const node=canvas.current,ctx=node?.getContext('2d'),api=chart.current,series=prices.current;
      if(node&&ctx&&api&&series){
        const scale=api.timeScale(),w=scale.width(),h=api.panes()[0]?.getHeight()??0,dpr=window.devicePixelRatio||1;
        const s=display.current,d=data.current;
        type XY={x:number;y:number};
        const points:Record<Key,XY[]>={tenkan:[],kijun:[],span_a:[],span_b:[],chikou:[]};
        const bands:{a:XY;b:XY}[]=[];
        if(s.enabled&&s.visible&&d&&d.scope===s.scope&&d.version===s.version){
          const first=scale.timeToIndex(d.times[0] as UTCTimestamp);
          if(first!=null){
            const project=(p:Point):XY|null=>{
              const x=scale.logicalToCoordinate((first+p.index) as Parameters<typeof scale.logicalToCoordinate>[0]);
              const y=series.priceToCoordinate(p.value);
              return x==null||y==null?null:{x,y};
            };
            for(const key of keys)for(const p of d.result[key]){
              const q=project(p);if(q)points[key].push(q);
            }
            const bByIndex=new Map(d.result.span_b.map(p=>[p.index,p]));
            for(const p of d.result.span_a){
              const b=bByIndex.get(p.index),a=project(p),other=b&&project(b);
              if(a&&other)bands.push({a,b:other});
            }
          }
        }
        const signature=JSON.stringify([w,h,dpr,s.styles,s.cloud,s.opacity,points,bands]);
        if(signature!==previous){
          previous=signature;node.width=Math.max(1,Math.round(w*dpr));node.height=Math.max(1,Math.round(h*dpr));
          node.style.width=w+'px';node.style.height=h+'px';ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,w,h);
          if(s.cloud){
            ctx.globalAlpha=s.opacity/100;
            for(let i=1;i<bands.length;i++){
              const p=bands[i-1],q=bands[i];
              const fill=(a:XY,b:XY,c:XY,d:XY,color:string)=>{ctx.fillStyle=color;ctx.beginPath();ctx.moveTo(a.x,a.y);ctx.lineTo(b.x,b.y);ctx.lineTo(c.x,c.y);ctx.lineTo(d.x,d.y);ctx.closePath();ctx.fill();};
              const diff0=p.b.y-p.a.y,diff1=q.b.y-q.a.y;
              if(diff0*diff1<0){
                const t=diff0/(diff0-diff1),mid={x:p.a.x+(q.a.x-p.a.x)*t,y:p.a.y+(q.a.y-p.a.y)*t};
                fill(p.a,mid,mid,p.b,diff0>=0?'#26a69a':'#ef5350');
                fill(mid,q.a,q.b,mid,diff1>=0?'#26a69a':'#ef5350');
              }else fill(p.a,q.a,q.b,p.b,diff0+diff1>=0?'#26a69a':'#ef5350');
            }
            ctx.globalAlpha=1;
          }
          for(const key of keys){
            if(!s.styles[key].visible)continue;
            ctx.strokeStyle=s.styles[key].color;ctx.lineWidth=s.styles[key].width;ctx.beginPath();
            points[key].forEach((p,i)=>i?ctx.lineTo(p.x,p.y):ctx.moveTo(p.x,p.y));ctx.stroke();
          }
        }
      }
      frame=requestAnimationFrame(render);
    }
    frame=requestAnimationFrame(render);return()=>cancelAnimationFrame(frame);
  },[chart,prices,enabled,visible,target]);
  return <>
    <TechnicalIndicators chart={chart} prices={prices} snapshot={snapshot} scope={scope} exchange={exchange} onIchimoku={()=>{setEnabled(true);setVisible(true);setSettings(true);setDialog(true);}} fib={fib}/>
    {enabled&&<div className="indicator-legend"><span>Ichimoku {periods.tenkan}/{periods.kijun}/{periods.span_b}/{periods.displacement}</span><button className="secondary" title="Настройки" onClick={()=>{setSettings(true);setDialog(true);}}>⚙</button><button className="secondary" title="Видимость" onClick={()=>setVisible(!visible)}>{visible?'◉':'○'}</button><button className="secondary" title="Удалить" onClick={()=>setEnabled(false)}>✕</button>{loading&&<small>Расчёт…</small>}{error&&<small role="alert">{error}</small>}</div>}
    {enabled&&visible&&target&&createPortal(<canvas ref={canvas} className="ichimoku-overlay" aria-hidden="true"/>,target)}
    {dialog&&<div className="replay-overlay" onClick={()=>setDialog(false)}>
      <div className="replay-dialog indicator-dialog" role="dialog" aria-modal="true" aria-label="Индикаторы" onClick={e=>e.stopPropagation()} onKeyDown={e=>{if(e.key==='Escape')setDialog(false);}}>
        <div className="replay-dialog-title"><strong>{settings?'Настройки Ишимоку':'Индикаторы'}</strong><button className="secondary" onClick={()=>setDialog(false)}>✕</button></div>
        {!settings?<><button className="secondary" onClick={()=>{fib();setDialog(false);}}>Fib — уровни Фибоначчи</button><button className="secondary" onClick={()=>{setEnabled(true);setVisible(true);setSettings(true);}}>Облако Ишимоку {enabled?'✓':''}</button></>:<>
          <div className="indicator-fields">{(Object.keys(periods) as (keyof typeof periods)[]).map((key,i)=><label key={key}>{['Tenkan-sen','Kijun-sen','Senkou Span B','Смещение'][i]}<input type="number" min={1} max={500} value={periods[key]} onChange={e=>{const n=Number(e.target.value);if(Number.isInteger(n)&&n>=1&&n<=500)setPeriods(p=>({...p,[key]:n}));}}/></label>)}</div>
          {keys.map(key=><div className="indicator-style-row" key={key}><label><input type="checkbox" checked={styles[key].visible} onChange={e=>setStyles(p=>({...p,[key]:{...p[key],visible:e.target.checked}}))}/>{names[key]}</label><input aria-label={names[key]+' цвет'} type="color" value={styles[key].color} onChange={e=>setStyles(p=>({...p,[key]:{...p[key],color:e.target.value}}))}/><select aria-label={names[key]+' толщина'} value={styles[key].width} onChange={e=>setStyles(p=>({...p,[key]:{...p[key],width:+e.target.value}}))}>{[1,2,3,4].map(n=><option key={n}>{n}</option>)}</select></div>)}
          <label className="indicator-style-row"><input type="checkbox" checked={cloud} onChange={e=>setCloud(e.target.checked)}/>Заливка облака</label>
          <label>Непрозрачность облака: {opacity}%<input type="range" min={0} max={80} value={opacity} onChange={e=>setOpacity(+e.target.value)}/></label>
          <div className="replay-dialog-actions"><button className="secondary" onClick={()=>{setPeriods(defaults);setStyles(defaultStyles());setCloud(true);setOpacity(18);}}>Сбросить</button><button onClick={()=>setDialog(false)}>Готово</button></div>
        </>}
      </div>
    </div>}
  </>;
}
