import asyncio
import json
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from school_lab.assignments import load_assignments
from school_lab.hashing import submission_hash
from school_lab.job_models import JobError
from school_lab.job_repository import SQLiteJobRepository
from school_lab.job_runner import JobRunner, JobService, SubprocessAnalyzerAdapter

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "results/lab3"


async def demonstrate(path: Path) -> dict[str, object]:
    assignments = load_assignments(ROOT / "data/lab2/assignments.json")
    with SQLiteJobRepository(path) as repo:
        service = JobService(repo)
        with (ROOT / "data/lab2/submissions.jsonl").open(encoding="utf-8") as source:
            for _, line in zip(range(20), source, strict=False):
                service.submit(json.loads(line))
        submissions = repo.submissions()
        primary = submissions[0]
        assignment = assignments[primary.assignment_id]
        original_hash = submission_hash(primary)
        first_jobs = [service.enqueue(value.submission_id, "length", assignments[value.assignment_id],
                                      f"batch:{value.submission_id}", queue_limit=20) for value in submissions]
        adapter = SubprocessAnalyzerAdapter()
        batch = await JobRunner(repo, 3, adapter).run()
        assert batch.statuses == {"succeeded": 20} and adapter.max_processes == 3
        pending = service.enqueue(primary.submission_id, "test-delay", assignment, "cancel-before")
        repo.request_cancel(pending.job_id)
        hanging = service.enqueue(primary.submission_id, "test-hang", assignment, "cancel-running", timeout_seconds=10)
        adapter = SubprocessAnalyzerAdapter()
        running = asyncio.create_task(JobRunner(repo, 3, adapter).run())
        _, child_pid = await asyncio.wait_for(adapter.started.get(), timeout=3)
        before_cancel = repo.require_job(hanging.job_id).status
        repo.request_cancel(hanging.job_id)
        await asyncio.wait_for(running, timeout=3)
        assert repo.require_job(hanging.job_id).status == "cancelled" and not adapter.active_pids
        timeout = service.enqueue(primary.submission_id, "test-hang", assignment, "timeout", timeout_seconds=0.15)
        await JobRunner(repo, 3).run()
        assert repo.require_job(timeout.job_id).status == "timed_out"
        failed = service.enqueue(primary.submission_id, "test-error", assignment, "error")
        await JobRunner(repo, 3).run()
        assert repo.require_job(failed.job_id).error_code == "adapter_error"
        failed_replay = service.enqueue(primary.submission_id, "test-error", assignment, "error")
        retry = service.enqueue(primary.submission_id, "test-error", assignment, "error-new-key")
        assert failed_replay.job_id == failed.job_id and retry.attempt_no == failed.attempt_no + 1
        await JobRunner(repo, 3).run()
        replay = service.enqueue(submissions[0].submission_id, "length", assignment, f"batch:{submissions[0].submission_id}")
        assert replay.job_id == first_jobs[0].job_id
        try:
            service.enqueue(primary.submission_id, "template", assignment, f"batch:{primary.submission_id}")
        except JobError as exc:
            conflict = exc.code
        else:
            raise AssertionError("Expected idempotency conflict")
        assert conflict == "conflict"
        rollback = service.enqueue(primary.submission_id, "length", assignment, "rollback")
        reports_before = repo.connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
        repo.connection.executescript("""
            CREATE TRIGGER demo_save_failure BEFORE UPDATE OF status ON jobs
            WHEN NEW.status='succeeded'
            BEGIN SELECT RAISE(ABORT, 'demonstration save failure'); END;
        """)
        await JobRunner(repo, 3).run()
        reports_after = repo.connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
        repo.connection.execute("DROP TRIGGER demo_save_failure")
        assert reports_before == reports_after and repo.get_report(rollback.job_id) is None
        assert repo.require_job(rollback.job_id).error_code == "storage_error"
        interrupted = service.enqueue(primary.submission_id, "length", assignment, "interrupted")
        repo.start(interrupted.job_id)
        survivor = service.enqueue(primary.submission_id, "length", assignment, "pending-after-restart")
    with SQLiteJobRepository(path) as repo:
        recovery = await JobRunner(repo, 3).run()
        assert repo.require_job(interrupted.job_id).error_code == "interrupted"
        assert repo.require_job(survivor.job_id).status == "succeeded"
        assert submission_hash(repo.get(primary.submission_id)) == original_hash
        preserved_report = repo.get_report(first_jobs[0].job_id)
        assert preserved_report is not None
        all_jobs = [job.to_dict() for job in repo.jobs()]
        assert all(job["status"] not in {"pending", "running"} for job in all_jobs)
        with sqlite3.connect(OUTPUT / "demo.sqlite") as target:
            repo.connection.backup(target)

    outputs = {}
    for command in ("status", "report"):
        result = await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "school_lab", command,
                                        first_jobs[0].job_id, "--db", str(path)], cwd=ROOT, check=True,
                                        text=True, capture_output=True)
        outputs[command] = json.loads(result.stdout)
    assert outputs["report"]["report_id"] == preserved_report.report_id
    return {"batch_20_limit_3": asdict(batch), "max_child_processes": 3,
            "pending_cancel": pending.job_id,
            "running_cancel": {"job_id": hanging.job_id, "before": before_cancel, "after": "cancelled",
                               "child_pid": child_pid, "active_children_after": 0},
            "timeout_job": timeout.job_id, "adapter_error_job": failed.job_id,
            "idempotency": {"same_job_id": replay.job_id, "conflict_code": conflict,
                            "failed_replay_job_id": failed_replay.job_id, "new_attempt": retry.attempt_no},
            "rollback": {"job_id": rollback.job_id, "status": "failed", "error_code": "storage_error",
                         "report_count_before": reports_before, "report_count_after": reports_after,
                         "orphan_report": False},
            "restart": {"recovery": asdict(recovery), "new_cli_processes": outputs},
            "original_submission_hash": original_hash, "original_unchanged": True, "jobs": all_jobs}


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="school-lab3-demo-") as temporary:
        results = asyncio.run(demonstrate(Path(temporary) / "history.sqlite"))
    (OUTPUT / "demo.json").write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("PASS: 20 jobs/limit 3, cancellation, timeout, errors, idempotency, rollback, restart")
    print(f"Saved: {OUTPUT / 'demo.json'}; {OUTPUT / 'demo.sqlite'}")


if __name__ == "__main__":
    main()
