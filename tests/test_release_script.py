"""scripts/release.py publishes the images that were run, and nothing else.

Driven through a fake shell that keeps the state the real commands would change: the
commit checked out, the local images and their IDs, the registry, the git tags. No test
here builds, pushes or tags anything.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
COMMIT = "c0ffee" + "0" * 34


def _load():
    spec = importlib.util.spec_from_file_location(
        "release", REPO / "scripts" / "release.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["release"] = module
    spec.loader.exec_module(module)
    return module


release = _load()
VERSION = release.version()
SERVICES = [s.name for s in release.images(VERSION)]
BAKED = [s for s in SERVICES if s != "mtdna"]


class FakeShell(release.Shell):
    def __init__(self, dry_run=False):
        super().__init__(dry_run=dry_run)
        self.head = COMMIT
        self.dirty = ""
        self.ids = {}
        self.repodigests = {}
        self.registry = {}
        self.tags = {}
        self.remote_tags = {}
        self.lightweight = set()
        self.older_runs = []
        self.registry_down = False
        self.versions_disagree = False
        self.check = "success"
        self.ran = []
        self.cleared = []
        self.would = []
        self.push_changes_digest = False

    def read(self, cmd, cwd=None):
        cmd = list(cmd)
        if cmd == ["git", "rev-parse", "HEAD"]:
            return self.head
        if cmd[:2] == ["git", "status"]:
            return self.dirty
        if cmd[:2] in (["git", "fetch"], ["git", "describe"]):
            return "v0.0.1" if cmd[1] == "describe" else ""
        if cmd[:3] == ["docker", "buildx", "bake"]:
            return json.dumps({"group": {"default": {"targets": BAKED}}})
        if cmd[:3] == ["docker", "image", "inspect"]:
            ref = cmd[-1]
            if cmd[4] == "{{.Id}}":
                return self.ids[ref]
            return " ".join([self.ids[ref], *self.repodigests.get(ref, [])])
        if cmd[:4] == ["docker", "buildx", "imagetools", "inspect"]:
            return json.dumps({"digest": self.registry[cmd[4]]})
        if cmd[:2] == ["git", "rev-parse"]:
            return self.tags[cmd[2].split("^")[0]]
        if cmd[:3] == ["git", "cat-file", "-t"]:
            tag = cmd[3].rsplit("/", 1)[-1]
            return "commit" if tag in self.lightweight else "tag"
        if cmd[:2] == ["git", "ls-remote"]:
            lines = []
            for ref in cmd[3:]:
                tag = ref.rsplit("/", 1)[-1].removesuffix("^{}")
                if tag in self.remote_tags:
                    sha = self.remote_tags[tag] if ref.endswith("^{}") else "t" * 40
                    lines.append(f"{sha}\t{ref}")
            return "\n".join(lines)
        if cmd[:3] == ["gh", "run", "list"]:
            sha = cmd[cmd.index("--commit") + 1]
            latest = {"status": "completed", "conclusion": self.check, "url": "u"}
            return json.dumps(self.older_runs + [{**latest, "headSha": sha}])
        if "tests/test_version_declarations_agree.py" in cmd:
            if self.versions_disagree:
                raise release.ReleaseError("1 failed: docker-bake.hcl names 0.4.7")
            return "1 passed"
        raise AssertionError(f"unexpected read: {cmd}")

    def probe(self, cmd):
        cmd = list(cmd)
        assert cmd[:4] == ["docker", "buildx", "imagetools", "inspect"], cmd
        if self.registry_down:
            return (
                1,
                "",
                "ERROR: toomanyrequests: You have reached your pull rate limit",
            )
        if cmd[4] in self.registry:
            return 0, json.dumps({"digest": self.registry[cmd[4]]}), ""
        return 1, "", f"ERROR: docker.io/{cmd[4]}: not found"

    def ok(self, cmd, cwd=None):
        cmd = list(cmd)
        if cmd[:3] == ["git", "merge-base", "--is-ancestor"]:
            return True
        if cmd[:3] == ["docker", "image", "inspect"]:
            return cmd[-1] in self.ids
        if cmd[:4] == ["docker", "buildx", "imagetools", "inspect"]:
            return cmd[-1] in self.registry
        if cmd[:2] == ["git", "rev-parse"]:
            return cmd[-1].rsplit("/", 1)[-1] in self.tags
        raise AssertionError(f"unexpected check: {cmd}")

    def change(self, cmd, cwd=None, env=None, log=None, clear=()):
        cmd = list(cmd)
        if self.dry_run:
            self.would.append(cmd)
            return
        self.ran.append((cmd, dict(env or {})))
        self.cleared.append(list(clear))
        if "bake" in cmd:
            for name in BAKED:
                self.ids[f"zaromicsresearch/zaropgx-{name}:{VERSION}"] = (
                    f"sha256:built-{name}"
                )
        elif "build" in cmd and "-t" in cmd:
            ref = cmd[cmd.index("-t") + 1]
            self.ids[ref] = "sha256:built-" + ref.split("zaropgx-")[1].split(":")[0]
        elif cmd[:2] == ["docker", "tag"]:
            self.ids[cmd[3]] = self.ids[cmd[2]]
        elif cmd[:2] == ["docker", "push"]:
            ref = cmd[2]
            digest = "sha256:other" if self.push_changes_digest else self.ids[ref]
            self.registry[ref] = digest
        elif cmd[:2] == ["git", "tag"]:
            self.tags[cmd[3]] = cmd[-1]
        elif cmd[:2] == ["git", "push"]:
            self.remote_tags[cmd[-1]] = self.tags[cmd[-1]]


@pytest.fixture(autouse=True)
def records(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "RECORDS", tmp_path / ".release")
    monkeypatch.setattr(
        release, "TEMPLATE", tmp_path / ".release" / "production.sh.tmpl"
    )
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(release.time, "sleep", lambda s: None)
    return tmp_path / ".release"


def _candidate():
    shell = FakeShell()
    release.candidate(shell)
    return shell


def _runs(shell, *prefix):
    return [cmd for cmd, _ in shell.ran if cmd[: len(prefix)] == list(prefix)]


def test_every_image_compose_names_is_released():
    assert set(SERVICES) == {
        "app",
        "pharmcat",
        "nextflow",
        "pypgx",
        "gatk-api",
        "genome-downloader",
        "zarohla",
        "mtdna",
    }


def test_the_candidate_is_built_once_from_the_commit_and_recorded():
    shell = _candidate()
    record = release.load_record(VERSION)

    assert record["commit"] == COMMIT
    assert set(record["images"]) == set(SERVICES)
    bakes = [(c, e) for c, e in shell.ran if "bake" in c]
    assert len(bakes) == 1
    cmd, env = bakes[0]
    assert cmd[cmd.index("-f") + 1] == "docker-bake.hcl" and "--load" in cmd
    assert "--push" not in cmd
    # The app image says which commit it was built from.
    assert env == {"ZAROPGX_TAG": VERSION, "ZAROPGX_COMMIT": COMMIT}
    (mtdna,) = [c for c, _ in shell.ran if "build" in c and "bake" not in c]
    assert mtdna[mtdna.index("--platform") + 1] == "linux/amd64"
    assert "--load" in mtdna, "else a container builder leaves it in the build cache"
    # From a tree of its own at the commit, removed afterwards.
    assert _runs(shell, "git", "worktree", "add")[0][-1] == COMMIT
    assert _runs(shell, "git", "worktree", "remove")
    assert not any(c[:2] == ["docker", "push"] for c, _ in shell.ran)


def test_a_released_version_is_not_built_again():
    """On main before the bump, pyproject still names the last release. Building that
    retagged the running install's images with unreleased code."""
    shell = FakeShell()
    shell.registry[f"zaromicsresearch/zaropgx-app:{VERSION}"] = "sha256:released"
    with pytest.raises(release.ReleaseError, match="already on the registry"):
        release.candidate(shell)
    assert shell.ran == []


def test_a_registry_that_cannot_be_asked_stops_the_candidate():
    """A rate limit read as 'not published' let a released commit be built again,
    and then pushed over its own tags."""
    shell = FakeShell()
    shell.registry_down = True
    with pytest.raises(release.ReleaseError, match="could not ask the registry"):
        release.candidate(shell)
    assert shell.ran == []


def test_publish_does_not_push_over_a_tag_the_registry_already_serves():
    shell = _candidate()
    shell.registry[f"zaromicsresearch/zaropgx-pypgx:{VERSION}"] = (
        "sha256:released-before"
    )
    shell.ran.clear()
    with pytest.raises(release.ReleaseError, match="already serves"):
        release.publish(shell)
    assert shell.ran == []


def test_status_reports_an_image_removed_here(capsys):
    shell = _candidate()
    release.publish(shell)
    del shell.ids[f"zaromicsresearch/zaropgx-app:{VERSION}"]
    assert release.status(shell) == 0
    line = next(
        l for l in capsys.readouterr().out.splitlines() if l.strip().startswith("app ")
    )
    assert "here as nothing" in line and "published" in line


def test_a_tag_on_another_commit_never_published_says_how_to_move_it():
    """A tag whose release check failed is on origin before any image: a fix then
    lands on main, and the candidate is a new commit."""
    shell = FakeShell()
    shell.remote_tags[f"v{VERSION}"] = "e" * 40
    with pytest.raises(release.ReleaseError, match="git push --delete origin"):
        release.candidate(shell)
    assert shell.ran == []


def test_a_tag_already_on_this_commit_is_built_again():
    """The tag pushed, the images not: the same commit can be built and published."""
    shell = FakeShell()
    shell.remote_tags[f"v{VERSION}"] = COMMIT
    release.candidate(shell)
    assert release.load_record(VERSION)["commit"] == COMMIT


def test_a_bump_that_missed_a_file_stops_before_the_build():
    shell = FakeShell()
    shell.versions_disagree = True
    with pytest.raises(release.ReleaseError, match="docker-bake.hcl"):
        release.candidate(shell)
    assert shell.ran == []


def test_an_older_run_of_the_same_tag_name_does_not_count():
    shell = _candidate()
    shell.check = "failure"
    shell.older_runs = [
        {
            "status": "completed",
            "conclusion": "success",
            "url": "old",
            "headSha": "e" * 40,
        }
    ]
    with pytest.raises(release.ReleaseError, match="release check failed"):
        release.publish(shell)
    assert not _runs(shell, "docker", "push")


def test_a_published_candidate_is_not_built_again():
    shell = _candidate()
    release.publish(shell)
    shell.ran.clear()
    with pytest.raises(release.ReleaseError, match="already released"):
        release.candidate(shell)
    assert shell.ran == []


def test_a_candidate_is_built_from_a_commit_not_a_dirty_tree():
    shell = FakeShell()
    shell.dirty = " M app/main.py"
    with pytest.raises(release.ReleaseError, match="uncommitted"):
        release.candidate(shell)
    assert shell.ran == []


def test_publish_pushes_exactly_the_candidates_images():
    shell = _candidate()
    shell.ran.clear()
    record = release.publish(shell)

    pushed = [c[2] for c in _runs(shell, "docker", "push")]
    assert sorted(pushed) == sorted(i["ref"] for i in record["images"].values())
    assert not any("bake" in c or "build" in c for c, _ in shell.ran), "publish rebuilt"
    assert record["published"]["digests"] == {
        name: image["id"] for name, image in record["images"].items()
    }
    # Tagged on the candidate's commit, pushed, and checked, before any image goes out.
    first_push = next(
        i for i, (c, _) in enumerate(shell.ran) if c[:2] == ["docker", "push"]
    )
    assert _runs(shell, "git", "tag")[0][-1] == COMMIT
    assert [c for c, _ in shell.ran[:first_push] if c[:2] == ["git", "push"]]


def test_an_image_rebuilt_since_the_candidate_is_refused():
    shell = _candidate()
    shell.ids[f"zaromicsresearch/zaropgx-pypgx:{VERSION}"] = "sha256:rebuilt"
    shell.ran.clear()
    with pytest.raises(release.ReleaseError, match="not what was run"):
        release.publish(shell)
    assert shell.ran == []


def test_a_moved_checkout_is_refused():
    shell = _candidate()
    shell.head = "f" * 40
    shell.ran.clear()
    with pytest.raises(release.ReleaseError, match="candidate's commit"):
        release.publish(shell)
    assert shell.ran == []


def test_a_tag_on_another_commit_is_refused():
    shell = _candidate()
    shell.tags[f"v{VERSION}"] = "e" * 40
    shell.ran.clear()
    with pytest.raises(release.ReleaseError, match="not the candidate's"):
        release.publish(shell)
    assert shell.ran == []


def test_a_lightweight_local_tag_is_not_pushed():
    """Pushed, the release check fails on it, and every later publish then refuses a
    lightweight tag on origin until someone deletes it there."""
    shell = _candidate()
    shell.tags[f"v{VERSION}"] = COMMIT
    shell.lightweight.add(f"v{VERSION}")
    shell.ran.clear()
    with pytest.raises(release.ReleaseError, match="lightweight"):
        release.publish(shell)
    assert shell.ran == []


def test_a_tag_on_origin_on_another_commit_is_refused():
    """No local tag, but origin has one from an earlier attempt: the release check
    would pass for that commit, and the images would go out under it."""
    shell = _candidate()
    shell.remote_tags[f"v{VERSION}"] = "e" * 40
    with pytest.raises(release.ReleaseError, match="origin's"):
        release.publish(shell)
    assert not _runs(shell, "docker", "push")


def test_the_build_ignores_versions_this_shell_exports():
    """PHARMCAT_VERSION=3.4.0 exported by a sourced .env would otherwise build 3.4.0
    into the release's PharmCAT image."""
    shell = _candidate()
    builds = [i for i, (c, _) in enumerate(shell.ran) if "bake" in c or "-t" in c]
    assert builds
    for i in builds:
        assert {"PHARMCAT_VERSION", "ZAROPGX_TAG", "ZAROPGX_COMMIT"} <= set(
            shell.cleared[i]
        )


def test_the_contents_check_runs_from_the_tree_that_was_built():
    shell = _candidate()
    (verify,) = [
        c for c, _ in shell.ran if any("verify_image_contents" in p for p in c)
    ]
    script = Path(verify[1])
    assert script.parts[-3:] == (VERSION, "scripts", "verify_image_contents.py")
    removed = next(
        i
        for i, (c, _) in enumerate(shell.ran)
        if c[:3] == ["git", "worktree", "remove"]
    )
    assert [c for c, _ in shell.ran].index(verify) < removed


def test_a_failed_release_check_stops_before_any_image_is_pushed():
    shell = _candidate()
    shell.check = "failure"
    with pytest.raises(release.ReleaseError, match="release check failed"):
        release.publish(shell)
    assert not _runs(shell, "docker", "push")


def test_a_registry_serving_another_digest_is_caught():
    shell = _candidate()
    shell.push_changes_digest = True
    with pytest.raises(release.ReleaseError, match="not the image pushed"):
        release.publish(shell)
    assert "published" not in release.load_record(VERSION)


def test_a_rehearsal_pushes_to_its_own_registry_without_tagging():
    shell = _candidate()
    shell.ran.clear()
    record = release.publish(shell, registry="localhost:5999")

    assert not _runs(shell, "git")
    pushed = [c[2] for c in _runs(shell, "docker", "push")]
    assert pushed and all(
        p.startswith("localhost:5999/zaromicsresearch/") for p in pushed
    )
    assert "published" not in record and "rehearsed:localhost:5999" in record


def test_a_dry_run_changes_nothing():
    shell = _candidate()
    shell.ran.clear()
    shell.dry_run = True
    release.publish(shell)

    assert shell.ran == []
    assert any(c[:2] == ["docker", "push"] for c in shell.would)
    assert "published" not in release.load_record(VERSION)


def test_production_fills_in_the_template(records):
    shell = _candidate()
    release.publish(shell)
    release.TEMPLATE.write_text(
        "# __PREVIOUS__ -> __VERSION__ at __COMMIT__\n__DIGESTS__\n", encoding="utf-8"
    )
    out = release.production(shell).read_text(encoding="utf-8")

    assert f"0.0.1 -> {VERSION} at {COMMIT[:12]}" in out
    assert "declare -A want=(" in out and "[app]=built-app" in out
    assert "__" not in out


def test_production_needs_a_published_release():
    _candidate()
    with pytest.raises(release.ReleaseError, match="not published"):
        release.production(FakeShell())


def test_release_records_stay_out_of_the_repository():
    assert ".release/" in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
