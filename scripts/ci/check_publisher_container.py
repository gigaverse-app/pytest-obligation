"""Run the publisher integration tests that build and execute its Docker image."""

import subprocess
from pathlib import Path

if __name__ == "__main__":
    subprocess.run(["node", "--test", "publish/sandbox.test.cjs"], cwd=Path(__file__).resolve().parents[2], check=True)
