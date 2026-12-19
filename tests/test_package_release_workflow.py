"""Exercise the actual release workflow's shell steps against disposable fixtures."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PackageReleaseWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = json.loads(Path(os.environ["RELEASE_WORKFLOW_JSON"]).read_text())["jobs"]

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.candidate = self.root / "candidate"
        self.candidate.mkdir()
        self.destination = self.root / "origin.git"
        self.git("init", "-q", "--initial-branch=main")
        self.git("init", "-q", "--bare", str(self.destination))
        self.git("config", "user.name", "Release fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("remote", "add", "origin", str(self.destination))
        (self.candidate / "composer.json").write_text(
            '{"name":"example/release-fixture","description":"Dry-run fixture","license":"MIT"}'
        )
        (self.candidate / "CHANGELOG.md").write_text("## 1.2.3\n\nFixture release notes.\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Disposable candidate")
        self.commit = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", self.commit)
        for destination, script in (
            ("release-preflight", Path(os.environ["REVIEWED_PREFLIGHT_SCRIPT"])),
            ("release-tools", ROOT / "scripts/release-operations.py"),
        ):
            directory = self.root / destination / "scripts"
            directory.mkdir(parents=True)
            shutil.copyfile(script, directory / script.name)
        self.env = dict(
            os.environ, DEFAULT_BRANCH="main", SOURCE_COMMIT=self.commit, PACKAGE="example/release-fixture",
            VERSION="1.2.3", CHANNEL="packagist", RELEASE_REPOSITORIES="[]",
            RUNNER_TEMP=str(self.root), GITHUB_OUTPUT=str(self.root / "outputs"),
            GITHUB_STEP_SUMMARY=str(self.root / "summary"),
        )

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.candidate, text=True).strip()

    def step(self, job, name, **env):
        script = next(step["run"] for step in self.jobs[job]["steps"] if step.get("name") == name)
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", script], cwd=self.root,
            env=self.env | env, text=True, capture_output=True,
        )

    def test_dry_run_retains_the_reviewed_plan_and_notes_without_a_tag(self):
        result = self.step("preflight", "Validate the candidate and retain the plan")
        self.assertEqual(result.returncode, 0, result.stderr)
        direct = subprocess.check_output(
            [sys.executable, os.environ["REVIEWED_PREFLIGHT_SCRIPT"], "--repository", str(self.candidate),
             "--package", self.env["PACKAGE"], "--commit", self.commit,
             "--version", "1.2.3", "--channel", "packagist"],
            cwd=self.root, env=self.env, text=True,
        )
        actual = json.loads((self.root / "release-plan.json").read_text())
        self.assertEqual(actual, json.loads(direct))
        self.assertEqual((self.root / "release-notes.md").read_text().strip(), "Fixture release notes.")
        self.assertEqual((self.root / "outputs").read_text(), "tag=v1.2.3\n")
        self.assertIn(self.commit, (self.root / "summary").read_text())
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_invalid_preflight_produces_no_usable_tag_output(self):
        result = self.step("preflight", "Validate the candidate and retain the plan", VERSION="bad")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Use SemVer", result.stderr)
        self.assertFalse((self.root / "outputs").exists())
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")

    def test_staging_only_plan_produces_no_usable_tag_output(self):
        planner = self.root / "release-preflight/scripts/release-preflight.py"
        planner.write_text(f"print({json.dumps({'validation': 'staging-only', 'tag': 'v1.2.3'})!r})\n")
        result = self.step("preflight", "Validate the candidate and retain the plan")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "outputs").exists())
        self.assertEqual(self.git("ls-remote", "--tags", "origin"), "")

    def test_dispatch_and_independent_review_guards(self):
        bin_directory = self.root / "bin"
        bin_directory.mkdir()
        gh = bin_directory / "gh"
        gh.write_text(
            '#!/bin/sh\nif [ "$3" = --jq ]; then printf "%s\\n" "$API_RESPONSE" | jq -r "$4";'
            ' else printf "%s\\n" "$API_RESPONSE"; fi\n'
        )
        gh.chmod(0o755)
        self.env.update(
            PATH=f"{bin_directory}:{os.environ['PATH']}", EVENT="workflow_dispatch",
            GITHUB_REF="refs/heads/main", DESTINATION="example/fixture",
            GITHUB_REPOSITORY="example/fixture", API_RESPONSE='{"visibility":"public"}',
        )
        entry = "Require a manual dispatch from the approved destination"
        self.assertEqual(self.step("preflight", entry).returncode, 0)
        for invalid in (
            {"EVENT": "push"}, {"DESTINATION": "example/other"},
            {"API_RESPONSE": '{"visibility":"private"}'},
            {"RELEASE_REPOSITORIES": '[{"type":"path","url":"/tmp/example"}]'},
        ):
            self.assertNotEqual(self.step("preflight", entry, **invalid).returncode, 0)
        user = {"type": "User", "reviewer": {"login": "fixture-maintainer"}}
        reviewer = {"type": "required_reviewers", "prevent_self_review": True, "reviewers": [user]}
        solo = reviewer | {"prevent_self_review": False}
        for mode, rules, actor, accepted in (
            ("false", [reviewer], "fixture-maintainer", True),
            ("false", [solo], "fixture-maintainer", False),
            ("true", [solo], "fixture-maintainer", True),
            ("true", [solo], "another-user", False),
            ("true", [reviewer], "fixture-maintainer", False),
            ("true", [solo | {"reviewers": [user, user]}], "fixture-maintainer", False),
            ("true", [], "fixture-maintainer", False),
        ):
            response = json.dumps({"protection_rules": rules})
            result = self.step("publish", "Verify configured release review",
                               API_RESPONSE=response, SOLO_MAINTAINER=mode, GITHUB_ACTOR=actor)
            self.assertEqual(result.returncode == 0, accepted)

    def test_tag_writes_require_all_successful_read_only_jobs_and_approval(self):
        publish = self.jobs["publish"]
        self.assertEqual(publish["if"], "inputs.publish")
        self.assertCountEqual(publish["needs"], ["preflight", "ci", "integrity"])
        self.assertEqual(publish["environment"], "package-release")
        self.assertEqual(publish["permissions"], {"contents": "write"})
        for name, job in self.jobs.items():
            if name != "publish":
                self.assertEqual(job["permissions"], {"contents": "read"})
        self.assertCountEqual(self.jobs["verify"]["needs"], ["preflight", "publish"])
        for name in ("ci", "integrity"):
            self.assertEqual(self.jobs[name]["with"]["checkout-ref"], "${{ inputs.commit }}")


if __name__ == "__main__":
    unittest.main()
