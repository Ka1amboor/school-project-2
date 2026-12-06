import argparse
import json
import os
import sqlite3
import tempfile
from dataclasses import asdict
from pathlib import Path

from .job_models import AnalysisJob, JobError
from .job_repository import SQLiteJobRepository
from .job_runner import JobRunner


def runner_for(repository: SQLiteJobRepository, args: argparse.Namespace) -> JobRunner:
    point = getattr(args, "simulate_crash", None)

    def checkpoint(stage: str, job: AnalysisJob) -> None:
        if stage == point:
            os._exit(91 if stage == "after_compute" else 92)

    return JobRunner(repository, args.concurrency_limit, checkpoint=checkpoint if point else None)


def export_logs(repository: SQLiteJobRepository, output: Path | None) -> None:
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8") as stream:
            for event in repository.events():
                stream.write(json.dumps(asdict(event), ensure_ascii=False) + "\n")


def copy_database(source: Path, destination: Path) -> None:
    if not source.is_file() or source.resolve() == destination.resolve():
        raise JobError("invalid_request", "Нужны существующий источник и другой путь назначения")
    if destination.exists():
        raise JobError("conflict", "Путь назначения уже существует; используйте новый файл")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".sqlite-copy-", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as original:
            tables = {row[0] for row in original.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"jobs", "reports", "submissions"} <= tables:
                raise JobError("invalid_request", "Это не база school-lab")
            with sqlite3.connect(temporary) as target:
                original.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise JobError("invalid_request", "Проверка целостности не пройдена")
        if destination.exists():
            raise JobError("conflict", "Путь назначения уже существует")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def handle_release(args: argparse.Namespace) -> int:
    if args.command in {"backup", "restore"}:
        source, target = (args.db, args.output) if args.command == "backup" else (args.backup, args.db)
        copy_database(source, target)
        print(json.dumps({"status": "ok", "source": str(source), "destination": str(target)}, ensure_ascii=False))
        return 0
    with SQLiteJobRepository(args.db) as repository:
        if args.command == "diagnostics":
            result = repository.diagnostics()
        elif args.command == "logs":
            export_logs(repository, args.output)
            result = {"events": [asdict(event) for event in repository.events()]} if args.output is None else {
                "events": len(repository.events()), "output": str(args.output)}
        else:
            job = repository.require_job(args.job_id)
            report = repository.get_report(job.job_id)
            if report is None:
                raise JobError("report_unavailable", "Отчёт ещё не сохранён")
            if args.command == "decide":
                result = asdict(repository.add_decision(report.report_id, args.teacher_id, args.outcome,
                                                        args.rationale, args.feedback))
            elif args.command == "decisions":
                result = {"decisions": [asdict(d) for d in repository.decisions(report.report_id)]}
            else:
                submission = repository.get(job.submission_id)
                if submission is None or submission.student_id != args.student_id:
                    raise JobError("not_found", "Отчёт не найден")
                result = {"report": asdict(report), "feedback": [
                    {"decision_id": d.decision_id, "outcome": d.outcome,
                     "feedback": d.public_feedback, "created_at": d.created_at}
                    for d in repository.decisions(report.report_id)]}
        if args.command == "diagnostics" and args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 0
