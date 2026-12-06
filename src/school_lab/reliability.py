import json
import math
import random
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .errors import AnalysisFailure, SubmissionError
from .job_models import AnalysisJob, JobError


class TransientError(JobError):
    def __init__(self, message: str = "Временная недоступность зависимости") -> None:
        super().__init__("dependency_unavailable", message)


class PermanentError(JobError):
    def __init__(self, message: str = "Ошибка plugin") -> None:
        super().__init__("plugin_failure", message)


@dataclass(frozen=True, slots=True)
class Failure:
    code: str
    kind: str
    message: str


MESSAGES = {
    "dependency_unavailable": "Зависимость временно недоступна",
    "transient_error": "Временная ошибка адаптера",
    "timeout": "Превышен тайм-аут анализа",
    "storage_error": "Не удалось сохранить результат",
    "invalid_report": "Анализатор вернул неверный отчёт",
    "invalid_code": "Код не может быть обработан выбранным анализатором",
    "schema_error": "Данные не соответствуют схеме",
    "plugin_failure": "Ошибка подключённого plugin",
    "adapter_error": "Ошибка адаптера",
    "cancelled": "Выполнение отменено",
    "interrupted": "Предыдущий исполнитель прерван",
    "cancel_requested": "Принята отмена задания",
}
TRANSIENT = frozenset({"dependency_unavailable", "transient_error", "timeout", "storage_error", "interrupted"})


def classify(error: Exception) -> Failure:
    if isinstance(error, TimeoutError):
        code = "timeout"
    elif isinstance(error, sqlite3.Error):
        code = "storage_error"
    elif isinstance(error, (AnalysisFailure, KeyError, TypeError, ValueError)):
        code = "invalid_report"
    elif isinstance(error, SyntaxError):
        code = "invalid_code"
    elif isinstance(error, SubmissionError):
        code = "schema_error"
    elif isinstance(error, JobError):
        code = error.code if error.code in MESSAGES else "plugin_failure"
    else:
        code = "adapter_error"
    return Failure(code, "transient" if code in TRANSIENT else "permanent", MESSAGES[code])


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 1
    base_delay: float = 0.1
    max_delay: float = 2.0
    jitter: float = 0.2
    seed: int = 20261206

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 20:
            raise JobError("invalid_request", "max_attempts должен быть целым числом от 1 до 20")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
               for v in (self.base_delay, self.max_delay, self.jitter)):
            raise JobError("invalid_request", "Параметры backoff должны быть конечными числами")
        if not 0 <= self.base_delay <= self.max_delay <= 60 or not 0 <= self.jitter <= 1:
            raise JobError("invalid_request", "Неверные границы backoff/jitter")
        if type(self.seed) is not int:
            raise JobError("invalid_request", "seed должен быть int")

    def delay(self, retry_index: int, generator: random.Random) -> float:
        base = min(self.max_delay, self.base_delay * 2 ** retry_index)
        return float(min(self.max_delay, max(0.0, base * generator.uniform(1 - self.jitter, 1 + self.jitter))))

    @classmethod
    def from_job(cls, job: AnalysisJob) -> "RetryPolicy":
        return cls(job.max_attempts, job.backoff_base, job.backoff_cap, job.jitter, job.random_seed)


def load_retry_policy(path: Path | None, max_attempts: int | None = None) -> RetryPolicy:
    data = json.loads(path.read_text(encoding="utf-8")) if path is not None else {"max_attempts": 3}
    if not isinstance(data, dict):
        raise JobError("invalid_request", "Конфигурация повторов должна быть объектом")
    if max_attempts is not None:
        data["max_attempts"] = max_attempts
    try:
        return RetryPolicy(**data)
    except TypeError as exc:
        raise JobError("invalid_request", "Неизвестные параметры повторов") from exc
