import test from 'node:test';
import assert from 'node:assert/strict';
import {addWarmup,projectedIndex,invalidated} from '../src/indicator-history.ts';

const row=(time)=>({open_time:new Date(time*1000).toISOString(),close_time:new Date((time+60)*1000).toISOString(),open:1,high:2,low:1,close:2,volume:1});
const snap=(times)=>({key:'s',entries:times.map(t=>[t,row(t)]),asOf:row(times.at(-1)).close_time,visibleIndex:0});

test('hidden warmup is strictly earlier than chart and deduplicated',()=>{
  const base=snap([600,660]);
  const full=addWarmup(base,[row(540),row(480),row(540),row(600),row(570),row(720)]);
  assert.deepEqual(full.entries.map(([time])=>time),[480,540,600,660]);
  assert.equal(full.visibleIndex,2);
  assert.equal(full.asOf,base.asOf);
  assert.equal(projectedIndex(1,2,100),null);
  assert.equal(projectedIndex(2,2,100),100);
  assert.equal(projectedIndex(3+26,2,100),127);
});

test('closed bar append retains last valid indicator result; rewind and leading-window change do not',()=>{
  assert.equal(invalidated(snap([600,660]),snap([600,660,720])),false);
  assert.equal(invalidated(snap([600,660,720]),snap([600,660])),true);
  assert.equal(invalidated(snap([600,660]),snap([660,720])),true);
  const base=snap([600,660]);
  assert.equal(invalidated(base,addWarmup(base,[row(540)])),true);
});
