import test from 'node:test';
import assert from 'node:assert/strict';
import {locateBar,markerRows,indicatorLines,mergeRows,unix} from '../src/replay-diagnostics-model.ts';
const iso=n=>new Date(n*1000).toISOString();
const bar=(start,end)=>[start,{open_time:iso(start),close_time:iso(end),open:1,high:2,low:1,close:2,volume:1}];
const rows=[bar(60,120),bar(180,240)];
const event=(seq,start,kind,extras={})=>({seq,bar_open:iso(start),time:iso(start+60),kind,action:'Submit',side:'long',accepted:true,...extras});
test('locates real displayed candle; never snaps across gaps or onto next candle',()=>{
  assert.equal(locateBar(rows,60),60);
  assert.equal(locateBar(rows,119),60);
  assert.equal(locateBar(rows,120),null);
  assert.equal(locateBar(rows,179),null);
  assert.equal(locateBar(rows,180),180);
  assert.equal(locateBar(rows,240),null);
});
test('signals and fills distinct, filter observation watermark, aggregate on higher chart TF',()=>{
  const events=[event(1,60,'command'),event(2,180,'entry'),event(3,180,'exit',{reason:'stop_loss'}),event(4,120,'entry')];
  let marks=markerRows(events,rows,iso(120));
  assert.deepEqual(marks.map(m=>[m.time,m.text]),[[60,'Сигнал LONG']]);
  marks=markerRows(events,rows,iso(240));
  assert.deepEqual(marks.map(m=>[m.time,m.text]),[[60,'Сигнал LONG'],[180,'LONG'],[180,'SL']]);
  marks=markerRows(events,[bar(0,300)],iso(240));
  assert.ok(marks.some(m=>m.text==='LONG ×2'&&m.time===0));
  assert.equal(markerRows([event(1,60,'command',{side:'short'})],rows,iso(120),true)[0].text,'Сигнал SELL');
});
test('actual visual indicator samples are placed on observed base candle, last sample for higher TF, no future',()=>{
  const make=(seq,open,value)=>({seq,bar_open:iso(open),time:iso(open+60),signal_close:iso(open),values:{ema:{value}}});
  const data=[make(1,60,null),make(2,180,4),make(3,240,8)];
  assert.deepEqual(indicatorLines(data,rows,iso(240),'ema').get('value'),[{time:60},{time:180,value:4}]);
  assert.deepEqual(indicatorLines(data,[bar(0,300)],iso(240),'ema').get('value'),[{time:0,value:4}]);
});
test('paged deltas deduplicate, reset clears old records and client retention bounded',()=>{
  const old=[{seq:1},{seq:2}],page={rows:[{seq:2},{seq:3}],reset:false,next:3};
  assert.deepEqual(mergeRows(old,page,2),[{seq:2},{seq:3}]);
  assert.deepEqual(mergeRows(old,{...page,reset:true,rows:[{seq:7}]}),[{seq:7}]);
});
