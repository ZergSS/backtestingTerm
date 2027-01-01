import type {Definition} from './strategy-model.ts';

export type StrategyAttachment={strategy_id:string;revision:number;name:string;kind:'visual'|'python';image_id?:string|null;signal_timeframe:string;require_full_coverage:boolean;warmup_start:string;warmup_bars:number};
export type StrategyState={strategy_active?:boolean;strategy_attachment?:StrategyAttachment|null;strategy_processed_bars?:number;strategy_error?:string|null};
export type AttachRequest={strategy_id:string;revision:number;warmup_days:number;config:Record<string,string>};
type ReplayClock={start:string;current:string;state:string};
export type StrategySummary={id:string;name:string;kind:'visual'|'python';revision:number;archived:boolean};
export type StrategyRevision={revision:number;created_at:string};
export type SelectedStrategy=StrategySummary&{selected_revision:number;draft:{kind:'visual';definition:Definition}|{kind:'python';name?:string;signal_timeframe?:string;engine?:'sdk'|'backtesting'}};

export function attachBlockReason(clock:ReplayClock,accountActive:boolean,busy:boolean):string {
  if(busy)return 'Дождитесь завершения операции.';
  if(accountActive)return 'Сначала сбросьте текущий виртуальный счёт.';
  if(Date.parse(clock.current)!==Date.parse(clock.start)||!['paused','stopped'].includes(clock.state))
    return 'Остановите Replay и вернитесь к его началу для подключения стратегии.';
  return '';
}
export function supportedReplayStrategy(exchange:string,market:string,symbol:string){
  const upper=symbol.trim().toUpperCase();
  return exchange==='moex'?['shares','futures'].includes(market):
    exchange==='bybit'&&(['linear','spot'].includes(market)&&upper.endsWith('USDT')||market==='inverse'&&upper.endsWith('USD'));
}
export function replayScenario(exchange:string,market:string):Record<string,string>{
  const moex=exchange==='moex';
  const config:Record<string,string>={
    balance:moex?'100000':market==='inverse'?'0.01':'10000',
    fee_rate:moex?'0.0005':market==='spot'?'0.001':'0.00055',
    max_leverage:'1',quantity_step:moex?'10':'0.001',min_quantity:moex?'10':'0.001',
    price_step:moex?'0.01':'0.1',slippage_bps:'0',min_notional:'0',
  };
  if(market==='inverse'||market==='futures'){config.quantity_step='1';config.min_quantity='1';}
  if(market==='futures'){config.contract_margin='';config.tick_value='';config.price_step='';}
  return config;
}
export function makeAttachRequest(saved:SelectedStrategy|null, market:string,config:Record<string,string>,warmupDays:number):AttachRequest {
  if(!saved||saved.archived||!Number.isInteger(saved.selected_revision)||saved.selected_revision<1)
    throw Error('Выберите сохранённую ревизию.');
  if(!Number.isInteger(warmupDays)||warmupDays<0||warmupDays>2)
    throw Error('Прогрев: от 0 до 2 дней.');
  if(saved.draft.kind==='python'&&saved.draft.engine==='backtesting')throw Error('Backtesting.py доступен только в Backtest.');
  const d=saved.draft.kind==='visual'?saved.draft.definition:null;
  if(d&&market==='spot'&&(d.short_entry||d.risk.leverage!==1))throw Error('Спот: только Long и плечо 1.');
  if(d&&market==='futures'&&d.risk.leverage!==1)throw Error('Фьючерсы MOEX: плечо 1, укажите ГО и стоимость шага.');
  const keys=['balance','fee_rate','max_leverage','quantity_step','min_quantity','price_step','slippage_bps','min_notional'];
  if(market==='futures')keys.push('contract_margin','tick_value');
  const clean:Record<string,string>={};
  for(const key of keys){
    const value=config[key]?.trim();
    if(!value||!Number.isFinite(Number(value)))throw Error('Заполните числовой параметр: '+key);
    const n=Number(value);
    if(['fee_rate','slippage_bps','min_notional'].includes(key)?n<0:n<=0)
      throw Error('Некорректное значение: '+key);
    clean[key]=value;
  }
  if(Number(clean.balance)>1e9||Number(clean.fee_rate)>.01||Number(clean.slippage_bps)>100)
    throw Error('Проверьте баланс, комиссию и проскальзывание.');
  if(Number(clean.max_leverage)<1||Number(clean.max_leverage)<(d?.risk.leverage??1))throw Error('Плечо стратегии больше лимита счёта.');
  if(['spot','futures'].includes(market)&&Number(clean.max_leverage)!==1)throw Error('Для этого рынка укажите плечо 1.');
  return {strategy_id:saved.id,revision:saved.selected_revision,warmup_days:warmupDays,config:clean};
}
