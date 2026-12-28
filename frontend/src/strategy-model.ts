export type Operand = {kind:'price';field:string}|{kind:'constant';value:number}|{kind:'indicator';indicator_id:string;line:string};
export type Condition = {left:Operand;operator:string;right:Operand};
export type Group = {match:'all'|'any';conditions:Condition[]};
export type RuleKey = 'long_entry'|'long_exit'|'short_entry'|'short_exit';
export type Indicator = {id:string;kind:string;[key:string]:string|number|null};
export type Definition = {name:string;description:string;signal_timeframe:string;require_full_coverage:boolean;indicators:Indicator[];risk:{margin:string;leverage:number;stop_loss_pct:string|null;take_profit_pct:string|null}} & Record<RuleKey,Group|null>;
export type Draft = {kind:'visual';definition:Definition}|{kind:'python';name:string;description:string;source:string;signal_timeframe:string;require_full_coverage:boolean};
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
  ichimoku:{params:{tenkan:9,kijun:26,span_b:52,displacement:26},lines:['tenkan','kijun','span_a','span_b','chikou','cloud_a','cloud_b']},
};
export const indicatorOperand = (i:Indicator):Operand=>({kind:'indicator',indicator_id:i.id,line:indicatorKinds[i.kind]?.lines[0]??'value'});
export const condition = ():Condition=>({left:{kind:'price',field:'close'},operator:'gt',right:{kind:'constant',value:0}});
export function template(exchange:string):Draft {
  const fast={id:'fast',kind:'ema',period:9},slow={id:'slow',kind:'ema',period:21};
  const cross=(operator:string):Group=>({match:'all',conditions:[{left:indicatorOperand(fast),operator,right:indicatorOperand(slow)}]});
  return {kind:'visual',definition:{name:'EMA 9 / 21',description:'Демонстрационная стратегия пересечения EMA.',signal_timeframe:'5m',require_full_coverage:false,indicators:[fast,slow],long_entry:cross('cross_above'),long_exit:cross('cross_below'),short_entry:null,short_exit:null,risk:{margin:exchange==='moex'?'10000':'1000',leverage:1,stop_loss_pct:null,take_profit_pct:null}}};
}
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
export type Scenario={exchange:string;market:string;symbol:string;start:string;end:string;warmupDays:number;config:Record<string,string>};
export const marketOptions:Record<string,string[]>={bybit:['linear','spot','inverse'],moex:['shares','futures']};
export function preset(exchange:string,market:string,symbol?:string):Scenario {
  const moex=exchange==='moex';
  const config:Record<string,string>={balance:moex?'100000':'10000',fee_rate:moex?'0.0005':'0.00055',max_leverage:'1',quantity_step:moex?'10':'0.001',min_quantity:moex?'10':'0.001',price_step:moex?'0.01':'0.1',slippage_bps:'0',min_notional:'0'};
  if(market==='futures'){config.quantity_step='1';config.min_quantity='1';config.contract_margin='';config.tick_value='';config.price_step='';}
  if(market==='inverse'){config.quantity_step='1';config.min_quantity='1';}
  const end=new Date();end.setUTCHours(0,0,0,0);
  return {exchange,market,symbol:symbol|| (moex?(market==='shares'?'SBER':''):(market==='inverse'?'BTCUSD':'BTCUSDT')),start:new Date(+end-86400000).toISOString().slice(0,16),end:end.toISOString().slice(0,16),warmupDays:1,config};
}
export function makeRun(id:string,revision:number,scenario:Scenario,definition:Definition) {
  const {exchange,market,symbol,start,end,warmupDays,config}=scenario;
  const from=new Date(start+'Z'),to=new Date(end+'Z'),warm=new Date(+from-warmupDays*86400000);
  if(!symbol.trim())throw Error('Введите тикер.');
  if(!Number.isInteger(warmupDays)||warmupDays<0||!Number.isFinite(+warm)||!Number.isFinite(+to)||+to<=+from||+to>Date.now()||+to-+warm>90*86400000)throw Error('Проверьте даты UTC: начало < конец, конец в прошлом, период вместе с прогревом ≤ 90 дней.');
  const numeric=Object.entries(config);
  for(const [key,value] of numeric)if(!value.trim()||!Number.isFinite(Number(value)))throw Error('Заполните числовой параметр: '+key);
  if(market==='spot'&&(definition.short_entry||definition.risk.leverage!==1))throw Error('Спот: только Long и плечо 1.');
  if(market==='futures'&&definition.risk.leverage!==1)throw Error('Фьючерсы MOEX: плечо 1, укажите ГО и стоимость шага.');
  if(Number(config.max_leverage)<definition.risk.leverage)throw Error('Плечо стратегии больше лимита счёта.');
  return {strategy_id:id,revision,instrument:{exchange,market,symbol:symbol.trim().toUpperCase(),base_timeframe:'1m'},start:from.toISOString(),end:to.toISOString(),warmup_start:warm.toISOString(),config};
}
