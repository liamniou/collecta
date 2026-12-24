"""SQLAlchemy models and session helpers."""
import hashlib
import json
from contextlib import contextmanager
from datetime import datetime

from sqlalchemy import (
    Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text, create_engine,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

from . import config

Base = declarative_base()

# Job lifecycle
QUEUED = "queued"
INGESTING = "ingesting"
EXTRACTING = "extracting"
MATCHING = "matching"
AWAITING_APPROVAL = "awaiting_approval"
DONE = "done"
ERROR = "error"

# Match states
APPROVED = "approved"
REVIEW = "review"
REJECTED = "rejected"


def job_id_for_url(url: str, content_type: str = "auto") -> str:
    """Deterministic short id from URL (+ non-auto content type) so each maps to one job."""
    key = (url or "").strip()
    if content_type and content_type != "auto":
        key += "|" + content_type
    return hashlib.sha256(key.encode()).hexdigest()[:12]


class Job(Base):
    __tablename__ = "jobs"

    id = Column(String(16), primary_key=True)
    source_url = Column(Text, nullable=False)
    list_name = Column(String(200))
    status = Column(String(40), default=QUEUED, index=True)
    stage = Column(String(200), default="")
    source_text = Column(Text, default="")
    error = Column(Text, default="")
    content_type = Column(String(30), default="auto")
    tmdb_list_id = Column(String(30), default="")
    kometa_order = Column(String(30), nullable=False, default=lambda: config.DEFAULT_KOMETA_ORDER,
                          server_default=config.DEFAULT_KOMETA_ORDER)
    radarr_status = Column(Text, default="")  # cached JSON map tmdb_id -> state
    radarr_checked_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)

    candidates = relationship("Candidate", back_populates="job", cascade="all, delete-orphan")
    matches = relationship("Match", back_populates="job", cascade="all, delete-orphan")
    publishes = relationship("Publish", back_populates="job", cascade="all, delete-orphan")
    sources = relationship("JobSource", back_populates="job", cascade="all, delete-orphan")


class Candidate(Base):
    __tablename__ = "candidates"

    id = Column(Integer, primary_key=True)
    job_id = Column(String(16), ForeignKey("jobs.id"), index=True)
    raw_title = Column(String(400))
    year_hint = Column(Integer)
    confidence = Column(Float, default=0.0)
    evidence = Column(Text, default="")

    job = relationship("Job", back_populates="candidates")


class Match(Base):
    __tablename__ = "matches"

    id = Column(Integer, primary_key=True)
    job_id = Column(String(16), ForeignKey("jobs.id"), index=True)
    tmdb_id = Column(Integer)
    title = Column(String(400))
    year = Column(Integer)
    poster_path = Column(String(300))
    overview = Column(Text, default="")
    state = Column(String(20), default=REVIEW)
    alternates_json = Column(Text, default="[]")
    # What the source said: the extracted title and the line it came from.
    raw_title = Column(String(400), default="")
    evidence = Column(Text, default="")
    evidence_image = Column(String(40), default="")  # file in FRAMES_DIR showing the title
    source_id = Column(Integer)  # JobSource it was imported from; NULL = the list's own source
    # NULL for matches created before this column existed; those count as already synced.
    created_at = Column(DateTime, default=datetime.utcnow)

    job = relationship("Job", back_populates="matches")

    @property
    def alternates(self):
        try:
            return json.loads(self.alternates_json or "[]")
        except json.JSONDecodeError:
            return []


class Publish(Base):
    __tablename__ = "publishes"

    id = Column(Integer, primary_key=True)
    job_id = Column(String(16), ForeignKey("jobs.id"), index=True)
    target = Column(String(20))  # tmdb | radarr | kometa
    status = Column(String(20))  # ok | error
    detail = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)

    job = relationship("Job", back_populates="publishes")


class JobSource(Base):
    """An extra source whose titles were imported (merged) into an existing list."""
    __tablename__ = "job_sources"

    id = Column(Integer, primary_key=True)
    job_id = Column(String(16), ForeignKey("jobs.id"), index=True)
    url = Column(Text, nullable=False)  # pasted text is stored here too (content_type=pasted_text)
    content_type = Column(String(30), default="auto")
    status = Column(String(20), default="queued")  # queued | running | ok | error
    extracted = Column(Integer, default=0)
    added = Column(Integer, default=0)
    message = Column(Text, default="")
    source_text = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)

    job = relationship("Job", back_populates="sources")


class Schedule(Base):
    """A source that is re-parsed on an interval; new titles are merged into its job."""
    __tablename__ = "schedules"

    id = Column(Integer, primary_key=True)
    name = Column(String(200), default="")
    source_url = Column(Text, nullable=False)
    content_type = Column(String(30), default="auto")
    interval_hours = Column(Integer, default=168)
    enabled = Column(Boolean, default=True)
    auto_approve = Column(Boolean, default=True)
    publish_tmdb = Column(Boolean, default=False)
    publish_radarr = Column(Boolean, default=False)
    publish_kometa = Column(Boolean, default=False)
    job_id = Column(String(16), default="")
    last_run_at = Column(DateTime)
    next_run_at = Column(DateTime, index=True)
    last_status = Column(String(20), default="")  # queued | running | ok | error
    last_message = Column(Text, default="")
    last_added = Column(Integer, default=0)
    last_extracted = Column(Integer, default=0)  # titles the source yielded on the last run
    created_at = Column(DateTime, default=datetime.utcnow)


class KeyValue(Base):
    """Small persistent store (e.g. cached TMDB session id)."""
    __tablename__ = "kv"

    key = Column(String(100), primary_key=True)
    value = Column(Text, default="")


engine = create_engine(
    config.DATABASE_URL, connect_args={"check_same_thread": False}, future=True
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


def init_db():
    Base.metadata.create_all(engine)
    _migrate()


def _migrate():
    """Add newly-introduced columns to existing tables without dropping data."""
    with engine.begin() as conn:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(jobs)")}
        if "radarr_status" not in cols:
            conn.exec_driver_sql("ALTER TABLE jobs ADD COLUMN radarr_status TEXT DEFAULT ''")
        if "radarr_checked_at" not in cols:
            conn.exec_driver_sql("ALTER TABLE jobs ADD COLUMN radarr_checked_at DATETIME")
        if "content_type" not in cols:
            conn.exec_driver_sql("ALTER TABLE jobs ADD COLUMN content_type TEXT DEFAULT 'auto'")
        if "kometa_order" not in cols:
            conn.exec_driver_sql(
                f"ALTER TABLE jobs ADD COLUMN kometa_order TEXT NOT NULL "
                f"DEFAULT '{config.DEFAULT_KOMETA_ORDER}'"
            )
        match_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(matches)")}
        if "created_at" not in match_cols:
            conn.exec_driver_sql("ALTER TABLE matches ADD COLUMN created_at DATETIME")
        for col, ddl in (("raw_title", "TEXT DEFAULT ''"), ("evidence", "TEXT DEFAULT ''"),
                         ("evidence_image", "VARCHAR(40) DEFAULT ''"), ("source_id", "INTEGER")):
            if col not in match_cols:
                conn.exec_driver_sql(f"ALTER TABLE matches ADD COLUMN {col} {ddl}")
        cand_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(candidates)")}
        if "evidence" not in cand_cols:
            conn.exec_driver_sql("ALTER TABLE candidates ADD COLUMN evidence TEXT DEFAULT ''")
        src_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(job_sources)")}
        if src_cols and "source_text" not in src_cols:
            conn.exec_driver_sql("ALTER TABLE job_sources ADD COLUMN source_text TEXT DEFAULT ''")
        sched_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(schedules)")}
        if "last_extracted" not in sched_cols:
            conn.exec_driver_sql("ALTER TABLE schedules ADD COLUMN last_extracted INTEGER DEFAULT 0")


@contextmanager
def get_session():
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def kv_get(session, key, default=None):
    row = session.get(KeyValue, key)
    return row.value if row else default


def kv_set(session, key, value):
    row = session.get(KeyValue, key)
    if row:
        row.value = value
    else:
        session.add(KeyValue(key=key, value=value))
