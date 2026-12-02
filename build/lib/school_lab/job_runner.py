"""Bounded asyncio scheduling, durable admission, deadlines and reaped sync subprocesses."""

import asyncio
import json
import math
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Protocol

from .analyzers import validate_report
from .errors import AnalysisFailure, SubmissionError
from .hashing import canonical_json
from .job_analyzers import create_job_analyzer
from .job_models import (
    AnalysisJob,
    JobError,
    JobStatus,
    context_from_payload,
    report_from_payload,
)
from .job_repository import JobRepository
from .models import AnalysisContext, AnalysisReport, Assignment, Submission
from .parsing import parse_submission, require_object


class AnalyzerAdapter(Protocol):
    async def analyze(self, analyzer_id: str, submission: Submission,
                      context: AnalysisContext) -> AnalysisReport: ...
    async def aclose(self) -> None: ...


class SubprocessAnalyzerAdapter:
    """One killable child per invocation. Cancellation finishes only after the child is reaped."""

    def __init__(self) -> None:
        self.active_pids: set[int] = set()
        self.max_processes = 0
        self.started: asyncio.Queue[tuple[str, int]] = asyncio.Queue()

    async def _stop(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.communicate(), timeout=0.5)
        except TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()

    async def analyze(self, analyzer_id: str, submission: Submission,
                      context: AnalysisContext) -> AnalysisReport:
        launch = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-m", "school_lab.job_worker", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        ))
        try:
            process = await asyncio.shield(launch)
        except asyncio.CancelledError:
            process = await launch
            await self._stop(process)
            raise
        self.active_pids.add(process.pid)
        self.max_processes = max(self.max_processes, len(self.active_pids))
        try:
            assert process.stdin is not None and process.stdout is not None
            payload = {"submission": asdict(submission), "analyzer_id": analyzer_id,
                       "context": context.config_payload(), "peers": [asdict(peer) for peer in context.peers]}
            process.stdin.write((canonical_json(payload) + "\n").encode("utf-8"))
            await process.stdin.drain()
            first = await process.stdout.readline()
            ready = json.loads(first)
            if ready != {"ready": True}:
                raise JobError("adapter_error", f"Рабочий процесс не запущен: {ready}")
            self.started.put_nowait((submission.submission_id, process.pid))
            assert process.stderr is not None
            output, error, _ = await asyncio.gather(process.stdout.read(), process.stderr.read(), process.wait())
            data = require_object(json.loads(output), "worker_response")
            if process.returncode != 0:
                raise JobError("adapter_error", str(data.get("message", error.decode("utf-8", errors="replace"))))
            return report_from_payload(data["report"])
        finally:
            # Shield cleanup so a timeout/cancellation cannot leave an unowned sync analyzer.
            cleanup = asyncio.create_task(self._stop(process))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
            finally:
                if process.returncode is not None:
                    self.active_pids.discard(process.pid)

    async def aclose(self) -> None:
        if self.active_pids:
            raise RuntimeError(f"Не завершены дочерние процессы: {self.active_pids}")


class JobService:
    def __init__(self, repository: JobRepository) -> None:
        self.repository = repository

    def submit(self, raw: object) -> tuple[Submission, str]:
        submission = parse_submission(raw)
        return submission, self.repository.save_submission(submission)

    def enqueue(self, submission_id: str, analyzer_id: str, assignment: Assignment,
                key: str, *, timeout_seconds: float = 10.0, queue_limit: int = 100,
                config_version: str = "1", threshold: float = 0.5,
                extra_templates: tuple[str, ...] = ()) -> AnalysisJob:
        submission = self.repository.get(submission_id)
        if submission is None:
            raise JobError("not_found", f"Сдача не найдена: {submission_id}")
        peers = tuple(peer for peer in self.repository.submissions()
                      if peer.assignment_id == submission.assignment_id
                      and peer.student_id != submission.student_id) if analyzer_id in {"token", "ast"} else ()
        context = AnalysisContext(assignment, "job", config_version, peers, threshold, extra_templates)
        return self.repository.enqueue(submission_id, analyzer_id, context, key, timeout_seconds, queue_limit)


@dataclass
class RunSummary:
    concurrency_limit: int
    max_active: int = 0
    processed: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    statuses: dict[str, int] = field(default_factory=dict)
    fatal_errors: list[str] = field(default_factory=list)


class JobRunner:
    def __init__(self, repository: JobRepository, concurrency_limit: int = 3,
                 adapter: AnalyzerAdapter | None = None, poll_interval: float = 0.02) -> None:
        if type(concurrency_limit) is not int or concurrency_limit < 1:
            raise JobError("invalid_request", "concurrency_limit должен быть положительным int")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise JobError("invalid_request", "poll_interval должен быть положительным")
        self.repository = repository
        self.concurrency_limit = concurrency_limit
        self.adapter = adapter or SubprocessAnalyzerAdapter()
        self.poll_interval = poll_interval

    async def _execute(self, job: AnalysisJob) -> None:
        try:
            submission = self.repository.get(job.submission_id)
            assert submission is not None
            context = context_from_payload(json.loads(job.config_json), self.repository.get)
            async with asyncio.timeout(job.timeout_seconds):
                report = await self.adapter.analyze(job.analyzer_id, submission, context)
            validate_report(report, submission, context)
            expected = create_job_analyzer(job.analyzer_id)
            if (report.analyzer_id, report.analyzer_version) != (job.analyzer_id, expected.analyzer_version):
                raise AnalysisFailure("Отчёт получен от другого анализатора/версии")
            self.repository.finish_success(job.job_id, report)
        except asyncio.CancelledError:
            self.repository.finish_failure(job.job_id, "cancelled", "cancelled", "Выполнение отменено")
            raise  # Never swallow cancellation of the execution task.
        except TimeoutError:
            self.repository.finish_failure(job.job_id, "timed_out", "timeout", "Превышен тайм-аут анализа")
        except JobError as exc:
            status: JobStatus = "cancelled" if exc.code == "cancel_requested" else "failed"
            self.repository.finish_failure(job.job_id, status, exc.code, str(exc))
        except sqlite3.Error as exc:
            self.repository.finish_failure(job.job_id, "failed", "storage_error", str(exc))
        except (AnalysisFailure, SubmissionError, KeyError, TypeError, ValueError) as exc:
            self.repository.finish_failure(job.job_id, "failed", "invalid_report", str(exc))
        except Exception as exc:  # noqa: BLE001 - collect-errors is the explicit adapter boundary.
            self.repository.finish_failure(job.job_id, "failed", "adapter_error", f"{type(exc).__name__}: {exc}")

    async def run(self) -> RunSummary:
        summary = RunSummary(self.concurrency_limit)
        active: dict[str, asyncio.Task[None]] = {}
        cancelling: set[str] = set()
        with self.repository.runner_lock():
            summary.recovered = self.repository.recover_interrupted()
            try:
                while True:
                    for job in self.repository.jobs("pending", self.concurrency_limit - len(active)):
                        current = self.repository.get_job(job.job_id)
                        if current is None or current.status != "pending":
                            continue
                        try:
                            started = self.repository.start(job.job_id)
                        except JobError as exc:
                            if exc.code == "invalid_transition":
                                continue  # Another CLI cancelled this pending job before admission.
                            raise
                        active[job.job_id] = asyncio.create_task(self._execute(started))
                        summary.processed.append(job.job_id)
                    summary.max_active = max(summary.max_active, len(active))
                    if not active:
                        break
                    for job_id, task in active.items():
                        current = self.repository.require_job(job_id)
                        if current.cancel_requested and job_id not in cancelling and not task.done():
                            task.cancel()
                            cancelling.add(job_id)
                    done, _ = await asyncio.wait(active.values(), timeout=self.poll_interval,
                                                  return_when=asyncio.FIRST_COMPLETED)
                    for job_id, task in tuple(active.items()):
                        if task in done:
                            outcomes = await asyncio.gather(task, return_exceptions=True)
                            for outcome in outcomes:
                                if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                                    summary.fatal_errors.append(f"{job_id}: {outcome}")
                            if task.cancelled() and self.repository.require_job(job_id).status == "running":
                                self.repository.finish_failure(job_id, "cancelled", "cancelled", "Отменено до входа в адаптер")
                            del active[job_id]
            finally:
                for job_id, task in active.items():
                    if not task.done() and job_id not in cancelling:
                        task.cancel()
                await asyncio.gather(*active.values(), return_exceptions=True)
                for job_id in active:
                    if self.repository.require_job(job_id).status == "running":
                        self.repository.finish_failure(job_id, "cancelled", "cancelled", "Остановка исполнителя")
                await self.adapter.aclose()
            for job_id in (*summary.recovered, *summary.processed):
                status = self.repository.require_job(job_id).status
                summary.statuses[status] = summary.statuses.get(status, 0) + 1
        return summary


def batch_contexts(assignments: Mapping[str, Assignment], submission: Submission) -> Assignment:
    try:
        return assignments[submission.assignment_id]
    except KeyError as exc:
        raise JobError("unknown_assignment", submission.assignment_id) from exc
