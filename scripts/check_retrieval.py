"""Run the offline retrieval checks from the IssueLens project root."""

import compileall
from pathlib import Path
import subprocess
import sys

from issuelens import gate


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    for name in ("issuelens", "tests", "scripts"):
        if not compileall.compile_dir(root / name, quiet=1):
            return 1
    result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=root)
    if result.returncode:
        return result.returncode
    check = gate.run_gate_selftest()
    print(f"Synthetic contract gate passed: {check['passed']}")
    print(f"Candidate-pool regression blocked: {check['regression_probe']['blocked_by_pool_regression']}")
    if not check["passed"]:
        print("Reference failures: " + ", ".join(check["release"]["failed_checks"]))
    return int(not check["passed"])


if __name__ == "__main__":
    sys.exit(main())
