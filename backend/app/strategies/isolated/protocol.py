"""Bounded JSON wire contract; never deserialize Python objects from the worker."""
import json
from decimal import Decimal
from typing import Any

from pydantic import TypeAdapter

from app.backtest.runner import Amend, Cancel, Close, SetBreakeven, SetProtection, SetTrailing, Submit
from app.strategies.sdk import StrategyEnvironment, SignalContext
from app.technical import ClosedTimeframeBar
from app.trading import OrderRequest

VERSION = 1
MAX_REQUEST = 512 * 1024
MAX_REPLY = 64 * 1024
MAX_SOURCE = 65536
MAX_COMMANDS = 32
ENVIRONMENT = TypeAdapter(StrategyEnvironment)
BAR = TypeAdapter(ClosedTimeframeBar)
SIGNAL = TypeAdapter(SignalContext)
COMMANDS = {cls.__name__: cls for cls in
            (Submit, Cancel, Amend, Close, SetBreakeven, SetProtection, SetTrailing)}
DECIMAL_FIELDS = {"margin", "price", "fraction", "stop_loss", "take_profit", "percent"}


class SandboxError(RuntimeError):
    """A failed strategy or isolation boundary; never a completed result."""


def encode(value: dict, limit: int) -> bytes:
    try:
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise SandboxError("Invalid protocol JSON") from exc
    if len(raw) + 1 > limit:
        raise SandboxError("Protocol frame exceeds byte limit")
    return raw + b"\n"


def _invalid_constant(value):
    raise ValueError("Nonfinite JSON constant")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def decode(raw: bytes, limit: int) -> dict:
    if len(raw) > limit or not raw.endswith(b"\n"):
        raise SandboxError("Invalid protocol frame size or termination")
    try:
        value = json.loads(raw, parse_constant=_invalid_constant, object_pairs_hook=_unique_pairs)
        if not isinstance(value, dict):
            raise ValueError("Expected object")
        return value
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise SandboxError("Malformed protocol JSON") from exc


def validate_message(value, fields, seq):
    if (set(value) != set(fields) or type(value.get("seq")) is not int
            or value["seq"] != seq or type(value.get("version")) is not int
            or value["version"] != VERSION):
        raise SandboxError("Invalid protocol envelope or sequence")


def _fields(data: Any, model):
    if not isinstance(data, dict) or set(data) - set(model.model_fields):
        raise SandboxError("Unknown or invalid command fields")
    for key, value in data.items():
        if key == "request":
            _fields(value, OrderRequest)
        elif key in DECIMAL_FIELDS and value is not None:
            # Exact bounded decimal strings only. Avoid hostile exponents and
            # enormous decimal formatting/rounding inside the trusted Core.
            if not isinstance(value, str) or not 1 <= len(value) <= 64:
                raise SandboxError("Expected bounded decimal string")
            try:
                number = Decimal(value)
                if (not number.is_finite() or abs(number.as_tuple().exponent) > 30
                        or abs(number) > Decimal("1e15")):
                    raise ValueError("Decimal out of bounds")
            except (ArithmeticError, ValueError) as exc:
                raise SandboxError("Invalid command decimal") from exc
        elif value is not None and (type(value) not in (str, int) or
                                    isinstance(value, str) and len(value) > 128):
            raise SandboxError("Invalid command field value")


def encode_commands(commands):
    if commands is None:
        return []
    result = []
    for command in commands:
        if len(result) >= MAX_COMMANDS:
            raise SandboxError("Too many commands per signal")
        if type(command) not in COMMANDS.values():
            raise SandboxError("Unsupported command")
        result.append({"type": type(command).__name__, "data": command.model_dump(mode="json")})
    return result


def decode_commands(values):
    if not isinstance(values, list) or len(values) > MAX_COMMANDS:
        raise SandboxError("Invalid command list")
    result = []
    for value in values:
        if not isinstance(value, dict) or set(value) != {"type", "data"}:
            raise SandboxError("Invalid command envelope")
        name, data = value["type"], value["data"]
        if not isinstance(name, str) or name not in COMMANDS:
            raise SandboxError("Unknown command type")
        model = COMMANDS[name]
        _fields(data, model)
        try:
            result.append(model.model_validate(data))
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise SandboxError("Invalid command parameters") from exc
    return tuple(result)
