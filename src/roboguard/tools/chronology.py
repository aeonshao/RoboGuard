"""Date-ordering check for fault, corrective-action and retest sequences.

Architecture placement: deterministic tool `check_chronology`. Exposed via RoboGuard MCP
and recomputed by the Finding validator. Only ISO 8601 calendar dates are parsed; a
same-day pair is UNDETERMINED because the day alone cannot establish order.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict

PairOrder = Literal["BEFORE", "SAME_DAY", "AFTER", "UNDETERMINED"]
Overall = Literal["ORDERED", "VIOLATED", "UNDETERMINED"]


class DatedEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    date: str


class ParsedEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    raw: str
    parsed: date | None


class PairResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    earlier: str
    later: str
    order: PairOrder


class ChronologyResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    events: tuple[ParsedEvent, ...]
    pairs: tuple[PairResult, ...]
    overall: Overall


def _parse(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def check_chronology(events: list[DatedEvent]) -> ChronologyResult:
    """Check that `events` occurred strictly in the order given.

    VIOLATED if any adjacent pair is out of order; ORDERED only if every pair is BEFORE;
    otherwise UNDETERMINED (unparseable date or same-day pair).
    """
    if len(events) < 2:
        raise ValueError("at least two events are required")
    parsed = tuple(ParsedEvent(label=e.label, raw=e.date, parsed=_parse(e.date)) for e in events)
    pairs = []
    for a, b in zip(parsed, parsed[1:], strict=False):
        if a.parsed is None or b.parsed is None:
            order: PairOrder = "UNDETERMINED"
        elif a.parsed < b.parsed:
            order = "BEFORE"
        elif a.parsed == b.parsed:
            order = "SAME_DAY"
        else:
            order = "AFTER"
        pairs.append(PairResult(earlier=a.label, later=b.label, order=order))
    orders = {p.order for p in pairs}
    overall: Overall = (
        "VIOLATED" if "AFTER" in orders else "ORDERED" if orders == {"BEFORE"} else "UNDETERMINED"
    )
    return ChronologyResult(events=parsed, pairs=tuple(pairs), overall=overall)
