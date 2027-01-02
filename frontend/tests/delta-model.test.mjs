import test from 'node:test';
import assert from 'node:assert/strict';
import {deltaDefaults,deltaDisplay,deltaMatches,deltaSettingsError} from '../src/delta-model.ts';
const point={ask:6,bid:10,open:0,high:6,low:-4,close:-4};
test('Delta columns and candles use signed net volume, actual extrema and configurable colors',()=>{
  assert.deepEqual(deltaDisplay(point,deltaDefaults),{value:-4,open:0,high:6,low:-4,close:-4,color:deltaDefaults.negative});
  assert.deepEqual(deltaDisplay(point,{...deltaDefaults,compact:true}),{value:4,open:0,high:6,low:0,close:4,color:deltaDefaults.negative});
});
test('absolute filter is inclusive and both directions are supported',()=>{
  const s={...deltaDefaults,filter:true,min:4,upper:6};
  assert.ok(deltaMatches(-4,s));
  assert.ok(deltaMatches(6,s));
  assert.ok(!deltaMatches(7,s));
  assert.ok(!deltaMatches(3,s));
  assert.equal(deltaDisplay(point,s).color,s.filterNegative);
  assert.ok(deltaSettingsError({...s,upper:3}));
  assert.ok(!deltaSettingsError({...s,upper:0}));
});

import {pendingDeltaBatches,deltaSignature} from '../src/delta-model.ts';
const now=Date.parse('2025-12-03T00:00:00Z');
const candle=(start,volume=100)=>({open_time:start,close_time:new Date(Date.parse(start)+3600000).toISOString(),volume});
test('Replay requests newest day first then only missing closed hours; retains confirmed values',()=>{
  const a=candle('2025-12-01T22:00:00Z'),b=candle('2025-12-01T23:00:00Z'),
    c=candle('2025-12-02T00:00:00Z'),d=candle('2025-12-02T01:00:00Z');
  const cache=new Map();
  assert.deepEqual(pendingDeltaBatches([a,b,c],cache,now),[[c],[a,b]]);
  cache.set(Date.parse(c.open_time),{signature:deltaSignature(c),point:{open_time:c.open_time,delta:point}});
  assert.deepEqual(pendingDeltaBatches([a,b,c,d],cache,now),[[d],[a,b]]);
  cache.set(Date.parse(a.open_time),{signature:deltaSignature(a),point:{open_time:a.open_time,delta:null}});
  assert.deepEqual(pendingDeltaBatches([a,b,c,d],cache,now),[[d],[b]]);
  assert.deepEqual(pendingDeltaBatches([a,b,c,d],cache,now,true),[[d],[a,b]]);
  assert.deepEqual(pendingDeltaBatches([a,b,candle(c.open_time,101)],cache,now),[[candle(c.open_time,101)],[b]]);
});
test('Replay never fetches current UTC day or bars outside initial seven-day window',()=>{
  const old=candle('2025-11-20T00:00:00Z'),recent=candle('2025-12-02T23:00:00Z'),today=candle('2025-12-03T00:00:00Z');
  assert.deepEqual(pendingDeltaBatches([old,recent,today],new Map(),now),[[recent]]);
});
