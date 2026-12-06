
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AIDeclaration:
    used: bool
    tool: str | None
    purpose: str | None
    verified_by_student: bool


@dataclass(frozen=True, slots=True)
class Submission:
    schema_version: int
    submission_id: str
    student_id: str
    assignment_id: str
    submitted_at: str
    text: str
    code: str
    template_id: str | None
    ai_declaration: AIDeclaration


@dataclass(frozen=True, slots=True)
class Assignment:
    assignment_id: str
    allowed_template: str
    requirements: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Evidence:
    submission_id: str
    field: str
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class Finding:
    kind: str
    score: float | None
    evidence: tuple[Evidence, ...]
    explanation: str


@dataclass(frozen=True, slots=True)
class AnalysisReport:
    report_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    analyzer_version: str
    config_hash: str
    findings: tuple[Finding, ...]
    created_at: str
    review_required: bool


@dataclass(frozen=True, slots=True)
class PluginSpec:
    analyzer_id: str
    factory: str
    version: str
    api_version: int = 1


@dataclass(frozen=True, slots=True)
class AnalysisContext:
    assignment: Assignment
    mode: str = "baseline"
    config_version: str = "1"
    peers: tuple[Submission, ...] = ()
    threshold: float = 0.5
    extra_templates: tuple[str, ...] = ()
    plugin: PluginSpec | None = None
    execution_attempt: int = 1

    def config_payload(self) -> dict[str, object]:
        from dataclasses import asdict

        from .hashing import submission_hash
        result: dict[str, object] = {
            "assignment": asdict(self.assignment),
            "mode": self.mode,
            "config_version": self.config_version,
            "peers": [
                {"submission_id": peer.submission_id, "submission_hash": submission_hash(peer)}
                for peer in self.peers
            ],
            "threshold": self.threshold,
            "extra_templates": self.extra_templates,
        }
        if self.plugin is not None:
            result["plugin"] = asdict(self.plugin)
        return result
