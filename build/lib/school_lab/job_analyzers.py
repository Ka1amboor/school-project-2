"""Sync analyzers from labs 1–2 behind one registry, including explicit test adapters."""

import threading
import time

from .analyzers import (
    Analyzer,
    DeclarationAnalyzer,
    LengthAnalyzer,
    TemplateAnalyzer,
    make_report,
)
from .comparison import compare
from .errors import AnalysisFailure
from .features import SimilarityConfig, extract_features
from .models import AnalysisContext, AnalysisReport, Finding, Submission

SUPPORTED_ANALYZERS = ("length", "template", "declaration", "token", "ast")
TEST_ANALYZERS = ("test-delay", "test-error", "test-hang")


class SimilarityJobAnalyzer:
    analyzer_version = "2.0"

    def __init__(self, method: str) -> None:
        self.analyzer_id = method

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        config = SimilarityConfig(context.config_version, context.extra_templates)
        primary = extract_features(submission, context.assignment, config)
        findings = []
        review_required = False
        for peer in context.peers:
            if peer.assignment_id != submission.assignment_id or peer.student_id == submission.student_id:
                continue
            secondary = extract_features(peer, context.assignment, config)
            pair = compare(primary, secondary, self.analyzer_id, context.threshold)
            findings.append(Finding(
                "similarity", pair.score,
                tuple(item for item in pair.evidence if item.submission_id == submission.submission_id),
                f"Кандидат {peer.submission_id}, SHA-256={secondary.submission_hash}. "
                f"Шаблоны основной сдачи: {pair.left_template_ranges}; "
                f"шаблоны кандидата: {pair.right_template_ranges}. "
                f"Диапазоны кандидата: {[(item.start_line, item.end_line) for item in pair.evidence if item.submission_id == peer.submission_id]}. "
                + pair.explanation + (f" Ошибки: {pair.errors}" if pair.errors else ""),
            ))
            review_required |= pair.review_required
        if not findings:
            findings.append(Finding("similarity", None, (), "Нет допустимых кандидатов; нужен ручной разбор."))
            review_required = True
        return make_report(submission, context, self.analyzer_id, self.analyzer_version,
                           tuple(findings), review_required=review_required)


class TestSyncAnalyzer:
    """Explicitly selected diagnostics; never selected by default."""

    analyzer_version = "1.0"

    def __init__(self, name: str) -> None:
        self.analyzer_id = name

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        if self.analyzer_id == "test-error":
            raise RuntimeError("Управляемая ошибка тестового адаптера")
        if self.analyzer_id == "test-hang":
            threading.Event().wait()  # Parent must terminate and reap this process.
        time.sleep(0.25)
        return make_report(submission, context, self.analyzer_id, self.analyzer_version,
                           (Finding("rubric_feedback", None, (), "Управляемая задержка завершена."),))


def create_job_analyzer(name: str) -> Analyzer:
    if name == "length":
        return LengthAnalyzer()
    if name == "template":
        return TemplateAnalyzer()
    if name == "declaration":
        return DeclarationAnalyzer()
    if name in {"token", "ast"}:
        return SimilarityJobAnalyzer(name)
    if name in TEST_ANALYZERS:
        return TestSyncAnalyzer(name)
    raise AnalysisFailure(f"Неизвестный анализатор: {name}")
