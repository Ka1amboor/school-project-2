from school_lab.analyzers import make_report
from school_lab.models import (
    AnalysisContext,
    AnalysisReport,
    Evidence,
    Finding,
    Submission,
)


class LineCountAnalyzer:
    analyzer_id = "line-count"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        lines = submission.code.splitlines()
        evidence = tuple(Evidence(submission.submission_id, "code", i, i)
                         for i, line in enumerate(lines, 1) if line.strip())
        finding = Finding("rubric_feedback", None, evidence, f"Строк кода: {len(lines)}.")
        return make_report(submission, context, self.analyzer_id, self.analyzer_version, (finding,))
