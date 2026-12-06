import json
import sqlite3
from dataclasses import replace

import pytest

from school_lab.analyzers import LengthAnalyzer
from school_lab.errors import AnalysisFailure, SubmissionError
from school_lab.hashing import stable_hash, submission_hash
from school_lab.job_models import JobError
from school_lab.job_repository import InMemoryJobRepository, SQLiteJobRepository
from school_lab.models import AnalysisContext, Assignment
from school_lab.parsing import parse_submission

ASSIGNMENT = Assignment("assignment-01", "from typing import Iterable\n", ("solve",))
CONTEXT = AnalysisContext(ASSIGNMENT)


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path, raw_submission):
    repository = (InMemoryJobRepository() if request.param == "memory"
                  else SQLiteJobRepository(tmp_path / "state.sqlite"))
    repository.save_submission(parse_submission(raw_submission))
    yield repository
    repository.close()


def enqueue(store, key="key", context=CONTEXT, analyzer="length", queue_limit=10):
    return store.enqueue("sub-001", analyzer, context, key, 5.0, queue_limit)


def test_submission_immutable_versions_and_duplicate(store, raw_submission):
    original = store.get("sub-001")
    assert store.save_submission(original) == "duplicate"
    with pytest.raises(SubmissionError, match="неизменяема"):
        store.save_submission(replace(original, text="changed"))
    assert store.get("sub-001") == original
    assert store.save_submission(replace(original, submission_id="sub-001-v2")) == "accepted"
    assert len(store.submissions()) == 2


def test_job_fields_and_idempotence_even_full(store):
    first = enqueue(store, queue_limit=1)
    assert first.status == "pending" and first.attempt_no == 1
    assert first.submission_hash == submission_hash(store.get("sub-001"))
    assert first.config_hash == stable_hash(CONTEXT.config_payload())
    assert first.created_at and first.updated_at and first.started_at is None
    assert enqueue(store, queue_limit=1) == first
    assert len(store.jobs()) == 1


@pytest.mark.parametrize("kind", ["submission", "analyzer", "configuration"])
def test_key_conflict_payload(store, kind):
    enqueue(store)
    sid, analyzer, context = "sub-001", "length", CONTEXT
    if kind == "submission":
        value = replace(store.get(sid), submission_id="other")
        store.save_submission(value)
        sid = value.submission_id
    elif kind == "analyzer":
        analyzer = "template"
    else:
        context = replace(CONTEXT, config_version="new")
    with pytest.raises(JobError) as error:
        store.enqueue(sid, analyzer, context, "key", 5, 10)
    assert error.value.code == "conflict"
    assert len(store.jobs()) == 1


def test_queue_full_preserves_submission_and_cancel_frees_slot(store):
    first = enqueue(store, queue_limit=1)
    with pytest.raises(JobError) as error:
        enqueue(store, key="second", queue_limit=1)
    assert error.value.code == "queue_full"
    assert store.get("sub-001") is not None
    assert store.pending_count() == 1
    cancelled = store.request_cancel(first.job_id)
    assert cancelled.status == "cancelled" and cancelled.started_at is None
    assert enqueue(store, key="second", queue_limit=1).attempt_no == 2


def test_failed_retry_requires_new_key_and_preserves_history(store):
    first = enqueue(store)
    store.start(first.job_id)
    store.finish_failure(first.job_id, "failed", "adapter_error", "controlled")
    assert enqueue(store).job_id == first.job_id
    assert enqueue(store).status == "failed"
    retry = enqueue(store, key="retry")
    assert retry.job_id != first.job_id and retry.attempt_no == 2
    assert len(store.jobs()) == 2


def test_success_and_report_committed_together(store):
    job = enqueue(store)
    started = store.start(job.job_id)
    report = LengthAnalyzer().analyze(store.get("sub-001"), CONTEXT)
    assert started.status == "running" and started.started_at
    finished = store.finish_success(job.job_id, report)
    assert finished.status == "succeeded" and finished.finished_at
    assert store.get_report(job.job_id) == report
    assert store.request_cancel(job.job_id) == finished
    assert store.finish_failure(job.job_id, "failed", "late", "late") == finished


def test_atomic_rollback_contract(store, monkeypatch):
    job = enqueue(store)
    store.start(job.job_id)
    report = LengthAnalyzer().analyze(store.get("sub-001"), CONTEXT)

    def fail():
        raise sqlite3.OperationalError("injected failure after report insert")

    monkeypatch.setattr(store, "_before_success_commit", fail)
    with pytest.raises(sqlite3.OperationalError):
        store.finish_success(job.job_id, report)
    assert store.require_job(job.job_id).status == "running"
    assert store.get_report(job.job_id) is None


def test_cancel_before_commit_cannot_publish_report(store):
    job = enqueue(store)
    store.start(job.job_id)
    store.request_cancel(job.job_id)
    report = LengthAnalyzer().analyze(store.get("sub-001"), CONTEXT)
    with pytest.raises(JobError) as error:
        store.finish_success(job.job_id, report)
    assert error.value.code == "cancel_requested"
    assert store.get_report(job.job_id) is None


def test_wrong_report_rejected_without_state_change(store):
    job = enqueue(store)
    store.start(job.job_id)
    report = LengthAnalyzer().analyze(store.get("sub-001"), CONTEXT)
    with pytest.raises(AnalysisFailure):
        store.finish_success(job.job_id, replace(report, submission_hash="wrong"))
    assert store.get_report(job.job_id) is None
    assert store.require_job(job.job_id).status == "running"


def test_recovery_marks_only_running_interrupted(store):
    first, second = enqueue(store), enqueue(store, "second")
    store.start(first.job_id)
    with store.runner_lock():
        assert store.recover_interrupted() == [first.job_id]
    assert store.require_job(first.job_id).error_code == "interrupted"
    assert store.require_job(second.job_id).status == "pending"
    assert store.get_report(first.job_id) is None


@pytest.mark.parametrize("seconds", [0, -1, float("nan"), float("inf"), True])
def test_invalid_timeout(store, seconds):
    with pytest.raises(JobError):
        store.enqueue("sub-001", "length", CONTEXT, "key", seconds, 10)


def test_single_runner_lock(store):
    with store.runner_lock(), pytest.raises(JobError) as error, store.runner_lock():
        pass
    assert error.value.code == "runner_busy"


def test_sqlite_real_trigger_rollback_and_reopen(tmp_path, raw_submission):
    path = tmp_path / "persist.sqlite"
    with SQLiteJobRepository(path) as store:
        store.save_submission(parse_submission(raw_submission))
        job = enqueue(store)
        store.start(job.job_id)
        report = LengthAnalyzer().analyze(store.get("sub-001"), CONTEXT)
        store.connection.executescript("""
            CREATE TRIGGER injected_failure BEFORE UPDATE OF status ON jobs
            WHEN NEW.status='succeeded'
            BEGIN SELECT RAISE(ABORT, 'controlled write failure'); END;
        """)
        with pytest.raises(sqlite3.IntegrityError, match="controlled write failure"):
            store.finish_success(job.job_id, report)
        assert store.connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 0
        assert store.require_job(job.job_id).status == "running"
        store.connection.execute("DROP TRIGGER injected_failure")
        store.finish_success(job.job_id, report)
    with SQLiteJobRepository(path) as reopened:
        assert reopened.get_report(job.job_id) == report
        assert reopened.require_job(job.job_id).status == "succeeded"
        assert reopened.get("sub-001") == parse_submission(raw_submission)
        assert enqueue(reopened).job_id == job.job_id


def test_sqlite_schema_rejects_ready_without_report(tmp_path, raw_submission):
    with SQLiteJobRepository(tmp_path / "schema.sqlite") as store:
        store.save_submission(parse_submission(raw_submission))
        job = enqueue(store)
        with pytest.raises(sqlite3.IntegrityError, match="succeeded requires report"):
            store.connection.execute("UPDATE jobs SET status='succeeded' WHERE job_id=?", (job.job_id,))


def test_sqlite_second_connection_cannot_steal_runner_lock(tmp_path):
    with (SQLiteJobRepository(tmp_path / "lock.sqlite") as first,
          SQLiteJobRepository(tmp_path / "lock.sqlite") as second,
          first.runner_lock(), pytest.raises(JobError), second.runner_lock()):
        pass


def test_peer_snapshot_is_part_of_configuration(store):
    peer = replace(store.get("sub-001"), submission_id="peer", student_id="peer-student")
    store.save_submission(peer)
    context = replace(CONTEXT, peers=(peer,))
    job = enqueue(store, context=context)
    assert json.loads(job.config_json)["peers"] == [{"submission_id": "peer", "submission_hash": submission_hash(peer)}]
    missing = replace(peer, submission_id="missing")
    with pytest.raises(AnalysisFailure):
        enqueue(store, key="missing", context=replace(CONTEXT, peers=(missing,)))
