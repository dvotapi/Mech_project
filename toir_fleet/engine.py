from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from toir_fleet.models import (
    EquipmentUnit,
    HourReading,
    MaintenancePeriodicityRow,
    ToCard,
    ToCardLine,
)

DEFAULT_HOURS_PER_DAY = 10.0
MIN_HISTORY_DAYS = 7


@dataclass
class ExpandedWorkRow:
    """Одна строка работы после развёртки вложенных карт ТО."""

    source_card: str
    pp_number: str | None
    description: str | None
    resource: str | None
    unit_measure: str | None
    quantity: str | None
    catalog_number: str | None
    labor_hours: float | None
    path: tuple[str, ...] = field(default_factory=tuple)


@dataclass
class PartAggregate:
    catalog_number: str
    resource: str | None
    quantity: str | None
    unit_measure: str | None


def _lines_for_card(session: Session, code: str, model_id: int) -> list[ToCardLine]:
    card = session.scalar(
        select(ToCard).where(ToCard.code == code, ToCard.model_id == model_id)
    )
    if not card:
        return []
    return list(
        session.scalars(
            select(ToCardLine)
            .where(ToCardLine.card_id == card.id)
            .order_by(ToCardLine.line_index)
        ).all()
    )


def expand_maintenance_card(
    session: Session,
    root_code: str,
    model_id: int,
    visited: frozenset[str] | None = None,
    path_prefix: tuple[str, ...] = (),
) -> list[ExpandedWorkRow]:
    """
    Разворачивает карту ТО для заданной модели: строки «Операции согласно карте ТО-X»
    заменяются содержимым соответствующей карты этой же модели.
    """
    if visited is None:
        visited = frozenset()
    code = root_code.strip()
    if code in visited:
        return []
    visited = visited | {code}

    out: list[ExpandedWorkRow] = []
    for line in _lines_for_card(session, code, model_id):
        if line.is_summary:
            continue
        desc = (line.description or "").strip()
        if not desc and not (line.catalog_number or "").strip():
            continue

        if line.references_card_code:
            nested = expand_maintenance_card(
                session,
                line.references_card_code,
                model_id,
                visited,
                path_prefix + (code,),
            )
            out.extend(nested)
            continue

        out.append(
            ExpandedWorkRow(
                source_card=code,
                pp_number=line.pp_number,
                description=line.description,
                resource=line.resource,
                unit_measure=line.unit_measure,
                quantity=line.quantity,
                catalog_number=line.catalog_number,
                labor_hours=line.labor_hours,
                path=path_prefix + (code,),
            )
        )
    return out


def total_labor_hours(rows: Iterable[ExpandedWorkRow]) -> float:
    s = 0.0
    for r in rows:
        if r.labor_hours is not None:
            s += float(r.labor_hours)
    return round(s, 4)


def aggregate_parts(rows: Iterable[ExpandedWorkRow]) -> list[PartAggregate]:
    seen: dict[str, PartAggregate] = {}
    for r in rows:
        cn = (r.catalog_number or "").strip()
        if not cn:
            continue
        if cn not in seen:
            seen[cn] = PartAggregate(
                catalog_number=cn,
                resource=r.resource,
                quantity=r.quantity,
                unit_measure=r.unit_measure,
            )
    return sorted(seen.values(), key=lambda p: p.catalog_number)


def ordered_periodicity(session: Session, model_id: int) -> list[MaintenancePeriodicityRow]:
    return list(
        session.scalars(
            select(MaintenancePeriodicityRow)
            .where(MaintenancePeriodicityRow.model_id == model_id)
            .order_by(
                MaintenancePeriodicityRow.interval_hours,
                MaintenancePeriodicityRow.sort_order,
            )
        ).all()
    )


def next_maintenance_threshold(
    session: Session, model_id: int, current_hours: float
) -> tuple[float, str] | None:
    """Ближайший порог наработки (м/ч) и вид ТО строго выше текущих м/ч."""
    for row in ordered_periodicity(session, model_id):
        if row.interval_hours > current_hours:
            return (row.interval_hours, row.maintenance_code)
    return None


def average_daily_hours(session: Session, unit_id: int) -> float:
    """
    Средняя наработка в сутки по логам. Если размах истории < 7 суток — 10 м/ч/сут.
    """
    readings = list(
        session.scalars(
            select(HourReading)
            .where(HourReading.unit_id == unit_id)
            .order_by(HourReading.recorded_at)
        ).all()
    )
    if len(readings) < 2:
        return DEFAULT_HOURS_PER_DAY

    by_day: dict[date, list[float]] = {}
    for hr in readings:
        d = hr.recorded_at.date() if isinstance(hr.recorded_at, datetime) else hr.recorded_at
        by_day.setdefault(d, []).append(float(hr.hours_value))

    days_sorted = sorted(by_day.keys())
    span_days = (days_sorted[-1] - days_sorted[0]).days
    if span_days < MIN_HISTORY_DAYS:
        return DEFAULT_HOURS_PER_DAY

    deltas: list[float] = []
    for i in range(1, len(days_sorted)):
        d0, d1 = days_sorted[i - 1], days_sorted[i]
        span = max((d1 - d0).days, 1)
        dh = abs(by_day[d1][-1] - by_day[d0][-1])
        deltas.append(dh / span)

    if not deltas:
        return DEFAULT_HOURS_PER_DAY
    return max(sum(deltas) / len(deltas), 0.01)


def _unit_model_id(session: Session, unit_id: int) -> int | None:
    u = session.get(EquipmentUnit, unit_id)
    return u.model_id if u else None


def forecast_days_to_next_to(
    session: Session,
    unit_id: int,
    current_hours: float | None = None,
) -> tuple[float | None, float | None, str | None]:
    """
    Возвращает (оставшиеся м/ч до порога, прогноз суток до порога, код ТО).
    """
    mid = _unit_model_id(session, unit_id)
    if mid is None:
        return None, None, None

    if current_hours is None:
        u = session.get(EquipmentUnit, unit_id)
        if not u:
            return None, None, None
        current_hours = float(u.current_hours)

    nxt = next_maintenance_threshold(session, mid, current_hours)
    if not nxt:
        return None, None, None
    threshold, code = nxt
    remaining = threshold - current_hours
    if remaining <= 0:
        return remaining, 0.0, code

    avg = average_daily_hours(session, unit_id)
    days = remaining / avg if avg else None
    return remaining, days, code


def forecast_date_next_to(
    session: Session,
    unit_id: int,
    current_hours: float | None = None,
    from_date: date | None = None,
) -> date | None:
    _, days, _ = forecast_days_to_next_to(session, unit_id, current_hours)
    if days is None:
        return None
    base = from_date or date.today()
    return base + timedelta(days=float(days))


def status_color_for_remaining_hours(remaining_motor_hours: float | None) -> str:
    if remaining_motor_hours is None:
        return "gray"
    if isinstance(remaining_motor_hours, float) and math.isnan(remaining_motor_hours):
        return "gray"
    if remaining_motor_hours < 24:
        return "red"
    if remaining_motor_hours < 72:
        return "yellow"
    return "green"


def list_to_card_codes(session: Session, model_id: int, exclude_eto: bool = True) -> list[str]:
    q = (
        select(ToCard.code)
        .where(ToCard.model_id == model_id)
        .order_by(ToCard.code)
    )
    rows = session.execute(q).scalars().all()
    if exclude_eto:
        return [c for c in rows if c != "ЕТО"]
    return list(rows)


def eto_lines(session: Session, model_id: int) -> list[ToCardLine]:
    card = session.scalar(
        select(ToCard).where(ToCard.code == "ЕТО", ToCard.model_id == model_id)
    )
    if not card:
        return []
    return list(
        session.scalars(
            select(ToCardLine)
            .where(ToCardLine.card_id == card.id)
            .order_by(ToCardLine.line_index)
        ).all()
    )
