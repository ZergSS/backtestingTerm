import test from 'node:test';
import assert from 'node:assert/strict';
import {replayDeadline,replayEnd,REPLAY_MAX_MONTHS} from '../src/replay-period.ts';

test('Replay supports 24 calendar months, including UTC leap day clamp',()=>{
  assert.equal(REPLAY_MAX_MONTHS,24);
  assert.equal(replayDeadline(new Date('2020-02-29T12:34:00Z')).toISOString(),'2022-02-28T12:34:00.000Z');
  assert.equal(replayDeadline(new Date('2023-01-01T10:00:00+03:00')).toISOString(),'2025-01-01T07:00:00.000Z');
});
test('Replay end remains bounded by closed historical minutes or archived days',()=>{
  const start=new Date('2024-01-01T00:00:00Z'),now=Date.parse('2025-03-01T12:34:56Z');
  assert.equal(replayEnd(start,'1m',now).toISOString(),'2025-03-01T12:34:00.000Z');
  assert.equal(replayEnd(start,'30s',now).toISOString(),'2025-03-01T00:00:00.000Z');
  assert.equal(replayEnd(start,'1m',Date.parse('2026-12-01T00:00:00Z')).toISOString(),'2026-01-01T00:00:00.000Z');
  assert.ok(Number.isNaN(+replayEnd(new Date('invalid'),'1m',now)));
});
