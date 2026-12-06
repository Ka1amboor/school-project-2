from abc import ABC, abstractmethod
from collections import Counter
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, replace
from typing import Literal, cast
from uuid import uuid4

from .job_models import AnalysisJob, JobError, now
from .models import AnalysisReport
from .reliability import Failure


@dataclass(frozen=True, slots=True)
class AnalysisAttempt:
    job_id: str
    attempt_no: int
    status: str
    phase: str
    started_at: str
    finished_at: str | None = None
    duration_ms: float | None = None
    error_code: str | None = None
    error_kind: str | None = None


@dataclass(frozen=True, slots=True)
class JobEvent:
    correlation_id: str
    job_id: str
    attempt_no: int
    status: str
    duration_ms: float
    error_code: str | None
    analyzer_version: str
    event: str
    created_at: str


@dataclass(frozen=True, slots=True)
class TeacherDecision:
    decision_id: str
    report_id: str
    teacher_id: str
    outcome: Literal["no_issue", "needs_clarification", "policy_violation"]
    rationale: str
    created_at: str
    public_feedback: str = ""


class JournalStore(ABC):
    @abstractmethod
    def transaction(self) -> AbstractContextManager[None]: ...
    @abstractmethod
    def require_job(self, job_id: str) -> AnalysisJob: ...
    @abstractmethod
    def _save_job(self, job: AnalysisJob) -> None: ...
    @abstractmethod
    def jobs(self, status: str | None = None, limit: int | None = None) -> list[AnalysisJob]: ...
    @abstractmethod
    def get_report(self, job_id: str) -> AnalysisReport | None: ...
    @abstractmethod
    def get_report_by_id(self, report_id: str) -> AnalysisReport | None: ...
    @abstractmethod
    def _save_attempt(self, attempt: AnalysisAttempt) -> None: ...
    @abstractmethod
    def attempts(self, job_id: str | None = None) -> list[AnalysisAttempt]: ...
    @abstractmethod
    def _save_event(self, event: JobEvent) -> None: ...
    @abstractmethod
    def events(self, job_id: str | None = None) -> list[JobEvent]: ...
    @abstractmethod
    def _save_decision(self, decision: TeacherDecision) -> None: ...
    @abstractmethod
    def decisions(self, report_id: str) -> list[TeacherDecision]: ...

    def event(self, job: AnalysisJob, name: str, duration_ms: float = 0.0) -> None:
        self._save_event(JobEvent(job.correlation_id or job.job_id, job.job_id, job.attempt_no,
                                 job.status, round(duration_ms, 3), job.error_code,
                                 job.analyzer_version or "1.0", name, now()))

    def begin_attempt(self, job: AnalysisJob) -> None:
        self._save_attempt(AnalysisAttempt(job.job_id, job.attempt_no, "running", "executing", now()))
        self.event(job, "attempt_started")

    def end_attempt(self, job: AnalysisJob, status: str, duration_ms: float | None,
                    error_code: str | None = None, error_kind: str | None = None) -> None:
        current = next((a for a in self.attempts(job.job_id) if a.attempt_no == job.attempt_no), None)
        if current is not None:
            self._save_attempt(replace(current, status=status, phase="finished", finished_at=now(),
                                       duration_ms=duration_ms, error_code=error_code, error_kind=error_kind))

    def computed(self, job_id: str, duration_ms: float) -> None:
        with self.transaction():
            job = self.require_job(job_id)
            current = next(a for a in self.attempts(job_id) if a.attempt_no == job.attempt_no)
            self._save_attempt(replace(current, phase="computed", duration_ms=duration_ms))
            self.event(job, "computed", duration_ms)

    def acknowledge(self, job_id: str) -> AnalysisJob:
        with self.transaction():
            job = self.require_job(job_id)
            if job.status != "succeeded" or self.get_report(job_id) is None:
                raise JobError("invalid_transition", "Подтверждать можно только сохранённый результат")
            if job.acknowledged_at is None:
                job = replace(job, acknowledged_at=now(), updated_at=now())
                self._save_job(job)
                self.event(job, "acknowledged")
            return job

    def retry(self, job_id: str, failure: Failure, duration_ms: float) -> AnalysisJob | None:
        with self.transaction():
            job = self.require_job(job_id)
            if job.status != "running" or failure.kind != "transient" or job.cancel_requested:
                return None
            if job.retry_count + 1 >= job.max_attempts:
                return None
            self.end_attempt(job, "failed", duration_ms, failure.code, failure.kind)
            self.event(replace(job, error_code=failure.code), "attempt_failed", duration_ms)
            updated = replace(job, retry_count=job.retry_count + 1, attempt_no=job.attempt_no + 1,
                              error_code=failure.code, error_message=failure.message, updated_at=now())
            self._save_job(updated)
            self.event(updated, "retry_scheduled", duration_ms)
            return updated

    def restart_attempt(self, job_id: str) -> AnalysisJob:
        with self.transaction():
            job = self.require_job(job_id)
            if job.status != "running" or job.cancel_requested:
                raise JobError("cancel_requested", "Принята отмена задания")
            job = replace(job, error_code=None, error_message=None, started_at=now(), updated_at=now())
            self._save_job(job)
            self.begin_attempt(job)
            return job

    def recover_journal(self) -> list[str]:
        with self.transaction():
            interrupted = self.jobs("running")
            for job in interrupted:
                current = next((a for a in self.attempts(job.job_id) if a.attempt_no == job.attempt_no), None)
                if current is None and job.retry_count > 0 and not job.cancel_requested:
                    updated = replace(job, status="pending", started_at=None, error_code=None,
                                      error_message=None, updated_at=now())
                    self._save_job(updated)
                    self.event(updated, "recovered_backoff")
                    continue
                self.end_attempt(job, "interrupted", None, "interrupted", "transient")
                if job.retry_count + 1 < job.max_attempts and not job.cancel_requested:
                    updated = replace(job, status="pending", retry_count=job.retry_count + 1,
                                      attempt_no=job.attempt_no + 1, error_code=None, error_message=None,
                                      started_at=None, finished_at=None, updated_at=now())
                else:
                    updated = replace(job, status="cancelled" if job.cancel_requested else "failed",
                                      error_code="cancelled" if job.cancel_requested else "interrupted",
                                      error_message="Предыдущий исполнитель прерван", finished_at=now(), updated_at=now())
                self._save_job(updated)
                self.event(updated, "recovered")
            return [job.job_id for job in interrupted]

    def add_decision(self, report_id: str, teacher_id: str, outcome: str,
                     rationale: str = "", public_feedback: str = "") -> TeacherDecision:
        if not teacher_id.strip() or outcome not in {"no_issue", "needs_clarification", "policy_violation"}:
            raise JobError("invalid_request", "Нужны teacher_id и допустимый outcome")
        if outcome == "policy_violation" and not rationale.strip():
            raise JobError("invalid_request", "Для policy_violation требуется непустое rationale")
        with self.transaction():
            if self.get_report_by_id(report_id) is None:
                raise JobError("not_found", "Отчёт не найден")
            decision = TeacherDecision(str(uuid4()), report_id, teacher_id,
                                       cast(Literal["no_issue", "needs_clarification", "policy_violation"], outcome),
                                       rationale, now(), public_feedback)
            self._save_decision(decision)
            return decision

    def diagnostics(self) -> dict[str, object]:
        jobs, attempts = self.jobs(), self.attempts()
        return {
            "jobs_total": len(jobs), "jobs_by_status": dict(Counter(job.status for job in jobs)),
            "attempts_total": len(attempts), "retries": sum(job.retry_count for job in jobs),
            "processing_time_ms": round(sum(attempt.duration_ms or 0 for attempt in attempts), 3),
            "unfinished_jobs": [job.job_id for job in jobs if job.status in {"running", "pending"}],
            "unacknowledged_results": [job.job_id for job in jobs if job.status == "succeeded" and job.acknowledged_at is None],
            "errors": [{"job_id": job.job_id, "correlation_id": job.correlation_id or job.job_id,
                        "attempt_no": job.attempt_no, "status": job.status, "error_code": job.error_code}
                       for job in jobs if job.error_code],
            "attempts": [asdict(attempt) for attempt in attempts],
        }
