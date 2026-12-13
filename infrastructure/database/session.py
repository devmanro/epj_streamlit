"""
infrastructure/database/session.py
────────────────────────────────────
SQLAlchemy session factory — local (SQLite / PostgreSQL) or Supabase backend.

Target selection
----------------
  DB_TARGET=local      (default)  → LOCAL_DB_URL, or data/app_local.db
  DB_TARGET=supabase              → st.secrets["postgres"] or SUPABASE_DB_URL

  LOCAL_DB_URL examples:
      sqlite:///./data/app_local.db           (relative → resolved vs. app root)
      sqlite:////abs/path/app_local.db
      postgresql+psycopg2://user:pw@localhost:5432/manifest

Every public helper accepts an optional `target` argument so a Streamlit UI
can switch between "local" and "supabase" at runtime.  When omitted, the
DB_TARGET environment variable is used.

Supabase notes
--------------
  • 5432 → direct connection  (supports keepalives, prepared statements)
  • 6543 → PgBouncer pooler   (transaction mode — limited feature set)
  We use port 5432 with NullPool for Streamlit (stateless, re-entrant env).
"""

import os
from contextlib import contextmanager
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

# Load local .env file if it exists
load_dotenv()

# Shared declarative base — import this in models.py
Base = declarative_base()

# ─────────────────────────────────────────────────────────────────────────────
#  Target + URL resolution
# ─────────────────────────────────────────────────────────────────────────────

VALID_TARGETS = ("local", "supabase")

# <app root>/infrastructure/database/session.py  →  parents[2] == <app root>
# Override with APP_ROOT env var for portable / frozen builds.
APP_ROOT = Path(os.getenv("APP_ROOT") or Path(__file__).resolve().parents[2])

DEFAULT_LOCAL_DB_PATH = APP_ROOT / "data" / "app_local.db"


def resolve_target(target: str | None = None) -> str:
    """Return a validated, lower-cased target ('local' or 'supabase')."""
    t = (target or os.getenv("DB_TARGET") or "local").strip().lower()
    if t not in VALID_TARGETS:
        raise ValueError(
            f"Invalid DB_TARGET {t!r}. Expected one of: {', '.join(VALID_TARGETS)}."
        )
    return t


def _normalize_sqlite_url(url_str: str) -> URL:
    """
    Resolve relative SQLite paths (sqlite:///./x.db, sqlite:///x.db) against
    APP_ROOT and create the parent folder, so every run hits the same file
    regardless of the current working directory.
    """
    url = make_url(url_str)
    db = url.database

    # In-memory DBs have no file to resolve
    if not db or db == ":memory:":
        return url

    path = Path(db)
    if not path.is_absolute():
        path = (APP_ROOT / path).resolve()

    path.parent.mkdir(parents=True, exist_ok=True)
    return url.set(database=path.as_posix())


def _get_local_url() -> URL:
    raw = (os.getenv("LOCAL_DB_URL") or "").strip()
    if not raw:
        DEFAULT_LOCAL_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        return make_url(f"sqlite:///{DEFAULT_LOCAL_DB_PATH.as_posix()}")

    url = make_url(raw)
    if url.get_backend_name() == "sqlite":
        return _normalize_sqlite_url(raw)
    return url


def _get_supabase_url() -> str:
    """
    Resolution order:
    1. st.secrets["postgres"] table (Streamlit Cloud secrets.toml)
    2. SUPABASE_DB_URL env var (local .env / shell)
    3. Raise — never silently use hardcoded creds in prod
    """
    # 1. Streamlit secrets [postgres] table
    try:
        pg = st.secrets.get("postgres")
        if pg:
            host = pg["host"]
            user = pg["user"]
            password = pg["password"]
            database = pg["dbname"]
            port = pg.get("port", 5432)
            return (
                f"postgresql+psycopg2://{user}:{password}"
                f"@{host}:{port}/{database}?sslmode=require"
            )
    except (KeyError, FileNotFoundError, AttributeError):
        pass

    # 2. SUPABASE_DB_URL env var
    db_url = os.getenv("SUPABASE_DB_URL")
    if db_url:
        return db_url

    # 3. Nothing found
    raise ValueError(
        "Supabase credentials not found in st.secrets['postgres'] "
        "or the SUPABASE_DB_URL environment variable."
    )


# ─────────────────────────────────────────────────────────────────────────────
#  Engine builders (one per backend)
# ─────────────────────────────────────────────────────────────────────────────

def _build_sqlite_engine(url: URL):
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False, "timeout": 15},
        echo=False,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_on_connect(dbapi_conn, _record):
        # Take over transaction control from pysqlite so SAVEPOINTs
        # (session.begin_nested) behave correctly — see SQLAlchemy docs
        # "Serializable isolation / Savepoints / Transactional DDL".
        dbapi_conn.isolation_level = None
        # Required for ON DELETE CASCADE (SQLite ignores FKs by default)
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    @event.listens_for(engine, "begin")
    def _sqlite_on_begin(conn):
        conn.exec_driver_sql("BEGIN")

    return engine


def _build_local_postgres_engine(url: URL):
    return create_engine(url, pool_pre_ping=True, echo=False)


def _build_supabase_engine():
    """
    Why NullPool?
    Streamlit reruns the script on every interaction. A persistent pool can
    accumulate stale/leaked connections across reruns, especially on
    Streamlit Cloud. NullPool opens a fresh connection per operation and
    closes it immediately — avoids exceeding Supabase free-tier limits.
    """
    # connect_args for DIRECT connections (port 5432).
    # Do NOT use these with PgBouncer port 6543.
    connect_args = {
        "connect_timeout":     10,
        "application_name":    "manifest_app",
        "sslmode":             "require",
        "keepalives":          1,
        "keepalives_idle":     30,
        "keepalives_interval": 5,
        "keepalives_count":    5,
    }
    return create_engine(
        _get_supabase_url(),
        poolclass=NullPool,
        connect_args=connect_args,
        echo=False,
    )


def _build_engine(target: str):
    if target == "supabase":
        return _build_supabase_engine()

    url = _get_local_url()
    if url.get_backend_name() == "sqlite":
        return _build_sqlite_engine(url)
    return _build_local_postgres_engine(url)


# ─────────────────────────────────────────────────────────────────────────────
#  Cached engine (one per target) + session factory
# ─────────────────────────────────────────────────────────────────────────────

@st.cache_resource(show_spinner=False)
def _get_engine(target: str):
    return _build_engine(target)


def _get_session_factory(target: str | None = None):
    return sessionmaker(
        bind=_get_engine(resolve_target(target)),
        autocommit=False,
        autoflush=False,
    )


# ─────────────────────────────────────────────────────────────────────────────
#  Public helpers
# ─────────────────────────────────────────────────────────────────────────────

@contextmanager
def get_session(target: str | None = None):
    """
    Yield a SQLAlchemy session, committing on success or rolling back on error.

    Usage:
        with get_session() as session:            # uses DB_TARGET
            session.add(some_object)
        with get_session("supabase") as session:  # explicit target
            ...
    """
    session = _get_session_factory(target)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def init_db(target: str | None = None):
    """
    Create all tables defined in models.py if they do not exist yet.
    Safe to call multiple times (CREATE TABLE IF NOT EXISTS semantics).
    """
    from infrastructure.database import models  # noqa: F401 — registers models on Base
    Base.metadata.create_all(bind=_get_engine(resolve_target(target)))


def get_engine(target: str | None = None):
    """Return the shared engine (useful for pd.read_sql, Alembic, etc.)."""
    return _get_engine(resolve_target(target))


def test_connection(target: str | None = None) -> tuple[bool, str]:
    """
    Ping the database (dialect-aware).
    Returns (True, version_string) or (False, error_message).
    """
    try:
        engine = _get_engine(resolve_target(target))
        query = (
            "SELECT sqlite_version()"
            if engine.dialect.name == "sqlite"
            else "SELECT version()"
        )
        with engine.connect() as conn:
            version = conn.execute(text(query)).scalar()
        label = "SQLite " if engine.dialect.name == "sqlite" else ""
        return True, f"{label}{version}"
    except Exception as exc:
        return False, str(exc)