import test from 'node:test';
import assert from 'node:assert/strict';
import {template,preset} from '../src/strategy-model.ts';
import {availableTargets,newAxis,newForm,compileOptimization,makeOptimizationRequest,rankedTrials,targetKey} from '../src/optimization-model.ts';

const definition=template('moex').definition;
const target=(field,id=null)=>availableTargets(definition).find(t=>t.field===field&&t.indicator_id===id);
const axis=(field,id,values)=>({...newAxis(target(field,id)),values});
const form=(axes,extra={})=>({...newForm(definition),axes,...extra});

test('indicator fields and risk axes refer to exact ids, not ambiguous dotted paths',()=>{
  const d={...definition,indicators:[{id:'a.b',kind:'macd',fast:5,slow:10,signal:3},{id:'a',kind:'volume'}]};
  const targets=availableTargets(d);
  assert.equal(targets.filter(t=>t.indicator_id==='a.b').length,3);
  assert.equal(targets.filter(t=>t.indicator_id==='a').length,0);
  assert.equal(targetKey(targets[0]),JSON.stringify(['a.b','fast']));
  assert.equal(target('stop_loss_pct').current,null);
});

test('grid enumerates lists and exact decimal ranges with inclusive aligned end',()=>{
  const result=compileOptimization(definition,form([
    axis('period','fast','5, 9; 12'),
    {...newAxis(target('stop_loss_pct')),mode:'range',from:'0.1',to:'0.4',step:'0.1'}
  ]));
  assert.deepEqual(result.spec.axes[0],{indicator_id:'fast',field:'period',values:['5','9','12']});
  assert.deepEqual(result.spec.axes[1].values,['0.1','0.2','0.3','0.4']);
  assert.equal(result.cardinality,12);
  assert.equal(result.trialCount,12);
});

test('rejects duplicate values or targets, fractional periods and oversize or reversed ranges',()=>{
  for(const [a,pattern] of [
    [axis('period','fast','1, 01.0'),/повторяться/],
    [axis('period','fast','2.1'),/целые/],
    [axis('period','fast','501'),/границ/],
    [{...newAxis(target('period','fast')),mode:'range',from:'1',to:'65',step:'1'},/64/],
    [{...newAxis(target('period','fast')),mode:'range',from:'10',to:'1',step:'1'},/начало/],
    [axis('stop_loss_pct',null,'0'),/границ/],
  ])assert.throws(()=>compileOptimization(definition,form([a])),pattern);
  assert.throws(()=>compileOptimization(definition,form([axis('period','fast','1,2'),axis('period','fast','3')])),/дважды/);
});

test('random search respects trial cap and grid rejects it',()=>{
  const axes=[axis('period','fast','5,6,7,8'),axis('period','slow','18,19,20,21')];
  assert.throws(()=>compileOptimization(definition,form(axes,{maxTrials:'4'})),/16 комбинаций/);
  const plan=compileOptimization(definition,form(axes,{method:'random',maxTrials:'4',seed:'12'}));
  assert.equal(plan.trialCount,4);
  assert.equal(plan.cardinality,16);
  assert.equal(plan.spec.seed,12);
});

test('submission uses immutable revision, UTC, decimals, and fixed scenario; base leverage does not reject sweep',()=>{
  const scenario={...preset('moex','shares','SBER'),start:'2025-12-01',end:'2025-12-02',warmupDays:1};
  const d={...definition,risk:{...definition.risk,leverage:2}};
  const plan=makeOptimizationRequest('a'.repeat(32),3,scenario,d,form([axis('leverage',null,'1,2')]));
  assert.equal(plan.body.run.revision,3);
  assert.equal(plan.body.run.warmup_start,'2025-11-30T00:00:00.000Z');
  assert.equal(plan.body.run.config.quantity_step,'10');
  assert.deepEqual(plan.body.spec.axes[0].values,['1','2']);
  assert.equal(plan.maximumBars,5760);
  assert.throws(()=>makeOptimizationRequest('x',1,{...scenario,market:'spot'}, {...d,short_entry:d.long_entry},form([axis('leverage',null,'1')])),/Спот/);
});

test('server ranking is authoritative, invalid and unranked follow in index order',()=>{
  const report={ranking:[3,0],trials:[{index:2,status:'invalid'},{index:0,status:'completed'},{index:1,status:'unranked'},{index:3,status:'completed'}]};
  assert.deepEqual(rankedTrials(report).map(t=>t.index),[3,0,1,2]);
  assert.deepEqual(report.trials.map(t=>t.index),[2,0,1,3]);
});

test('Python optimizer preserves parameter names and int/float types, not visual risk fields',async()=>{
  const {makePythonOptimizationRequest,newPythonForm,newPythonAxis}=await import('../src/optimization-model.ts');
  const draft={kind:'python',name:'Python',description:'',source:'pass',signal_timeframe:'5m',require_full_coverage:false,engine:'sdk'};
  const scenario={...preset('bybit','linear','BTCUSDT'),start:'2025-12-01',end:'2025-12-02',warmupDays:1};
  const form={...newPythonForm(),axes:[
    {...newPythonAxis(),target:'period',values:'5; 10'},
    {...newPythonAxis(),target:'threshold',valueType:'float',mode:'range',from:'0.1',to:'0.3',step:'0.1'}
  ]};
  const plan=makePythonOptimizationRequest('a'.repeat(32),2,scenario,draft,form);
  assert.equal(plan.body.spec.kind,'python');
  assert.equal(plan.body.run.revision,2);
  assert.deepEqual(plan.body.spec.axes,[
    {indicator_id:null,field:'period',value_type:'int',values:['5','10']},
    {indicator_id:null,field:'threshold',value_type:'float',values:['0.1','0.2','0.3']}
  ]);
  assert.equal(plan.trialCount,6);
  assert.throws(()=>makePythonOptimizationRequest('x',1,scenario,draft,{...form,maxTrials:'33'}),/32/);
  assert.throws(()=>makePythonOptimizationRequest('x',1,scenario,draft,{...form,axes:[{...newPythonAxis(),target:'environment',values:'1'}]}),/имя/);
  assert.throws(()=>makePythonOptimizationRequest('x',1,{...scenario,market:'spot'},{...draft,engine:'backtesting'},form),/Backtesting.py/);
});

test('native optimize uses a bounded full grid and includes verification cost',async()=>{
  const {makePythonOptimizationRequest,newPythonForm,newPythonAxis}=await import('../src/optimization-model.ts');
  const draft={kind:'python',name:'Native',source:'pass',signal_timeframe:'5m',engine:'backtesting'};
  const scenario={...preset('moex','shares','SBER'),start:'2025-12-01',end:'2025-12-02',warmupDays:1};
  const form={...newPythonForm(),optimizer:'native',axes:[{...newPythonAxis(),target:'units',values:'1;2'}]};
  const plan=makePythonOptimizationRequest('x',1,scenario,draft,form);
  assert.equal(plan.body.spec.optimizer,'native');
  assert.equal(plan.maximumBars,2880*5);
  assert.throws(()=>makePythonOptimizationRequest('x',1,scenario,draft,{...form,method:'random'}),/полный перебор/);
  assert.throws(()=>makePythonOptimizationRequest('x',1,scenario,{...draft,engine:'sdk'},form),/Backtesting.py/);
});

test('holdout boundary is UTC and accounts for one independent evaluation',async()=>{
  const {defaultHoldout}=await import('../src/optimization-model.ts');
  const scenario={...preset('moex','shares','SBER'),start:'2025-12-01',end:'2025-12-03',warmupDays:1};
  const axes=[axis('period','fast','5; 9')];
  const plan=makeOptimizationRequest('x',1,scenario,definition,form(axes,{holdoutStart:'2025-12-02'}));
  assert.equal(plan.body.spec.holdout_start,'2025-12-02T00:00:00.000Z');
  assert.equal(plan.maximumBars,2880*3);
  assert.equal(plan.trialCount,2);
  assert.equal(defaultHoldout(scenario),'2025-12-02 09:36');
  assert.throws(()=>makeOptimizationRequest('x',1,scenario,definition,form(axes,{holdoutStart:scenario.end})),/Out-of-Sample/);
});

test('Walk-Forward uses complete disjoint test windows and accounts for expanding training',()=>{
  const scenario={...preset('moex','shares','SBER'),start:'2025-12-01',end:'2025-12-04',warmupDays:0};
  const axes=[axis('period','fast','5; 9')];
  const walkForward={trainHours:'24',testHours:'24',mode:'rolling'};
  const plan=makeOptimizationRequest('x',1,scenario,definition,form(axes,{walkForward}));
  assert.deepEqual(plan.body.spec.walk_forward,{train_minutes:1440,test_minutes:1440,mode:'rolling'});
  assert.equal(plan.windowCount,2);
  assert.equal(plan.trialCount,4);
  assert.equal(plan.maximumBars,8640);
  const expanded=makeOptimizationRequest('x',1,scenario,definition,form(axes,{walkForward:{...walkForward,mode:'expanding'}}));
  assert.equal(expanded.maximumBars,11520);
  assert.throws(()=>makeOptimizationRequest('x',1,scenario,definition,form(axes,{walkForward:{...walkForward,testHours:'48'}})),/2 до 16/);
  assert.throws(()=>makeOptimizationRequest('x',1,scenario,definition,form(axes,{walkForward,holdoutStart:'2025-12-02'})),/либо/);
});

test('Walk-Forward charts preserve window gaps and only deduplicate within each window',async()=>{
  const {walkForwardSeries}=await import('../src/optimization-model.ts');
  const row=(window_index,time,equity_index,drawdown_pct)=>({window_index,time,equity_index,drawdown_pct});
  const t='2025-12-01T01:00:00Z';
  const points=[row(0,t,'110','0'),row(0,t,'108','2'),row(2,t,'108','2'),
    row(2,'2025-12-01T02:00:00Z','100','10')];
  const result=walkForwardSeries(points,'equity_index');
  assert.deepEqual(result.map(r=>r.window),[0,2]);
  assert.deepEqual(result.map(r=>r.data.map(p=>p.value)),[[108],[108,100]]);
  assert.deepEqual(walkForwardSeries(points,'drawdown_pct').map(r=>r.data.map(p=>p.value)),[[2],[2,10]]);
});

test('extended Python budget admits a complete grid beyond 32, with explicit budget and zero overall time limit',async()=>{
  const {newPythonForm,newPythonAxis,makePythonOptimizationRequest}=await import('../src/optimization-model.ts');
  const scenario={...preset('bybit','linear','ENAUSDT'),start:'2025-01-01',end:'2025-07-01',warmupDays:30};
  const draft={kind:'python',name:'SDK',description:'',source:'pass',signal_timeframe:'15m',require_full_coverage:false,engine:'sdk'};
  const form={...newPythonForm(),axes:[{...newPythonAxis(),target:'period',mode:'range',from:'1',to:'40',step:'1'}],maxTrials:'40'};
  const plan=()=>makePythonOptimizationRequest('x',1,scenario,draft,{...form,extendedBudget:true,barBudget:'20000000',timeMinutes:'0'});
  assert.throws(()=>makePythonOptimizationRequest('x',1,scenario,draft,form));
  assert.equal(plan().trialCount,40);
  assert.deepEqual(plan().body.spec.research_budget,{bar_evaluations:20000000,time_limit_seconds:0});
  assert.throws(()=>makePythonOptimizationRequest('x',1,scenario,draft,{...form,extendedBudget:true,barBudget:'0',timeMinutes:'0'}));
  assert.throws(()=>makePythonOptimizationRequest('x',1,scenario,draft,{...form,extendedBudget:true,barBudget:'20000000',timeMinutes:'0',walkForward:{trainHours:'24',testHours:'24',mode:'rolling'}}),/2 до 16/);
});

test('parallel Python workers are explicit and restricted to independent platform trials',async()=>{
  const {newPythonForm,newPythonAxis,makePythonOptimizationRequest}=await import('../src/optimization-model.ts');
  const scenario={...preset('bybit','linear','ENAUSDT'),start:'2025-01-01',end:'2025-01-04',warmupDays:1};
  const draft={kind:'python',name:'SDK',source:'pass',signal_timeframe:'15m',engine:'sdk'};
  const form={...newPythonForm(),axes:[{...newPythonAxis(),target:'period',values:'5;9;13'}]};
  const plan=extra=>makePythonOptimizationRequest('x',1,scenario,draft,{...form,...extra});
  assert.equal(plan({parallelWorkers:'2'}).body.spec.parallel_workers,2);
  assert.equal(plan({parallelWorkers:'2'}).maximumBars,plan({}).maximumBars);
  assert.throws(()=>plan({parallelWorkers:'9'}));
  assert.equal(plan({parallelWorkers:'2',holdoutStart:'2025-01-03'}).body.spec.parallel_workers,2);
});

test('scenario timeframe labels, mixed axes and validation are consistent across editors',async()=>{
  const {newPythonForm,newPythonAxis,makePythonOptimizationRequest,scenarioTargets,newAxis,axisValueLabel}=await import('../src/optimization-model.ts');
  const scenario={...preset('bybit','linear','ENAUSDT'),start:'2025-01-01',end:'2025-01-04',warmupDays:1};
  const draft={kind:'python',name:'SDK',source:'pass',signal_timeframe:'15m',engine:'sdk'};
  const frame={...newPythonAxis(),scope:'scenario',target:'signal_timeframe',values:'5m; 15m; 1h'};
  const fee={...newPythonAxis(),scope:'scenario',target:'fee_rate',valueType:'float',values:'0.0005; 0.001'};
  const python={...newPythonForm(),axes:[{...newPythonAxis(),target:'period',values:'200;300'},frame,fee]};
  const plan=makePythonOptimizationRequest('x',1,scenario,draft,python);
  assert.equal(plan.trialCount,12);
  assert.deepEqual(plan.body.spec.axes[1].values,['5','15','60']);
  assert.equal(axisValueLabel(plan.body.spec.axes[1],'60'),'1h');
  assert.equal(plan.body.spec.axes[2].scope,'scenario');
  assert.ok(makePythonOptimizationRequest('x',1,scenario,draft,{...python,holdoutStart:'2025-01-03'}).body.spec.holdout_start);
  assert.throws(()=>makePythonOptimizationRequest('x',1,scenario,draft,{...python,axes:[{...frame,values:'2m'}]}));
  const visualAxis={...newAxis(scenarioTargets('5m',scenario)[0]),values:'5m; 1h'};
  const v=makeOptimizationRequest('x',1,scenario,definition,form([visualAxis]));
  assert.deepEqual(v.body.spec.axes[0].values,['5','60']);
  assert.equal(v.body.spec.axes[0].scope,'scenario');
});

test('TPE uses pinned configuration and bounded unique trial plan; Pareto requires return objective',()=>{
  const axes=[axis('period','fast','5,6,7,8'),axis('period','slow','18,19,20,21')];
  const options={method:'tpe',maxTrials:'4',tpeStartup:'2',seed:'12',pareto:true};
  const plan=compileOptimization(definition,form(axes,options));
  assert.equal(plan.trialCount,4);
  assert.deepEqual(plan.spec.tpe,{version:'4.6.0',algorithm:'1',startup_trials:2});
  assert.equal(plan.spec.pareto,true);
  assert.throws(()=>compileOptimization(definition,form(axes,{...options,objective:'profit_factor'})),/Pareto/);
  assert.equal(compileOptimization(definition,form(axes,{...options,holdoutStart:'2025-12-01',holdoutSelection:'pareto_min_drawdown',holdoutMaxDrawdown:'5'})).spec.holdout_max_drawdown_pct,'5');
});

test('parallel TPE Walk-Forward accepts extended budget and automatic windows',async()=>{
  const {newPythonForm,newPythonAxis,makePythonOptimizationRequest,autoWalkForward}=await import('../src/optimization-model.ts');
  const scenario={...preset('bybit','linear','ENAUSDT'),start:'2025-01-01',end:'2025-01-09',warmupDays:1};
  const draft={kind:'python',name:'SDK',source:'pass',signal_timeframe:'15m',engine:'sdk'};
  const plan=makePythonOptimizationRequest('x',1,scenario,draft,{...newPythonForm(),axes:[{...newPythonAxis(),target:'period',values:'5;9;13'}],method:'tpe',pareto:true,holdoutSelection:'pareto_min_drawdown',parallelWorkers:'3',walkForward:autoWalkForward(scenario),extendedBudget:true,barBudget:'20000000',timeMinutes:'60'});
  assert.equal(plan.windowCount,4);
  assert.equal(plan.body.spec.parallel_workers,3);
  assert.equal(plan.body.spec.holdout_selection,'pareto_min_drawdown');
  assert.equal(plan.body.spec.research_budget.time_limit_seconds,3600);
});
