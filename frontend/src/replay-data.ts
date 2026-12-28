/** Pure chart delta preparation. An inconsistent cursor must request a full snapshot. */
export type ReplayCandle={open_time:string;close_time:string;open:number;high:number;low:number;close:number;volume:number};
const timeOf=(bar:ReplayCandle)=>Math.floor(Date.parse(bar.open_time)/1000);
function equal(a:ReplayCandle|undefined,b:ReplayCandle){
  return !!a&&a.open_time===b.open_time&&a.close_time===b.close_time&&a.open===b.open&&a.high===b.high&&a.low===b.low&&a.close===b.close&&a.volume===b.volume;
}
export function prepareReplayPatch(existing:Map<number,ReplayCandle>,incoming:ReplayCandle[],delta:boolean){
  let previous=-Infinity;
  const last=[...existing.keys()].at(-1)??-Infinity;
  const changed:ReplayCandle[]=[];
  for(const row of incoming){
    const time=timeOf(row);
    if(!Number.isFinite(time)||time<=previous||(delta&&time<last))
      throw Error('Несогласованный порядок свечей Replay');
    previous=time;
    if(!delta||!equal(existing.get(time),row))changed.push(row);
  }
  let rows=delta?(changed.length?new Map(existing):existing):new Map<number,ReplayCandle>();
  for(const row of changed)rows.set(timeOf(row),row);
  const trim=rows.size>5500;
  if(trim)rows=new Map([...rows.entries()].slice(-5000));
  return {rows,changed,rebuild:!delta||trim,added:!delta||previous>last};
}
