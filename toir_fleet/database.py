from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from toir_fleet.migrations import migrate_regulations_model_id, migrate_wheeled_odometer
from toir_fleet.models import Base

DEFAULT_DB_NAME = "toir_fleet.sqlite3"


def _streamlit_secret(*path: str) -> str | None:
    try:
        import streamlit as st

        cur = st.secrets
        for key in path:
            if key not in cur:
                return None
            cur = cur[key]
    except Exception:
        return None
    if cur is None:
        return None
    value = str(cur).strip()
    return value or None


def _supabase_secret(*keys: str) -> str | None:
    sections = ("supabase", "postgres", "database")
    for key in keys:
        value = _streamlit_secret(key)
        if value:
            return value
        for section in sections:
            value = _streamlit_secret(section, key)
            if value:
                return value
    return None


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def default_db_path() -> Path:
    env = os.environ.get("TOIR_DB_PATH")
    if env:
        return Path(env).expanduser().resolve()
    return project_root() / DEFAULT_DB_NAME


def get_engine(db_path: Path | None = None):
    path = db_path or default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return create_engine(f"sqlite:///{path}", echo=False, future=True)


def supabase_database_url() -> str | None:
    """
    PostgreSQL URL для self-hosted Supabase.

    Поддерживаются готовые URL из env или .streamlit/secrets.toml:
    - TOIR_SUPABASE_DB_URL
    - SUPABASE_DB_URL
    - [supabase].db_url / [supabase].database_url / [supabase].url

    Или набор параметров:
    - TOIR_SUPABASE_DB_HOST / SUPABASE_DB_HOST
    - TOIR_SUPABASE_DB_PORT / SUPABASE_DB_PORT
    - TOIR_SUPABASE_DB_NAME / SUPABASE_DB_NAME
    - TOIR_SUPABASE_DB_USER / SUPABASE_DB_USER
    - TOIR_SUPABASE_DB_PASSWORD / SUPABASE_DB_PASSWORD
    """
    direct = (
        os.environ.get("TOIR_SUPABASE_DB_URL")
        or os.environ.get("SUPABASE_DB_URL")
        or _supabase_secret(
            "TOIR_SUPABASE_DB_URL",
            "SUPABASE_DB_URL",
            "db_url",
            "database_url",
            "url",
        )
    )
    if direct:
        return direct

    def _env(name: str, default: str | None = None) -> str | None:
        lower = name.lower()
        aliases = {
            "HOST": ("host", "db_host"),
            "PORT": ("port", "db_port"),
            "NAME": ("name", "database", "dbname", "db_name"),
            "USER": ("user", "username", "db_user"),
            "PASSWORD": ("password", "db_password"),
        }
        return (
            os.environ.get(f"TOIR_SUPABASE_DB_{name}")
            or os.environ.get(f"SUPABASE_DB_{name}")
            or _supabase_secret(*aliases.get(name, (lower,)))
            or default
        )

    host = _env("HOST")
    user = _env("USER")
    password = _env("PASSWORD")
    database = _env("NAME")
    if not all([host, user, password, database]):
        return None

    return URL.create(
        "postgresql+psycopg2",
        username=user,
        password=password,
        host=host,
        port=int(_env("PORT", "5432") or "5432"),
        database=database,
    ).render_as_string(hide_password=False)


def get_supabase_engine():
    url = supabase_database_url()
    if not url:
        return None
    return create_engine(url, echo=False, future=True, pool_pre_ping=True)


def init_schema(engine) -> None:
    Base.metadata.create_all(engine)
    migrate_regulations_model_id(engine)
    migrate_wheeled_odometer(engine)


def get_session(engine) -> Session:
    return Session(bind=engine)
