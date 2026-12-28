import test from 'node:test';
import assert from 'node:assert/strict';
import {MAX_PYTHON_SOURCE,pythonTemplates,sdkHints} from '../src/python-sdk-assist.ts';

test('SDK suggestions use context-specific account and candle fields',()=>{
  assert.ok(sdkHints('    context.account.po').some(h=>h.label==='positions'));
  assert.ok(!sdkHints('    context.account.po').some(h=>h.label==='open'));
  assert.ok(sdkHints('    context.candle.cl').some(h=>h.label==='close'));
  assert.ok(sdkHints('from app.technical import EM').some(h=>h.label==='EMA'));
});
test('Python templates are bounded SDK classes and snippets are explicit',()=>{
  for(const template of Object.values(pythonTemplates)){
    assert.ok(template.source.length<=MAX_PYTHON_SOURCE);
    assert.match(template.source,/class \w+\(SignalStrategy\):/);
    assert.match(template.source,/def on_signal\(self, context\):/);
  }
  assert.ok(sdkHints('Submit').some(h=>h.label==='submit_long'&&h.snippet));
});
