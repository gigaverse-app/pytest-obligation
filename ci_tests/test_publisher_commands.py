"""Run the publisher's Node unit tests as part of the CI contract suite."""

import subprocess
import unittest
from pathlib import Path


class PublisherTests(unittest.TestCase):
    def test_publisher_commands(self):
        subprocess.run(
            ["node", "--test", "report/publish.test.cjs", "publish/publish.test.cjs", "preview/preview.test.cjs"],
            cwd=Path(__file__).resolve().parents[1],
            check=True,
        )
