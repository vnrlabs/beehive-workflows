#!/usr/bin/env python3
"""Trusted release operations used by the reusable GitHub Actions workflow."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def git(*args):
    return subprocess.run(["git", *args], text=True, capture_output=True, check=True).stdout


def notes(commit, tag):
    changelog = git("show", f"{commit}:CHANGELOG.md")
    version = re.escape(tag.removeprefix("v"))
    headings = list(re.finditer(r"^##[ \t]+(.+)$", changelog, re.MULTILINE))
    for index, heading in enumerate(headings):
        if re.match(rf"\[?v?{version}(?:\]|\s|$)", heading[1]):
            end = headings[index + 1].start() if index + 1 < len(headings) else len(changelog)
            entry = changelog[heading.end():end].strip()
            if entry:
                return entry
    raise ValueError(f"CHANGELOG.md needs a nonempty section for {tag}.")


def remote_target(ref):
    rows = git("ls-remote", "--tags", "origin", ref, f"{ref}^{{}}").splitlines()
    refs = dict(reversed(row.split()) for row in rows)
    return refs.get(f"{ref}^{{}}", refs.get(ref))


def tag_once(commit, tag):
    ref = f"refs/tags/{tag}"
    git("check-ref-format", ref)
    target = remote_target(ref)
    if target == commit:
        return "existing"
    if target:
        raise ValueError(f"Remote tag {tag} points to {target}, expected {commit}.")
    push = subprocess.run(["git", "push", "origin", f"{commit}:{ref}"], text=True, capture_output=True)
    target = remote_target(ref)
    if target == commit:
        return "created" if push.returncode == 0 else "existing"
    if target:
        raise ValueError(f"Remote tag {tag} was created for a different commit: {target}.")
    raise ValueError(f"Tag push failed: {push.stderr.strip()}")


def verify_channel(commit, tag, package, channel):
    version = tag.removeprefix("v")
    auth = os.environ.get("COMPOSER_AUTH") if channel == "private-git" else None
    repositories = json.loads(os.environ.get("RELEASE_REPOSITORIES", "[]")) if channel == "private-git" else []
    manifest = {"name": "beehive/release-verification", "require": {package: version}}
    if repositories:
        manifest["repositories"] = repositories
    with tempfile.TemporaryDirectory(prefix="beehive-release-verification-") as temp:
        root = Path(temp)
        (root / "composer.json").write_text(json.dumps(manifest))
        env = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSER")}
        env["COMPOSER_HOME"] = str(root / "composer-home")
        if auth:
            env["COMPOSER_AUTH"] = auth
        subprocess.run(
            ["composer", "install", "--no-dev", "--no-interaction", "--no-progress",
             "--no-plugins", "--no-scripts", "--prefer-dist"],
            cwd=root, env=env, check=True,
        )
        lock = json.loads((root / "composer.lock").read_text())
        candidate = next((entry for entry in lock["packages"] if entry["name"] == package), {})
        references = {candidate.get(key, {}).get("reference") for key in ("source", "dist")}
        if commit not in references:
            raise ValueError(f"{package} {version} did not resolve to the expected commit {commit}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("notes", "tag", "verify"))
    parser.add_argument("--commit", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--package")
    parser.add_argument("--channel", choices=("packagist", "private-git"))
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit) or not re.fullmatch(r"v[0-9][0-9A-Za-z.+-]*", args.tag):
        parser.error("Use the full commit and tag from the successful release preflight.")
    try:
        if args.operation == "notes":
            print(notes(args.commit, args.tag))
        elif args.operation == "tag":
            print(tag_once(args.commit, args.tag))
        else:
            if not args.package or not args.channel:
                parser.error("Channel verification requires --package and --channel.")
            verify_channel(args.commit, args.tag, args.package, args.channel)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"Release {args.operation} failed: {error.stderr or error}\n")
    except (ValueError, OSError) as error:
        parser.exit(1, f"Release {args.operation} failed: {error}\n")


if __name__ == "__main__":
    main()
