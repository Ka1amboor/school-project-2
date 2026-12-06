import asyncio
import json
import math
import random
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from typing import Protocol

from .analyzers import validate_report
from .errors import AnalysisFailure
from .hashing import canonical_json
from .job_models import (
    AnalysisJob,
    JobError,
    JobStatus,
    context_from_payload,
    report_from_payload,
)
from .job_repository import JobRepository
from .models import AnalysisContext, AnalysisReport, Assignment, PluginSpec, Submission
from .parsing import parse_submission, require_object
from .plugins import resolve_analyzer
from .reliability import RetryPolicy, classify


class AnalyzerAdapter(Protocol):
    async def analyze(self, analyzer_id: str, submission: Submission,
                      context: AnalysisContext) -> AnalysisReport: ...
    async def aclose(self) -> None: ...


class SubprocessAnalyzerAdapter:
    """Отмена завершается после остановки дочернего процесса."""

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
                       "context": context.config_payload(), "peers": [asdict(peer) for peer in context.peers],
                       "execution_attempt": context.execution_attempt}
            process.stdin.write((canonical_json(payload) + "\n").encode("utf-8"))
            await process.stdin.drain()
            first = await process.stdout.readline()
            ready = json.loads(first)
            if ready != {"ready": True}:
                code = ready.get("error_code", "adapter_error") if isinstance(ready, dict) else "adapter_error"
                raise JobError(str(code), "Рабочий процесс не запущен")
            self.started.put_nowait((submission.submission_id, process.pid))
            assert process.stderr is not None
            output, _error, _ = await asyncio.gather(process.stdout.read(), process.stderr.read(), process.wait())
            data = require_object(json.loads(output), "worker_response")
            if process.returncode != 0:
                code = data.get("error_code", "adapter_error")
                raise JobError(str(code), "Рабочий процесс завершился с ошибкой")
            return report_from_payload(data["report"])
        finally:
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
                extra_templates: tuple[str, ...] = (), plugin: PluginSpec | None = None,
                retry_policy: RetryPolicy | None = None) -> AnalysisJob:
        submission = self.repository.get(submission_id)
        if submission is None:
            raise JobError("not_found", f"Сдача не найдена: {submission_id}")
        peers = tuple(peer for peer in self.repository.submissions()
                      if peer.assignment_id == submission.assignment_id
                      and peer.student_id != submission.student_id) if analyzer_id in {"token", "ast"} else ()
        context = AnalysisContext(assignment, "job", config_version, peers, threshold, extra_templates, plugin)
        return self.repository.enqueue(submission_id, analyzer_id, context, key, timeout_seconds, queue_limit, retry_policy)


@dataclass
class RunSummary:
    concurrency_limit: int
    max_active: int = 0
    processed: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    statuses: dict[str, int] = field(default_factory=dict)
    fatal_errors: list[str] = field(default_factory=list)
    duration_ms: float = 0.0
    retries: int = 0
    acknowledged: list[str] = field(default_factory=list)


class JobRunner:
    def __init__(self, repository: JobRepository, concurrency_limit: int = 3,
                 adapter: AnalyzerAdapter | None = None, poll_interval: float = 0.02,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 generator: random.Random | None = None,
                 checkpoint: Callable[[str, AnalysisJob], None] | None = None) -> None:
        if type(concurrency_limit) is not int or concurrency_limit < 1:
            raise JobError("invalid_request", "concurrency_limit должен быть положительным int")
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise JobError("invalid_request", "poll_interval должен быть положительным")
        self.repository = repository
        self.concurrency_limit = concurrency_limit
        self.adapter = adapter or SubprocessAnalyzerAdapter()
        self.poll_interval = poll_interval
        self.sleep = sleep
        self.generator = generator
        self.checkpoint = checkpoint

    async def _execute(self, job: AnalysisJob) -> None:
        try:
            policy = RetryPolicy.from_job(job)
            generator = self.generator or random.Random(f"{job.random_seed}:{job.submission_hash}:{job.analyzer_id}")
            while True:
                started = time.perf_counter()
                try:
                    submission = self.repository.get(job.submission_id)
                    assert submission is not None
                    context = context_from_payload(json.loads(job.config_json), self.repository.get)
                    context = replace(context, execution_attempt=job.retry_count + 1)
                    async with asyncio.timeout(job.timeout_seconds):
                        report = await self.adapter.analyze(job.analyzer_id, submission, context)
                    validate_report(report, submission, context)
                    version = job.analyzer_version or resolve_analyzer(job.analyzer_id, context).analyzer_version
                    if (report.analyzer_id, report.analyzer_version) != (job.analyzer_id, version):
                        raise AnalysisFailure("Отчёт получен от другого анализатора/версии")
                    self.repository.computed(job.job_id, (time.perf_counter() - started) * 1000)
                    if self.checkpoint:
                        self.checkpoint("after_compute", job)
                    self.repository.finish_success(job.job_id, report)
                    if self.checkpoint:
                        self.checkpoint("after_save", job)
                    self.repository.acknowledge(job.job_id)
                    return
                except Exception as exc:  # noqa: BLE001
                    if self.repository.get_report(job.job_id) is not None:
                        self.repository.acknowledge(job.job_id)
                        return
                    failure = classify(exc)
                    duration = (time.perf_counter() - started) * 1000
                    retried = self.repository.retry(job.job_id, failure, duration)
                    if retried is not None:
                        await self.sleep(policy.delay(job.retry_count, generator))
                        job = self.repository.restart_attempt(job.job_id)
                        continue
                    current = self.repository.require_job(job.job_id)
                    status: JobStatus = ("cancelled" if current.cancel_requested or failure.code == "cancel_requested" else
                                         "timed_out" if failure.code == "timeout" else "failed")
                    self.repository.finish_failure(job.job_id, status, failure.code, failure.message, duration, failure.kind)
                    return
        except asyncio.CancelledError:
            self.repository.finish_failure(job.job_id, "cancelled", "cancelled", "Выполнение отменено")
            raise

    async def run(self) -> RunSummary:
        summary = RunSummary(self.concurrency_limit)
        active: dict[str, asyncio.Task[None]] = {}
        cancelling: set[str] = set()
        run_started = time.perf_counter()
        retries_before = sum(job.retry_count for job in self.repository.jobs())
        with self.repository.runner_lock():
            summary.recovered = self.repository.recover_interrupted()
            for saved in self.repository.jobs("succeeded"):
                if saved.acknowledged_at is None and self.repository.get_report(saved.job_id) is not None:
                    self.repository.acknowledge(saved.job_id)
                    summary.acknowledged.append(saved.job_id)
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
                                continue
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
                                    summary.fatal_errors.append(f"{job_id}: storage_error")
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
            for job_id in dict.fromkeys((*summary.recovered, *summary.processed)):
                status = self.repository.require_job(job_id).status
                summary.statuses[status] = summary.statuses.get(status, 0) + 1
        summary.duration_ms = round((time.perf_counter() - run_started) * 1000, 3)
        summary.retries = sum(job.retry_count for job in self.repository.jobs()) - retries_before
        return summary


def batch_contexts(assignments: Mapping[str, Assignment], submission: Submission) -> Assignment:
    try:
        return assignments[submission.assignment_id]
    except KeyError as exc:
        raise JobError("unknown_assignment", submission.assignment_id) from exc
