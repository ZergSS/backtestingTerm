import test from 'node:test';
import assert from 'node:assert/strict';
import {template,blankPython,preset,makeRun,references,indicatorKinds,indicatorOperand} from '../src/strategy-model.ts';

test('visual EMA template uses valid indicator references and an explicit scenario',()=>{
  const draft=template('moex');
  assert.equal(draft.definition.risk.margin,'10000');
  assert.equal(draft.definition.long_entry.conditions[0].operator,'cross_above');
  assert.equal(draft.definition.long_exit.conditions[0].operator,'cross_below');
  assert.equal(references(draft.definition,'fast'),true);
  assert.equal(references(draft.definition,'unknown'),false);
  assert.equal(blankPython().kind,'python');
  for(const [kind,spec] of Object.entries(indicatorKinds)) {
    assert.equal(indicatorOperand({kind,id:'x'}).line,spec.lines[0]);
  }
});

const scenario=()=>({...preset('moex','shares','sber'),start:'2025-12-01T00:00',end:'2025-12-02T00:00',warmupDays:1});
test('run uses immutable selected revision, UTC dates and decimal scenario fields',()=>{
  const run=makeRun('a'.repeat(32),2,scenario(),template('moex').definition);
  assert.equal(run.revision,2);
  assert.deepEqual(run.instrument,{exchange:'moex',market:'shares',symbol:'SBER',base_timeframe:'1m'});
  assert.equal(run.warmup_start,'2025-11-30T00:00:00.000Z');
  assert.equal(run.config.quantity_step,'10');
});
test('invalid intervals and unsupported risk combinations rejected before submission',()=>{
  const s=scenario(),d=template('moex').definition;
  assert.throws(()=>makeRun('x',1,{...s,end:s.start},d),/даты/);
  assert.throws(()=>makeRun('x',1,{...s,warmupDays:90},d),/даты/);
  assert.throws(()=>makeRun('x',1,{...s,config:{...s.config,quantity_step:''}},d),/числовой/);
  assert.throws(()=>makeRun('x',1,{...s,market:'spot'},{...d,short_entry:d.long_entry}),/Спот/);
  assert.throws(()=>makeRun('x',1,s,{...d,risk:{...d.risk,leverage:2}}),/лимита/);
});
