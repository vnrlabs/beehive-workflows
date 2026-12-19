"""Integration checks for the preflight with native Git and Composer."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PREFLIGHT = Path(__file__).resolve().parents[1] / "scripts" / "release-preflight.py"


class ReleasePreflightTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.repository = self.root / "package"
        self.repository.mkdir()
        self.remote = self.root / "destination.git"
        self.git("init", "-q", "--initial-branch=main")
        self.git("config", "user.name", "Preflight Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.manifest = {
            "name": "example/release-candidate",
            "description": "Standalone release preflight fixture.",
            "type": "library",
            "license": "MIT",
        }

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repository, text=True).strip()

    def commit(self):
        (self.repository / "composer.json").write_text(json.dumps(self.manifest))
        self.git("add", "composer.json")
        self.git("commit", "-qm", "Fixture")
        return self.git("rev-parse", "HEAD")

    def run_plan(self, commit, *options, version="1.2.3", env=None):
        return subprocess.run(
            [sys.executable, str(PREFLIGHT), "--repository", str(self.repository),
             "--package", self.manifest["name"], "--commit", commit,
             "--version", version, "--channel", "packagist", *options],
            env=env, capture_output=True, text=True,
        )

    def successful_plan(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_exact_commit_and_matching_annotated_remote_tag(self):
        commit = self.commit()
        self.manifest["require"] = {"example/local-only-unpublished": "^1"}
        self.commit()  # The working branch and candidate commit now differ.
        env = dict(os.environ, COMPOSER_AUTH="invalid JSON that must be ignored")
        plan = self.successful_plan(self.run_plan(commit, env=env))
        self.assertEqual(plan["commit"], commit)
        self.assertEqual(plan["tag"], "v1.2.3")
        self.assertEqual(plan["channel"], "packagist")
        self.assertEqual(plan["tag_status"], "missing")
        self.assertEqual(plan["runtime_dependency_order"], [])
        self.assertEqual(self.git("tag"), "")
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
        self.git("tag", "-a", "v1.2.3", "-m", "Fixture tag", commit)
        self.git("push", "-q", "origin", "refs/tags/v1.2.3")
        self.git("tag", "-d", "v1.2.3")
        retry = self.successful_plan(self.run_plan(commit))
        self.assertEqual(retry["tag_status"], "matching")
        conflict = self.run_plan(self.git("rev-parse", "HEAD"))
        self.assertIn("Destination tag v1.2.3 points to", conflict.stderr)
        self.assertNotEqual(conflict.returncode, 0)

    def test_public_dependency_resolves_from_packagist(self):
        self.manifest["require"] = {"psr/log": "^3"}
        plan = self.successful_plan(self.run_plan(self.commit()))
        self.assertEqual(plan["validation"], "intended-channel")
        self.assertEqual(plan["runtime_dependency_order"][0]["package"], "psr/log")
        self.assertTrue(plan["runtime_dependency_order"][0]["version"].lstrip("v").startswith("3."))

    def test_invalid_version_and_mutable_commit(self):
        commit = self.commit()
        for version in ("1.2", "v1.2.3", "1.2.3-01"):
            with self.subTest(version=version):
                self.assertIn("Use SemVer", self.run_plan(commit, version=version).stderr)
        self.assertIn("full 40-character", self.run_plan("HEAD").stderr)
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")

    def test_staging_uses_native_constraints_and_cannot_clear_public_release(self):
        dependency = "example/local-only-unpublished"
        leaf = "example/release-leaf"
        development = "example/release-dev"
        self.manifest["require"] = {dependency: "^1"}
        self.manifest["require-dev"] = {development: "^1"}
        registry = [
            {"type": "package", "package": [
                {"name": dependency, "version": "1.4.0", "type": "metapackage", "require": {leaf: "^1"}},
                {"name": dependency, "version": "2.0.0", "type": "metapackage", "require": {leaf: "^1"}},
                {"name": leaf, "version": "1.0.0", "type": "metapackage"},
                {"name": development, "version": "1.2.0", "type": "metapackage"},
            ]},
            {"packagist.org": False},
        ]
        self.manifest["repositories"] = registry
        commit = self.commit()
        registry_file = self.root / "repositories.json"
        registry_file.write_text(json.dumps(registry))
        options = ("--staging", "--repositories", str(registry_file))
        plan = self.successful_plan(self.run_plan(commit, *options, version="2.0.0-rc.1"))
        self.assertEqual(plan["validation"], "staging-only")
        self.assertEqual(plan["runtime_dependency_order"], [
            {"package": leaf, "version": "1.0.0"},
            {"package": dependency, "version": "1.4.0"},
        ])
        self.assertEqual(plan["development_versions"], {development: "1.2.0"})
        self.manifest["require"][dependency] = "^3"
        incompatible = self.run_plan(self.commit(), *options)
        self.assertNotEqual(incompatible.returncode, 0)
        self.assertIn(dependency, incompatible.stderr)
        public = self.run_plan(commit)
        self.assertNotEqual(public.returncode, 0)
        self.assertIn("could not be found", public.stderr)
        self.assertIn(dependency, public.stderr)
        self.assertIn("Public preflight uses Packagist only",
                      self.run_plan(commit, "--repositories", str(registry_file)).stderr)
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
        registry[0]["package"][2]["require"] = {dependency: "^1"}
        registry_file.write_text(json.dumps(registry))
        cycle = self.run_plan(commit, *options)
        self.assertNotEqual(cycle.returncode, 0)
        self.assertIn("dependency cycle", cycle.stderr)


if __name__ == "__main__":
    unittest.main()
