"""Incremental gzip serialization for immutable long-running backtest artifacts."""
import gzip
from io import BytesIO, TextIOWrapper

from pydantic import TypeAdapter

from app.backtest.data import FundingEvent, MarkBar
from app.backtest.reporting import json_chunks
from app.backtest.runner import BacktestCancelled
from app.models.market import Candle

BATCH = 2048
ADAPTERS = {
    "candles": TypeAdapter(tuple[Candle, ...]),
    "marks": TypeAdapter(tuple[MarkBar, ...]),
    "funding": TypeAdapter(tuple[FundingEvent, ...]),
}


def check(event):
    if event.is_set():
        raise BacktestCancelled()


def pack_chunks(chunks, event):
    buffer=BytesIO()
    with gzip.GzipFile(fileobj=buffer,mode="wb",compresslevel=3,mtime=0) as stream:
        for chunk in chunks:
            check(event)
            stream.write(chunk)
    return buffer.getvalue()


def input_chunks(inputs):
    dataset=inputs.dataset
    # Retain exact Pydantic serialization of every record, without a huge JSON string.
    header=dataset.model_dump_json(exclude=set(ADAPTERS)).encode()
    yield b'{"dataset":'+header[:-1]
    for name,adapter in ADAPTERS.items():
        yield b',"'+name.encode()+b'":['
        rows=getattr(dataset,name)
        for i in range(0,len(rows),BATCH):
            if i: yield b","
            yield adapter.dump_json(rows[i:i+BATCH])[1:-1]
        yield b"]"
    yield b'},"account_config_json":'
    yield from json_chunks(inputs.account_config_json)
    yield b"}"


def pack_input(inputs,event):
    return pack_chunks(input_chunks(inputs),event)


def pack_csv(report,kind,event):
    buffer=BytesIO()
    with gzip.GzipFile(fileobj=buffer,mode="wb",compresslevel=3,mtime=0) as stream:
        with TextIOWrapper(stream,encoding="utf-8-sig",newline="") as text:
            class CancellableWriter:
                def write(self, value):
                    check(event)
                    return text.write(value)
            report.write_csv(kind,CancellableWriter())
    return buffer.getvalue()
