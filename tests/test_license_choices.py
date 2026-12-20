"""Exercise the release workflow's Composer license review."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class LicenseChoicesTest(unittest.TestCase):
    def test_alternative_license_uses_the_reviewed_option(self):
        workflow = json.loads(Path(os.environ["PACKAGE_INTEGRITY_JSON"]).read_text())
        steps = workflow["jobs"]["integrity"]["steps"]
        script = next(step["run"] for step in steps if step.get("name") == "Check reviewed runtime licenses")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "consumer").mkdir()
            composer = root / "composer"
            composer.write_text('#!/bin/sh\ncat "$RELEASE_DIR/metadata.json"\n')
            composer.chmod(0o755)
            env = dict(os.environ, RELEASE_DIR=directory, APPROVED_LICENSES='["BSD-3-Clause"]',
                       PATH=f"{directory}:{os.environ['PATH']}")
            for declarations, succeeds in (
                (["BSD-3-Clause", "GPL-2.0-only"], True),
                (["GPL-2.0-only"], False),
                (["(BSD-3-Clause and GPL-2.0-only)"], False),
                ([], False),
            ):
                with self.subTest(declarations=declarations):
                    (root / "metadata.json").write_text(json.dumps(
                        {"dependencies": {"example/package": {"license": declarations}}}
                    ))
                    result = subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                                            env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode == 0, succeeds, result.stderr)
