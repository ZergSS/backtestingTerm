export const MAX_HISTORY_MONTHS=24;
export const REPLAY_MAX_MONTHS=MAX_HISTORY_MONTHS;

/** Same UTC calendar arithmetic as the backend, including February 29. */
export function historyDeadline(start:Date):Date {
  const cap=new Date(+start);
  if(!Number.isFinite(+cap))return cap;
  const day=cap.getUTCDate();
  cap.setUTCDate(1);
  cap.setUTCMonth(cap.getUTCMonth()+REPLAY_MAX_MONTHS);
  // Clone instead of Date.UTC(year, ...), whose years 0–99 are treated as 1900–1999.
  const next=new Date(+cap);
  next.setUTCMonth(next.getUTCMonth()+1,0);
  cap.setUTCDate(Math.min(day,next.getUTCDate()));
  return cap;
}
export const replayDeadline=historyDeadline;
export function replayEnd(start:Date,timeframe:string,now=Date.now()):Date {
  const interval=timeframe==='30s'?86400000:60000;
  return new Date(Math.min(+replayDeadline(start),Math.floor(now/interval)*interval));
}
