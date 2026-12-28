import test from 'node:test';
import assert from 'node:assert/strict';
import {template,blankPython,preset,makeRun,references,indicatorKinds,indicatorOperand,parseUtcMinute,normalizeUtcMinute,validatePeriod,endAfterDays,maxBacktestEnd} from '../src/strategy-model.ts';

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
  assert.throws(()=>makeRun('x',1,{...s,end:s.start},d),/Конец должен быть позже/);
  assert.throws(()=>makeRun('x',1,{...s,warmupDays:731},d),/Прогрев/);
  assert.throws(()=>makeRun('x',1,{...s,config:{...s.config,quantity_step:''}},d),/числовой/);
  assert.throws(()=>makeRun('x',1,{...s,market:'spot'},{...d,short_entry:d.long_entry}),/Спот/);
  assert.throws(()=>makeRun('x',1,s,{...d,risk:{...d.risk,leverage:2}}),/лимита/);
});

test('date-only input and UTC minutes normalize without local timezone shifts',()=>{
  assert.equal(normalizeUtcMinute('2025-12-01'),'2025-12-01T00:00');
  assert.equal(normalizeUtcMinute('2025-12-01 13:15'),'2025-12-01T13:15');
  assert.equal(parseUtcMinute('2025-12-01T13:15Z').toISOString(),'2025-12-01T13:15:00.000Z');
  for(const value of ['','2025-02-29','2025-04-31','2025-13-01','2025-12-01 24:00','2025-12-01 00:60'])
    assert.equal(parseUtcMinute(value),null);
});

test('date validation explains exact error and honors inclusive two-calendar-year limit',()=>{
  const now=Date.parse('2026-01-01T00:00:00Z');
  const validate=(patch={})=>validatePeriod({...scenario(),...patch},now);
  assert.match(validate({start:'2025-02-30'}).message,/Начало:/);
  assert.match(validate({end:''}).message,/Конец:/);
  assert.match(validate({end:'2025-12-01'}).message,/Конец должен быть позже/);
  assert.match(validate({end:'2026-01-02'}).message,/будущем/);
  assert.match(validate({warmupDays:NaN}).message,/Прогрев:/);
  assert.match(validate({warmupDays:.5}).message,/Прогрев:/);
  const exactly=validate({start:'2024-01-02',end:'2026-01-01',warmupDays:1});
  assert.equal(exactly.ok,true);
  assert.equal(exactly.totalDays,731);
  assert.equal(exactly.maxDays,731);
  assert.match(validate({start:'2024-01-01 23:59',end:'2026-01-01',warmupDays:1}).message,/24 календарных месяца/);
  assert.equal(validate({start:'2020-03-01',end:'2022-02-28',warmupDays:1}).ok,true);
  assert.equal(validate({start:'2020-03-01',end:'2022-02-28 00:01',warmupDays:1}).ok,false);
  assert.equal(maxBacktestEnd('2024-01-02',1,now),'2026-01-01T00:00');
  assert.equal(maxBacktestEnd('2025-12-01',1,now),'2026-01-01T00:00');
});
test('one-day shortcut creates exclusive end and declines future ranges',()=>{
  const now=Date.parse('2025-12-03T00:00:00Z');
  assert.equal(endAfterDays('2025-12-01',1,now),'2025-12-02T00:00');
  assert.equal(endAfterDays('2025-12-01 13:15',1,now),'2025-12-02T13:15');
  assert.equal(endAfterDays('2025-12-01',7,now),null);
  assert.equal(endAfterDays('2025-02-30',1,now),null);
  const run=makeRun('a'.repeat(32),1,{...scenario(),start:'2025-12-01',end:'2025-12-02'},template('moex').definition);
  assert.equal(run.start,'2025-12-01T00:00:00.000Z');
  assert.equal(run.end,'2025-12-02T00:00:00.000Z');
});

test('Python run references saved revision, not source or runner options',()=>{
  const s=scenario();
  const run=makeRun('a'.repeat(32),3,s);
  assert.equal(run.revision,3);
  assert.equal(run.instrument.symbol,'SBER');
  assert.equal('source' in run,false);
  assert.equal('broker_socket' in run,false);
  assert.throws(()=>makeRun('a'.repeat(32),3,{...s,end:s.start}),/Конец должен быть позже/);
});
