import json
import subprocess
import sys
from pathlib import Path

from school_lab.cli import main

ROOT = Path(__file__).resolve().parents[1]


def cli(*args):
    return subprocess.run([sys.executable, "-m", "school_lab", *map(str, args)],
                          capture_output=True, text=True, cwd=ROOT, timeout=20, check=False)


def test_new_cli_process_reads_previous_report_and_idempotency(tmp_path):
    db = tmp_path / "state.sqlite"
    submitted = cli("submit", ROOT / "data/submissions.jsonl", "--db", db)
    assert submitted.returncode == 0, submitted.stderr
    request = ["analyze", "--db", db, "--assignments", ROOT / "data/assignments.json",
               "--submission-id", "sub-001", "--idempotency-key", "once", "--analyzer", "length"]
    first = cli(*request)
    assert first.returncode == 0, first.stderr
    job = json.loads(first.stdout)["jobs"][0]
    assert job["status"] == "succeeded"
    second = cli(*request)
    assert json.loads(second.stdout)["jobs"][0]["job_id"] == job["job_id"]
    status = cli("status", job["job_id"], "--db", db)
    assert json.loads(status.stdout)["status"] == "succeeded"
    report = cli("report", job["job_id"], "--db", db)
    assert report.returncode == 0
    assert json.loads(report.stdout)["submission_id"] == "sub-001"


def test_cli_batch_20_limit_3(tmp_path):
    db = tmp_path / "batch.sqlite"
    assert cli("submit", ROOT / "data/lab2/submissions.jsonl", "--db", db).returncode == 0
    result = cli("analyze", "--db", db, "--assignments", ROOT / "data/lab2/assignments.json",
                 "--limit", "20", "--concurrency-limit", "3", "--queue-limit", "20", "--key-prefix", "batch")
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["executor"]["statuses"] == {"succeeded": 20}
    assert summary["executor"]["max_active"] == 3
    assert len(summary["jobs"]) == 20


def test_queue_overflow_explicit_and_saved_submission_retained(tmp_path):
    db = tmp_path / "overflow.sqlite"
    assert cli("submit", ROOT / "data/submissions.jsonl", "--db", db).returncode == 0
    result = cli("analyze", "--db", db, "--assignments", ROOT / "data/assignments.json",
                 "--queue-limit", "1", "--enqueue-only", "--key-prefix", "overflow")
    assert result.returncode == 1
    assert {row["code"] for row in json.loads(result.stdout)["admission_errors"]} == {"queue_full"}
    repeat = cli("submit", ROOT / "data/submissions.jsonl", "--db", db)
    assert len(json.loads(repeat.stdout)["duplicate"]) == 3


def test_enqueue_cancel_and_run_are_separate_commands(tmp_path):
    db = tmp_path / "pending.sqlite"
    cli("submit", ROOT / "data/submissions.jsonl", "--db", db)
    queued = cli("analyze", "--db", db, "--assignments", ROOT / "data/assignments.json",
                 "--submission-id", "sub-001", "--enqueue-only", "--idempotency-key", "pending")
    job_id = json.loads(queued.stdout)["jobs"][0]["job_id"]
    assert json.loads(cli("cancel", job_id, "--db", db).stdout)["status"] == "cancelled"
    assert cli("run", "--db", db).returncode == 0
    assert cli("report", job_id, "--db", db).returncode == 1


def test_idempotency_conflict_exit_code(tmp_path):
    db = tmp_path / "conflict.sqlite"
    cli("submit", ROOT / "data/submissions.jsonl", "--db", db)
    request = ["analyze", "--db", db, "--assignments", ROOT / "data/assignments.json",
               "--idempotency-key", "same", "--enqueue-only"]
    assert cli(*request, "--submission-id", "sub-001").returncode == 0
    conflict = cli(*request, "--submission-id", "sub-002")
    assert conflict.returncode == 1
    assert json.loads(conflict.stdout)["admission_errors"][0]["code"] == "conflict"


def test_status_missing_job_error(tmp_path, capsys):
    assert main(["status", "missing", "--db", str(tmp_path / "absent.sqlite")]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "not_found"
