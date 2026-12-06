import argparse
import asyncio
import json
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from school_lab.assignments import load_assignments
from school_lab.hashing import stable_hash
from school_lab.job_repository import SQLiteJobRepository
from school_lab.job_runner import JobRunner, JobService
from school_lab.plugins import load_plugins
from school_lab.reliability import RetryPolicy

ROOT = Path(__file__).resolve().parents[1]
SEED = 20261206


async def sample(max_attempts: int) -> dict[str, object]:
    plugins = load_plugins(ROOT / "data/lab4/plugins.json")
    assignments = load_assignments(ROOT / "data/assignments.json")
    original = json.loads((ROOT / "data/submissions.jsonl").read_text(encoding="utf-8").splitlines()[0])
    policy = RetryPolicy(max_attempts, 0.01, 0.05, 0.2, SEED)
    with (tempfile.TemporaryDirectory(prefix="school-lab4-load-") as temporary,
          SQLiteJobRepository(Path(temporary) / "load.sqlite") as repo):
        service = JobService(repo)
        for index in range(20):
            raw = dict(original, submission_id=f"load-{index:02}", student_id=f"synthetic-{index:02}")
            raw["ai_declaration"] = {"used": True, "tool": "OpenAI Codex", "purpose": "Нагрузочный пример",
                                     "verified_by_student": False}
            value, _ = service.submit(raw)
            name = "word-count" if index < 12 else "flaky-plugin" if index < 16 else "offline-plugin" if index < 18 else "broken-plugin"
            service.enqueue(value.submission_id, name, assignments[value.assignment_id], f"load-{index:02}",
                            queue_limit=20, plugin=plugins[name], retry_policy=policy)
        start = time.perf_counter()
        summary = await JobRunner(repo, 3).run()
        wall = time.perf_counter() - start
        diagnostics = repo.diagnostics()
        outcomes = [{"submission_id": job.submission_id, "status": job.status, "error_code": job.error_code,
                     "retry_count": job.retry_count} for job in repo.jobs()]
        return {"max_attempts": max_attempts, "wall_seconds": wall, "throughput": 20 / wall,
                "successful": summary.statuses.get("succeeded", 0), "errors": summary.statuses.get("failed", 0),
                "retries": summary.retries, "attempts": diagnostics["attempts_total"],
                "max_active": summary.max_active, "outcomes_hash": stable_hash(outcomes)}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if args.repeats < 3:
        parser.error("Нужно минимум три повтора")
    rows = []
    for repeat in range(args.repeats):
        for limit in ((1, 3) if repeat % 2 == 0 else (3, 1)):
            row = dict(asyncio.run(sample(limit)), repeat=repeat + 1)
            rows.append(row)
            print(f"max_attempts={limit}, repeat={repeat + 1}, wall={row['wall_seconds']:.4f}s, "
                  f"success={row['successful']}, errors={row['errors']}, retries={row['retries']}", flush=True)
    medians = []
    for limit in (1, 3):
        group = [row for row in rows if row["max_attempts"] == limit]
        assert len({row["outcomes_hash"] for row in group}) == 1
        medians.append({"max_attempts": limit, **{key: statistics.median(row[key] for row in group)
                        for key in ("wall_seconds", "throughput", "successful", "errors", "retries", "attempts")}})
    result = {"environment": {"python": sys.version, "platform": platform.platform(), "sqlite": sqlite3.sqlite_version},
              "seed": SEED, "records": 20, "concurrency_limit": 3, "queue_limit": 20, "repeats": args.repeats,
              "retry_policy": asdict(RetryPolicy(3, 0.01, 0.05, 0.2, SEED)),
              "workload": {"word-count": 12, "flaky-plugin": 4, "offline-plugin": 2, "broken-plugin": 2},
              "timing_boundary": "JobRunner.run: subprocess, journal, backoff and report commit; admission excluded",
              "samples": rows, "medians": medians}
    output = ROOT / "results/lab4"
    output.mkdir(parents=True, exist_ok=True)
    (output / "performance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
