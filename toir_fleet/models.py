from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


SupabaseMetadata = MetaData(schema="public")

DrillingRig = Table(
    "drilling_rigs",
    SupabaseMetadata,
    Column("id", Integer, primary_key=True),
    Column("garage_number", String),
    Column("brand", String),
    Column("model", String),
)

DrillingOperation = Table(
    "drilling_operations",
    SupabaseMetadata,
    Column("id", Integer, primary_key=True),
    Column("rig_id", Integer),
    Column("work_date", Date),
    Column("engine_hours_end", Numeric),
)


class EquipmentModel(Base):
    __tablename__ = "equipment_models"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    machine_type: Mapped[str] = mapped_column(String(128), default="Буровая установка")
    brand: Mapped[str] = mapped_column(String(128), default="JK Drilling")
    model_name: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    engine_brand: Mapped[str | None] = mapped_column(String(128), nullable=True)
    engine_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    engine_power_kw: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_t: Mapped[float | None] = mapped_column(Float, nullable=True)
    length_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    width_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    height_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    wheeled: Mapped[bool] = mapped_column(Boolean, default=False)
    """Колёсная техника: учёт километража и модели шасси на борту."""

    units: Mapped[list["EquipmentUnit"]] = relationship(back_populates="model")
    periodicity_rows: Mapped[list["MaintenancePeriodicityRow"]] = relationship(
        back_populates="model", cascade="all, delete-orphan"
    )
    to_cards: Mapped[list["ToCard"]] = relationship(
        back_populates="model", cascade="all, delete-orphan"
    )


class EquipmentUnit(Base):
    __tablename__ = "equipment_units"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("equipment_models.id"), nullable=False)
    internal_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    serial_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    current_hours: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    current_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    chassis_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(64), default="В работе")

    model: Mapped["EquipmentModel"] = relationship(back_populates="units")
    hour_readings: Mapped[list["HourReading"]] = relationship(
        back_populates="unit",
        order_by="HourReading.recorded_at",
        cascade="all, delete-orphan",
    )
    eto_checks: Mapped[list["EtoChecklistItem"]] = relationship(
        back_populates="unit",
        cascade="all, delete-orphan",
    )


class HourReading(Base):
    __tablename__ = "hour_readings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("equipment_units.id"), nullable=False)
    hours_value: Mapped[float] = mapped_column(Float, nullable=False)
    km_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    source: Mapped[str] = mapped_column(String(64), default="МАКС")

    unit: Mapped["EquipmentUnit"] = relationship(back_populates="hour_readings")


class MaintenancePeriodicityRow(Base):
    """Строка графика «Наработка → Вид ТО» из Периодичность ТО.csv."""

    __tablename__ = "maintenance_periodicity"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("equipment_models.id"), nullable=False)
    interval_hours: Mapped[float] = mapped_column(Float, nullable=False)
    maintenance_code: Mapped[str] = mapped_column(String(32), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    model: Mapped["EquipmentModel"] = relationship(back_populates="periodicity_rows")


class ToCard(Base):
    """Карта ТО (ТО-50, ТО-1000) или ЕТО — привязана к модели техники."""

    __tablename__ = "to_cards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("equipment_models.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    is_eto: Mapped[bool] = mapped_column(Boolean, default=False)
    title: Mapped[str | None] = mapped_column(String(256), nullable=True)

    model: Mapped["EquipmentModel"] = relationship(back_populates="to_cards")
    lines: Mapped[list["ToCardLine"]] = relationship(
        back_populates="card", order_by="ToCardLine.line_index"
    )

    __table_args__ = (UniqueConstraint("model_id", "code", name="uq_to_card_model_code"),)


class ToCardLine(Base):
    __tablename__ = "to_card_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    card_id: Mapped[int] = mapped_column(ForeignKey("to_cards.id"), nullable=False)
    line_index: Mapped[int] = mapped_column(Integer, nullable=False)
    pp_number: Mapped[str | None] = mapped_column(String(16), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    resource: Mapped[str | None] = mapped_column(Text, nullable=True)
    unit_measure: Mapped[str | None] = mapped_column(String(32), nullable=True)
    quantity: Mapped[str | None] = mapped_column(String(64), nullable=True)
    catalog_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    labor_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_summary: Mapped[bool] = mapped_column(Boolean, default=False)
    references_card_code: Mapped[str | None] = mapped_column(String(32), nullable=True)

    card: Mapped["ToCard"] = relationship(back_populates="lines")


class EtoChecklistItem(Base):
    """Отметки ежесменного осмотра по борту и дате."""

    __tablename__ = "eto_checklist_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("equipment_units.id"), nullable=False)
    shift_date: Mapped[date] = mapped_column(Date, nullable=False)
    line_index: Mapped[int] = mapped_column(Integer, nullable=False)
    done: Mapped[bool] = mapped_column(Boolean, default=False)

    unit: Mapped["EquipmentUnit"] = relationship(back_populates="eto_checks")

    __table_args__ = (
        UniqueConstraint("unit_id", "shift_date", "line_index", name="uq_eto_unit_date_line"),
    )
