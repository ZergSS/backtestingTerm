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
