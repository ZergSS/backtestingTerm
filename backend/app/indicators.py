from pydantic import BaseModel, Field

from app.technical.ichimoku import ichimoku_plot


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
    return ichimoku_plot(body.bars, body.tenkan, body.kijun, body.span_b, body.displacement)
