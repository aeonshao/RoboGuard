"""Unit-aware numeric comparison.

Architecture placement: deterministic tool `compare_quantity`. Exposed to specialists via
RoboGuard MCP for values they extract from free text, and called directly by the Finding
validator to recompute any comparison a finding relies on. No tolerance is applied.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

Relation = Literal["<", "<=", ">", ">=", "=="]

# alias -> (dimension, scale, offset); base value = value * scale + offset
_UNITS: dict[str, tuple[str, float, float]] = {}
for _dim, _base, _table in (
    ("length", "m", {"mm": 1e-3, "cm": 1e-2, "m": 1, "km": 1e3, "in": 0.0254, "ft": 0.3048}),
    ("speed", "m/s", {"m/s": 1, "mps": 1, "km/h": 1 / 3.6, "kph": 1 / 3.6, "mph": 0.44704}),
    ("mass", "kg", {"g": 1e-3, "kg": 1, "t": 1e3, "lb": 0.45359237}),
    ("ratio", "%", {"%": 1, "pct": 1, "percent": 1}),
    ("illuminance", "lx", {"lx": 1, "lux": 1}),
    ("time", "s", {"ms": 1e-3, "s": 1, "min": 60, "h": 3600}),
    ("density", "per_100m2", {"per_100m2": 1, "per_m2": 100}),
    ("gloss", "gu", {"gu": 1}),
):
    for _alias, _scale in _table.items():
        _UNITS[_alias] = (_dim, _scale, 0.0)
for _alias, (_scale, _offset) in {
    "c": (1, 0),
    "°c": (1, 0),
    "degc": (1, 0),
    "f": (5 / 9, -160 / 9),
    "°f": (5 / 9, -160 / 9),
    "degf": (5 / 9, -160 / 9),
    "k": (1, -273.15),
}.items():
    _UNITS[_alias] = ("temperature", _scale, _offset)

BASE_UNITS = {
    "length": "m",
    "speed": "m/s",
    "mass": "kg",
    "ratio": "%",
    "illuminance": "lx",
    "time": "s",
    "density": "per_100m2",
    "gloss": "gu",
    "temperature": "°C",
}
SUPPORTED_UNITS = tuple(sorted(_UNITS))

_PRECISION = 9  # decimal places kept after conversion, to absorb float artefacts only


class QuantityComparison(BaseModel):
    model_config = ConfigDict(frozen=True)

    dimension: str
    base_unit: str
    value_base: float
    bound_base: float
    relation: Relation
    satisfied: bool


def to_base(value: float, unit: str) -> tuple[str, float]:
    """(dimension, value in the dimension's base unit). Raises ValueError on unknown unit."""
    try:
        dim, scale, offset = _UNITS[unit.strip().lower()]
    except KeyError:
        supported = ", ".join(SUPPORTED_UNITS)
        raise ValueError(f"unsupported unit {unit!r}; supported: {supported}") from None
    return dim, round(value * scale + offset, _PRECISION)


def compare_quantity(
    value: float, unit: str, relation: Relation, bound: float, bound_unit: str
) -> QuantityComparison:
    """Evaluate `value unit <relation> bound bound_unit`. Raises ValueError if the units
    are unknown or measure different dimensions."""
    dim, v = to_base(value, unit)
    bound_dim, b = to_base(bound, bound_unit)
    if dim != bound_dim:
        raise ValueError(f"cannot compare {dim} ({unit}) with {bound_dim} ({bound_unit})")
    satisfied = {
        "<": v < b,
        "<=": v <= b,
        ">": v > b,
        ">=": v >= b,
        "==": v == b,
    }[relation]
    return QuantityComparison(
        dimension=dim,
        base_unit=BASE_UNITS[dim],
        value_base=v,
        bound_base=b,
        relation=relation,
        satisfied=satisfied,
    )
