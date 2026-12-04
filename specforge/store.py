"""Checkpoints: the persistent state of every run, stage and model request.

A run is identified by a fingerprint: the SHA-256 of its input files' content plus every setting and prompt version
that changes what the model is asked. Uploading the same documents again finds the same run, restores the stages it
completed and skips every model request that already succeeded, so only failed or unfinished work is repeated.

Tables (see migrations/ for the schema history):
    runs        one row per fingerprint attempt: status, inputs, timings, heartbeat
    stage_runs  one row per run and pipeline stage: status, attempts, output, duration
    task_runs   one row per run and model request (keyed by a hash of the prompt): status, attempts, reply
    jobs        web jobs, so the job list and Resume survive a server restart

Every state change is its own committed transaction, and a stage's output is written in the same transaction that
marks it COMPLETED, so a crash leaves either the old state or the new one, never half of each.
"""
import logging
import os
import socket
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (JSON, BigInteger, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint,
                        create_engine, select, update)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

log = logging.getLogger(__name__)

PENDING, IN_PROGRESS, COMPLETED, FAILED, RETRYING = "PENDING", "IN_PROGRESS", "COMPLETED", "FAILED", "RETRYING"
ACTIVE = (IN_PROGRESS, RETRYING)
# A run whose heartbeat is older than this is treated as interrupted (crash, kill or restart) and can be resumed.
STALE_AFTER = 120.0
HEARTBEAT_EVERY = 20.0
JSONType = JSON().with_variant(JSONB(), "postgresql")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    # SQLite returns naive datetimes; they were written in UTC.
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


class Base(DeclarativeBase):
    pass


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default=PENDING)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(Text, default="")
    inputs: Mapped[list] = mapped_column(JSONType, default=list)
    settings: Mapped[dict] = mapped_column(JSONType, default=dict)
    out_dir: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class StageRun(Base):
    __tablename__ = "stage_runs"
    __table_args__ = (UniqueConstraint("run_id", "stage", name="uq_stage_runs_run_stage"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    stage: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default=PENDING)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    input_ref: Mapped[str] = mapped_column(String(64), default="")
    output: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class TaskRun(Base):
    __tablename__ = "task_runs"
    __table_args__ = (UniqueConstraint("run_id", "key", name="uq_task_runs_run_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    stage: Mapped[int] = mapped_column(Integer, default=0)
    key: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default=PENDING)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str] = mapped_column(String(128), default="")
    output: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class JobRecord(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    prepared_by: Mapped[str] = mapped_column(Text, default="")
    llm_mode: Mapped[str] = mapped_column(String(16), default="normal")
    files: Mapped[list] = mapped_column(JSONType, default=list)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    stage: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created: Mapped[float] = mapped_column(Float, default=time.time)
    result: Mapped[dict | None] = mapped_column(JSONType, nullable=True)


class Store:
    """Database access for checkpoints. Safe to share between threads: every call opens its own session."""

    def __init__(self, url: str):
        if url.startswith("sqlite:///"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        kwargs = {"connect_args": {"check_same_thread": False, "timeout": 30}} if url.startswith("sqlite") else \
            {"pool_pre_ping": True, "pool_size": 10, "max_overflow": 10}
        self.url = url
        self.engine = create_engine(url, future=True, **kwargs)
        self.session = sessionmaker(self.engine, expire_on_commit=False)
        # PostgreSQL serialises concurrent updates of a row with SELECT ... FOR UPDATE. SQLite ignores that, so its
        # write transactions are serialised inside the process instead (SpecForge is one process per database file).
        self._writes = threading.Lock() if url.startswith("sqlite") else nullcontext()

    @contextmanager
    def tx(self):
        """One transaction: committed on success, rolled back on any error."""
        with self._writes, self.session() as s, s.begin():
            yield s

    def migrate(self) -> None:
        """Brings the schema up to date with the Alembic migrations in migrations/."""
        from alembic import command
        from alembic.config import Config

        root = Path(__file__).resolve().parent.parent
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "migrations"))
        cfg.attributes["connection_url"] = self.url
        with _quiet("alembic"):
            command.upgrade(cfg, "head")

    # --- runs ---------------------------------------------------------------------------------

    def open_run(self, fingerprint: str, *, title: str, inputs: list, settings: dict, out_dir: str,
                 fresh: bool = False) -> tuple[str, list[int]]:
        """Finds the run for these inputs and settings, or starts one. Returns its id and the stages it has
        already completed. A run still active in another live process is not taken over."""
        owner = _owner()
        with self.tx() as s:
            run = None if fresh else s.scalars(
                select(Run).where(Run.fingerprint == fingerprint).order_by(Run.created_at.desc()).limit(1)
                .with_for_update()).first()
            if run is not None and run.status in ACTIVE and not _stale(run) and run.owner != owner:
                raise RunBusy(f"these documents are already being processed (run {run.id}); "
                              f"wait for it to finish or stop it first")
            if run is None:
                run = Run(id=uuid.uuid4().hex, fingerprint=fingerprint, title=title, inputs=inputs,
                          settings=settings, out_dir=out_dir)
                s.add(run)
                status = IN_PROGRESS
            else:
                status = RETRYING if run.status != COMPLETED else IN_PROGRESS
            run.status, run.attempts, run.owner, run.error = status, (run.attempts or 0) + 1, owner, None
            run.out_dir, run.updated_at, run.heartbeat_at, run.finished_at = out_dir, _now(), _now(), None
            s.flush()
            done = list(s.scalars(select(StageRun.stage).where(StageRun.run_id == run.id,
                                                                StageRun.status == COMPLETED)
                                  .order_by(StageRun.stage)))
            return run.id, done

    def finish_run(self, run_id: str, status: str, error: str | None = None) -> None:
        with self.tx() as s:
            run = s.get(Run, run_id)
            run.status, run.error, run.updated_at, run.finished_at = status, error, _now(), _now()
            run.duration_ms = int((_now() - _aware(run.created_at)).total_seconds() * 1000)
            if status != COMPLETED:
                # Work cut short stays resumable: mark what was running as failed, keep what completed.
                for model in (StageRun, TaskRun):
                    s.execute(update(model).where(model.run_id == run_id, model.status.in_(ACTIVE))
                              .values(status=FAILED, error=error or "interrupted", finished_at=_now()))

    def heartbeat(self, run_id: str) -> None:
        with self.tx() as s:
            s.execute(update(Run).where(Run.id == run_id).values(heartbeat_at=_now()))

    def recover_interrupted(self) -> int:
        """Marks runs that stopped without finishing (crash, kill, restart) as FAILED so they can be resumed."""
        with self.tx() as s:
            runs = [r for r in s.scalars(select(Run).where(Run.status.in_(ACTIVE))) if _stale(r)]
            for run in runs:
                run.status, run.error, run.updated_at = FAILED, "interrupted: the process stopped", _now()
                for model in (StageRun, TaskRun):
                    s.execute(update(model).where(model.run_id == run.id, model.status.in_(ACTIVE))
                              .values(status=FAILED, error="interrupted: the process stopped"))
            return len(runs)

    def run(self, run_id: str) -> Run | None:
        with self.session() as s:
            return s.get(Run, run_id)

    # --- stages -------------------------------------------------------------------------------

    def stage_output(self, run_id: str, stage: int) -> dict | None:
        with self.session() as s:
            row = s.scalars(select(StageRun).where(StageRun.run_id == run_id, StageRun.stage == stage)).first()
            return row.output if row is not None and row.status == COMPLETED else None

    def begin_stage(self, run_id: str, stage: int, name: str, input_ref: str = "") -> None:
        def apply(row: StageRun) -> None:
            row.status = RETRYING if row.attempts else IN_PROGRESS
            row.attempts += 1
            row.name, row.input_ref, row.error, row.output = name, input_ref, None, None
            row.started_at, row.finished_at, row.duration_ms = _now(), None, None
        self._upsert(StageRun, {"run_id": run_id, "stage": stage}, {"name": name, "attempts": 0}, apply)

    def complete_stage(self, run_id: str, stage: int, output: dict) -> None:
        """Stores the stage's output and marks it COMPLETED in one transaction."""
        with self.tx() as s:
            row = s.scalars(select(StageRun).where(StageRun.run_id == run_id, StageRun.stage == stage)
                            .with_for_update()).one()
            row.status, row.output, row.error, row.finished_at = COMPLETED, output, None, _now()
            row.duration_ms = int((_now() - _aware(row.started_at or _now())).total_seconds() * 1000)
            s.execute(update(Run).where(Run.id == run_id).values(updated_at=_now(), heartbeat_at=_now()))

    def fail_stage(self, run_id: str, stage: int, error: str) -> None:
        with self.tx() as s:
            s.execute(update(StageRun).where(StageRun.run_id == run_id, StageRun.stage == stage)
                      .values(status=FAILED, error=error[:4000], finished_at=_now()))

    def stages(self, run_id: str) -> list[StageRun]:
        with self.session() as s:
            return list(s.scalars(select(StageRun).where(StageRun.run_id == run_id).order_by(StageRun.stage)))

    # --- model requests -----------------------------------------------------------------------

    def task_output(self, run_id: str, key: str) -> str | None:
        with self.session() as s:
            row = s.scalars(select(TaskRun).where(TaskRun.run_id == run_id, TaskRun.key == key)).first()
            return row.output if row is not None and row.status == COMPLETED else None

    def begin_task(self, run_id: str, key: str, kind: str, stage: int) -> None:
        def apply(row: TaskRun) -> None:
            row.status = RETRYING if row.attempts else IN_PROGRESS
            row.attempts += 1
            row.stage, row.error, row.started_at, row.finished_at = stage, None, _now(), None
        self._upsert(TaskRun, {"run_id": run_id, "key": key}, {"kind": kind, "attempts": 0}, apply)

    def task_attempt_failed(self, run_id: str, key: str, error: str) -> None:
        with self.tx() as s:
            s.execute(update(TaskRun).where(TaskRun.run_id == run_id, TaskRun.key == key)
                      .values(status=RETRYING, attempts=TaskRun.attempts + 1, error=error[:4000]))

    def complete_task(self, run_id: str, key: str, output: str, model: str = "") -> None:
        with self.tx() as s:
            row = s.scalars(select(TaskRun).where(TaskRun.run_id == run_id, TaskRun.key == key)
                            .with_for_update()).one()
            row.status, row.output, row.model, row.error, row.finished_at = COMPLETED, output, model, None, _now()
            row.duration_ms = int((_now() - _aware(row.started_at or _now())).total_seconds() * 1000)

    def fail_task(self, run_id: str, key: str, error: str) -> None:
        with self.tx() as s:
            s.execute(update(TaskRun).where(TaskRun.run_id == run_id, TaskRun.key == key)
                      .values(status=FAILED, error=error[:4000], finished_at=_now()))

    def task_counts(self, run_id: str) -> dict[str, int]:
        with self.session() as s:
            statuses = list(s.scalars(select(TaskRun.status).where(TaskRun.run_id == run_id)))
        return {status: statuses.count(status) for status in sorted(set(statuses))}

    # --- web jobs -----------------------------------------------------------------------------

    def save_job(self, job_id: str, **fields) -> None:
        def apply(row: JobRecord) -> None:
            for name, value in fields.items():
                setattr(row, name, value)
        self._upsert(JobRecord, {"id": job_id}, {}, apply)

    def jobs(self) -> list[JobRecord]:
        with self.session() as s:
            return list(s.scalars(select(JobRecord).order_by(JobRecord.created)))

    # --- helpers ------------------------------------------------------------------------------

    def _upsert(self, model, key: dict, defaults: dict, apply) -> None:
        """Inserts the row identified by `key` if it is missing, then applies `apply` to it, in one transaction.
        A concurrent insert of the same key is retried as an update instead of creating a duplicate."""
        for attempt in range(3):
            try:
                with self.tx() as s:
                    row = s.scalars(select(model).filter_by(**key).with_for_update()).first()
                    if row is None:
                        row = model(**key, **defaults)
                        s.add(row)
                    apply(row)
                return
            except IntegrityError:
                if attempt == 2:
                    raise


class RunBusy(RuntimeError):
    pass


class Heartbeat:
    """Keeps a run's heartbeat fresh from a background thread while the run is in progress."""

    def __init__(self, store: Store, run_id: str):
        self.store, self.run_id = store, run_id
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, daemon=True, name=f"heartbeat-{run_id[:8]}")

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(5)

    def _beat(self) -> None:
        while not self._stop.wait(HEARTBEAT_EVERY):
            try:
                self.store.heartbeat(self.run_id)
            except Exception as e:  # a missed beat only makes the run look stale sooner
                log.debug(f"heartbeat failed: {e}")


def _owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _stale(run: Run) -> bool:
    beat = _aware(run.heartbeat_at or run.updated_at)
    return beat is None or (_now() - beat).total_seconds() > STALE_AFTER


@contextmanager
def _quiet(name: str):
    logger = logging.getLogger(name)
    level = logger.level
    logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        logger.setLevel(level)


_stores: dict[str, Store] = {}
_stores_lock = threading.Lock()


def open_store(url: str) -> Store:
    """One migrated Store per database URL for the whole process."""
    with _stores_lock:
        if url not in _stores:
            store = Store(url)
            store.migrate()
            _stores[url] = store
        return _stores[url]
