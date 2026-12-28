import test from 'node:test';
import assert from 'node:assert/strict';
import {prepareReplayPatch} from '../src/replay-data.ts';

const row=(time,close=10)=>({open_time:new Date(time*1000).toISOString(),close_time:new Date((time+60)*1000).toISOString(),open:10,high:12,low:9,close,volume:1});

test('repeated unchanged poll does not redraw candles; new bar is appended',()=>{
  const existing=new Map([[600,row(600)],[660,row(660)]]);
  const same=prepareReplayPatch(existing,[row(660)],true);
  assert.equal(same.rows,existing);
  assert.deepEqual(same.changed,[]);
  assert.equal(same.added,false);
  const updated=prepareReplayPatch(existing,[row(660,11),row(720)],true);
  assert.deepEqual([...updated.rows.keys()],[600,660,720]);
  assert.equal(updated.rows.get(660).close,11);
  assert.equal(updated.added,true);
  assert.equal(existing.get(660).close,10);
});

test('stale delta is rejected before map mutation and full snapshot replaces old timeframe',()=>{
  const existing=new Map([[600,row(600)],[660,row(660)]]);
  assert.throws(()=>prepareReplayPatch(existing,[row(600),row(720)],true),/порядок/);
  assert.equal(existing.size,2);
  const full=prepareReplayPatch(existing,[row(300),row(900)],false);
  assert.equal(full.rebuild,true);
  assert.deepEqual([...full.rows.keys()],[300,900]);
});
