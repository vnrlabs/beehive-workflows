#!/usr/bin/env python3
"""Plan one immutable package release using Git and Composer."""
import argparse
from graphlib import CycleError, TopologicalSorter
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit


SEMVER = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


class PreflightError(Exception):
    pass


def command(args, directory, step, env=None):
    result = subprocess.run(args, cwd=directory, env=env, capture_output=True)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise PreflightError(f"{step} failed:\n{detail}")
    return result.stdout


def release_tag(version):
    match = SEMVER.fullmatch(version)
    if not match or (match[1] and any(
        part.isdigit() and len(part) > 1 and part.startswith("0")
        for part in match[1].split(".")
    )):
        raise PreflightError("Use SemVer without the v prefix, for example 1.2.3 or 1.2.3-rc.1.")
    return f"v{version}"


def inspect_tags(repository, remote, tag, commit):
    destinations = command(
        ["git", "remote", "get-url", "--push", "--all", remote],
        repository, "Read the release destination",
    ).decode().splitlines()
    if len(destinations) != 1:
        raise PreflightError("The release remote must have exactly one push destination.")
    destination = destinations[0]
    parsed = urlsplit(destination) if "://" in destination else None
    if parsed and (parsed.password is not None or parsed.query or parsed.fragment
                   or (parsed.scheme in ("http", "https") and parsed.username is not None)):
        raise PreflightError("Use a Git credential helper or SSH instead of credentials in the remote URL.")
    ref = f"refs/tags/{tag}"
    local = command(
        ["git", "for-each-ref", "--format=%(refname)", ref], repository, "Inspect local tags",
    ).decode().splitlines()
    if ref in local:
        target = command(["git", "rev-parse", f"{ref}^{{commit}}"], repository, "Peel the local tag")
        if target.decode().strip() != commit:
            raise PreflightError(f"Local tag {tag} points to a different commit.")
    remote_refs = dict(
        (name, target)
        for target, name in (
            row.split() for row in command(
                ["git", "ls-remote", "--tags", "--", destination, ref, f"{ref}^{{}}"],
                repository, "Inspect destination tags",
            ).decode().splitlines()
        )
    )
    target = remote_refs.get(f"{ref}^{{}}", remote_refs.get(ref))
    if target and target != commit:
        raise PreflightError(f"Destination tag {tag} points to {target}, expected {commit}.")
    return destination, "matching" if target else "missing"


def resolve(directory, composer_home, auth, step, root_version=None):
    composer_home.mkdir(exist_ok=True)
    env = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSER")}
    env["COMPOSER_HOME"] = str(composer_home)
    if root_version:
        env["COMPOSER_ROOT_VERSION"] = root_version
    if auth:
        env["COMPOSER_AUTH"] = auth
    command(
        ["composer", "update", "--no-install", "--no-audit", "--no-interaction", "--no-progress",
         "--no-plugins", "--no-scripts"],
        directory, step, env,
    )
    return json.loads((directory / "composer.lock").read_text())


def reachable(graph, start):
    seen = {start}
    pending = [start]
    while pending:
        for node in graph[pending.pop()] - seen:
            seen.add(node)
            pending.append(node)
    return seen


def dependency_order(packages, *, allow_external_cycles, candidate):
    # Composer selects versions. Sort only to report dependencies before their consumers.
    versions = {package["name"]: package["version"] for package in packages}
    graph = {
        package["name"]: versions.keys() & package.get("require", {}).keys()
        for package in sorted(packages, key=lambda package: package["name"])
    }
    cycles = []
    while True:
        try:
            names = list(TopologicalSorter({name: sorted(deps) for name, deps in graph.items()}).static_order())
            return [{"package": name, "version": versions[name]} for name in names], cycles
        except CycleError as error:
            seed = error.args[1][0]
            # Inspect the whole strongly connected group, even if the first cycle
            # returned by graphlib happens to omit a Beehive package in the group.
            reverse = {name: set() for name in graph}
            for name, deps in graph.items():
                for dep in deps:
                    reverse[dep].add(name)
            group = reachable(graph, seed) & reachable(reverse, seed)
            if not allow_external_cycles or any(name == candidate or name.startswith("vnrlabs/") for name in group):
                raise PreflightError(f"Composer resolved a dependency cycle involving {', '.join(sorted(group))}.") from error

            cycles.append(sorted(group))
            predecessors = set().union(*(graph[name] for name in group)) - group
            for name, deps in graph.items():
                if name in group:
                    graph[name] = predecessors.copy()
                elif deps & group:
                    deps.update(group)


def plan(args):
    repository = args.repository.resolve()
    tag = release_tag(args.version)
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise PreflightError("Provide the full 40-character lowercase Git commit SHA.")
    commit = command(
        ["git", "rev-parse", "--verify", f"{args.commit}^{{commit}}"], repository, "Verify candidate commit",
    ).decode().strip()
    if commit != args.commit:
        raise PreflightError("The selected object must be the release commit itself.")
    destination, tag_status = inspect_tags(repository, args.remote, tag, commit)

    isolated_public = args.channel == "packagist" and not args.staging
    if isolated_public and args.repositories:
        raise PreflightError("Public preflight uses Packagist only. Use --staging for custom repositories.")
    repositories = json.loads(args.repositories.read_text()) if args.repositories else []
    if not isinstance(repositories, list) or not all(isinstance(repo, dict) for repo in repositories):
        raise PreflightError("Provide custom repositories as a JSON array of Composer repository objects.")
    auth = None if isolated_public else os.environ.get("COMPOSER_AUTH")

    with tempfile.TemporaryDirectory(prefix="beehive-release-") as temp:
        scratch = Path(temp)
        composer_home = scratch / "composer-home"
        source = scratch / "candidate"
        source.mkdir()
        archive = command(["git", "archive", commit], repository, "Read immutable package source")
        with tarfile.open(fileobj=io.BytesIO(archive)) as package_archive:
            package_archive.extractall(source, filter="data")
        manifest_path = source / "composer.json"
        if not manifest_path.is_file():
            raise PreflightError("The selected standalone commit must have composer.json at its root.")
        manifest = json.loads(manifest_path.read_text())
        if not isinstance(manifest, dict) or manifest.get("name") != args.package or "version" in manifest:
            raise PreflightError("Composer name must match --package, and the manifest must omit version.")
        requirements = manifest.get("require", {})
        dev_requirements = manifest.get("require-dev", {})

        consumer = scratch / "consumer"
        consumer.mkdir()
        candidate = {
            "type": "path", "url": str(source),
            "options": {"symlink": False, "versions": {args.package: args.version}},
        }
        (consumer / "composer.json").write_text(json.dumps({
            "name": "beehive/release-preflight",
            "require": {args.package: args.version},
            "repositories": [candidate, *repositories],
        }))
        runtime = resolve(consumer, composer_home, auth, "Resolve runtime dependencies")
        ordered, runtime_cycles = dependency_order(
            runtime["packages"], allow_external_cycles=isolated_public, candidate=args.package,
        )

        # Resolve the development root independently with its declared constraints.
        manifest["repositories"] = repositories
        manifest_path.write_text(json.dumps(manifest))
        development = resolve(
            source, composer_home, auth, "Resolve development dependencies", args.version,
        )
        _, development_cycles = dependency_order(
            development["packages"] + development["packages-dev"],
            allow_external_cycles=isolated_public, candidate=args.package,
        )

    return {
        "package": args.package, "commit": commit, "version": args.version, "tag": tag,
        "destination": destination, "channel": args.channel, "tag_status": tag_status,
        "planned_tag_action": "reuse existing tag" if tag_status == "matching" else "create tag after approval",
        "validation": "staging-only" if args.staging else "intended-channel",
        "required_evidence": ["shared CI and integrity checks", "release approval", "post-tag channel verification"],
        "runtime_constraints": requirements, "development_constraints": dev_requirements,
        "runtime_dependency_order": [entry for entry in ordered if entry["package"] != args.package],
        "external_dependency_cycles": {"runtime": runtime_cycles, "development": development_cycles},
        "development_versions": {
            package["name"]: package["version"] for package in development["packages-dev"]
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--remote", default="origin")
    parser.add_argument("--package", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--channel", required=True, choices=("packagist", "private-git"))
    parser.add_argument("--staging", action="store_true")
    parser.add_argument("--repositories", type=Path, help="JSON array of trusted Composer repository objects")
    args = parser.parse_args()
    try:
        print(json.dumps(plan(args), indent=2))
    except (PreflightError, OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"Release preflight: {error}\n")


if __name__ == "__main__":
    main()
