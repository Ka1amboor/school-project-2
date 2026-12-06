import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import asdict, replace

import pytest

from school_lab.analyzers import make_report
from school_lab.job_repository import InMemoryJobRepository, SQLiteJobRepository
from school_lab.job_runner import JobRunner, JobService, SubprocessAnalyzerAdapter
from school_lab.models import AnalysisContext, Assignment, Finding
from school_lab.parsing import parse_submission

ASSIGNMENT = Assignment("assignment-01", "from typing import Iterable\n", ("solve",))


class ControlledAdapter:
    def __init__(self, mode="normal"):
        self.started = asyncio.Queue()
        self.gates = {}
        self.active = self.maximum = self.cancelled = self.closed = 0
        self.mode = mode

    async def analyze(self, analyzer_id, submission, context):
        self.active += 1
        self.maximum = max(self.maximum, self.active)
        gate = self.gates.setdefault(submission.submission_id, asyncio.Event())
        self.started.put_nowait(submission.submission_id)
        try:
            await gate.wait()
            if self.mode == "error":
                raise RuntimeError("controlled adapter failure")
            report = make_report(submission, context, analyzer_id, "1.0",
                                 (Finding("rubric_feedback", None, (), "Controlled test report"),))
            return replace(report, config_hash="invalid") if self.mode == "invalid" else report
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1

    async def aclose(self):
        self.closed += 1
        assert self.active == 0


def prepare(repo, raw_submission, count=1, analyzer="length", timeout=5.0, queue_limit=100):
    service = JobService(repo)
    jobs = []
    for i in range(count):
        raw = dict(raw_submission, submission_id=f"sub-{i:03}", student_id=f"student-{i:03}")
        submission, _ = service.submit(raw)
        jobs.append(service.enqueue(submission.submission_id, analyzer, ASSIGNMENT, f"key-{i}",
                                    timeout_seconds=timeout, queue_limit=queue_limit))
    return jobs


def test_20_jobs_limit_3_event_barriers(raw_submission):
    async def scenario():
        repo = InMemoryJobRepository()
        jobs = prepare(repo, raw_submission, 20, queue_limit=20)
        adapter = ControlledAdapter()
        task = asyncio.create_task(JobRunner(repo, 3, adapter).run())
        first = [await asyncio.wait_for(adapter.started.get(), 1) for _ in range(3)]
        assert adapter.active == 3 and repo.pending_count() == 17
        for sid in first:
            adapter.gates[sid].set()
        for _ in range(17):
            sid = await asyncio.wait_for(adapter.started.get(), 1)
            assert adapter.active <= 3
            adapter.gates[sid].set()
        summary = await asyncio.wait_for(task, 2)
        assert summary.max_active == adapter.maximum == 3
        assert summary.statuses == {"succeeded": 20}
        assert all(repo.get_report(job.job_id) for job in jobs)
        assert adapter.active == 0 and adapter.closed == 1
    asyncio.run(scenario())


def test_pending_cancellation_does_not_invoke_adapter(raw_submission):
    async def scenario():
        repo = InMemoryJobRepository()
        job = prepare(repo, raw_submission)[0]
        repo.request_cancel(job.job_id)
        adapter = ControlledAdapter()
        await JobRunner(repo, 3, adapter).run()
        assert adapter.started.empty()
        assert repo.require_job(job.job_id).status == "cancelled"
        assert repo.get_report(job.job_id) is None
    asyncio.run(scenario())


def test_running_cancellation(raw_submission):
    async def scenario():
        repo = InMemoryJobRepository()
        job = prepare(repo, raw_submission)[0]
        adapter = ControlledAdapter()
        task = asyncio.create_task(JobRunner(repo, 1, adapter).run())
        await asyncio.wait_for(adapter.started.get(), 1)
        repo.request_cancel(job.job_id)
        summary = await asyncio.wait_for(task, 1)
        assert summary.statuses == {"cancelled": 1}
        assert adapter.active == 0 and adapter.cancelled == 1
        assert repo.get_report(job.job_id) is None
    asyncio.run(scenario())


def test_slot_held_until_cancelled_analyzer_is_cleaned_up(raw_submission):
    async def scenario():
        cleanup_entered, cleanup_release = asyncio.Event(), asyncio.Event()

        class Adapter(ControlledAdapter):
            async def analyze(self, analyzer_id, submission, context):
                try:
                    return await super().analyze(analyzer_id, submission, context)
                except asyncio.CancelledError:
                    cleanup_entered.set()
                    await cleanup_release.wait()
                    raise

        repo = InMemoryJobRepository()
        jobs = prepare(repo, raw_submission, 2)
        adapter = Adapter()
        task = asyncio.create_task(JobRunner(repo, 1, adapter).run())
        await asyncio.wait_for(adapter.started.get(), 1)
        repo.request_cancel(jobs[0].job_id)
        await asyncio.wait_for(cleanup_entered.wait(), 1)
        assert repo.require_job(jobs[1].job_id).status == "pending"
        assert adapter.started.empty()
        cleanup_release.set()
        sid = await asyncio.wait_for(adapter.started.get(), 1)
        adapter.gates[sid].set()
        summary = await asyncio.wait_for(task, 1)
        assert summary.max_active == 1
        assert summary.statuses == {"cancelled": 1, "succeeded": 1}
    asyncio.run(scenario())


def test_timeout_unblocks_controlled_hang(raw_submission):
    async def scenario():
        repo = InMemoryJobRepository()
        job = prepare(repo, raw_submission, timeout=0.05)[0]
        adapter = ControlledAdapter()
        summary = await asyncio.wait_for(JobRunner(repo, 1, adapter).run(), 1)
        assert summary.statuses == {"timed_out": 1}
        assert repo.require_job(job.job_id).error_code == "timeout"
        assert adapter.active == 0 and adapter.cancelled == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("mode,code", [("error", "adapter_error"), ("invalid", "invalid_report")])
def test_failure_collects_remaining_results(raw_submission, mode, code):
    async def scenario():
        repo = InMemoryJobRepository()
        jobs = prepare(repo, raw_submission, 3)
        adapter = ControlledAdapter(mode)
        task = asyncio.create_task(JobRunner(repo, 2, adapter).run())
        for _ in jobs:
            sid = await asyncio.wait_for(adapter.started.get(), 1)
            adapter.gates[sid].set()
        summary = await asyncio.wait_for(task, 2)
        assert len(summary.processed) == 3
        assert summary.statuses == {"failed": 3}
        assert all(repo.require_job(job.job_id).error_code == code for job in jobs)
    asyncio.run(scenario())


def test_cancelled_error_propagates_on_runner_shutdown(raw_submission):
    async def scenario():
        repo = InMemoryJobRepository()
        jobs = prepare(repo, raw_submission, 5)
        adapter = ControlledAdapter()
        task = asyncio.create_task(JobRunner(repo, 3, adapter).run())
        for _ in range(3):
            await asyncio.wait_for(adapter.started.get(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert adapter.active == 0 and adapter.closed == 1
        statuses = [repo.require_job(job.job_id).status for job in jobs]
        assert statuses.count("cancelled") == 3 and statuses.count("pending") == 2
    asyncio.run(scenario())


def test_execute_does_not_swallow_cancelled_error(raw_submission):
    async def scenario():
        repo = InMemoryJobRepository()
        job = prepare(repo, raw_submission)[0]
        adapter = ControlledAdapter()
        task = asyncio.create_task(JobRunner(repo, 1, adapter)._execute(repo.start(job.job_id)))
        await asyncio.wait_for(adapter.started.get(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert repo.require_job(job.job_id).status == "cancelled"
    asyncio.run(scenario())


def test_sqlite_save_failure_is_failed_without_orphan_report(raw_submission, tmp_path, monkeypatch):
    async def scenario():
        with SQLiteJobRepository(tmp_path / "failure.sqlite") as repo:
            job = prepare(repo, raw_submission)[0]
            adapter = ControlledAdapter()

            def fault():
                raise sqlite3.OperationalError("controlled save failure")

            monkeypatch.setattr(repo, "_before_success_commit", fault)
            task = asyncio.create_task(JobRunner(repo, 1, adapter).run())
            sid = await asyncio.wait_for(adapter.started.get(), 1)
            adapter.gates[sid].set()
            await asyncio.wait_for(task, 1)
            assert repo.require_job(job.job_id).error_code == "storage_error"
            assert repo.get_report(job.job_id) is None
    asyncio.run(scenario())


def test_real_sync_hang_cancel_reaps_process(raw_submission):
    async def scenario():
        repo = InMemoryJobRepository()
        job = prepare(repo, raw_submission, analyzer="test-hang", timeout=10)[0]
        adapter = SubprocessAnalyzerAdapter()
        task = asyncio.create_task(JobRunner(repo, 1, adapter).run())
        _, pid = await asyncio.wait_for(adapter.started.get(), 3)
        repo.request_cancel(job.job_id)
        await asyncio.wait_for(task, 3)
        assert not adapter.active_pids
        assert repo.require_job(job.job_id).status == "cancelled"
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    asyncio.run(scenario())


@pytest.mark.parametrize("timeout", [0.15, 0.000001])
def test_real_sync_hang_timeout_reaps_process(raw_submission, timeout):
    async def scenario():
        repo = InMemoryJobRepository()
        job = prepare(repo, raw_submission, analyzer="test-hang", timeout=timeout)[0]
        adapter = SubprocessAnalyzerAdapter()
        await asyncio.wait_for(JobRunner(repo, 1, adapter).run(), 3)
        assert not adapter.active_pids
        assert repo.require_job(job.job_id).status == "timed_out"
    asyncio.run(scenario())


def test_parent_pipe_eof_stops_a_hung_sync_worker(raw_submission):
    process = subprocess.Popen([sys.executable, "-m", "school_lab.job_worker"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        value = parse_submission(raw_submission)
        payload = {"submission": asdict(value), "analyzer_id": "test-hang",
                   "context": AnalysisContext(ASSIGNMENT).config_payload(), "peers": []}
        process.stdin.write(json.dumps(payload) + "\n")
        process.stdin.flush()
        assert json.loads(process.stdout.readline()) == {"ready": True}
        process.stdin.close()
        assert process.wait(timeout=3) == 70
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        process.stdout.close()
        process.stderr.close()


@pytest.mark.parametrize("analyzer", ["length", "template", "declaration", "token", "ast"])
def test_original_sync_analyzers_use_same_runner(raw_submission, analyzer):
    async def scenario():
        repo = InMemoryJobRepository()
        jobs = prepare(repo, raw_submission, 2, analyzer=analyzer)
        summary = await asyncio.wait_for(JobRunner(repo, 2).run(), 5)
        assert summary.statuses == {"succeeded": 2}
        assert all(repo.get_report(job.job_id).analyzer_id == analyzer for job in jobs)
    asyncio.run(scenario())


def test_one_failed_sync_job_does_not_lose_good_result(raw_submission):
    async def scenario():
        repo = InMemoryJobRepository()
        bad = prepare(repo, raw_submission, analyzer="test-error")[0]
        good = JobService(repo).enqueue(bad.submission_id, "length", ASSIGNMENT, "good")
        summary = await asyncio.wait_for(JobRunner(repo, 2).run(), 5)
        assert summary.statuses == {"failed": 1, "succeeded": 1}
        assert repo.require_job(bad.job_id).error_code == "adapter_error"
        assert repo.get_report(good.job_id)
    asyncio.run(scenario())
