#!/usr/bin/env python
"""Capture real-browser screenshots of the IssueLens workbench.

Starts the canonical synthetic workbench on an ephemeral loopback port with an
isolated temporary SQLite review file, then drives headless Edge/Chrome through
CDP via ``scripts/capture_workbench_screenshots.mjs``.  Screenshots are written
to ``docs/screenshots/`` and are safe to commit (canonical synthetic fixture
only, no review database or private corpus is included).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from issuelens import api, workbench  # noqa: E402


def main() -> int:
    node_script = REPO / "scripts" / "capture_workbench_screenshots.mjs"
    output_dir = REPO / "docs" / "screenshots"
    output_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="issuelens-screenshots-"))
    corpus_path = workbench.default_fixture_corpus()
    server = api.create_server(
        corpus_path=corpus_path,
        host="127.0.0.1",
        port=0,
        review_path=temp_dir / "reviews.sqlite3",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"
    env = os.environ.copy()
    env["ISSUELENS_CAPTURE_URL"] = base_url
    env["ISSUELENS_SCREENSHOT_DIR"] = str(output_dir)
    env.setdefault("PYTHONUTF8", "1")
    try:
        result = subprocess.run(
            ["node", str(node_script)],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.stdout:
            print(result.stdout, end="")
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr)
        return result.returncode
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
