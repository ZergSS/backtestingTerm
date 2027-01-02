/** Local SDK completions, not a Python language server or execution engine. */
export const MAX_PYTHON_SOURCE=65536;
export type Hint={label:string;detail:string;insert?:string;snippet?:boolean};
const hints=(names:string[],detail:string):Hint[]=>names.map(label=>({label,detail}));
export function sdkHints(before:string):Hint[]{
  if(/\bcontext\.account\.[\w]*$/.test(before))
    return hints(['positions','pending_orders','balance','equity','cash','available','mark_price','candle','index','time'],'Снимок виртуального счёта (только чтение)');
  if(/\bcontext\.candle\.[\w]*$/.test(before))
    return hints(['open','high','low','close','volume','open_time','close_time'],'Закрытая сигнальная свеча');
  if(/\bcontext\.[\w]*$/.test(before))
    return hints(['account','candle','bar','index','time'],'Контекст закрытого сигнала');
  if(/\bfrom app\.technical import /.test(before))
    return hints(['SMA','EMA','WMA','RMA','RSI','ATR','MACD','DMI','ADX','BollingerBands','LogVolatility','Volume','RVOL','VWAP','Ichimoku','VolumeDeltaEstimate','CumulativeDeltaEstimate'],'Потоковый индикатор SDK');
  return [
    ...hints(['SignalStrategy','Submit','Close','Cancel','Amend','OrderRequest','SetProtection','SetBreakeven','SetTrailing'],'Компонент Python SDK'),
    {label:'sdk_import',detail:'Импорт базовых команд SDK',insert:'from app.strategies.sdk import SignalStrategy, OrderRequest, Submit, Close'},
    {label:'on_signal',detail:'Обработчик закрытого сигнала',insert:'def on_signal(self, context):\n    ${1:return None}',snippet:true},
    {label:'on_signal_warmup',detail:'Прогрев без торговых команд',insert:'def on_signal_warmup(self, bar):\n    ${1:pass}',snippet:true},
    {label:'submit_long',detail:'Виртуальная рыночная заявка Long',insert:'Submit(request=OrderRequest(side="long", margin=Decimal("${1:1000}")))',snippet:true},
    {label:'submit_short',detail:'Виртуальная рыночная заявка Short (не spot)',insert:'Submit(request=OrderRequest(side="short", margin=Decimal("${1:1000}")))',snippet:true},
    {label:'close_position',detail:'Закрыть виртуальную позицию',insert:'Close(position_id=${1:position.id})',snippet:true},
  ];
}
export const pythonTemplates:Record<string,{title:string;source:string}>={
  empty:{title:'Пустая стратегия',source:`from app.strategies.sdk import SignalStrategy

class MyStrategy(SignalStrategy):
    def on_signal(self, context):
        return None
`},
  ema:{title:'EMA 9 / 21',source:`from decimal import Decimal
from app.strategies.sdk import SignalStrategy, OrderRequest, Submit, Close
from app.technical import EMA

class EMACross(SignalStrategy):
    def __init__(self, environment):
        super().__init__(environment)
        self.fast = EMA(9)
        self.slow = EMA(21)
        self.previous = (None, None)
        self.margin = Decimal("1000")  # Сценарная маржа; настройте для инструмента

    def update(self, close):
        old = self.previous
        now = (self.fast.update(close), self.slow.update(close))
        self.previous = now
        if None in (*old, *now):
            return False, False
        return old[0] <= old[1] and now[0] > now[1], old[0] >= old[1] and now[0] < now[1]

    def on_signal_warmup(self, bar):
        self.update(bar.candle.close)

    def on_signal(self, context):
        above, below = self.update(context.candle.close)
        account = context.account
        if account.positions and below:
            return [Close(position_id=p.id) for p in account.positions if not p.close_pending]
        if not account.positions and not account.pending_orders and above:
            return [Submit(request=OrderRequest(side="long", margin=self.margin))]
        return None
`},
};
