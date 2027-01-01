import test from 'node:test';
import assert from 'node:assert/strict';
import {attachBlockReason,supportedReplayStrategy,replayScenario,makeAttachRequest} from '../src/replay-strategy-model.ts';
import {template} from '../src/strategy-model.ts';

const id='a'.repeat(32);
const saved=(market='moex',revision=1)=>({id,name:'EMA',kind:'visual',revision:4,selected_revision:revision,archived:false,draft:template(market)});
const start='2025-12-01T00:00:00Z';
const clock={start,current:start,state:'paused'};

test('attach requires fresh paused or stopped replay with no account or operation',()=>{
  assert.equal(attachBlockReason(clock,false,false),'');
  assert.equal(attachBlockReason({...clock,state:'stopped',current:'2025-12-01T03:00:00+03:00'},false,false),'');
  for(const [state,account,busy] of [[{...clock,state:'playing'},false,false],[{...clock,current:'2025-12-01T00:01:00Z'},false,false],[clock,true,false],[clock,false,true]])
    assert.ok(attachBlockReason(state,account,busy));
});

test('supported instruments match paper replay API',()=>{
  for(const [e,m,s,ok] of [['moex','shares','SBER',true],['moex','futures','RIH4',true],['bybit','linear','BTCUSDT',true],['bybit','spot','ETHUSDT',true],['bybit','inverse','BTCUSD',true],['bybit','linear','BTCUSDC',false],['bybit','inverse','BTCUSDT',false],['else','linear','BTCUSDT',false]])
    assert.equal(supportedReplayStrategy(e,m,s),ok);
});

test('attach uses selected immutable revision, not latest, with explicit decimal scenario',()=>{
  const strategy=saved('moex',2),config=replayScenario('moex','shares');
  const body=makeAttachRequest(strategy,'shares',config,1);
  assert.deepEqual(body,{strategy_id:id,revision:2,warmup_days:1,config});
  assert.equal(config.balance,'100000');
  assert.equal(config.quantity_step,'10');
  assert.equal(replayScenario('bybit','linear').quantity_step,'0.001');
  assert.equal(replayScenario('bybit','inverse').balance,'0.01');
  assert.equal(replayScenario('bybit','inverse').quantity_step,'1');
  config.balance='500';
  assert.equal(body.config.balance,'100000');
});

test('reject invalid selection, native backtesting, unsupported warmup and numeric/risk settings',()=>{
  const strategy=saved('bybit');
  const config=replayScenario('bybit','linear');
  for(const choice of [null,{...strategy,archived:true},{...strategy,draft:{kind:'python',engine:'backtesting'}},{...strategy,selected_revision:0}])
    assert.throws(()=>makeAttachRequest(choice,'linear',config,1));
  for(const days of [-1,3,1.5])assert.throws(()=>makeAttachRequest(strategy,'linear',config,days));
  for(const values of [{balance:''},{fee_rate:'1'},{min_quantity:'0'},{price_step:'-1'},{slippage_bps:'101'},{max_leverage:'0.5'}])
    assert.throws(()=>makeAttachRequest(strategy,'linear',{...config,...values},1));
  strategy.draft.definition.risk.leverage=2;
  assert.throws(()=>makeAttachRequest(strategy,'spot',config,1));
  assert.throws(()=>makeAttachRequest(strategy,'linear',config,1));
  assert.equal(makeAttachRequest(strategy,'linear',{...config,max_leverage:'3'},2).config.max_leverage,'3');
});

test('MOEX futures need fixed guarantee margin, tick value and tick size',()=>{
  const strategy=saved('moex');
  const config=replayScenario('moex','futures');
  assert.throws(()=>makeAttachRequest(strategy,'futures',config,0));
  const complete={...config,price_step:'10',contract_margin:'15000',tick_value:'20'};
  assert.equal(makeAttachRequest(strategy,'futures',complete,0).config.contract_margin,'15000');
  strategy.draft.definition.risk.leverage=2;
  assert.throws(()=>makeAttachRequest(strategy,'futures',complete,0));
});

test('SDK revision attaches with scenario; native engine remains Backtest-only',()=>{
  const strategy={...saved('bybit',2),kind:'python',draft:{kind:'python',engine:'sdk',signal_timeframe:'5m'}};
  const config=replayScenario('bybit','linear');
  assert.equal(makeAttachRequest(strategy,'linear',config,1).revision,2);
  assert.throws(()=>makeAttachRequest({...strategy,draft:{kind:'python',engine:'backtesting'}},'linear',config,1),/Backtesting.py/);
});
