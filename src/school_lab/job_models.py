import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Literal

from .assignments import parse_assignment
from .errors import AnalysisFailure
from .hashing import submission_hash
from .models import (
    AnalysisContext,
    AnalysisReport,
    Evidence,
    Finding,
    PluginSpec,
    Submission,
)
from .parsing import require_bool, require_object, require_string

JobStatus = Literal["pending", "running", "succeeded", "failed", "cancelled", "timed_out"]
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "timed_out"})


class JobError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class AnalysisJob:
    job_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    config_hash: str
    config_json: str
    idempotency_key: str
    status: JobStatus
    attempt_no: int
    timeout_seconds: float
    created_at: str
    updated_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    cancel_requested: bool = False
    correlation_id: str = ""
    analyzer_version: str = ""
    max_attempts: int = 1
    retry_count: int = 0
    backoff_base: float = 0.1
    backoff_cap: float = 2.0
    jitter: float = 0.2
    random_seed: int = 20261206
    acknowledged_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        result = asdict(self)
        result.pop("config_json")
        result["configuration"] = json.loads(self.config_json)
        return result


def context_from_payload(raw: object, lookup: Callable[[str], Submission | None]) -> AnalysisContext:
    data = require_object(raw, "context")
    assignment = parse_assignment(data["assignment"])
    peers_raw = data.get("peers", [])
    templates = data.get("extra_templates", [])
    threshold = data.get("threshold", 0.5)
    if not isinstance(peers_raw, list) or not isinstance(templates, list):
        raise AnalysisFailure("Контекст содержит неверный список")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1:
        raise AnalysisFailure("Порог должен быть числом от 0 до 1")
    peers = []
    raw_plugin = data.get("plugin")
    plugin = PluginSpec(**raw_plugin) if isinstance(raw_plugin, dict) else None
    for raw_peer in peers_raw:
        reference = require_object(raw_peer, "peer")
        peer = lookup(require_string(reference["submission_id"], "peer.submission_id"))
        if peer is None or submission_hash(peer) != reference["submission_hash"]:
            raise AnalysisFailure("Версия связанной сдачи недоступна или изменена")
        peers.append(peer)
    return AnalysisContext(
        assignment, require_string(data["mode"], "mode"),
        require_string(data["config_version"], "config_version"), tuple(peers), float(threshold),
        tuple(require_string(template, "extra_templates[]") for template in templates),
        plugin,
    )


def integer(raw: object) -> int:
    if type(raw) is not int:
        raise AnalysisFailure("Номер строки должен быть int")
    return raw


def report_from_payload(raw: object) -> AnalysisReport:
    data = require_object(raw, "report")
    raw_findings = data["findings"]
    if not isinstance(raw_findings, list):
        raise AnalysisFailure("findings должен быть списком")
    findings = []
    for raw_finding in raw_findings:
        finding = require_object(raw_finding, "finding")
        raw_evidence = finding["evidence"]
        if not isinstance(raw_evidence, list):
            raise AnalysisFailure("evidence должен быть списком")
        evidence = []
        for raw_item in raw_evidence:
            item = require_object(raw_item, "evidence")
            evidence.append(Evidence(
                require_string(item["submission_id"], "submission_id"),
                require_string(item["field"], "field"), integer(item["start_line"]), integer(item["end_line"]),
            ))
        score = finding["score"]
        if score is not None and (isinstance(score, bool) or not isinstance(score, (int, float))):
            raise AnalysisFailure("score должен быть числом либо null")
        findings.append(Finding(
            require_string(finding["kind"], "kind"), score, tuple(evidence),
            require_string(finding["explanation"], "explanation"),
        ))
    return AnalysisReport(
        report_id=require_string(data["report_id"], "report_id"),
        submission_id=require_string(data["submission_id"], "submission_id"),
        submission_hash=require_string(data["submission_hash"], "submission_hash"),
        analyzer_id=require_string(data["analyzer_id"], "analyzer_id"),
        analyzer_version=require_string(data["analyzer_version"], "analyzer_version"),
        config_hash=require_string(data["config_hash"], "config_hash"), findings=tuple(findings),
        created_at=require_string(data["created_at"], "created_at"),
        review_required=require_bool(data["review_required"], "review_required"),
    )
