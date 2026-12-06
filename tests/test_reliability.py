import asyncio
import json
import random
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from school_lab.analyzers import LengthAnalyzer
from school_lab.errors import SubmissionError
from school_lab.job_models import JobError
from school_lab.job_repository import InMemoryJobRepository, SQLiteJobRepository
from school_lab.job_runner import JobRunner, JobService
from school_lab.models import AnalysisContext, Assignment, Finding
from school_lab.plugins import load_plugins
from school_lab.release_cli import copy_database
from school_lab.reliability import PermanentError, RetryPolicy, TransientError, classify

ROOT = Path(__file__).resolve().parents[1]
ASSIGNMENT = Assignment("assignment-01", "from typing import Iterable\n", ("solve",))
CONTEXT = AnalysisContext(ASSIGNMENT)


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path, raw_submission):
    value = InMemoryJobRepository() if request.param == "memory" else SQLiteJobRepository(tmp_path / "state.sqlite")
    JobService(value).submit(raw_submission)
    yield value
    value.close()


class SequenceAdapter:
    def __init__(self, failures=2, error=None):
        self.failures = failures
        self.error = error or TransientError()
        self.calls = []

    async def analyze(self, analyzer_id, submission, context):
        self.calls.append(context.execution_attempt)
        if len(self.calls) <= self.failures:
            raise self.error
        return LengthAnalyzer().analyze(submission, context)

    async def aclose(self):
        pass


def enqueue(store, key="key", policy=None):
    return store.enqueue("sub-001", "length", CONTEXT, key, 5, 10, policy or RetryPolicy(3, 0, 0, 0))


async def no_wait(delay):
    assert delay >= 0


def test_transient_retries_bounded_and_one_report(store):
    job = enqueue(store)
    adapter = SequenceAdapter()
    summary = asyncio.run(JobRunner(store, adapter=adapter, sleep=no_wait).run())
    assert adapter.calls == [1, 2, 3]
    assert summary.retries == 2 and summary.statuses == {"succeeded": 1}
    assert [a.status for a in store.attempts(job.job_id)] == ["failed", "failed", "succeeded"]
    assert store.require_job(job.job_id).attempt_no == 3
    assert store.require_job(job.job_id).acknowledged_at
    report = store.get_report(job.job_id)
    assert report and not store.decisions(report.report_id)


@pytest.mark.parametrize("error,code", [(PermanentError(), "plugin_failure"), (SyntaxError("bad"), "invalid_code")])
def test_permanent_error_never_retried(store, error, code):
    job = enqueue(store)
    adapter = SequenceAdapter(20, error)
    asyncio.run(JobRunner(store, adapter=adapter, sleep=no_wait).run())
    assert adapter.calls == [1]
    assert store.require_job(job.job_id).error_code == code
    assert store.require_job(job.job_id).retry_count == 0
    assert store.get_report(job.job_id) is None


def test_unavailable_dependency_exhausts_retry_budget(store):
    job = enqueue(store)
    adapter = SequenceAdapter(20)
    asyncio.run(JobRunner(store, adapter=adapter, sleep=no_wait).run())
    assert adapter.calls == [1, 2, 3]
    assert store.require_job(job.job_id).status == "failed"
    assert store.require_job(job.job_id).error_code == "dependency_unavailable"
    assert len(store.attempts(job.job_id)) == 3


def test_jitter_injectable_and_deterministic(store):
    policy = RetryPolicy(3, 0.1, 1, 0.25, 7)
    enqueue(store, policy=policy)
    delays = []

    async def wait(delay):
        delays.append(delay)

    asyncio.run(JobRunner(store, adapter=SequenceAdapter(), sleep=wait, generator=random.Random(7)).run())
    expected_rng = random.Random(7)
    assert delays == [policy.delay(i, expected_rng) for i in range(2)]
    assert RetryPolicy(4, 0.1, 0.3, 0).delay(10, random.Random(1)) == 0.3


@pytest.mark.parametrize("values", [{"max_attempts": 0}, {"max_attempts": True}, {"base_delay": -1},
                                    {"max_delay": float("inf")}, {"jitter": 2}, {"seed": "bad"}])
def test_bad_retry_configuration(values):
    with pytest.raises(JobError):
        RetryPolicy(**values)


def test_schema_error_never_creates_job(store):
    with pytest.raises(SubmissionError):
        JobService(store).submit({"invalid": True})
    assert store.jobs() == []


def test_repeat_result_write_returns_existing_canonical_report(store):
    job = enqueue(store)
    store.start(job.job_id)
    report = LengthAnalyzer().analyze(store.get("sub-001"), CONTEXT)
    first = store.finish_success(job.job_id, report)
    assert store.finish_success(job.job_id, report) == first
    assert store.finish_success(job.job_id, replace(report, report_id="new-id")) == first
    assert store.get_report(job.job_id).report_id == report.report_id
    with pytest.raises(JobError, match="Канонический"):
        store.finish_success(job.job_id, replace(report, findings=(Finding("rubric_feedback", None, (), "changed"),)))


def test_unknown_commit_result_is_read_without_recomputation(store, monkeypatch):
    job = enqueue(store)
    original = store.finish_success

    def committed_then_error(job_id, report):
        original(job_id, report)
        raise sqlite3.OperationalError("commit acknowledgement lost")

    monkeypatch.setattr(store, "finish_success", committed_then_error)
    adapter = SequenceAdapter(0)
    asyncio.run(JobRunner(store, adapter=adapter, sleep=no_wait).run())
    assert adapter.calls == [1]
    assert store.require_job(job.job_id).status == "succeeded"
    assert store.require_job(job.job_id).acknowledged_at


def test_restart_during_backoff_preserves_planned_attempt(store):
    job = enqueue(store)
    store.start(job.job_id)
    planned = store.retry(job.job_id, classify(TransientError()), 1)
    assert planned.attempt_no == 2
    with store.runner_lock():
        store.recover_interrupted()
    recovered = store.require_job(job.job_id)
    assert recovered.status == "pending" and recovered.attempt_no == 2 and recovered.retry_count == 1
    adapter = SequenceAdapter(0)
    asyncio.run(JobRunner(store, adapter=adapter).run())
    assert adapter.calls == [2]


def test_sensitive_exception_is_absent_from_logs_and_diagnostics(store):
    secret = "sk-private-test-token-123"
    code = "def secret_student_solution(): return 12345"
    job = enqueue(store)
    asyncio.run(JobRunner(store, adapter=SequenceAdapter(20, RuntimeError(secret + code))).run())
    output = json.dumps({"events": [asdict(e) for e in store.events()], "diagnostics": store.diagnostics()})
    assert secret not in output and code not in output
    required = {"correlation_id", "job_id", "attempt_no", "status", "duration_ms", "error_code", "analyzer_version"}
    assert all(required <= asdict(event).keys() for event in store.events())
    assert all(event.correlation_id == job.correlation_id for event in store.events())


def test_decision_is_separate_and_append_only(store):
    job = enqueue(store)
    asyncio.run(JobRunner(store, adapter=SequenceAdapter(0)).run())
    report = store.get_report(job.job_id)
    assert store.decisions(report.report_id) == []
    with pytest.raises(JobError, match="rationale"):
        store.add_decision(report.report_id, "teacher", "policy_violation", "  ")
    first = store.add_decision(report.report_id, "teacher-1", "needs_clarification", "private", "Поясните алгоритм")
    second = store.add_decision(report.report_id, "teacher-2", "no_issue", "Проверено", "Работа принята")
    assert first.decision_id != second.decision_id
    assert store.decisions(report.report_id) == [first, second]
    assert store.get_report(job.job_id) == report


def cli(*args, expected=0, env=None):
    result = subprocess.run([sys.executable, "-m", "school_lab", *map(str, args)], cwd=ROOT,
                            capture_output=True, text=True, timeout=15, check=False, env=env)
    assert result.returncode == expected, result.stderr
    return json.loads(result.stdout) if result.stdout else None


@pytest.mark.parametrize("point,exit_code,attempts", [("after_compute", 91, 2), ("after_save", 92, 1)])
def test_actual_cli_crash_windows(tmp_path, point, exit_code, attempts):
    database = tmp_path / "crash.sqlite"
    cli("submit", ROOT / "data/submissions.jsonl", "--db", database)
    cli("analyze", "--db", database, "--assignments", ROOT / "data/assignments.json",
        "--submission-id", "sub-001", "--idempotency-key", "once", "--max-attempts", "3",
        "--simulate-crash", point, expected=exit_code)
    with SQLiteJobRepository(database) as repo:
        before = repo.jobs()[0]
        saved = repo.get_report(before.job_id)
        assert (saved is None) == (point == "after_compute")
        if saved:
            assert before.acknowledged_at is None
    cli("run", "--db", database)
    with SQLiteJobRepository(database) as repo:
        job = repo.jobs()[0]
        assert job.job_id == before.job_id and job.status == "succeeded" and job.acknowledged_at
        assert len(repo.attempts(job.job_id)) == attempts
        assert repo.connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 1
        if saved:
            assert repo.get_report(job.job_id) == saved
        cli("run", "--db", database)
        assert len(repo.attempts(job.job_id)) == attempts


def test_plugin_contract_and_failures_are_isolated(tmp_path):
    database = tmp_path / "plugins.sqlite"
    cli("submit", ROOT / "data/submissions.jsonl", "--db", database)
    common = ["analyze", "--db", database, "--assignments", ROOT / "data/assignments.json",
              "--plugins", ROOT / "data/lab4/plugins.json", "--submission-id", "sub-001", "--enqueue-only"]
    for analyzer in ("word-count", "broken-plugin", "flaky-plugin", "offline-plugin"):
        cli(*common, "--analyzer", analyzer, "--idempotency-key", analyzer, "--retry-config", ROOT / "data/lab4/retry.json")
    cli("run", "--db", database, expected=1)
    with SQLiteJobRepository(database) as repo:
        jobs = {job.analyzer_id: job for job in repo.jobs()}
        assert jobs["word-count"].status == jobs["flaky-plugin"].status == "succeeded"
        assert jobs["broken-plugin"].retry_count == 0
        assert jobs["offline-plugin"].retry_count == 2
        assert repo.get_report(jobs["flaky-plugin"].job_id).analyzer_id == "flaky-plugin"


def test_external_plugin_loaded_by_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "examples"))
    database = tmp_path / "external.sqlite"
    cli("submit", ROOT / "data/submissions.jsonl", "--db", database)
    result = cli("analyze", "--db", database, "--assignments", ROOT / "data/assignments.json",
                 "--plugins", ROOT / "examples/plugins.json", "--analyzer", "line-count", "--limit", "1")
    report = cli("report", result["jobs"][0]["job_id"], "--db", database)
    assert report["analyzer_id"] == "line-count"


def test_bad_plugin_api_rejected(tmp_path):
    path = tmp_path / "plugins.json"
    path.write_text('{"api_version":2,"plugins":[]}', encoding="utf-8")
    with pytest.raises(JobError):
        load_plugins(path)


def test_student_view_and_backup_restore(tmp_path):
    database = tmp_path / "decisions.sqlite"
    cli("submit", ROOT / "data/submissions.jsonl", "--db", database)
    result = cli("analyze", "--db", database, "--assignments", ROOT / "data/assignments.json", "--submission-id", "sub-001")
    job_id = result["jobs"][0]["job_id"]
    for outcome in ("needs_clarification", "no_issue"):
        cli("decide", job_id, "--db", database, "--teacher-id", "teacher", "--outcome", outcome,
            "--rationale", "private rationale", "--feedback", "public feedback")
    view = cli("student-report", job_id, "--db", database, "--student-id", "student-001")
    assert len(view["feedback"]) == 2 and "private rationale" not in json.dumps(view)
    cli("student-report", job_id, "--db", database, "--student-id", "other", expected=1)
    backup, restored = tmp_path / "backup.sqlite", tmp_path / "restored.sqlite"
    cli("backup", "--db", database, "--output", backup)
    cli("restore", "--backup", backup, "--db", restored)
    assert cli("student-report", job_id, "--db", restored, "--student-id", "student-001") == view
    with pytest.raises(JobError, match="уже существует"):
        copy_database(backup, restored)


def test_previous_database_opens_without_changing_reports(tmp_path):
    source = ROOT / "results/lab3/demo.sqlite"
    target = tmp_path / "legacy.sqlite"
    shutil.copy2(source, target)
    with sqlite3.connect(target) as old:
        before = old.execute("SELECT report_id,payload FROM reports ORDER BY report_id").fetchall()
    with SQLiteJobRepository(target) as upgraded:
        after = upgraded.connection.execute("SELECT report_id,payload FROM reports ORDER BY report_id").fetchall()
        assert before == after
        assert upgraded.connection.execute("SELECT version FROM schema_revisions WHERE component='reliability'").fetchone()[0] == 1
