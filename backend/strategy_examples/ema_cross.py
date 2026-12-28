"""Python editor template: same execution semantics as visual EMA crossover."""
from decimal import Decimal
from app.strategies.sdk import Close, OrderRequest, SignalStrategy, Submit
from app.technical import EMA


class EMACross(SignalStrategy):
    def __init__(self, environment, fast=9, slow=21, margin=Decimal("10")):
        super().__init__(environment)
        if not 1 <= fast < slow <= 500:
            raise ValueError("Expected 1 <= fast < slow <= 500")
        self.fast,self.slow=EMA(fast),EMA(slow)
        self.margin=margin
        self.previous=(None,None)

    def update(self, close):
        old=self.previous
        now=(self.fast.update(close),self.slow.update(close))
        self.previous=now
        if None in (*old,*now):
            return False,False
        return old[0]<=old[1] and now[0]>now[1],old[0]>=old[1] and now[0]<now[1]

    def on_signal_warmup(self, bar):
        self.update(bar.candle.close)

    def on_signal(self, context):
        above,below=self.update(context.candle.close)
        account=context.account
        if account.positions:
            if below:
                return [Close(position_id=p.id) for p in account.positions if not p.close_pending]
        elif not account.pending_orders and above:
            return [Submit(request=OrderRequest(side="long",margin=self.margin,leverage=1,sl_mode="price_pct",tp_mode="price_pct"))]
