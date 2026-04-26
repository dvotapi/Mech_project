"""Одноразовые правки схемы SQLite (добавление model_id к регламентам)."""

from __future__ import annotations

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine


def _default_model_id(conn) -> int | None:
    return conn.execute(text("SELECT MIN(id) FROM equipment_models")).scalar()


def migrate_regulations_model_id(engine: Engine) -> None:
    """Добавляет model_id к periodicity и to_cards; сохраняет id карт для to_card_lines."""
    insp = inspect(engine)
    tables = insp.get_table_names()
    if "equipment_models" not in tables:
        return

    mid = None
    with engine.connect() as c:
        mid = _default_model_id(c)
    if mid is None:
        return

    with engine.begin() as conn:
        if "maintenance_periodicity" in tables:
            pcols = {c["name"] for c in insp.get_columns("maintenance_periodicity")}
            if "model_id" not in pcols:
                conn.execute(
                    text(
                        "ALTER TABLE maintenance_periodicity ADD COLUMN "
                        "model_id INTEGER REFERENCES equipment_models(id)"
                    )
                )
                conn.execute(
                    text(
                        "UPDATE maintenance_periodicity SET model_id = :mid "
                        "WHERE model_id IS NULL"
                    ),
                    {"mid": mid},
                )

        if "to_cards" not in tables:
            return

        tcols = {c["name"] for c in insp.get_columns("to_cards")}
        if "model_id" in tcols:
            return

        conn.execute(text("PRAGMA foreign_keys=OFF"))
        conn.execute(
            text(
                """
                CREATE TABLE to_cards_new (
                    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                    model_id INTEGER NOT NULL,
                    code VARCHAR(32) NOT NULL,
                    is_eto INTEGER NOT NULL DEFAULT 0,
                    title VARCHAR(256),
                    FOREIGN KEY(model_id) REFERENCES equipment_models (id),
                    UNIQUE (model_id, code)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO to_cards_new (id, model_id, code, is_eto, title)
                SELECT id, :mid, code, COALESCE(is_eto, 0), title
                FROM to_cards
                """
            ),
            {"mid": mid},
        )
        conn.execute(text("DROP TABLE to_cards"))
        conn.execute(text("ALTER TABLE to_cards_new RENAME TO to_cards"))
        conn.execute(text("PRAGMA foreign_keys=ON"))


def migrate_wheeled_odometer(engine: Engine) -> None:
    """Добавляет признак колёсной модели, пробег и шасси на борту, км в логе МАКС."""
    insp = inspect(engine)
    tables = insp.get_table_names()
    if "equipment_models" not in tables:
        return

    mcols = {c["name"] for c in insp.get_columns("equipment_models")}
    ucols = (
        {c["name"] for c in insp.get_columns("equipment_units")}
        if "equipment_units" in tables
        else set()
    )
    hcols = (
        {c["name"] for c in insp.get_columns("hour_readings")}
        if "hour_readings" in tables
        else set()
    )

    with engine.begin() as conn:
        if "wheeled" not in mcols:
            conn.execute(
                text(
                    "ALTER TABLE equipment_models ADD COLUMN wheeled INTEGER NOT NULL DEFAULT 0"
                )
            )
        if "equipment_units" in tables:
            if "current_km" not in ucols:
                conn.execute(text("ALTER TABLE equipment_units ADD COLUMN current_km REAL"))
            if "chassis_model" not in ucols:
                conn.execute(
                    text("ALTER TABLE equipment_units ADD COLUMN chassis_model VARCHAR(128)")
                )
        if "hour_readings" in tables and "km_value" not in hcols:
            conn.execute(text("ALTER TABLE hour_readings ADD COLUMN km_value REAL"))
