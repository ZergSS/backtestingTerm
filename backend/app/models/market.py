from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, model_validator


class Exchange(StrEnum):
    BYBIT = "bybit"
    MOEX = "moex"


class Timeframe(StrEnum):
    S30 = "30s"
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"
    W1 = "1w"
    MONTH = "1M"


class Candle(BaseModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    open_time: AwareDatetime
    close_time: AwareDatetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @model_validator(mode="after")
    def validate_candle(self):
        if self.close_time <= self.open_time:
            raise ValueError("invalid candle interval")
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError("invalid OHLC")
        if self.volume < 0:
            raise ValueError("negative volume")
        return self
