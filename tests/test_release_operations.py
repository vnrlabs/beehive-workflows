"""Exercise release primitives against temporary repositories and channel metadata."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

OPERATIONS = Path(__file__).resolve().parents[1] / "scripts" / "release-operations.py"
TAG = "v1.2.3"


class ReleaseOperationsTest(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.checkout = self.root / "package"
        self.checkout.mkdir()
        self.remote = self.root / "destination.git"
        self.git("init", "-q")
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("remote", "add", "origin", str(self.remote))
        (self.checkout / "CHANGELOG.md").write_text(
            "# Changes\n\n## [1.2.3] - 2026-01-01\n\nInitial feature.\n\n## 1.2.2\n\nPrevious entry.\n"
        )
        self.git("add", "CHANGELOG.md")
        self.git("commit", "-qm", "Fixture package")
        self.commit = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.checkout, text=True).strip()

    def operation(self, name, *args, commit=None, tag=TAG, env=None):
        return subprocess.run(
            [sys.executable, str(OPERATIONS), name, "--commit", commit or self.commit,
             "--tag", tag, *args],
            cwd=self.checkout, env=env, text=True, capture_output=True,
        )

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_notes_and_tag_are_tied_to_the_exact_commit(self):
        self.git("commit", "--allow-empty", "-qm", "Development update")
        current = self.git("rev-parse", "HEAD")
        self.assertNotEqual(current, self.commit)
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
        self.assertEqual(self.assert_success(self.operation("notes")), "Initial feature.")
        missing = self.operation("notes", tag="v1.2.4")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("needs a nonempty section", missing.stderr)
        self.assertEqual(self.assert_success(self.operation("tag")), "created")
        expected = f"{self.commit}\trefs/tags/{TAG}"
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), expected)
        self.assertEqual(self.assert_success(self.operation("tag")), "existing")
        conflict = self.operation("tag", commit=current)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("points to", conflict.stderr)
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), expected)

    def test_failed_channel_verification_preserves_tag_for_retry(self):
        self.assertEqual(self.assert_success(self.operation("tag")), "created")
        # Use a local private Composer registry fixture. Its first response is empty.
        package_directory = self.root / "registry"
        package_directory.mkdir()
        registry = [{"type": "composer", "url": package_directory.as_uri()}, {"packagist.org": False}]
        env = dict(os.environ, RELEASE_REPOSITORIES=json.dumps(registry))
        metadata = package_directory / "packages.json"
        metadata.write_text('{"packages": {}}')
        args = ("--package", "example/release-operations", "--channel", "private-git")
        failed = self.operation("verify", *args, env=env)
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.assert_success(self.operation("tag")), "existing")
        fixture = {
            "name": "example/release-operations", "version": "1.2.3", "type": "metapackage",
            "source": {"type": "git", "url": self.remote.as_uri(), "reference": self.commit},
        }
        metadata.write_text(json.dumps({"packages": {fixture["name"]: {"1.2.3": fixture}}}))
        self.assert_success(self.operation("verify", *args, env=env))
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), f"{self.commit}\trefs/tags/{TAG}")


if __name__ == "__main__":
    unittest.main()
