from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Iterable

from sqlalchemy import desc, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from toir_fleet.models import (
    DrillingOperation,
    DrillingRig,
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


def _is_drilling_unit(unit: EquipmentUnit | None) -> bool:
    if not unit or not unit.model:
        return False
    if unit.model.wheeled:
        return False
    machine_type = (unit.model.machine_type or "").lower()
    return "бур" in machine_type or "drill" in machine_type or machine_type in {"", "—"}


def _configured_supabase_engine(pg_engine: Engine | None = None) -> Engine | None:
    if pg_engine is not None:
        return pg_engine
    try:
        from toir_fleet.database import get_supabase_engine

        return get_supabase_engine()
    except Exception:
        return None


def _supabase_rig_id(pg_engine: Engine, internal_id: str) -> object | None:
    try:
        with pg_engine.connect() as conn:
            return conn.execute(
                select(DrillingRig.c.id)
                .where(DrillingRig.c.garage_number == internal_id)
                .limit(1)
            ).scalar_one_or_none()
    except SQLAlchemyError:
        return None


def _latest_supabase_hours(pg_engine: Engine, rig_id: object) -> float | None:
    try:
        with pg_engine.connect() as conn:
            value = conn.execute(
                select(DrillingOperation.c.engine_hours_end)
                .where(
                    DrillingOperation.c.rig_id == rig_id,
                    DrillingOperation.c.engine_hours_end.is_not(None),
                )
                .order_by(desc(DrillingOperation.c.work_date), desc(DrillingOperation.c.id))
                .limit(1)
            ).scalar_one_or_none()
    except SQLAlchemyError:
        return None
    return float(value) if value is not None else None


def _supabase_history(pg_engine: Engine, rig_id: object) -> list[tuple[date, float]]:
    try:
        with pg_engine.connect() as conn:
            rows = conn.execute(
                select(
                    DrillingOperation.c.work_date,
                    DrillingOperation.c.engine_hours_end,
                )
                .where(
                    DrillingOperation.c.rig_id == rig_id,
                    DrillingOperation.c.work_date.is_not(None),
                    DrillingOperation.c.engine_hours_end.is_not(None),
                )
                .order_by(DrillingOperation.c.work_date, DrillingOperation.c.id)
            ).all()
    except SQLAlchemyError:
        return []

    history: list[tuple[date, float]] = []
    for work_date, hours in rows:
        if isinstance(work_date, datetime):
            d = work_date.date()
        else:
            d = work_date
        if d is not None and hours is not None:
            history.append((d, float(hours)))
    return history


def insert_drilling_operation(
    pg_engine: Engine,
    internal_id: str,
    hours_value: float,
    work_date: date,
) -> bool:
    rig_id = _supabase_rig_id(pg_engine, internal_id)
    if rig_id is None:
        return False

    with pg_engine.begin() as conn:
        conn.execute(
            insert(DrillingOperation).values(
                rig_id=rig_id,
                work_date=work_date,
                engine_hours_end=Decimal(str(hours_value)),
            )
        )
    return True


def _average_from_history(history: list[tuple[date, float]]) -> float:
    if len(history) < 2:
        return DEFAULT_HOURS_PER_DAY

    by_day: dict[date, list[float]] = {}
    for d, hours in history:
        by_day.setdefault(d, []).append(hours)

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


def current_hours_with_source(
    session: Session,
    unit_id: int,
    pg_engine: Engine | None = None,
) -> tuple[float | None, str]:
    unit = session.get(EquipmentUnit, unit_id)
    if not unit:
        return None, "Нет данных"

    sqlite_hours = float(unit.current_hours)
    if not _is_drilling_unit(unit):
        return sqlite_hours, "SQLite"

    pg = _configured_supabase_engine(pg_engine)
    if pg is None:
        return sqlite_hours, "SQLite (Supabase не настроен)"

    rig_id = _supabase_rig_id(pg, unit.internal_id)
    if rig_id is None:
        return sqlite_hours, "SQLite (нет борта в Supabase)"

    latest = _latest_supabase_hours(pg, rig_id)
    if latest is None:
        return sqlite_hours, "SQLite (нет операций Supabase)"
    return latest, "Supabase"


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


def average_daily_hours(
    session: Session,
    unit_id: int,
    pg_engine: Engine | None = None,
) -> float:
    """
    Средняя наработка в сутки по логам.

    Для буровых сначала берём историю окончания смен из Supabase
    (public.drilling_operations.engine_hours_end по rig_id). Если подключения,
    борта или операций нет — используем локальные HourReading из SQLite.
    """
    unit = session.get(EquipmentUnit, unit_id)
    if _is_drilling_unit(unit):
        pg = _configured_supabase_engine(pg_engine)
        if pg is not None and unit is not None:
            rig_id = _supabase_rig_id(pg, unit.internal_id)
            if rig_id is not None:
                history = _supabase_history(pg, rig_id)
                if history:
                    return _average_from_history(history)

    readings = list(
        session.scalars(
            select(HourReading)
            .where(HourReading.unit_id == unit_id)
            .order_by(HourReading.recorded_at)
        ).all()
    )
    history: list[tuple[date, float]] = []
    for hr in readings:
        d = hr.recorded_at.date() if isinstance(hr.recorded_at, datetime) else hr.recorded_at
        history.append((d, float(hr.hours_value)))
    return _average_from_history(history)


def _unit_model_id(session: Session, unit_id: int) -> int | None:
    u = session.get(EquipmentUnit, unit_id)
    return u.model_id if u else None


def forecast_days_to_next_to(
    session: Session,
    unit_id: int,
    current_hours: float | None = None,
    pg_engine: Engine | None = None,
) -> tuple[float | None, float | None, str | None]:
    """
    Возвращает (оставшиеся м/ч до порога, прогноз суток до порога, код ТО).
    """
    mid = _unit_model_id(session, unit_id)
    if mid is None:
        return None, None, None

    unit = session.get(EquipmentUnit, unit_id)
    if current_hours is None or _is_drilling_unit(unit):
        actual_hours, _ = current_hours_with_source(session, unit_id, pg_engine)
        if actual_hours is None:
            return None, None, None
        current_hours = actual_hours

    nxt = next_maintenance_threshold(session, mid, current_hours)
    if not nxt:
        return None, None, None
    threshold, code = nxt
    remaining = threshold - current_hours
    if remaining <= 0:
        return remaining, 0.0, code

    avg = average_daily_hours(session, unit_id, pg_engine)
    days = remaining / avg if avg else None
    return remaining, days, code


def forecast_date_next_to(
    session: Session,
    unit_id: int,
    current_hours: float | None = None,
    from_date: date | None = None,
    pg_engine: Engine | None = None,
) -> date | None:
    _, days, _ = forecast_days_to_next_to(session, unit_id, current_hours, pg_engine)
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
