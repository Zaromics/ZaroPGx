#!/usr/bin/env python3
"""Cut a release: build every image once, run it, then publish those same images.

    scripts/release.py candidate             build the release's images here, unpublished
    scripts/release.py status                the candidate, here and on the registry
    scripts/release.py publish [--dry-run]   tag it, push the candidate's images, check them
    scripts/release.py production            write the production upgrade script

The images that go out are the images that were run. `candidate` builds all of them
from the commit checked out, tags them with the release's version, keeps them on this
machine and records each one's ID in .release/<version>.json. Run them: compose.yml at
that commit names those tags, so `docker compose up -d` uses them as they are. `publish`
then pushes those images and nothing else. It refuses if the commit has moved, or an
image's ID is not the one recorded (it was rebuilt or retagged since), and afterwards
checks that the registry serves each tag at the digest of the image that was pushed.

Before, each release was built by `docker buildx bake --push` from the tag, so what was
published was a fresh build no one had run.

`publish --registry localhost:5000` rehearses a publish against a registry of your own:
it pushes the same images under that host's name and makes the same checks, without a
git tag or GitHub. `--dry-run` runs the checks and prints what would change.

`production` fills in .release/production.sh.tmpl, a template kept out of the repository
because it names production's host, with the release's version, commit and registry
digests, and writes .release/upgrade-production-<version>.sh.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

REPO = Path(__file__).resolve().parents[1]
RECORDS = REPO / ".release"
TEMPLATE = RECORDS / "production.sh.tmpl"
sys.path.insert(0, str(REPO / "scripts"))
import verify_image_contents  # noqa: E402

RELEASE_CHECK = "release-check.yml"


class ReleaseError(Exception):
    """A check failed; the message says which, and nothing was changed."""


class Shell:
    """Every command the script runs. `read` never changes anything and always runs;
    `change` is what --dry-run prints instead of running."""

    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run

    def read(self, cmd: Sequence[str], cwd: Optional[Path] = None) -> str:
        done = subprocess.run(
            list(cmd), cwd=cwd or REPO, capture_output=True, text=True, check=False
        )
        if done.returncode != 0:
            raise ReleaseError(
                f"{shlex.join(cmd)}: {done.stderr.strip() or done.stdout}"
            )
        return done.stdout.strip()

    def probe(self, cmd: Sequence[str]) -> "tuple[int, str, str]":
        """Exit status, stdout and stderr, for a read whose failure has kinds."""
        done = subprocess.run(list(cmd), cwd=REPO, capture_output=True, text=True)
        return done.returncode, done.stdout.strip(), done.stderr.strip()

    def ok(self, cmd: Sequence[str], cwd: Optional[Path] = None) -> bool:
        done = subprocess.run(
            list(cmd), cwd=cwd or REPO, capture_output=True, check=False
        )
        return done.returncode == 0

    def change(
        self,
        cmd: Sequence[str],
        cwd: Optional[Path] = None,
        env: Optional[Dict[str, str]] = None,
        log: Optional[Path] = None,
        clear: Sequence[str] = (),
    ) -> None:
        """Run `cmd`, with `env` added to this environment and `clear` taken out."""
        shown = " ".join(f"{k}={v}" for k, v in (env or {}).items())
        line = f"{shown} {shlex.join(cmd)}".strip()
        if self.dry_run:
            print(f"  would run: {line}")
            return
        print(f"  {line}" + (f"  > {log}" if log else ""), flush=True)
        out = open(log, "w") if log else None
        try:
            done = subprocess.run(
                list(cmd),
                cwd=cwd or REPO,
                env={
                    **{k: v for k, v in os.environ.items() if k not in clear},
                    **(env or {}),
                },
                stdout=out,
                stderr=subprocess.STDOUT if out else None,
                check=False,
            )
        finally:
            if out:
                out.close()
        if done.returncode != 0:
            raise ReleaseError(
                f"{line} exited {done.returncode}" + (f"; see {log}" if log else "")
            )


# --------------------------------------------------------------------------
# What the release is
# --------------------------------------------------------------------------


def version() -> str:
    """pyproject.toml's version, which compose.yml's image tags have to name."""
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    found = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    if not found:
        raise ReleaseError("pyproject.toml names no version")
    return found.group(1)


def images(release: str) -> List[verify_image_contents.Service]:
    """Every image the release publishes: each compose.yml service built from here.
    compose.yml at this commit must name every one of them at this release's tag."""
    found = verify_image_contents.services()
    compose = (REPO / "compose.yml").read_text(encoding="utf-8")
    for service in found:
        ref = service.image(release)
        if f"image: {ref}" not in compose:
            raise ReleaseError(
                f"compose.yml does not name {ref}; the version bump missed it"
            )
    return found


def bake_targets(shell: Shell) -> List[str]:
    printed = json.loads(
        shell.read(["docker", "buildx", "bake", "-f", "docker-bake.hcl", "--print"])
    )
    return list(printed["group"]["default"]["targets"])


def bake_variables() -> List[str]:
    """What docker-bake.hcl reads from the environment. A release builds with its
    defaults, which name what compose.yml runs (tests/test_downloader_reference_integrity
    holds them equal), never with whatever this shell exports: PHARMCAT_VERSION=3.4.0
    left there by a sourced .env would build 3.4.0 into the release's PharmCAT image."""
    text = (REPO / "docker-bake.hcl").read_text(encoding="utf-8")
    return re.findall(r'^variable "(\w+)"', text, re.M)


def record_path(release: str) -> Path:
    return RECORDS / f"{release}.json"


def load_record(release: str) -> dict:
    path = record_path(release)
    if not path.exists():
        raise ReleaseError(
            f"no candidate for {release}: run `scripts/release.py candidate`"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def save_record(release: str, record: dict) -> None:
    RECORDS.mkdir(exist_ok=True)
    record_path(release).write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8"
    )


def head(shell: Shell) -> str:
    return shell.read(["git", "rev-parse", "HEAD"])


def require_clean(shell: Shell) -> None:
    dirty = shell.read(["git", "status", "--porcelain", "--untracked-files=no"])
    if dirty:
        raise ReleaseError(
            "the checkout has uncommitted changes; a release is built from a commit"
        )


def require_on_main(shell: Shell, commit: str, remote: str = "origin") -> None:
    """By ancestry, not by any pull request's state."""
    shell.read(["git", "fetch", "--quiet", remote, "main"])
    if not shell.ok(["git", "merge-base", "--is-ancestor", commit, f"{remote}/main"]):
        raise ReleaseError(f"{commit[:12]} is not on {remote}/main")


def local_id(shell: Shell, ref: str) -> Optional[str]:
    if not shell.ok(["docker", "image", "inspect", ref]):
        return None
    return shell.read(["docker", "image", "inspect", "--format", "{{.Id}}", ref])


def local_digests(shell: Shell, ref: str) -> List[str]:
    """The image's ID and the registry digests docker knows it by: a containerd image
    store's ID is the digest, the classic store's is not."""
    shown = shell.read(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            "{{.Id}}{{range .RepoDigests}} {{.}}{{end}}",
            ref,
        ]
    )
    return [part.split("@")[-1] for part in shown.split()]


def registry_digest(shell: Shell, ref: str) -> Optional[str]:
    """The digest the registry serves `ref` at, or None when it has no such tag. Not
    being able to ask (network, auth, a rate limit) is an error, not None: the checks
    that read this would otherwise take it for "not published"."""
    code, out, err = shell.probe(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            ref,
            "--format",
            "{{json .Manifest}}",
        ]
    )
    if code == 0:
        return json.loads(out)["digest"]
    if err.rstrip().endswith("not found"):
        return None
    raise ReleaseError(f"could not ask the registry about {ref}: {err or out}")


def previous_tag(shell: Shell, commit: str) -> Optional[str]:
    try:
        return shell.read(
            ["git", "describe", "--tags", "--abbrev=0", "--match", "v*", f"{commit}^"]
        )
    except ReleaseError:
        return None


# --------------------------------------------------------------------------
# candidate
# --------------------------------------------------------------------------


def require_unreleased(shell: Shell, release: str, commit: str) -> None:
    """A version is built once. On main before the bump, pyproject still names the last
    release, and building it would retag the running install's images with unreleased
    code. Released means published: the record says so, or the registry has its images.
    A tag alone is not, since publish pushes it before the images, and a tag whose
    release check failed is moved by hand, not lived with."""
    tag = f"v{release}"
    path = record_path(release)
    if path.exists() and "published" in json.loads(path.read_text("utf-8")):
        raise ReleaseError(f"{release} is already released; bump the version first")
    if registry_digest(shell, f"{verify_image_contents.REGISTRY_PREFIX}app:{release}"):
        raise ReleaseError(
            f"{release} is already on the registry; bump the version first"
        )
    tagged = None
    if shell.ok(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"]):
        tagged = shell.read(["git", "rev-parse", f"{tag}^{{commit}}"])
    else:
        listed = shell.read(["git", "ls-remote", "origin", f"refs/tags/{tag}^{{}}"])
        tagged = listed.split()[0] if listed else None
    if tagged and tagged != commit:
        raise ReleaseError(
            f"{tag} is on {tagged[:12]}, not this commit, and {release} was never "
            f"published. If its release check failed, delete the tag (git tag -d {tag}; "
            f"git push --delete origin {tag}) and build again; otherwise bump the version"
        )


def version_check() -> List[str]:
    """The check the Release check runs on the tag: every version declaration agrees.
    Run before the build, so a bump that missed a file stops here rather than after
    the tag is pushed."""
    test = [
        "-q",
        "-p",
        "no:cacheprovider",
        "--noconftest",
        "tests/test_version_declarations_agree.py",
    ]
    if importlib.util.find_spec("pytest"):
        return [sys.executable, "-m", "pytest", *test]
    for runner in (
        ["uv", "tool", "run", "--from", "pytest==9.1.1", "pytest"],
        ["pipx", "run", "--spec", "pytest==9.1.1", "pytest"],
    ):
        if shutil.which(runner[0]):
            return [*runner, *test]
    raise ReleaseError("the version check needs pytest, uv or pipx")


def candidate(shell: Shell, allow_unmerged: bool = False) -> dict:
    release = version()
    services = images(release)
    require_clean(shell)
    commit = head(shell)
    require_unreleased(shell, release, commit)
    shell.read(version_check())
    if not allow_unmerged:
        require_on_main(shell, commit)
    targets = bake_targets(shell)
    by_hand = [s for s in services if s.name not in targets]

    # A tree of its own, at the commit: the checkout can move while this builds, and an
    # image is only as current as the tree it was built in.
    tree = (
        Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        / "zaropgx-release"
        / release
    )
    if tree.exists():
        shell.change(["git", "worktree", "remove", "--force", str(tree)])
    shell.change(["git", "worktree", "add", "--detach", str(tree), commit])
    logs = RECORDS / f"{release}-logs"
    if not shell.dry_run:
        logs.mkdir(parents=True, exist_ok=True)
    # ZAROPGX_COMMIT stamps the app image; without it the app reports "unknown" and
    # cannot say whether the code it serves is the code it was built with.
    env = {"ZAROPGX_TAG": release, "ZAROPGX_COMMIT": commit}
    clear = bake_variables()
    since = previous_tag(shell, commit)
    try:
        print(f"Building {release} from {commit[:12]} in {tree}")
        # bake's GitHub Actions cache exists only in Actions.
        shell.change(
            [
                "nice",
                "-n",
                "19",
                "docker",
                "buildx",
                "bake",
                "-f",
                "docker-bake.hcl",
                "--set",
                "*.cache-from=",
                "--set",
                "*.cache-to=",
                "--load",
            ],
            cwd=tree,
            env=env,
            clear=clear,
            log=logs / "bake.log",
        )
        for service in by_hand:
            # mtdna is not a bake target: its base image would exhaust an Actions
            # runner's disk (docker-bake.hcl says so at the top). linux/amd64 as the
            # bake targets are, because every install pulls it as that.
            shell.change(
                [
                    "nice",
                    "-n",
                    "19",
                    "docker",
                    "build",
                    # Into the image store, as the bake's --load: a docker-container
                    # builder otherwise leaves it in the build cache, and the record
                    # would take whatever image already had the tag.
                    "--load",
                    "--platform",
                    "linux/amd64",
                    "-f",
                    service.dockerfile,
                    "-t",
                    service.image(release),
                    service.context,
                ],
                cwd=tree,
                env=env,
                clear=clear,
                log=logs / f"{service.name}.log",
            )
        # Each image carries the files this release changed, as they are at the
        # commit. Run from the tree that was built, whose Dockerfiles and compose.yml
        # say what each image copies: the checkout may have moved since.
        if since:
            shell.change(
                [
                    sys.executable,
                    str(tree / "scripts" / "verify_image_contents.py"),
                    "--tag",
                    release,
                    "--since",
                    since,
                    "--until",
                    commit,
                    "--rev",
                    commit,
                ],
                cwd=tree,
                log=logs / "verify-image-contents.log",
            )
    finally:
        shell.change(["git", "worktree", "remove", "--force", str(tree)])

    record = {
        "version": release,
        "commit": commit,
        "built": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "images": {},
    }
    if shell.dry_run:
        return record
    for service in services:
        ref = service.image(release)
        found = local_id(shell, ref)
        if not found:
            raise ReleaseError(f"{ref} was not built")
        record["images"][service.name] = {"ref": ref, "id": found}

    save_record(release, record)
    print(f"\nCandidate {release} recorded in {record_path(release)}.")
    print(f"Run it: check out {commit[:12]}, then `docker compose up -d`.")
    return record


# --------------------------------------------------------------------------
# publish
# --------------------------------------------------------------------------


def require_unchanged(shell: Shell, record: dict) -> None:
    if head(shell) != record["commit"]:
        raise ReleaseError(
            f"HEAD is not the candidate's commit {record['commit'][:12]}; check it out"
        )
    for name, image in record["images"].items():
        now = local_id(shell, image["ref"])
        if now != image["id"]:
            raise ReleaseError(
                f"{image['ref']} is {now or 'gone'}, not the candidate's {image['id']}: "
                "it was rebuilt or retagged since, so it is not what was run"
            )


def tag_and_check(shell: Shell, record: dict, wait: int) -> None:
    tag = f"v{record['version']}"
    commit = record["commit"]
    if shell.ok(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"]):
        tagged = shell.read(["git", "rev-parse", f"{tag}^{{commit}}"])
        if tagged != commit:
            raise ReleaseError(
                f"{tag} is on {tagged[:12]}, not the candidate's {commit[:12]}"
            )
        if shell.read(["git", "cat-file", "-t", f"refs/tags/{tag}"]) != "tag":
            raise ReleaseError(
                f"{tag} here is a lightweight tag; delete it (git tag -d {tag}) and "
                "publish makes an annotated one"
            )
    else:
        shell.change(
            ["git", "tag", "-a", tag, "-m", f"ZaroPGx {record['version']}", commit]
        )
    # The remote tag, peeled to its commit: one pushed earlier from another commit
    # would have the check below pass for that commit, and the images go out under it.
    listed = shell.read(
        ["git", "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"]
    )
    refs = dict(reversed(line.split()) for line in listed.splitlines())
    if f"refs/tags/{tag}^{{}}" in refs:
        if refs[f"refs/tags/{tag}^{{}}"] != commit:
            raise ReleaseError(
                f"origin's {tag} is on {refs[f'refs/tags/{tag}^{{}}'][:12]}, not the "
                f"candidate's {commit[:12]}"
            )
    elif refs:
        raise ReleaseError(
            f"origin's {tag} is a lightweight tag; releases use git tag -a"
        )
    else:
        shell.change(["git", "push", "origin", tag])
    if shell.dry_run:
        print(f"  would wait for {RELEASE_CHECK} on {tag}")
        return
    # The tag check: annotated, on main, and naming the version every declaration gives.
    deadline = time.monotonic() + wait
    while True:
        runs = json.loads(
            shell.read(
                [
                    "gh",
                    "run",
                    "list",
                    "--workflow",
                    RELEASE_CHECK,
                    "--branch",
                    tag,
                    "--commit",
                    commit,
                    "--json",
                    "status,conclusion,url,headSha",
                    "--limit",
                    "1",
                ]
            )
        )
        # --commit filters by it; the check here too, in case a gh ignores the flag.
        runs = [run for run in runs if run.get("headSha") == commit]
        if runs and runs[0]["status"] == "completed":
            if runs[0]["conclusion"] != "success":
                raise ReleaseError(f"the release check failed: {runs[0]['url']}")
            print(f"  release check passed: {runs[0]['url']}")
            return
        if time.monotonic() > deadline:
            raise ReleaseError(f"the release check on {tag} did not finish in {wait} s")
        time.sleep(15)


def publish(shell: Shell, registry: Optional[str] = None, wait: int = 900) -> dict:
    release = version()
    record = load_record(release)
    require_unchanged(shell, record)
    # A tag the registry already serves at another image is a release out there:
    # pushing over it would change what installs already pulled.
    for image in record["images"].values():
        ref = image["ref"] if registry is None else f"{registry}/{image['ref']}"
        served = registry_digest(shell, ref)
        if served and served not in local_digests(shell, image["ref"]):
            raise ReleaseError(
                f"the registry already serves {ref} at {served}, another image; "
                "a published release is not pushed over"
            )
    if registry is None:
        require_on_main(shell, record["commit"])
        tag_and_check(shell, record, wait)

    digests: Dict[str, str] = {}
    for name, image in record["images"].items():
        ref = image["ref"] if registry is None else f"{registry}/{image['ref']}"
        if registry is not None:
            shell.change(["docker", "tag", image["ref"], ref])
        shell.change(["docker", "push", ref])
        if shell.dry_run:
            continue
        served = registry_digest(shell, ref)
        if served is None or served not in local_digests(shell, ref):
            raise ReleaseError(
                f"the registry serves {ref} at {served}, which is not the image pushed"
            )
        digests[name] = served
        print(f"  {ref}  {served}")
    if shell.dry_run:
        return record
    key = "published" if registry is None else f"rehearsed:{registry}"
    record[key] = {
        "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "digests": digests,
    }
    save_record(release, record)
    if registry is None:
        print(
            f"\nPublished {release}. Next: the GitHub release (gh release create v{release}),"
        )
        print("then `scripts/release.py production`.")
    else:
        print(f"\nRehearsed against {registry}: every image is served as pushed.")
    return record


# --------------------------------------------------------------------------
# status and production
# --------------------------------------------------------------------------


def status(shell: Shell) -> int:
    release = version()
    try:
        record = load_record(release)
    except ReleaseError as e:
        print(e)
        return 1
    print(f"{release}: candidate from {record['commit'][:12]}, built {record['built']}")
    if head(shell) != record["commit"]:
        print(f"  HEAD has moved from it to {head(shell)[:12]}")
    for name, image in record["images"].items():
        now = local_id(shell, image["ref"])
        here = "here" if now == image["id"] else f"here as {now or 'nothing'} (REBUILT)"
        served = registry_digest(shell, image["ref"])
        if served is None:
            there = "unpublished"
        elif served == image["id"] or (
            now and served in local_digests(shell, image["ref"])
        ):
            there = "published"
        else:
            there = f"registry has {served}"
        print(f"  {name:<18} {image['id'][:19]}  {here}, {there}")
    return 0


def production(shell: Shell) -> Path:
    release = version()
    record = load_record(release)
    if "published" not in record:
        raise ReleaseError(f"{release} is not published yet")
    if not TEMPLATE.exists():
        raise ReleaseError(f"no {TEMPLATE}: the production template is kept there")
    want = " ".join(
        f"[{name}]={digest.split(':')[-1][:12]}"
        for name, digest in sorted(record["published"]["digests"].items())
    )
    text = TEMPLATE.read_text(encoding="utf-8")
    for key, value in (
        ("__VERSION__", release),
        ("__PREVIOUS__", (previous_tag(shell, record["commit"]) or "v?").lstrip("v")),
        ("__COMMIT__", record["commit"][:12]),
        ("__DIGESTS__", f"declare -A want=({want})"),
    ):
        text = text.replace(key, value)
    out = RECORDS / f"upgrade-production-{release}.sh"
    out.write_text(text, encoding="utf-8")
    out.chmod(0o700)
    print(out)
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    c = sub.add_parser("candidate", help="build every image from HEAD, here")
    c.add_argument(
        "--allow-unmerged",
        action="store_true",
        help="build a commit that is not on origin/main (a rehearsal)",
    )
    c.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("publish", help="tag, push the candidate's images, check them")
    p.add_argument("--registry", help="push to this registry host instead, to rehearse")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--wait", type=int, default=900, help="seconds to wait for the tag check"
    )
    sub.add_parser("status", help="the candidate, here and on the registry")
    sub.add_parser("production", help="write the production upgrade script")
    args = ap.parse_args(argv)
    shell = Shell(dry_run=getattr(args, "dry_run", False))
    try:
        if args.command == "candidate":
            candidate(shell, allow_unmerged=args.allow_unmerged)
        elif args.command == "publish":
            publish(shell, registry=args.registry, wait=args.wait)
        elif args.command == "status":
            return status(shell)
        else:
            production(shell)
    except ReleaseError as e:
        print(f"release: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
