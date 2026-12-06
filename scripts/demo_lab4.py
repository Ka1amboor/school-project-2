import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from school_lab.job_repository import SQLiteJobRepository
from school_lab.release_cli import copy_database

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "results/lab4"


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    commands = []

    def cli(*args, expected=0):
        result = subprocess.run([sys.executable, "-m", "school_lab", *map(str, args)],
                                cwd=ROOT, text=True, capture_output=True, check=False, timeout=30)
        commands.append({"command": ["python", "-m", "school_lab", *map(str, args)],
                         "exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr})
        assert result.returncode == expected, result.stderr
        return json.loads(result.stdout) if result.stdout else None

    with tempfile.TemporaryDirectory(prefix="school-lab4-demo-") as temporary:
        directory = Path(temporary)
        database = directory / "school.sqlite"
        cli("submit", ROOT / "data/submissions.jsonl", "--db", database)
        common = ["analyze", "--db", database, "--assignments", ROOT / "data/assignments.json",
                  "--plugins", ROOT / "data/lab4/plugins.json", "--retry-config", ROOT / "data/lab4/retry.json"]
        ids = {}
        for analyzer, sid in (("word-count", "sub-001"), ("broken-plugin", "sub-002"), ("flaky-plugin", "sub-003")):
            result = cli(*common, "--submission-id", sid, "--analyzer", analyzer,
                         "--idempotency-key", analyzer, "--enqueue-only")
            ids[analyzer] = result["jobs"][0]["job_id"]
        batch = cli("run", "--db", database, "--concurrency-limit", "3", expected=1)
        assert batch["executor"]["statuses"] == {"succeeded": 2, "failed": 1}
        cli(*common, "--submission-id", "sub-001", "--analyzer", "offline-plugin",
            "--idempotency-key", "offline", expected=1)
        raw = json.loads((ROOT / "data/submissions.jsonl").read_text(encoding="utf-8").splitlines()[0])
        raw.update(submission_id="invalid-code", student_id="synthetic-invalid", code="def broken(:\n")
        raw["ai_declaration"] = {"used": True, "tool": "OpenAI Codex", "purpose": "Граничный учебный пример",
                                 "verified_by_student": False}
        bad_input = directory / "invalid-code.jsonl"
        bad_input.write_text(json.dumps(raw, ensure_ascii=False) + "\n", encoding="utf-8")
        cli("submit", bad_input, "--db", database)
        invalid = cli(*common, "--submission-id", "invalid-code", "--analyzer", "ast",
                      "--idempotency-key", "invalid", expected=1)
        assert invalid["jobs"][0]["error_code"] == "invalid_code"
        crash_windows = []
        for point, expected_exit in (("after_compute", 91), ("after_save", 92)):
            cli(*common, "--submission-id", "sub-001", "--analyzer", "length",
                "--idempotency-key", point, "--simulate-crash", point, expected=expected_exit)
            with SQLiteJobRepository(database) as repo:
                before = next(job for job in repo.jobs() if job.idempotency_key == point)
                report_before = repo.get_report(before.job_id)
            recovery = cli("run", "--db", database)
            with SQLiteJobRepository(database) as repo:
                after = repo.require_job(before.job_id)
                report_after = repo.get_report(after.job_id)
                assert after.status == "succeeded" and after.acknowledged_at
                assert report_before is None or report_before == report_after
                assert repo.finish_success(after.job_id, report_after).job_id == after.job_id
                crash_windows.append({"point": point, "exit_code": expected_exit, "job_id": after.job_id,
                                      "before_status": before.status, "after_status": after.status,
                                      "report_before": report_before.report_id if report_before else None,
                                      "report_after": report_after.report_id, "attempts": len(repo.attempts(after.job_id)),
                                      "recovery": recovery["executor"]})
        job_id = ids["word-count"]
        cli("report", job_id, "--db", database)
        for outcome, rationale, feedback in (
            ("needs_clarification", "Нужно пояснение выбранного алгоритма", "Поясните алгоритм на защите"),
            ("no_issue", "Пояснение получено, проверено преподавателем", "Работа принята"),
        ):
            cli("decide", job_id, "--db", database, "--teacher-id", "teacher-01", "--outcome", outcome,
                "--rationale", rationale, "--feedback", feedback)
        cli("decide", job_id, "--db", database, "--teacher-id", "teacher-01",
            "--outcome", "policy_violation", expected=1)
        student = cli("student-report", job_id, "--db", database, "--student-id", "student-001")
        assert len(student["feedback"]) == 2 and "rationale" not in json.dumps(student)
        cli("student-report", job_id, "--db", database, "--student-id", "other", expected=1)
        backup, restored = directory / "backup.sqlite", directory / "restored.sqlite"
        cli("backup", "--db", database, "--output", backup)
        cli("restore", "--backup", backup, "--db", restored)
        assert cli("student-report", job_id, "--db", restored, "--student-id", "student-001") == student
        diagnostics = cli("diagnostics", "--db", database, "--output", OUTPUT / "diagnostics.json")
        cli("logs", "--db", database, "--output", OUTPUT / "events.jsonl")
        snapshot = directory / "snapshot.sqlite"
        copy_database(database, snapshot)
        shutil.copy2(snapshot, OUTPUT / "demo.sqlite")
    result = {"batch": batch["executor"], "crash_windows": crash_windows, "student_view": student,
              "backup_restore_equal": True, "diagnostics": diagnostics, "commands": commands}
    (OUTPUT / "demo.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("PASS: retries, isolated plugin failure, two crashes, one canonical result, teacher history, backup/restore")


if __name__ == "__main__":
    main()
