import argparse
import asyncio
import json
import math
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .assignments import load_assignments
from .configuration import load_similarity_config
from .errors import AnalysisFailure, SubmissionError
from .job_models import AnalysisJob, JobError
from .job_repository import SQLiteJobRepository
from .job_runner import JobService, batch_contexts
from .plugins import load_plugins
from .release_cli import export_logs, runner_for
from .reliability import load_retry_policy
from .sources import JSONLSource


def concise(job: AnalysisJob) -> dict[str, object]:
    return {"job_id": job.job_id, "submission_id": job.submission_id,
            "analyzer_id": job.analyzer_id, "status": job.status, "attempt_no": job.attempt_no,
            "error_code": job.error_code, "error_message": job.error_message}


def persistent_import(path: Path, service: JobService) -> tuple[dict[str, object], int]:
    accepted: list[str] = []
    duplicate: list[str] = []
    errors: list[dict[str, object]] = []
    with JSONLSource(path).open() as records:
        for item in records:
            if item.error:
                errors.append({"line_no": item.line_no, **item.error.to_dict()})
                continue
            try:
                submission, status = service.submit(item.raw)
                (accepted if status == "accepted" else duplicate).append(submission.submission_id)
            except SubmissionError as exc:
                errors.append({"line_no": item.line_no, **exc.to_dict()})
    return {"accepted": accepted, "duplicate": duplicate, "errors": errors}, 1 if errors else 0


def handle_jobs(args: argparse.Namespace) -> int:
    with SQLiteJobRepository(args.db) as repository:
        service = JobService(repository)
        if args.command == "submit":
            summary, code = persistent_import(args.path, service)
        elif args.command == "status":
            summary = (repository.require_job(args.job_id).to_dict() if args.job_id else
                       {"jobs": [concise(job) for job in repository.jobs()]})
            code = 0
        elif args.command == "report":
            job = repository.require_job(args.job_id)
            report = repository.get_report(job.job_id)
            if report is None:
                raise JobError("report_unavailable", f"Отчёт ещё не существует: status={job.status}")
            summary, code = asdict(report), 0
        elif args.command == "cancel":
            summary, code = repository.request_cancel(args.job_id).to_dict(), 0
        elif args.command == "run":
            execution = asyncio.run(runner_for(repository, args).run())
            summary = {"executor": asdict(execution), "jobs": [concise(repository.require_job(job_id))
                       for job_id in (*execution.recovered, *execution.processed)]}
            code = int(bool(execution.fatal_errors or any(
                status != "succeeded" for status in execution.statuses
            )))
        else:
            if args.path is not None:
                raise JobError("invalid_request", "Сначала сохраните JSONL командой submit, затем analyze --db")
            if args.submission_id and args.submission_ids:
                raise JobError("invalid_request", "Укажите --submission-id либо --submission-ids")
            if args.queue_limit < 1 or args.concurrency_limit < 1:
                raise JobError("invalid_request", "Лимиты должны быть положительными")
            if not math.isfinite(args.timeout) or args.timeout <= 0 or not 0 <= args.threshold <= 1:
                raise JobError("invalid_request", "Неверный тайм-аут либо порог")
            ids = ([args.submission_id] if args.submission_id else args.submission_ids) or [
                value.submission_id for value in repository.submissions()
            ]
            ids = list(dict.fromkeys(ids))
            if args.limit is not None:
                if args.limit < 1:
                    raise JobError("invalid_request", "--limit должен быть положительным")
                ids = ids[:args.limit]
            if not ids:
                raise JobError("invalid_request", "Нет принятых сдач для анализа")
            if args.idempotency_key and len(ids) != 1:
                raise JobError("invalid_request", "--idempotency-key требует одну сдачу; для пакета используйте --key-prefix")
            prefix = args.key_prefix or f"batch-{uuid4()}"
            assignments = load_assignments(args.assignments)
            config = load_similarity_config(args.config)
            plugins = load_plugins(args.plugins)
            policy = load_retry_policy(args.retry_config, args.max_attempts)
            admitted, errors = [], []
            for sid in ids:
                try:
                    submission = repository.get(sid)
                    if submission is None:
                        raise JobError("not_found", sid)
                    assignment = batch_contexts(assignments, submission)
                    admitted.append(service.enqueue(
                        sid, args.analyzer, assignment, args.idempotency_key or f"{prefix}:{sid}",
                        timeout_seconds=args.timeout, queue_limit=args.queue_limit,
                        config_version=config.version, threshold=args.threshold,
                        extra_templates=config.extra_templates,
                        plugin=plugins.get(args.analyzer), retry_policy=policy,
                    ))
                except (JobError, SubmissionError, AnalysisFailure) as exc:
                    errors.append({"submission_id": sid, "code": getattr(exc, "code", "invalid_request"),
                                   "message": str(exc)})
            summary = {"key_prefix": prefix, "admission_errors": errors}
            fatal_errors = []
            if not args.enqueue_only:
                execution = asyncio.run(runner_for(repository, args).run())
                summary["executor"] = asdict(execution)
                fatal_errors = execution.fatal_errors
            summary["jobs"] = [concise(repository.require_job(job.job_id)) for job in admitted]
            code = int(bool(errors or fatal_errors or any(repository.require_job(job.job_id).status in {
                "failed", "timed_out", "cancelled"
            } for job in admitted)))
            if args.output is not None:
                args.output.mkdir(parents=True, exist_ok=True)
                (args.output / "jobs.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                                                       encoding="utf-8")
        export_logs(repository, getattr(args, "log", None))
        print(json.dumps(summary, ensure_ascii=False))
        return code
