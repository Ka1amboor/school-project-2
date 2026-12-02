"""One state contract for in-memory and SQLite storage; success/report share a transaction."""

import json
import math
import sqlite3
import sys
import threading
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Self
from uuid import uuid4

from .analyzers import validate_report
from .errors import SubmissionError
from .hashing import canonical_json, stable_hash, submission_hash
from .job_analyzers import create_job_analyzer
from .job_models import (
    TERMINAL,
    AnalysisJob,
    JobError,
    JobStatus,
    context_from_payload,
    now,
    report_from_payload,
)
from .models import AnalysisContext, AnalysisReport, Submission
from .parsing import parse_submission


class JobRepository(ABC):
    @abstractmethod
    def transaction(self) -> AbstractContextManager[None]: ...
    @abstractmethod
    def get(self, submission_id: str) -> Submission | None: ...
    @abstractmethod
    def submissions(self) -> list[Submission]: ...
    @abstractmethod
    def _insert_submission(self, value: Submission) -> None: ...
    @abstractmethod
    def get_job(self, job_id: str) -> AnalysisJob | None: ...
    @abstractmethod
    def _by_key(self, key: str) -> AnalysisJob | None: ...
    @abstractmethod
    def jobs(self, status: str | None = None, limit: int | None = None) -> list[AnalysisJob]: ...
    @abstractmethod
    def _save_job(self, job: AnalysisJob) -> None: ...
    @abstractmethod
    def _save_report(self, job_id: str, report: AnalysisReport) -> None: ...
    @abstractmethod
    def get_report(self, job_id: str) -> AnalysisReport | None: ...
    @abstractmethod
    def runner_lock(self) -> AbstractContextManager[None]: ...
    @abstractmethod
    def close(self) -> None: ...

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def save_submission(self, value: Submission) -> str:
        with self.transaction():
            previous = self.get(value.submission_id)
            if previous is not None:
                if submission_hash(previous) != submission_hash(value):
                    raise SubmissionError("conflict", "submission_id", "Оригинальная сдача неизменяема")
                return "duplicate"
            self._insert_submission(value)
            return "accepted"

    def pending_count(self) -> int:
        return len(self.jobs("pending"))

    def next_attempt(self, digest: str, analyzer_id: str, config_hash: str) -> int:
        return 1 + max((job.attempt_no for job in self.jobs()
                        if (job.submission_hash, job.analyzer_id, job.config_hash) ==
                        (digest, analyzer_id, config_hash)), default=0)

    def enqueue(self, submission_id: str, analyzer_id: str, context: AnalysisContext,
                key: str, timeout_seconds: float, queue_limit: int) -> AnalysisJob:
        if not key.strip():
            raise JobError("invalid_request", "idempotency_key не должен быть пустым")
        if type(queue_limit) is not int or queue_limit < 1:
            raise JobError("invalid_request", "queue_limit должен быть положительным int")
        if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise JobError("invalid_request", "Тайм-аут должен быть конечным положительным числом")
        create_job_analyzer(analyzer_id)  # Reject unknown adapters before queue admission.
        with self.transaction():
            submission = self.get(submission_id)
            if submission is None:
                raise JobError("not_found", f"Сдача не найдена: {submission_id}")
            if submission.assignment_id != context.assignment.assignment_id:
                raise JobError("invalid_request", "Контекст относится к другому заданию")
            config_json = canonical_json(context.config_payload())
            # Ensure that persisted peer references resolve to the exact accepted versions.
            context_from_payload(json.loads(config_json), self.get)
            digest, config_hash = submission_hash(submission), stable_hash(context.config_payload())
            previous = self._by_key(key)
            if previous is not None:
                if (previous.submission_hash, previous.analyzer_id, previous.config_hash) != (
                    digest, analyzer_id, config_hash
                ):
                    raise JobError("conflict", "idempotency_key уже использован для другой нагрузки")
                return previous  # Including terminal failed attempts; no implicit retry.
            if self.pending_count() >= queue_limit:
                raise JobError("queue_full", "Очередь заполнена; принятая сдача остаётся в хранилище")
            timestamp = now()
            job = AnalysisJob(
                str(uuid4()), submission_id, digest, analyzer_id, config_hash, config_json, key,
                "pending", self.next_attempt(digest, analyzer_id, config_hash), float(timeout_seconds),
                timestamp, timestamp,
            )
            self._save_job(job)
            return job

    def require_job(self, job_id: str) -> AnalysisJob:
        job = self.get_job(job_id)
        if job is None:
            raise JobError("not_found", f"Задание не найдено: {job_id}")
        return job

    def start(self, job_id: str) -> AnalysisJob:
        with self.transaction():
            job = self.require_job(job_id)
            if job.status != "pending":
                raise JobError("invalid_transition", f"Нельзя начать job в состоянии {job.status}")
            job = replace(job, status="running", started_at=now(), updated_at=now())
            self._save_job(job)
            return job

    def request_cancel(self, job_id: str) -> AnalysisJob:
        with self.transaction():
            job = self.require_job(job_id)
            if job.status in TERMINAL:
                return job
            if job.status == "pending":
                updated = replace(job, cancel_requested=True, updated_at=now(), status="cancelled",
                                  finished_at=now(), error_code="cancelled", error_message="Отменено до старта")
            else:
                updated = replace(job, cancel_requested=True, updated_at=now())
            self._save_job(updated)
            return updated

    def finish_failure(self, job_id: str, status: JobStatus, code: str, message: str) -> AnalysisJob:
        if status not in {"failed", "timed_out", "cancelled"}:
            raise JobError("invalid_transition", "Ожидается failed, timed_out либо cancelled")
        with self.transaction():
            job = self.require_job(job_id)
            if job.status in TERMINAL:
                return job
            job = replace(job, status=status, finished_at=now(), updated_at=now(),
                          error_code=code, error_message=message)
            self._save_job(job)
            return job

    def _before_success_commit(self) -> None:
        """Fault injection seam for the identical in-memory/SQLite contract tests."""

    def finish_success(self, job_id: str, report: AnalysisReport) -> AnalysisJob:
        with self.transaction():
            job = self.require_job(job_id)
            if job.status != "running":
                raise JobError("invalid_transition", "Отчёт сохраняется только для running job")
            if job.cancel_requested:
                raise JobError("cancel_requested", "До фиксации результата принята отмена")
            submission = self.get(job.submission_id)
            assert submission is not None
            context = context_from_payload(json.loads(job.config_json), self.get)
            validate_report(report, submission, context)
            analyzer = create_job_analyzer(job.analyzer_id)
            if (report.analyzer_id, report.analyzer_version, report.config_hash) != (
                job.analyzer_id, analyzer.analyzer_version, job.config_hash
            ):
                raise JobError("invalid_report", "Отчёт не соответствует заданию")
            self._save_report(job_id, report)
            self._before_success_commit()
            updated = replace(job, status="succeeded", updated_at=now(), finished_at=now())
            self._save_job(updated)
            return updated

    def recover_interrupted(self) -> list[str]:
        # Called only by the owner of the exclusive runner lock. Pending jobs remain runnable.
        with self.transaction():
            interrupted = self.jobs("running")
            for job in interrupted:
                self._save_job(replace(job, status="failed", error_code="interrupted",
                                       error_message="Предыдущий исполнитель прерван; нужен новый ключ",
                                       finished_at=now(), updated_at=now()))
            return [job.job_id for job in interrupted]


class InMemoryJobRepository(JobRepository):
    def __init__(self) -> None:
        self._submissions: dict[str, Submission] = {}
        self._jobs: dict[str, AnalysisJob] = {}
        self._reports: dict[str, AnalysisReport] = {}
        self._mutex = threading.RLock()
        self._runner = threading.Lock()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._mutex:
            snapshot = (self._submissions.copy(), self._jobs.copy(), self._reports.copy())
            try:
                yield
            except BaseException:
                self._submissions, self._jobs, self._reports = snapshot
                raise

    def get(self, submission_id: str) -> Submission | None:
        return self._submissions.get(submission_id)

    def submissions(self) -> list[Submission]:
        return sorted(self._submissions.values(), key=lambda value: value.submission_id)

    def _insert_submission(self, value: Submission) -> None:
        self._submissions[value.submission_id] = value

    def get_job(self, job_id: str) -> AnalysisJob | None:
        return self._jobs.get(job_id)

    def _by_key(self, key: str) -> AnalysisJob | None:
        return next((job for job in self._jobs.values() if job.idempotency_key == key), None)

    def jobs(self, status: str | None = None, limit: int | None = None) -> list[AnalysisJob]:
        result = sorted((job for job in self._jobs.values() if status is None or job.status == status),
                        key=lambda job: (job.created_at, job.job_id))
        return result if limit is None else result[:limit]

    def _save_job(self, job: AnalysisJob) -> None:
        self._jobs[job.job_id] = job

    def _save_report(self, job_id: str, report: AnalysisReport) -> None:
        if job_id in self._reports:
            raise JobError("conflict", "Отчёт попытки уже существует")
        self._reports[job_id] = report

    def get_report(self, job_id: str) -> AnalysisReport | None:
        return self._reports.get(job_id)

    @contextmanager
    def runner_lock(self) -> Iterator[None]:
        if not self._runner.acquire(blocking=False):
            raise JobError("runner_busy", "Исполнитель для этого хранилища уже работает")
        try:
            yield
        finally:
            self._runner.release()

    def close(self) -> None:
        pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (version INTEGER PRIMARY KEY CHECK(version=1));
INSERT OR IGNORE INTO metadata VALUES (1);
CREATE TABLE IF NOT EXISTS submissions (
    submission_id TEXT PRIMARY KEY, content_hash TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    submission_id TEXT NOT NULL REFERENCES submissions(submission_id),
    submission_hash TEXT NOT NULL, analyzer_id TEXT NOT NULL, config_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed','cancelled','timed_out')),
    attempt_no INTEGER NOT NULL CHECK(attempt_no > 0), created_at TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_by_status ON jobs(status, created_at, job_id);
CREATE INDEX IF NOT EXISTS jobs_by_attempt ON jobs(submission_hash, analyzer_id, config_hash, attempt_no);
CREATE TABLE IF NOT EXISTS reports (
    report_id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id), payload TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS succeeded_requires_report BEFORE UPDATE OF status ON jobs
WHEN NEW.status = 'succeeded' AND NOT EXISTS (SELECT 1 FROM reports WHERE job_id=NEW.job_id)
BEGIN SELECT RAISE(ABORT, 'succeeded requires report'); END;
"""


class SQLiteJobRepository(JobRepository):
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(SCHEMA)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    def get(self, submission_id: str) -> Submission | None:
        row = self.connection.execute("SELECT payload FROM submissions WHERE submission_id=?", (submission_id,)).fetchone()
        return parse_submission(json.loads(row[0])) if row else None

    def submissions(self) -> list[Submission]:
        return [parse_submission(json.loads(row[0])) for row in self.connection.execute(
            "SELECT payload FROM submissions ORDER BY submission_id"
        )]

    def _insert_submission(self, value: Submission) -> None:
        self.connection.execute("INSERT INTO submissions VALUES (?,?,?)",
                                (value.submission_id, submission_hash(value), canonical_json(asdict(value))))

    def get_job(self, job_id: str) -> AnalysisJob | None:
        row = self.connection.execute("SELECT payload FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return AnalysisJob(**json.loads(row[0])) if row else None

    def _by_key(self, key: str) -> AnalysisJob | None:
        row = self.connection.execute("SELECT payload FROM jobs WHERE idempotency_key=?", (key,)).fetchone()
        return AnalysisJob(**json.loads(row[0])) if row else None

    def jobs(self, status: str | None = None, limit: int | None = None) -> list[AnalysisJob]:
        sql, params = "SELECT payload FROM jobs", []
        if status is not None:
            sql += " WHERE status=?"
            params.append(status)
        sql += " ORDER BY created_at,job_id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(str(limit))
        return [AnalysisJob(**json.loads(row[0])) for row in self.connection.execute(sql, params)]

    def pending_count(self) -> int:
        return int(self.connection.execute("SELECT COUNT(*) FROM jobs WHERE status='pending'").fetchone()[0])

    def next_attempt(self, digest: str, analyzer_id: str, config_hash: str) -> int:
        row = self.connection.execute(
            "SELECT COALESCE(MAX(attempt_no),0)+1 FROM jobs WHERE submission_hash=? AND analyzer_id=? AND config_hash=?",
            (digest, analyzer_id, config_hash),
        ).fetchone()
        return int(row[0])

    def _save_job(self, job: AnalysisJob) -> None:
        self.connection.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE "
            "SET status=excluded.status, payload=excluded.payload",
            (job.job_id, job.idempotency_key, job.submission_id, job.submission_hash, job.analyzer_id,
             job.config_hash, job.status, job.attempt_no, job.created_at, canonical_json(asdict(job))),
        )

    def _save_report(self, job_id: str, report: AnalysisReport) -> None:
        self.connection.execute("INSERT INTO reports VALUES (?,?,?)",
                                (report.report_id, job_id, canonical_json(asdict(report))))

    def get_report(self, job_id: str) -> AnalysisReport | None:
        row = self.connection.execute("SELECT payload FROM reports WHERE job_id=?", (job_id,)).fetchone()
        return report_from_payload(json.loads(row[0])) if row else None

    @contextmanager
    def runner_lock(self) -> Iterator[None]:
        # OS locks disappear on process death; a second CLI cannot recover a live runner's jobs.
        with self.path.with_suffix(self.path.suffix + ".lock").open("a+b") as stream:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    stream.seek(0)
                    if not stream.read(1):
                        stream.write(b"0")
                        stream.flush()
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise JobError("runner_busy", "Для этой БД уже запущен исполнитель") from exc
            try:
                yield
            finally:
                if sys.platform == "win32":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def close(self) -> None:
        self.connection.close()
