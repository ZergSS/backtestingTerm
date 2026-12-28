export type IndicatorBar={open_time:string;close_time:string;open:number;high:number;low:number;close:number;volume:number};
export type Entries=[number,IndicatorBar][];
export type IndicatorSnapshot={key:string;entries:Entries;asOf:string;visibleIndex:number};

/** Add only fully closed history strictly before the first visible candle. */
export function addWarmup(snapshot:IndicatorSnapshot,warmup:IndicatorBar[]):IndicatorSnapshot {
  if(!snapshot.entries.length||!warmup.length||snapshot.entries.length>=20000)return snapshot;
  const first=snapshot.entries[0][0];
  const unique=new Map<number,IndicatorBar>();
  for(const bar of warmup){
    const time=Date.parse(bar.open_time)/1000;
    if(Number.isFinite(time)&&time<first&&Date.parse(bar.close_time)<=first*1000)
      unique.set(time,bar);
  }
  const prefix=[...unique.entries()].sort((a,b)=>a[0]-b[0]).slice(-(20000-snapshot.entries.length));
  if(!prefix.length)return snapshot;
  return {...snapshot,key:snapshot.key+'|warmup|'+prefix.length+'|'+prefix[0][0],entries:[...prefix,...snapshot.entries],visibleIndex:prefix.length};
}

/** Map source-aligned calculation indices to chart logical indices. */
export function projectedIndex(index:number,visibleIndex:number,firstLogical:number):number|null{
  return index<visibleIndex?null:firstLogical+index-visibleIndex;
}

/** Appending closed bars can retain the previous calculation; rewind cannot. */
export function invalidated(previous:IndicatorSnapshot|undefined,next:IndicatorSnapshot):boolean{
  return !previous||previous.visibleIndex!==next.visibleIndex||!next.entries.length
    ||previous.entries[0]?.[0]!==next.entries[0]?.[0]
    ||(previous.entries.at(-1)?.[0]??Infinity)>(next.entries.at(-1)?.[0]??-Infinity);
}
