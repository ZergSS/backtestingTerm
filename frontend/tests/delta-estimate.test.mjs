import test from 'node:test';
import assert from 'node:assert/strict';
import {indicatorKinds,availableIndicatorKinds,indicatorLabel,changeIndicatorKind,template} from '../src/strategy-model.ts';
import {sdkHints} from '../src/python-sdk-assist.ts';

test('Legacy estimates remain readable but are not offered as indicators or SDK suggestions',()=>{
  for(const kind of ['delta_estimate','cvd_estimate']){
    assert.match(indicatorLabel(kind),/оценка/);
    assert.ok(!availableIndicatorKinds.includes(kind));
    assert.deepEqual(indicatorKinds[kind],{params:{},lines:['value']});
    const def=changeIndicatorKind(template('bybit').definition,'fast',kind);
    assert.deepEqual(def.indicators[0],{id:'fast',kind});
    assert.equal(def.long_entry.conditions[0].left.line,'value');
  }
  const hints=sdkHints('from app.technical import ');
  for(const label of ['VolumeDeltaEstimate','CumulativeDeltaEstimate'])
    assert.ok(!hints.some(h=>h.label===label));
});
