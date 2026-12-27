from pydantic import BaseModel, Field
from math import isfinite


class PriceBar(BaseModel):
    high: float
    low: float
    close: float


class IchimokuRequest(BaseModel):
    bars: list[PriceBar] = Field(max_length=100000)
    tenkan: int = Field(default=9, ge=1, le=500)
    kijun: int = Field(default=26, ge=1, le=500)
    span_b: int = Field(default=52, ge=1, le=500)
    displacement: int = Field(default=26, ge=1, le=500)


def ichimoku(body: IchimokuRequest):
    bars = body.bars
    for bar in bars:
        if not all(isfinite(x) for x in (bar.high, bar.low, bar.close)) or not bar.low <= bar.close <= bar.high:
            raise ValueError("Invalid OHLC data")
    result = {key: [] for key in ("tenkan", "kijun", "span_a", "span_b", "chikou")}

    def midpoint(i, period):
        if i + 1 < period:
            return None
        window = bars[i + 1 - period:i + 1]
        return (max(x.high for x in window) + min(x.low for x in window)) / 2

    def add(key, index, value, source):
        if value is not None and index >= 0:
            result[key].append({"index": index, "value": value, "source": source})

    for i, bar in enumerate(bars):
        tenkan = midpoint(i, body.tenkan)
        kijun = midpoint(i, body.kijun)
        add("tenkan", i, tenkan, i)
        add("kijun", i, kijun, i)
        add("span_a", i + body.displacement,
            (tenkan + kijun) / 2 if tenkan is not None and kijun is not None else None, i)
        add("span_b", i + body.displacement, midpoint(i, body.span_b), i)
        add("chikou", i - body.displacement, bar.close, i)
    return result
