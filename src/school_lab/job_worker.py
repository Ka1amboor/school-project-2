import json
import os
import sys
import threading
from dataclasses import asdict, replace

from .hashing import canonical_json
from .job_models import context_from_payload, integer
from .parsing import parse_submission, require_object, require_string
from .plugins import resolve_analyzer
from .reliability import classify


def watch_parent_pipe() -> None:
    os.read(sys.stdin.fileno(), 1)
    os._exit(70)


def main() -> int:
    try:
        data = require_object(json.loads(sys.stdin.readline()), "worker_request")
        submission = parse_submission(data["submission"])
        raw_peers = data["peers"]
        if not isinstance(raw_peers, list):
            raise TypeError("peers must be a list")
        peers = {value.submission_id: value for value in map(parse_submission, raw_peers)}
        context = context_from_payload(data["context"], peers.get)
        context = replace(context, execution_attempt=integer(data.get("execution_attempt", 1)))
        analyzer = resolve_analyzer(require_string(data["analyzer_id"], "analyzer_id"), context)
        threading.Thread(target=watch_parent_pipe, daemon=True).start()
        print('{"ready":true}', flush=True)
        report = analyzer.analyze(submission, context)
        print(canonical_json({"report": asdict(report)}), flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        failure = classify(exc)
        print(canonical_json({"error_code": failure.code, "message": failure.message}), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
