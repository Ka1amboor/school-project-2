from .analyzers import make_report
from .models import AnalysisContext, AnalysisReport, Evidence, Finding, Submission
from .reliability import PermanentError, TransientError


class WordCountAnalyzer:
    analyzer_id = "word-count"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        evidence = tuple(Evidence(submission.submission_id, "text", i, i)
                         for i, line in enumerate(submission.text.splitlines(), 1) if line.strip())
        finding = Finding("rubric_feedback", None, evidence,
                          f"Слов в пояснении: {len(submission.text.split())}. Это не оценка правильности решения.")
        return make_report(submission, context, self.analyzer_id, self.analyzer_version, (finding,))


class BrokenAnalyzer(WordCountAnalyzer):
    analyzer_id = "broken-plugin"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        raise PermanentError()


class FlakyAnalyzer(WordCountAnalyzer):
    analyzer_id = "flaky-plugin"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        if context.execution_attempt <= 2:
            raise TransientError()
        return super().analyze(submission, context)


class OfflineAnalyzer(WordCountAnalyzer):
    analyzer_id = "offline-plugin"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        raise TransientError()
