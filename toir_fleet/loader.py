from __future__ import annotations

import csv
import io
import re
from pathlib import Path

import pandas as pd
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from toir_fleet.database import project_root
from toir_fleet.models import (
    EquipmentModel,
    EquipmentUnit,
    MaintenancePeriodicityRow,
    ToCard,
    ToCardLine,
)

LABOR_COL_CANDIDATES = ("Труд-ты (ч/ч)", "Труд-ты(ч/ч)", "Труд-ты")

DISK_DEFAULT_MODEL_NAME = "JK830-2"

REF_CARD_RE = re.compile(
    r"(?:Операции\s+)?согласно\s+карте\s+((?:ТО|TO)-\d+)",
    re.IGNORECASE,
)


def normalize_to_code(raw: str) -> str:
    m = re.match(r"^(?:ТО|TO)-(\d+)$", raw.strip(), re.IGNORECASE)
    if m:
        return f"ТО-{m.group(1)}"
    return raw.strip()


def parse_comma_float(value) -> float | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    s = str(value).strip()
    if not s or s in ("—", "-", "–", "nan"):
        return None
    s = s.replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _normalize_catalog(val) -> str | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    s = str(val).strip()
    if not s or s in ("—", "-", "–"):
        return None
    return s


def _is_design_equipment_csv(path: Path) -> bool:
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            row = next(reader, None)
            if not row:
                return False
            second = next(reader, None)
            if second and "(PK)" in str(second[0]):
                return True
    except OSError:
        pass
    return False


def resolve_model_id_for_import(
    session: Session, *, model_name: str | None = None, model_id: int | None = None
) -> int | None:
    if model_id is not None:
        return model_id if session.get(EquipmentModel, model_id) else None
    name = model_name or DISK_DEFAULT_MODEL_NAME
    em = session.scalar(select(EquipmentModel).where(EquipmentModel.model_name == name))
    if em:
        return em.id
    em = session.scalar(select(EquipmentModel).order_by(EquipmentModel.id))
    return em.id if em else None


def delete_to_cards_for_model(session: Session, model_id: int) -> None:
    card_ids = list(
        session.scalars(select(ToCard.id).where(ToCard.model_id == model_id)).all()
    )
    if card_ids:
        session.execute(delete(ToCardLine).where(ToCardLine.card_id.in_(card_ids)))
    session.execute(delete(ToCard).where(ToCard.model_id == model_id))


def delete_periodicity_for_model(session: Session, model_id: int) -> None:
    session.execute(
        delete(MaintenancePeriodicityRow).where(MaintenancePeriodicityRow.model_id == model_id)
    )


def delete_regulations_for_model(session: Session, model_id: int) -> None:
    """Полностью удаляет периодичность и все карты ТО/ЕТО для модели."""
    delete_periodicity_for_model(session, model_id)
    delete_to_cards_for_model(session, model_id)


def seed_equipment_model_and_units(session: Session, data_dir: Path) -> None:
    models_path = data_dir / "Проектирвание БД - equipment_models.csv"
    units_path = data_dir / "Проектирвание БД - equipment_units.csv"

    model_name = DISK_DEFAULT_MODEL_NAME
    em = session.scalar(select(EquipmentModel).where(EquipmentModel.model_name == model_name))
    if em is None:
        em = EquipmentModel(
            machine_type="Буровая установка",
            brand="JK Drilling",
            model_name=model_name,
            engine_brand="Cummins",
            engine_model="QSZ13-C450-30",
            engine_power_kw=335.0,
            weight_t=22.0,
            length_m=10.6,
            width_m=2.55,
            height_m=3.4,
        )
        session.add(em)
        session.flush()

    existing_units = set(session.scalars(select(EquipmentUnit.internal_id)).all())
    demo_boards = [
        ("Борт-001", "SN-JK830-001", 1240.0),
        ("Борт-002", "SN-JK830-002", 980.5),
        ("Борт-003", "SN-JK830-003", 2100.0),
    ]

    if _is_design_equipment_csv(units_path):
        for internal_id, serial, hours in demo_boards:
            if internal_id in existing_units:
                continue
            session.add(
                EquipmentUnit(
                    model_id=em.id,
                    internal_id=internal_id,
                    serial_number=serial,
                    current_hours=hours,
                    status="В работе",
                )
            )
        return

    try:
        df = pd.read_csv(units_path, encoding="utf-8-sig")
    except Exception:
        for internal_id, serial, hours in demo_boards:
            if internal_id in existing_units:
                continue
            session.add(
                EquipmentUnit(
                    model_id=em.id,
                    internal_id=internal_id,
                    serial_number=serial,
                    current_hours=hours,
                    status="В работе",
                )
            )
        return

    cols = {c.lower().strip(): c for c in df.columns}
    id_col = cols.get("internal_id") or cols.get("бортовой номер")
    if id_col is None:
        for internal_id, serial, hours in demo_boards:
            if internal_id in existing_units:
                continue
            session.add(
                EquipmentUnit(
                    model_id=em.id,
                    internal_id=internal_id,
                    serial_number=serial,
                    current_hours=hours,
                    status="В работе",
                )
            )
        return

    for _, row in df.iterrows():
        internal_id = str(row.get(id_col, "")).strip()
        if not internal_id or internal_id in existing_units:
            continue
        serial = None
        if "serial_number" in df.columns:
            serial = row.get("serial_number")
        ch = 0.0
        if "current_hours" in df.columns:
            ch = float(parse_comma_float(row.get("current_hours")) or 0)
        session.add(
            EquipmentUnit(
                model_id=em.id,
                internal_id=internal_id,
                serial_number=str(serial) if serial and str(serial) != "nan" else None,
                current_hours=ch,
                status="В работе",
            )
        )


def _periodicity_df_to_rows(df: pd.DataFrame, model_id: int) -> list[MaintenancePeriodicityRow]:
    hour_col = next(c for c in df.columns if "Наработка" in str(c) or "м/ч" in str(c))
    try:
        to_col = next(c for c in df.columns if "Вид" in str(c) and "ТО" in str(c))
    except StopIteration:
        to_col = df.columns[1] if len(df.columns) > 1 else df.columns[0]

    rows: list[MaintenancePeriodicityRow] = []
    for i, row in df.iterrows():
        h = parse_comma_float(row[hour_col])
        code = str(row[to_col]).strip()
        if h is None or not code or code.lower() == "nan":
            continue
        rows.append(
            MaintenancePeriodicityRow(
                model_id=model_id,
                interval_hours=float(h),
                maintenance_code=code,
                sort_order=int(i),
            )
        )
    return rows


def load_periodicity(session: Session, data_dir: Path, model_id: int) -> None:
    path = data_dir / "Карты ТОиР - Периодичность ТО.csv"
    df = pd.read_csv(path, encoding="utf-8-sig")
    delete_periodicity_for_model(session, model_id)
    for row in _periodicity_df_to_rows(df, model_id):
        session.add(row)


def ingest_periodicity_csv_bytes(session: Session, model_id: int, raw: bytes) -> None:
    df = pd.read_csv(io.BytesIO(raw), encoding="utf-8-sig")
    delete_periodicity_for_model(session, model_id)
    for row in _periodicity_df_to_rows(df, model_id):
        session.add(row)


def _find_labor_column(df: pd.DataFrame) -> str | None:
    for c in df.columns:
        c_clean = str(c).replace("\xa0", " ").strip()
        for cand in LABOR_COL_CANDIDATES:
            if cand in c_clean:
                return c
    return None


def _normalize_to_dataframe(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, encoding="utf-8-sig")
    df.columns = [str(c).replace("\xa0", " ").strip() for c in df.columns]
    return df


def _normalize_df_bytes(raw: bytes) -> pd.DataFrame:
    df = pd.read_csv(io.BytesIO(raw), encoding="utf-8-sig")
    df.columns = [str(c).replace("\xa0", " ").strip() for c in df.columns]
    return df


def _row_to_line_fields(row: pd.Series, labor_col: str | None) -> dict:
    desc = row.get("Описание работы")
    desc = "" if desc is None or (isinstance(desc, float) and pd.isna(desc)) else str(desc).strip()

    pp = row.get("№ пп")
    pp_s = None if pp is None or (isinstance(pp, float) and pd.isna(pp)) else str(pp).strip()
    if not pp_s:
        pp_s = None

    resource = row.get("Ресурс / Запчасть")
    resource = (
        None
        if resource is None or (isinstance(resource, float) and pd.isna(resource))
        else str(resource).strip()
    )

    unit_m = row.get("Ед. изм.")
    if unit_m is None or (isinstance(unit_m, float) and pd.isna(unit_m)):
        unit_m = None
    else:
        unit_m = str(unit_m).strip() or None

    qty = row.get("Кол-во")
    if qty is None or (isinstance(qty, float) and pd.isna(qty)):
        qty_s = None
    else:
        qty_s = str(qty).strip() or None

    cat = row.get("№ по каталогу")
    catalog = _normalize_catalog(cat)

    labor = parse_comma_float(row[labor_col]) if labor_col and labor_col in row.index else None

    is_summary = bool(pp_s and pp_s.upper().startswith("ИТОГО")) or (
        desc.upper().startswith("ИТОГО")
    )

    ref_code = None
    if desc and not is_summary:
        m = REF_CARD_RE.search(desc)
        if m:
            ref_code = normalize_to_code(m.group(1))

    return {
        "pp_number": pp_s,
        "description": desc or None,
        "resource": resource,
        "unit_measure": unit_m,
        "quantity": qty_s,
        "catalog_number": catalog,
        "labor_hours": labor,
        "is_summary": is_summary,
        "references_card_code": ref_code,
    }


def _ingest_card_dataframe(
    session: Session, model_id: int, df: pd.DataFrame, code: str, is_eto: bool, title: str | None
) -> None:
    labor_col = _find_labor_column(df)
    card = ToCard(model_id=model_id, code=code, is_eto=is_eto, title=title or code)
    session.add(card)
    session.flush()
    idx = 0
    for _, row in df.iterrows():
        fields = _row_to_line_fields(row, labor_col)
        if not fields["description"] and not fields["pp_number"]:
            continue
        if fields["description"] and fields["description"].lower().startswith("рекомендации"):
            continue
        if fields["description"] and "рекомендации" in fields["description"].lower():
            continue
        session.add(ToCardLine(card_id=card.id, line_index=idx, **fields))
        idx += 1


def load_to_cards(session: Session, data_dir: Path, model_id: int) -> None:
    delete_to_cards_for_model(session, model_id)

    maps_dir = data_dir
    for path in sorted(maps_dir.glob("Карты ТОиР - ТО-*.csv")):
        m = re.search(r"ТО-(\d+)\.csv$", path.name)
        if not m:
            continue
        code = f"ТО-{m.group(1)}"
        df = _normalize_to_dataframe(path)
        _ingest_card_dataframe(session, model_id, df, code, False, code)

    eto_path = maps_dir / "Карты ТОиР - ЕТО.csv"
    if eto_path.exists():
        df = _normalize_to_dataframe(eto_path)
        _ingest_card_dataframe(session, model_id, df, "ЕТО", True, "Ежедневное обслуживание (ЕТО)")


def _filename_to_card_meta(name: str) -> tuple[str, bool] | None:
    base = Path(name).name
    m = re.search(r"(?:ТО|TO)-(\d+)", base, re.IGNORECASE)
    if m:
        return (f"ТО-{m.group(1)}", False)
    if re.search(r"ЕТО", base, re.IGNORECASE):
        return ("ЕТО", True)
    return None


def import_reglament_from_uploads(
    session: Session,
    model_id: int,
    periodicity_bytes: bytes | None,
    card_files: list[tuple[str, bytes]],
) -> tuple[int, int]:
    """
    Загружает периодичность и/или карты ТО из загруженных файлов (по одному файлу на карту).
    Возвращает (число загруженных строк периодичности за этот вызов, число загруженных карт).
    """
    n_per = 0
    n_cards = 0
    if periodicity_bytes:
        df = pd.read_csv(io.BytesIO(periodicity_bytes), encoding="utf-8-sig")
        delete_periodicity_for_model(session, model_id)
        prow = _periodicity_df_to_rows(df, model_id)
        for row in prow:
            session.add(row)
        n_per = len(prow)

    for fname, raw in card_files:
        meta = _filename_to_card_meta(fname)
        if not meta:
            continue
        code, is_eto = meta
        session.execute(
            delete(ToCardLine).where(
                ToCardLine.card_id.in_(
                    select(ToCard.id).where(
                        ToCard.model_id == model_id,
                        ToCard.code == code,
                    )
                )
            )
        )
        session.execute(delete(ToCard).where(ToCard.model_id == model_id, ToCard.code == code))
        df = _normalize_df_bytes(raw)
        title = "Ежедневное обслуживание (ЕТО)" if is_eto else code
        _ingest_card_dataframe(session, model_id, df, code, is_eto, title)
        n_cards += 1

    return n_per, n_cards


def load_all_csv(
    session: Session,
    data_dir: Path | None = None,
    *,
    disk_model_name: str | None = None,
) -> None:
    root = data_dir or project_root()
    seed_equipment_model_and_units(session, root)
    session.flush()
    mid = resolve_model_id_for_import(session, model_name=disk_model_name or DISK_DEFAULT_MODEL_NAME)
    if mid is None:
        return
    load_periodicity(session, root, mid)
    load_to_cards(session, root, mid)


def run_full_reload(engine, data_dir: Path | None = None) -> None:
    from toir_fleet.database import get_session, init_schema

    init_schema(engine)
    with get_session(engine) as session:
        load_all_csv(session, data_dir)
        session.commit()
