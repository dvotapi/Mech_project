from __future__ import annotations

import sys
from pathlib import Path

# Streamlit может запускать скрипт так, что родитель каталога `toir_fleet` не в sys.path
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from datetime import date, datetime

import pandas as pd
import streamlit as st
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from toir_fleet.database import (
    default_db_path,
    get_engine,
    get_session,
    get_supabase_engine,
    init_schema,
)
from toir_fleet.engine import (
    aggregate_parts,
    average_daily_hours,
    current_hours_with_source,
    expand_maintenance_card,
    eto_lines,
    forecast_date_next_to,
    forecast_days_to_next_to,
    insert_drilling_operation,
    list_to_card_codes,
    status_color_for_remaining_hours,
    total_labor_hours,
)
from toir_fleet.loader import (
    DISK_DEFAULT_MODEL_NAME,
    import_reglament_from_uploads,
    load_all_csv,
)
from toir_fleet.models import EquipmentModel, EquipmentUnit, EtoChecklistItem, HourReading

st.set_page_config(page_title="UpTime", layout="wide")


def _bump_dashboard_revision() -> None:
    """Меняет ключ виджета таблицы, чтобы Streamlit не оставлял старый кэш отображения."""
    st.session_state["dashboard_table_rev"] = int(st.session_state.get("dashboard_table_rev", 0)) + 1


@st.cache_resource
def _engine():
    eng = get_engine()
    init_schema(eng)
    return eng


@st.cache_resource
def _supabase_engine():
    return get_supabase_engine()


def _ensure_loaded(sess: Session) -> None:
    from toir_fleet.models import ToCard

    if sess.scalar(select(ToCard).limit(1)) is None:
        load_all_csv(sess)
        sess.commit()


def _sess():
    engine = _engine()
    sess = get_session(engine)
    _ensure_loaded(sess)
    return engine, sess


def _model_wheeled(m: EquipmentModel | None) -> bool:
    return bool(m and m.wheeled)


def _model_drilling(m: EquipmentModel | None) -> bool:
    if not m or m.wheeled:
        return False
    mt = (m.machine_type or "").lower()
    return "бур" in mt or "drill" in mt or mt in {"", "—"}


def _format_unit_pick(u: EquipmentUnit) -> str:
    s = f"{u.internal_id} — м/ч {u.current_hours:g}"
    if u.model and u.model.wheeled:
        km = u.current_km
        s += f", км {km:g}" if km is not None else ", км —"
    return s


def _status_label(remaining: float | None) -> str:
    c = status_color_for_remaining_hours(remaining)
    if c == "red":
        return "Критично (< 24 м/ч)"
    if c == "yellow":
        return "Внимание (< 72 м/ч)"
    if c == "green":
        return "Норма"
    return "Нет данных"


def page_dashboard(sess: Session) -> None:
    st.subheader("Сводка по борту")
    sess.expire_all()
    units = list(
        sess.scalars(
            select(EquipmentUnit)
            .options(selectinload(EquipmentUnit.model))
            .order_by(EquipmentUnit.internal_id)
        ).all()
    )
    if not units:
        st.warning("Нет единиц техники. Выполните загрузку CSV (init_db).")
        return

    pg_engine = _supabase_engine()
    rows = []
    for u in units:
        current_hours, source = current_hours_with_source(sess, u.id, pg_engine)
        if current_hours is None:
            current_hours = float(u.current_hours)
        rem, days, code = forecast_days_to_next_to(sess, u.id, current_hours, pg_engine)
        fdate = forecast_date_next_to(sess, u.id, current_hours, pg_engine=pg_engine)
        avg = average_daily_hours(sess, u.id, pg_engine)
        model_name = u.model.model_name if u.model else ""
        wh = _model_wheeled(u.model)
        km_disp = round(float(u.current_km), 1) if wh and u.current_km is not None else "—"
        ch_disp = (u.chassis_model or "—") if wh else "—"
        rows.append(
            {
                "Бортовой номер": u.internal_id,
                "Модель": model_name,
                "Текущие м/ч": round(float(current_hours), 2),
                "Источник м/ч": source,
                "Пробег, км": km_disp,
                "Шасси": ch_disp,
                "Следующее ТО": code or "—",
                "Осталось м/ч": round(rem, 1) if rem is not None else None,
                "Прогноз даты": fdate.strftime("%d.%m.%Y") if fdate else "—",
                "Ср. м/ч/сут (прогноз)": round(avg, 2),
                "Статус": _status_label(rem),
            }
        )

    df = pd.DataFrame(rows)

    def _style_row(s):
        rem = s["Осталось м/ч"]
        c = status_color_for_remaining_hours(rem)
        if c == "red":
            return ["background-color: #ffcccc"] * len(s)
        if c == "yellow":
            return ["background-color: #fff3cd"] * len(s)
        return [""] * len(s)

    tbl_key = f"dashboard_units_{st.session_state.get('dashboard_table_rev', 0)}"
    st.dataframe(
        df.style.apply(_style_row, axis=1),
        use_container_width=True,
        hide_index=True,
        key=tbl_key,
    )
    st.caption(
        "Цвет строки: красный — до порога ТО осталось менее 24 м/ч, жёлтый — менее 72 м/ч. "
        "Прогноз даты: (порог − текущие м/ч) / средняя наработка в сутки; при короткой истории (< 7 суток) используется 10 м/ч/сут."
    )


def page_naryad(sess: Session) -> None:
    st.subheader("Генератор наряда")
    models = list(sess.scalars(select(EquipmentModel).order_by(EquipmentModel.model_name)).all())
    if not models:
        st.warning("Нет моделей техники в справочнике.")
        return
    model_ids = [m.id for m in models]

    def _fmt_model_id(mid: int) -> str:
        m = next(x for x in models if x.id == mid)
        return (
            f"{m.model_name} — {m.brand} ({m.machine_type})"
            + (" · колёсная" if m.wheeled else "")
        )

    sel_mid = st.selectbox("Модель техники", model_ids, format_func=_fmt_model_id)
    sel_mod = sess.get(EquipmentModel, sel_mid)
    if sel_mod is None:
        st.error("Модель не найдена.")
        return
    codes = list_to_card_codes(sess, sel_mod.id)
    if not codes:
        st.warning("Для выбранной модели нет загруженных карт ТО. Импортируйте CSV на вкладке «Модели и регламенты».")
        return
    choice = st.selectbox("Вид ТО", codes, index=codes.index("ТО-1000") if "ТО-1000" in codes else 0)

    expanded = expand_maintenance_card(sess, choice, sel_mod.id)
    st.metric("Итого трудозатраты, н/ч", f"{total_labor_hours(expanded):.2f}")

    works = pd.DataFrame(
        [
            {
                "Источник": r.source_card,
                "№ пп": r.pp_number or "",
                "Описание": r.description or "",
                "Ресурс": r.resource or "",
                "Ед.изм.": r.unit_measure or "",
                "Кол-во": r.quantity or "",
                "Каталожный №": r.catalog_number or "",
                "Труд-ты, ч/ч": r.labor_hours if r.labor_hours is not None else "",
            }
            for r in expanded
        ]
    )
    st.markdown("**Работы (с развёрткой вложенных ТО)**")
    st.dataframe(works, use_container_width=True, hide_index=True)

    parts = aggregate_parts(expanded)
    st.markdown("**Запчасти и расходники (по каталожному номеру)**")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "№ по каталогу": p.catalog_number,
                    "Наименование": p.resource or "",
                    "Кол-во": p.quantity or "",
                    "Ед.": p.unit_measure or "",
                }
                for p in parts
            ]
        ),
        use_container_width=True,
        hide_index=True,
    )


def page_max(sess: Session) -> None:
    st.subheader("Сообщение из МАКС (наработка)")
    st.caption(
        "Чтобы дашборд обновился, обязательно нажмите **«Записать»**. "
        "Переключение вкладок без сохранения не записывает моточасы в базу."
    )
    units = list(
        sess.scalars(
            select(EquipmentUnit)
            .options(selectinload(EquipmentUnit.model))
            .order_by(EquipmentUnit.internal_id)
        ).all()
    )
    if not units:
        st.warning("Нет бортов в базе.")
        return
    # Нельзя класть ORM-объекты в selectbox: после rerun Streamlit может вернуть
    # экземпляр не из текущей Session → ошибка при refresh/commit.
    board_ids = [u.internal_id for u in units]

    def _label_board(iid: str) -> str:
        u = next(x for x in units if x.internal_id == iid)
        return _format_unit_pick(u)

    pick_id = st.selectbox("Борт", board_ids, format_func=_label_board)
    unit = sess.scalar(
        select(EquipmentUnit)
        .options(selectinload(EquipmentUnit.model))
        .where(EquipmentUnit.internal_id == pick_id)
    )
    if unit is None:
        st.error("Борт не найден в базе.")
        return
    unit_id = unit.id
    pg_engine = _supabase_engine()
    current_hours, current_source = current_hours_with_source(sess, unit.id, pg_engine)
    current_hours = current_hours if current_hours is not None else float(unit.current_hours)
    st.caption(f"Текущая наработка для ввода: {current_hours:g} м/ч. Источник: {current_source}.")
    shift = st.date_input("Дата смены", value=date.today())
    new_h = st.number_input(
        "Новые моточасы",
        min_value=0.0,
        value=float(current_hours),
        step=0.1,
        format="%.2f",
    )
    new_km = None
    chassis_in = None
    if unit.model and unit.model.wheeled:
        st.caption("Для колёсной техники укажите также пробег; модель шасси можно уточнить.")
        cur_km = float(unit.current_km) if unit.current_km is not None else 0.0
        new_km = st.number_input(
            "Новый пробег, км",
            min_value=0.0,
            value=cur_km,
            step=0.1,
            format="%.1f",
        )
        chassis_in = st.text_input(
            "Модель шасси",
            value=(unit.chassis_model or "").strip(),
            placeholder="Например, КАМАЗ-6520, Mercedes Actros MP5",
        )
    if st.button("Записать"):
        unit_db = sess.scalar(
            select(EquipmentUnit)
            .options(selectinload(EquipmentUnit.model))
            .where(EquipmentUnit.id == unit_id)
        )
        if unit_db is None:
            st.error("Борт не найден.")
            return
        prev_hours, prev_source = current_hours_with_source(sess, unit_db.id, pg_engine)
        prev_hours = prev_hours if prev_hours is not None else float(unit_db.current_hours)
        if new_h < float(prev_hours):
            st.error("Новые моточасы не могут быть меньше текущих.")
            return
        if unit_db.model and unit_db.model.wheeled and new_km is not None:
            prev_km = float(unit_db.current_km) if unit_db.current_km is not None else None
            if prev_km is not None and new_km < prev_km:
                st.error("Новый пробег не может быть меньше текущего.")
                return
        is_wheeled = bool(unit_db.model and unit_db.model.wheeled)
        is_drilling = _model_drilling(unit_db.model)
        wrote_supabase = False
        if is_drilling and pg_engine is not None:
            try:
                wrote_supabase = insert_drilling_operation(
                    pg_engine,
                    unit_db.internal_id,
                    float(new_h),
                    shift,
                )
            except SQLAlchemyError as ex:
                st.error(f"Не удалось записать наработку в Supabase: {ex}")
                return

        unit_db.current_hours = float(new_h)
        if is_wheeled and new_km is not None:
            unit_db.current_km = float(new_km)
            cm = (chassis_in or "").strip()
            unit_db.chassis_model = cm if cm else None

        if is_wheeled or not wrote_supabase:
            sess.add(
                HourReading(
                    unit_id=unit_id,
                    hours_value=float(new_h),
                    km_value=float(new_km) if (is_wheeled and new_km is not None) else None,
                    recorded_at=datetime.utcnow(),
                    source="МАКС" if is_wheeled else f"МАКС / fallback ({prev_source})",
                )
            )
        sess.commit()
        _bump_dashboard_revision()
        if wrote_supabase:
            st.success("Сохранено в Supabase. Локальная SQLite обновлена как кэш текущих м/ч.")
        elif is_drilling:
            st.warning("Борт не найден в Supabase или подключение не настроено. Записано в SQLite как fallback.")
        else:
            st.success("Сохранено в SQLite. Откройте вкладку «Дашборд» — таблица обновится.")
        st.rerun()


def page_eto(sess: Session) -> None:
    st.subheader("Ежесменный осмотр (ЕТО)")

    units = list(
        sess.scalars(
            select(EquipmentUnit)
            .options(selectinload(EquipmentUnit.model))
            .order_by(EquipmentUnit.internal_id)
        ).all()
    )
    if not units:
        st.warning("Нет бортов в базе.")
        return
    board = st.selectbox("Борт", [u.internal_id for u in units])
    unit = next(u for u in units if u.internal_id == board)
    unit_id = unit.id
    lines = [ln for ln in eto_lines(sess, unit.model_id) if not ln.is_summary]
    if not lines:
        st.warning(
            f"Карта ЕТО для модели «{unit.model.model_name if unit.model else '?'}» не загружена. "
            "Импортируйте файл «…ЕТО.csv» на вкладке «Модели и регламенты»."
        )
        return

    shift = st.date_input("Дата смены", value=date.today())

    existing = {
        r.line_index: r.done
        for r in sess.scalars(
            select(EtoChecklistItem).where(
                EtoChecklistItem.unit_id == unit_id,
                EtoChecklistItem.shift_date == shift,
            )
        ).all()
    }

    st.caption("Отметьте выполненные пункты карты ЕТО для выбранной смены.")
    done_flags = []
    for ln in lines:
        key = f"eto_{unit_id}_{shift}_{ln.line_index}"
        default = existing.get(ln.line_index, False)
        label = f"**{ln.pp_number or '—'}** — {ln.description or ''}"
        done = st.checkbox(label, value=default, key=key)
        done_flags.append((ln.line_index, done))

    if st.button("Сохранить отметки ЕТО"):
        for line_index, done in done_flags:
            row = sess.scalar(
                select(EtoChecklistItem).where(
                    EtoChecklistItem.unit_id == unit_id,
                    EtoChecklistItem.shift_date == shift,
                    EtoChecklistItem.line_index == line_index,
                )
            )
            if row:
                row.done = done
            else:
                sess.add(
                    EtoChecklistItem(
                        unit_id=unit_id,
                        shift_date=shift,
                        line_index=line_index,
                        done=done,
                    )
                )
        sess.commit()
        st.success("Сохранено.")


def page_models(sess: Session) -> None:
    st.subheader("Справочник моделей и импорт регламентов")

    st.markdown("**Новая модель техники**")
    with st.form("new_model"):
        c1, c2 = st.columns(2)
        with c1:
            mt = st.text_input("Тип машины", value="Буровая установка")
            br = st.text_input("Марка (производитель)", value="")
            mn = st.text_input("Модель (уникальное имя)", value="", help="Например, JK830-2")
        with c2:
            eb = st.text_input("Марка двигателя", value="")
            emo = st.text_input("Модель двигателя", value="")
            ep = st.text_input("Мощность двигателя, кВт", value="")
        wheeled = st.checkbox(
            "Колёсная техника (учёт километража и модели шасси на борту)",
            value=False,
        )
        if st.form_submit_button("Добавить модель"):
            name = (mn or "").strip()
            if not name:
                st.error("Укажите модель.")
            elif sess.scalar(select(EquipmentModel).where(EquipmentModel.model_name == name)):
                st.error("Модель с таким именем уже есть.")
            else:
                kw = None
                if (ep or "").strip():
                    try:
                        kw = float(str(ep).strip().replace(",", ".").replace(" ", ""))
                    except ValueError:
                        kw = None
                sess.add(
                    EquipmentModel(
                        machine_type=(mt or "").strip() or "—",
                        brand=(br or "").strip() or "—",
                        model_name=name,
                        engine_brand=eb.strip() or None,
                        engine_model=emo.strip() or None,
                        engine_power_kw=kw,
                        wheeled=bool(wheeled),
                    )
                )
                sess.commit()
                st.success(f"Модель «{name}» добавлена. Загрузите для неё CSV периодичности и карт ТО.")
                st.rerun()

    st.divider()
    st.markdown("**Импорт регламентов (CSV)**")
    models = list(sess.scalars(select(EquipmentModel).order_by(EquipmentModel.model_name)).all())
    if not models:
        return
    imp_mids = [m.id for m in models]

    def _fmt_imp_mid(mid: int) -> str:
        m = next(x for x in models if x.id == mid)
        return f"{m.model_name} — {m.brand}" + (" (колёсная)" if m.wheeled else "")

    pick_mid = st.selectbox(
        "Модель для загрузки файлов",
        imp_mids,
        key="import_model_pick",
        format_func=_fmt_imp_mid,
    )
    st.caption(
        "Файл периодичности: как «Периодичность ТО.csv» (колонки наработка и вид ТО). "
        "Карты: имена вроде «…ТО-50.csv», «…ТО-1000.csv», «…ЕТО.csv»."
    )
    per_bytes = None
    fper = st.file_uploader("Периодичность ТО (один CSV)", type=["csv"], key="up_per")
    if fper is not None:
        per_bytes = fper.getvalue()

    fcards = st.file_uploader(
        "Карты ТО и ЕТО (один или несколько CSV)",
        type=["csv"],
        accept_multiple_files=True,
        key="up_cards",
    )
    card_pairs: list[tuple[str, bytes]] = []
    if fcards:
        if not isinstance(fcards, list):
            fcards = [fcards]
        for f in fcards:
            card_pairs.append((f.name, f.getvalue()))

    if st.button("Импортировать в базу", key="btn_import_reg"):
        pick_row = sess.get(EquipmentModel, pick_mid)
        if pick_row is None:
            st.error("Модель не найдена.")
        elif not per_bytes and not card_pairs:
            st.error("Выберите хотя бы один файл.")
        else:
            try:
                n_per, n_cards = import_reglament_from_uploads(
                    sess, pick_row.id, per_bytes, card_pairs
                )
                sess.commit()
                _bump_dashboard_revision()
                st.success(
                    f"Готово. Строк периодичности: {n_per if per_bytes else '— (не меняли)'}, "
                    f"карт ТО/ЕТО: {n_cards}."
                )
                st.rerun()
            except Exception as ex:
                sess.rollback()
                st.error(f"Ошибка импорта: {ex}")

    st.divider()
    st.markdown("**Новый борт**")
    with st.form("new_unit"):
        nu_mids = [m.id for m in models]

        def _fmt_nu_mid(mid: int) -> str:
            m = next(x for x in models if x.id == mid)
            return f"{m.model_name} ({m.brand})" + (" · колёсная" if m.wheeled else "")

        nu_mid = st.selectbox("Модель борта", nu_mids, format_func=_fmt_nu_mid)
        um_cur = sess.get(EquipmentModel, nu_mid)
        is_wheel = bool(um_cur and um_cur.wheeled)
        iid = st.text_input("Бортовой номер", value="")
        sn = st.text_input("Заводской номер (необязательно)", value="")
        hrs = st.number_input("Текущие моточасы", min_value=0.0, value=0.0, step=1.0)
        ch = st.text_input(
            "Модель шасси",
            value="",
            disabled=not is_wheel,
            help="Для колёсной модели: шасси / база (например, КАМАЗ-6520).",
        )
        km0 = st.number_input(
            "Текущий пробег, км",
            min_value=0.0,
            value=0.0,
            step=1.0,
            disabled=not is_wheel,
        )
        if st.form_submit_button("Добавить борт"):
            um = sess.get(EquipmentModel, nu_mid)
            if um is None:
                st.error("Модель не найдена.")
            else:
                tag = (iid or "").strip()
                if not tag:
                    st.error("Укажите бортовой номер.")
                elif sess.scalar(select(EquipmentUnit).where(EquipmentUnit.internal_id == tag)):
                    st.error("Такой бортовой номер уже занят.")
                else:
                    ch_v = (ch or "").strip() or None
                    km_v = float(km0) if um.wheeled else None
                    sess.add(
                        EquipmentUnit(
                            model_id=um.id,
                            internal_id=tag,
                            serial_number=(sn or "").strip() or None,
                            current_hours=float(hrs),
                            current_km=km_v,
                            chassis_model=ch_v if um.wheeled else None,
                            status="В работе",
                        )
                    )
                    sess.commit()
                    _bump_dashboard_revision()
                    st.success(f"Борт «{tag}» добавлен.")
                    st.rerun()

    st.divider()
    st.markdown("**Удалить борт (установку)**")
    st.caption(
        "Удаляется сам борт и все связанные данные: логи наработки из МАКС и отметки ЕТО. "
        "Модель техники и карты ТО из базы не удаляются."
    )
    units_all = list(
        sess.scalars(
            select(EquipmentUnit)
            .options(selectinload(EquipmentUnit.model))
            .order_by(EquipmentUnit.internal_id)
        ).all()
    )
    if not units_all:
        st.info("Нет бортов для удаления.")
    else:
        del_ids = [u.internal_id for u in units_all]

        def _fmt_del_unit(iid: str) -> str:
            u = next(x for x in units_all if x.internal_id == iid)
            return f"{u.internal_id} — модель «{u.model.model_name if u.model else '?'}»"

        del_pick = st.selectbox(
            "Выберите борт",
            del_ids,
            key="delete_unit_pick",
            format_func=_fmt_del_unit,
        )
        confirm = st.text_input(
            "Для подтверждения введите бортовой номер точь-в-точь",
            key="delete_unit_confirm",
            placeholder=del_pick,
        )
        if st.button("Удалить этот борт навсегда", type="primary", key="delete_unit_btn"):
            if (confirm or "").strip() != del_pick:
                st.error("Текст подтверждения не совпадает с бортовым номером.")
            else:
                uid = sess.scalar(
                    select(EquipmentUnit.id).where(EquipmentUnit.internal_id == del_pick)
                )
                tag = del_pick
                if uid is None:
                    st.error("Борт не найден в базе.")
                else:
                    sess.execute(delete(HourReading).where(HourReading.unit_id == uid))
                    sess.execute(delete(EtoChecklistItem).where(EtoChecklistItem.unit_id == uid))
                    sess.execute(delete(EquipmentUnit).where(EquipmentUnit.id == uid))
                    sess.commit()
                    _bump_dashboard_revision()
                    st.success(f"Борт «{tag}» удалён из базы.")
                    st.rerun()


def main() -> None:
    st.title("Планирование ТОиР — буровой флот")
    st.caption(f"База: `{default_db_path()}`")

    engine, sess = _sess()
    try:
        tab_d, tab_n, tab_m, tab_e, tab_r = st.tabs(
            [
                "Дашборд",
                "Генератор наряда",
                "Ввод из МАКС",
                "Ежесменный осмотр",
                "Модели и регламенты",
            ]
        )
        with tab_d:
            page_dashboard(sess)
        with tab_n:
            page_naryad(sess)
        with tab_m:
            page_max(sess)
        with tab_e:
            page_eto(sess)
        with tab_r:
            page_models(sess)

        with st.sidebar:
            st.header("Обслуживание")
            st.caption(
                f"Перезагрузка с диска — только модель «{DISK_DEFAULT_MODEL_NAME}» "
                f"(файлы «Карты ТОиР …» в папке проекта)."
            )
            if st.button("Перезагрузить регламенты из CSV"):
                load_all_csv(sess)
                sess.commit()
                _bump_dashboard_revision()
                st.success("Готово.")
                st.rerun()
    finally:
        sess.close()


if __name__ == "__main__":
    main()
