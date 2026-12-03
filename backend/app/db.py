from collections.abc import Generator

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


settings = get_settings()
engine = create_engine(settings.database_url, pool_pre_ping=True, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    from app import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    columns = {item['name'] for item in inspect(engine).get_columns('documents')}
    required = {'parse_version', 'parse_artifact_path', 'parse_error_code', 'parse_completed_at'}
    if not required.issubset(columns):
        raise RuntimeError('Database schema is outdated; apply backend/migrations/001_m2.sql before starting the API')
    task_columns = {item['name'] for item in inspect(engine).get_columns('tasks')}
    if not {'stage', 'cancel_requested', 'started_at', 'updated_at', 'input_hash', 'event_seq'}.issubset(task_columns):
        raise RuntimeError('Database schema is outdated; apply backend/migrations/006_m11.sql before starting the API')
