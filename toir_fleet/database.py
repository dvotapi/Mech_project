from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from toir_fleet.migrations import migrate_regulations_model_id, migrate_wheeled_odometer
from toir_fleet.models import Base

DEFAULT_DB_NAME = "toir_fleet.sqlite3"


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


def init_schema(engine) -> None:
    Base.metadata.create_all(engine)
    migrate_regulations_model_id(engine)
    migrate_wheeled_odometer(engine)


def get_session(engine) -> Session:
    return Session(bind=engine)
