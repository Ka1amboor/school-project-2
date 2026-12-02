"""Private subprocess entry point: executes a registered sync analyzer, never student code."""

import json
import os
import sys
import threading
from dataclasses import asdict

from .hashing import canonical_json
from .job_analyzers import create_job_analyzer
from .job_models import context_from_payload
from .parsing import parse_submission, require_object, require_string


def watch_parent_pipe() -> None:
    # The parent keeps stdin open for the entire invocation. Its death closes the
    # pipe, including SIGKILL; a hung analyzer then exits instead of being orphaned.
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
        analyzer = create_job_analyzer(require_string(data["analyzer_id"], "analyzer_id"))
        threading.Thread(target=watch_parent_pipe, daemon=True).start()
        print('{"ready":true}', flush=True)
        report = analyzer.analyze(submission, context)
        print(canonical_json({"report": asdict(report)}), flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001 - errors must cross the isolated process as data.
        print(canonical_json({"error_code": "adapter_error", "message": f"{type(exc).__name__}: {exc}"}), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
