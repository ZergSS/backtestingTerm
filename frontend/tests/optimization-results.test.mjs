import test from 'node:test';
import assert from 'node:assert/strict';
import {heatmapSlice,heatmapColors,comparisonMode,comparisonValues} from '../src/optimization-results.ts';

const report={spec:{axes:[{values:['5','9']},{values:['18','21','30']},{values:['0.1','0.2']}]},trials:[
  {index:0,status:'completed',score:'10'},
  {index:2,status:'completed',score:'5'},
  {index:4,status:'unranked',score:null},
  {index:6,status:'invalid',score:null},
  {index:11,status:'completed',score:'25'},
],ranking:[11,0,2]};
test('sparse heatmap respects mixed-radix indices and fixed values; no phantom trials',()=>{
  const cells=heatmapSlice(report,0,1,[0,0,0]);
  assert.deepEqual(cells.map(row=>row.map(t=>t?.index??null)),[[0,6],[2,null],[4,null]]);
  assert.deepEqual(heatmapColors(cells,false),[[1,null],[0,null],[null,null]]);
  assert.deepEqual(heatmapColors(cells,true),[[0,null],[1,null],[null,null]]);
  assert.deepEqual(heatmapSlice(report,1,0,[0,0,1]).map(row=>row.map(t=>t?.index??null)),[[null,null,null],[null,null,11]]);
});
test('equal scores are neutral and no OOS or global walk-forward winner is fabricated',()=>{
  assert.deepEqual(heatmapColors([[report.trials[0]]],false),[[0.5]]);
  assert.equal(comparisonValues(report).best.index,11);
  const wf={...report,ranking:[],walk_forward_result:{evaluated_windows:2,analytics:{compounded_return_pct:'1.2',curve_status:'partial'}}};
  assert.equal(comparisonMode(wf),'Walk-Forward');
  assert.equal(comparisonValues(wf).best,undefined);
  assert.equal(comparisonValues(wf).oosReturn,'1.2');
  assert.equal(comparisonValues(wf).curveStatus,'partial');
});
test('comparison pairs the selected IS candidate with the actual OOS trial',()=>{
  const selected={...report,holdout:{trial:{index:2,return_pct:'1'}}};
  assert.equal(comparisonValues(selected).best.index,2);
  assert.equal(comparisonValues({...selected,holdout:{trial:null}}).best,undefined);
});
