import test from 'node:test';
import assert from 'node:assert/strict';
import {periodError,parseSessions,validDay} from '../src/historical-data-model.ts';

test('archive period is exact UTC days and capped at two calendar years',()=>{
  const p={instrument:{exchange:'moex',market:'shares',symbol:'SBER',base_timeframe:'1m'},start_day:'2024-02-29',end_day:'2026-02-28'};
  assert.equal(periodError(p,'2027-01-01'),'');
  assert.match(periodError({...p,end_day:'2026-03-01'},'2027-01-01'),/24/);
  assert.match(periodError({...p,end_day:'2028-01-01'},'2027-01-01'),/UTC/);
  assert.equal(validDay('2025-02-29'),false);
  assert.equal(validDay('2024-02-29'),true);
  assert.ok(periodError({...p,instrument:{...p.instrument,exchange:'bybit',market:'linear'}},'2027-01-01'));
});
test('operator sessions are sorted UTC ranges; blank explicitly represents closed day',()=>{
  assert.deepEqual(parseSessions(''),[]);
  assert.deepEqual(parseSessions('07:00–15:50\n16:00-24:00'),[{start:420,end:950},{start:960,end:1440}]);
  for(const s of ['07:00-06:00','24:00-24:00','06:00-07:00\n06:59-08:00','00:00-25:00','7:00-8:00'])assert.throws(()=>parseSessions(s));
});

test('archive permits 731-day range through leap year but rejects an extra UTC day',()=>{
  for(const [exchange,market,symbol] of [['moex','shares','SBER'],['bybit','linear','BTCUSDT']]){
    const p={instrument:{exchange,market,symbol,base_timeframe:'1m'},start_day:'2023-01-01',end_day:'2025-01-01'};
    assert.equal(periodError(p,'2027-01-01'),'');
    assert.match(periodError({...p,end_day:'2025-01-02'},'2027-01-01'),/24/);
  }
});
