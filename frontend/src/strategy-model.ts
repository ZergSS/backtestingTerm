import {historyDeadline} from './replay-period.ts';
export type Operand = {kind:'price';field:string}|{kind:'constant';value:number}|{kind:'indicator';indicator_id:string;line:string};
export type Condition = {left:Operand;operator:string;right:Operand};
export type Group = {match:'all'|'any';conditions:Condition[]};
export type RuleKey = 'long_entry'|'long_exit'|'short_entry'|'short_exit';
export type Indicator = {id:string;kind:string;[key:string]:string|number|null};
export type Definition = {name:string;description:string;signal_timeframe:string;require_full_coverage:boolean;indicators:Indicator[];risk:{margin:string;leverage:number;stop_loss_pct:string|null;take_profit_pct:string|null}} & Record<RuleKey,Group|null>;
export type ResearchOrigin={optimization_id:string;candidate_index:number;window?:number|null;source_revision?:number|null;scenario:{input_id:string;signal_timeframe:string;config:Record<string,unknown>}};
export type Draft = ({kind:'visual';definition:Definition}|{kind:'python';name:string;description:string;source:string;signal_timeframe:string;require_full_coverage:boolean;environment_image?:string|null;engine?:'sdk'|'backtesting';project_snapshot?:string|null;project_module?:string|null;project_class?:string|null;parameters?:Record<string,{value_type:"int"|"float";value:string}>})&{research_origin?:ResearchOrigin|null};
export const rules: [RuleKey,string][] = [['long_entry','Вход Long'],['long_exit','Выход Long'],['short_entry','Вход Short'],['short_exit','Выход Short']];
export const frames = ['1m','5m','15m','30m','1h','4h','1d','1w','1M'];
export const priceFields = ['open','high','low','close','volume'];
export const operators = [['gt','>'],['gte','≥'],['lt','<'],['lte','≤'],['cross_above','Пересекает вверх'],['cross_below','Пересекает вниз']];
export const indicatorKinds: Record<string,{params:Record<string,number>;lines:string[]}> = {
  sma:{params:{period:20},lines:['value']},ema:{params:{period:20},lines:['value']},wma:{params:{period:20},lines:['value']},rma:{params:{period:14},lines:['value']},rsi:{params:{period:14},lines:['value']},atr:{params:{period:14},lines:['value']},rvol:{params:{period:20},lines:['value']},volatility:{params:{period:20},lines:['value']},
  macd:{params:{fast:12,slow:26,signal:9},lines:['macd','signal','histogram']},
  dmi:{params:{period:14,adx_period:14},lines:['plus_di','minus_di','adx']},
  bollinger:{params:{period:20,multiplier:2},lines:['basis','upper','lower']},
  volume:{params:{},lines:['value']},vwap:{params:{},lines:['value']},
  delta_estimate:{params:{},lines:['value']},cvd_estimate:{params:{},lines:['value']},
  ichimoku:{params:{tenkan:9,kijun:26,span_b:52,displacement:26},lines:['tenkan','kijun','span_a','span_b','chikou','cloud_a','cloud_b']},
};
export const availableIndicatorKinds = Object.keys(indicatorKinds).filter(k=>k!=='delta_estimate'&&k!=='cvd_estimate');
export const indicatorLabel = (kind:string)=>kind==='delta_estimate'?'Delta (прежняя оценка)':kind==='cvd_estimate'?'CVD (прежняя оценка)':kind.toUpperCase();
export const indicatorOperand = (i:Indicator):Operand=>({kind:'indicator',indicator_id:i.id,line:indicatorKinds[i.kind]?.lines[0]??'value'});
export const condition = ():Condition=>({left:{kind:'price',field:'close'},operator:'gt',right:{kind:'constant',value:0}});
export function template(exchange:string):Draft {
  const fast={id:'fast',kind:'ema',period:9},slow={id:'slow',kind:'ema',period:21};
  const cross=(operator:string):Group=>({match:'all',conditions:[{left:indicatorOperand(fast),operator,right:indicatorOperand(slow)}]});
  return {kind:'visual',definition:{name:'EMA 9 / 21',description:'Демонстрационная стратегия пересечения EMA.',signal_timeframe:'5m',require_full_coverage:false,indicators:[fast,slow],long_entry:cross('cross_above'),long_exit:cross('cross_below'),short_entry:null,short_exit:null,risk:{margin:exchange==='moex'?'10000':'1000',leverage:1,stop_loss_pct:null,take_profit_pct:null}}};
}
export type PythonEnvironment={name:string;image_id:string;base_image_id:string;requirements:string[];imports:string[];packages:Record<string,string>;created_at:string;engine?:'sdk'|'backtesting';project_sha?:string|null;python_version?:string|null};
export function blankPython():Draft {
  return {kind:'python',name:'Python стратегия',description:'',signal_timeframe:'5m',require_full_coverage:false,source:`from app.strategies.sdk import SignalStrategy

class MyStrategy(SignalStrategy):
    def on_signal(self, context):
        # Возвращайте команды Submit / Close.
        return None
`};
}
export function references(def:Definition,id:string):boolean {
  return rules.some(([key])=>def[key]?.conditions.some(c=>[c.left,c.right].some(o=>o.kind==='indicator'&&o.indicator_id===id)));
}
/** Change type without deleting the indicator or invalidating its rule references.
 * Compatible parameter names and output lines keep their existing values;
 * new parameters/lines use the selected indicator's defaults.
 */
export function changeIndicatorKind(def:Definition,id:string,kind:string):Definition {
  const current=def.indicators.find(i=>i.id===id);
  if(!current||current.kind===kind||!Object.hasOwn(indicatorKinds,kind))return def;
  const spec=indicatorKinds[kind];
  const previous=indicatorKinds[current.kind];
  const params=Object.fromEntries(Object.entries(spec.params).map(([key,fallback])=>{
    const value=current[key];
    return [key,previous&&Object.hasOwn(previous.params,key)&&typeof value==='number'&&Number.isFinite(value)?value:fallback];
  }));
  const next={...def,indicators:def.indicators.map(i=>i.id===id?{id,kind,...params}:i)};
  const remap=(operand:Operand):Operand=>operand.kind==='indicator'&&operand.indicator_id===id&&!spec.lines.includes(operand.line)
    ?{...operand,line:spec.lines[0]}:operand;
  for(const [key] of rules){
    const group=def[key];
    if(group)next[key]={...group,conditions:group.conditions.map(c=>({...c,left:remap(c.left),right:remap(c.right)}))};
  }
  return next;
}
export type StrategyContext={name:string;kind:Draft["kind"];signal_timeframe:string;parameters:Record<string,{value_type:"int"|"float";value:string}>;engine?:string|null;source_revision?:number|null};
export type ParameterHint={name:string;value:string;value_type:"int"|"float";source:"saved"|"literal_default"};
export type SpecificationSnapshot={instrument:{exchange:string;market:string;symbol:string;base_timeframe:"1m"};observed_at:string;source:"current_exchange";fields:Record<string,string>};
export type SpecificationOrigin=Omit<SpecificationSnapshot,"source">&{mode:"current_snapshot"|"manual_override"};
export function parameterText(context?:StrategyContext|null){
  return context?Object.entries(context.parameters??{}).map(([k,v])=>k+"="+v.value).join("; "):"";
}
export type Scenario={exchange:string;market:string;symbol:string;start:string;end:string;warmupDays:number;datasetId?:string;specificationOrigin?:SpecificationOrigin;config:Record<string,string>};
export const marketOptions:Record<string,string[]>={bybit:['linear','spot','inverse'],moex:['shares','futures']};
export function preset(exchange:string,market:string,symbol?:string):Scenario {
  const moex=exchange==='moex';
  const config:Record<string,string>={balance:moex?'100000':'10000',fee_rate:moex?'0.0005':'0.00055',max_leverage:'1',quantity_step:moex?'10':'0.001',min_quantity:moex?'10':'0.001',price_step:moex?'0.01':'0.1',slippage_bps:'0',min_notional:'0'};
  if(market==='futures'){config.quantity_step='1';config.min_quantity='1';config.contract_margin='';config.tick_value='';config.price_step='';}
  if(market==='inverse'){config.quantity_step='1';config.min_quantity='1';}
  const end=new Date();end.setUTCHours(0,0,0,0);
  return {exchange,market,symbol:symbol|| (moex?(market==='shares'?'SBER':''):(market==='inverse'?'BTCUSD':'BTCUSDT')),start:new Date(+end-86400000).toISOString().slice(0,16),end:end.toISOString().slice(0,16),warmupDays:1,config};
}
export function applySpecification(scenario:Scenario,snapshot:SpecificationSnapshot):Scenario{
  const {instrument,observed_at}=snapshot;
  if(instrument.exchange!==scenario.exchange||instrument.market!==scenario.market||instrument.symbol!==scenario.symbol.trim().toUpperCase())throw Error("Спецификация относится к другому инструменту.");
  const allowed=new Set(["price_step","quantity_step","min_quantity","min_notional","leverage_step","contract_margin","tick_value","min_price","max_price","max_quantity","max_market_quantity"]);
  const fields:Record<string,string>=Object.fromEntries(Object.entries(snapshot.fields).filter(([k,v])=>allowed.has(k)&&Number.isFinite(Number(v))));
  // Account leverage is a scenario choice, never automatically raised.
  return {...scenario,config:{...scenario.config,...fields},specificationOrigin:{instrument,observed_at,fields,mode:"current_snapshot"}};
}
export function specificationForRun(scenario:Scenario):SpecificationOrigin|undefined{
  const origin=scenario.specificationOrigin;
  if(!origin)return undefined;
  if(origin.instrument.exchange!==scenario.exchange||origin.instrument.market!==scenario.market||origin.instrument.symbol!==scenario.symbol.trim().toUpperCase())return undefined;
  const changed=Object.entries(origin.fields).some(([k,v])=>scenario.config[k]===undefined||scenario.config[k].trim()!==v.trim());
  return {...origin,mode:changed?"manual_override":"current_snapshot"};
}
export function changeScenarioSymbol(scenario:Scenario,symbol:string):Scenario{
  const next=symbol.toUpperCase();
  if(next===scenario.symbol)return scenario;
  const defaults=preset(scenario.exchange,scenario.market,next).config;
  // Contract limits are not transferable between symbols. Preserve budget and fee.
  return {...scenario,symbol:next,datasetId:undefined,specificationOrigin:undefined,
    config:{...defaults,balance:scenario.config.balance,fee_rate:scenario.config.fee_rate,
      max_leverage:scenario.config.max_leverage,slippage_bps:scenario.config.slippage_bps}};
}
const DAY_MS=86400000;
export const MAX_BACKTEST_WARMUP_DAYS=730;

/** Interpret calendar dates/minutes as UTC, independently of the user's local zone. */
export function parseUtcMinute(raw:string):Date|null {
  const match=/^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2})Z?)?$/.exec(raw.trim());
  if(!match||Number(match[1].slice(0,4))<1000)return null;
  const minute=match[1]+'T'+(match[2]??'00:00');
  const date=new Date(minute+'Z');
  return Number.isFinite(+date)&&date.toISOString().slice(0,16)===minute?date:null;
}
export function normalizeUtcMinute(raw:string):string|null {
  return parseUtcMinute(raw)?.toISOString().slice(0,16)??null;
}
type PeriodInput=Pick<Scenario,'start'|'end'|'warmupDays'>;
type PeriodValidation={ok:true;from:Date;to:Date;warm:Date;tradingDays:number;totalDays:number;maxDays:number;deadline:Date}|{ok:false;message:string};
const displayUtc=(date:Date)=>date.toISOString().slice(0,16).replace('T',' ')+' UTC';
export function validatePeriod({start,end,warmupDays}:PeriodInput,now=Date.now()):PeriodValidation {
  const from=parseUtcMinute(start),to=parseUtcMinute(end);
  if(!from)return {ok:false,message:'Начало: введите корректную дату (ГГГГ-ММ-ДД или ГГГГ-ММ-ДД ЧЧ:ММ UTC).'};
  if(!to)return {ok:false,message:'Конец: введите корректную дату (ГГГГ-ММ-ДД или ГГГГ-ММ-ДД ЧЧ:ММ UTC).'};
  if(+to<=+from)return {ok:false,message:'Конец должен быть позже начала. Для теста за один день нажмите «1 день» (конец = начало + 24 часа).'};
  if(+to>now)return {ok:false,message:'Конец '+displayUtc(to)+' находится в будущем. Выберите не позднее '+displayUtc(new Date(now))+'.'};
  if(!Number.isInteger(warmupDays)||warmupDays<0||warmupDays>MAX_BACKTEST_WARMUP_DAYS)return {ok:false,message:'Прогрев: укажите целое число от 0 до 730 дней.'};
  const warm=new Date(+from-warmupDays*DAY_MS),tradingDays=(+to-+from)/DAY_MS,totalDays=(+to-+warm)/DAY_MS;
  const deadline=historyDeadline(warm),maxDays=(+deadline-+warm)/DAY_MS;
  if(+to>+deadline)return {ok:false,message:'Период с прогревом: '+totalDays.toLocaleString('ru-RU',{maximumFractionDigits:4})+' дн. Максимум 24 календарных месяца (2 года), до '+displayUtc(deadline)+'. Сократите интервал или прогрев.'};
  return {ok:true,from,to,warm,tradingDays,totalDays,maxDays,deadline};
}
export function maxBacktestEnd(start:string,warmupDays:number,now=Date.now()):string|null {
  const from=parseUtcMinute(start);
  if(!from||!Number.isInteger(warmupDays)||warmupDays<0||warmupDays>MAX_BACKTEST_WARMUP_DAYS)return null;
  const to=new Date(Math.min(+historyDeadline(new Date(+from-warmupDays*DAY_MS)),Math.floor(now/60000)*60000));
  return +to>+from?to.toISOString().slice(0,16):null;
}
/** A deliberate range shortcut; never move the other field silently. */
export function endAfterDays(start:string,days:number,now=Date.now()):string|null {
  const from=parseUtcMinute(start);
  if(!from||!Number.isInteger(days)||days<=0)return null;
  const to=new Date(+from+days*DAY_MS);
  return +to<=now?to.toISOString().slice(0,16):null;
}
export function makeRun(id:string,revision:number,scenario:Scenario,definition?:Definition) {
  const {exchange,market,symbol,config}=scenario;
  if(!symbol.trim())throw Error('Введите тикер.');
  if(scenario.datasetId&&!/^[a-f0-9]{64}$/.test(scenario.datasetId))throw Error('Некорректный ID набора Offline.');
  const period=validatePeriod(scenario);
  if(!period.ok)throw Error(period.message);
  const {from,to,warm}=period;
  const optional=new Set(["min_price","max_price","max_quantity","max_market_quantity","leverage_step"]);
  const numeric=Object.entries(config).filter(([key,value])=>!optional.has(key)||value.trim());
  for(const [key,value] of numeric)if(!value.trim()||!Number.isFinite(Number(value)))throw Error('Заполните числовой параметр: '+key);
  if(definition&&market==='spot'&&(definition.short_entry||definition.risk.leverage!==1))throw Error('Спот: только Long и плечо 1.');
  if(definition&&market==='futures'&&definition.risk.leverage!==1)throw Error('Фьючерсы MOEX: плечо 1, укажите ГО и стоимость шага.');
  if(definition&&Number(config.max_leverage)<definition.risk.leverage)throw Error('Плечо стратегии больше лимита счёта.');
  return {strategy_id:id,revision,instrument:{exchange,market,symbol:symbol.trim().toUpperCase(),base_timeframe:'1m'},start:from.toISOString(),end:to.toISOString(),warmup_start:warm.toISOString(),config:Object.fromEntries(numeric),...(scenario.datasetId?{archive_dataset_id:scenario.datasetId}:{}),...(specificationForRun(scenario)?{specification_origin:specificationForRun(scenario)}:{})};
}
