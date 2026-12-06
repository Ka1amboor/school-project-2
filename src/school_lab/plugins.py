import importlib
import json
import re
from pathlib import Path
from typing import cast

from .analyzers import Analyzer
from .job_analyzers import create_job_analyzer
from .job_models import JobError
from .models import AnalysisContext, PluginSpec


def validate_spec(spec: PluginSpec) -> None:
    if spec.api_version != 1:
        raise JobError("plugin_failure", "Поддерживается plugin API версии 1")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", spec.analyzer_id):
        raise JobError("plugin_failure", "Неверный analyzer_id plugin")
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", spec.version):
        raise JobError("plugin_failure", "Версия plugin должна иметь вид 1.0 или 1.0.0")
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", spec.factory):
        raise JobError("plugin_failure", "Фабрика должна иметь вид module:Class")


def load_plugins(path: Path | None) -> dict[str, PluginSpec]:
    if path is None:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("api_version") != 1 or not isinstance(raw.get("plugins"), list):
        raise JobError("plugin_failure", "Неверная конфигурация plugin API")
    result = {}
    for row in raw["plugins"]:
        try:
            spec = PluginSpec(**row)
            validate_spec(spec)
        except (TypeError, AttributeError) as exc:
            raise JobError("plugin_failure", "Неверное описание plugin") from exc
        if spec.analyzer_id in result:
            raise JobError("plugin_failure", "Повторный analyzer_id plugin")
        result[spec.analyzer_id] = spec
    return result


def resolve_analyzer(name: str, context: AnalysisContext) -> Analyzer:
    spec = context.plugin
    if spec is None:
        return create_job_analyzer(name)
    validate_spec(spec)
    if spec.analyzer_id != name:
        raise JobError("plugin_failure", "Plugin не соответствует заданию")
    try:
        module_name, factory_name = spec.factory.split(":")
        factory = getattr(importlib.import_module(module_name), factory_name)
        value = factory()
    except (ImportError, AttributeError, TypeError) as exc:
        raise JobError("plugin_failure", "Не удалось загрузить фабрику plugin") from exc
    if (getattr(value, "analyzer_id", None), getattr(value, "analyzer_version", None)) != (name, spec.version):
        raise JobError("plugin_failure", "Идентификатор или версия plugin не совпадает с конфигурацией")
    if not callable(getattr(value, "analyze", None)):
        raise JobError("plugin_failure", "У plugin отсутствует analyze")
    return cast(Analyzer, value)
