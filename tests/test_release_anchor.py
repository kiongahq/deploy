"""Release notes start from the newest release that is on this branch.

`last-release-sha` overrides the release tag and release-please never ignores
it. A commit from another history makes the next notes list everything, and one
left behind after a release repeats what already shipped."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RELEASE = "chore(main): release "


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)


def problem(root, anchor):
    """Why release notes must not start from this commit, or None."""
    if not re.fullmatch(r"[0-9a-f]{40}", anchor):
        return "last-release-sha must be a full commit hash"
    if git(root, "merge-base", "--is-ancestor", anchor, "HEAD").returncode:
        return "last-release-sha is not on this branch"
    if not git(root, "log", "-1", "--format=%s", anchor).stdout.startswith(RELEASE):
        return "last-release-sha is not a release commit"
    # The release being made is the tip, or the side a merge commit brings in.
    current = git(root, "rev-parse", "HEAD", "HEAD^2").stdout.split()
    for line in git(root, "log", "--format=%H %s", f"{anchor}..HEAD").stdout.splitlines():
        sha, _, subject = line.partition(" ")
        if subject.startswith(RELEASE) and sha not in current:
            return f"'{subject}' came after last-release-sha; remove last-release-sha"
    return None


def test_release_notes_start_from_the_newest_release():
    anchor = json.loads((ROOT / "release-please-config.json").read_text()).get("last-release-sha")
    if anchor is None:
        return  # release-please uses the newest release tag
    if git(ROOT, "rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        assert not os.environ.get("KIONGA_REQUIRE_FULL_HISTORY"), "the checkout must fetch full history"
        pytest.skip("needs full history")
    assert problem(ROOT, anchor) is None


@pytest.fixture
def repo(tmp_path):
    def commit(subject):
        done = git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=/dev/null",
                   "commit", "-q", "--allow-empty", "-m", subject)
        assert done.returncode == 0, done.stderr
        return git(tmp_path, "rev-parse", "HEAD").stdout.strip()

    git(tmp_path, "init", "-q", "-b", "main")
    commit("feat: start")
    return tmp_path, commit


def test_accepts_the_newest_release_and_the_one_being_made(repo):
    root, commit = repo
    anchor = commit(RELEASE + "0.1.0")
    commit("fix: later")
    assert problem(root, anchor) is None
    git(root, "switch", "-q", "-c", "release")
    commit(RELEASE + "0.2.0")
    assert problem(root, anchor) is None
    git(root, "switch", "-q", "main")
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.com", "merge", "-q", "--no-ff", "-m", "Merge", "release")
    assert git(root, "rev-parse", "HEAD^2").returncode == 0
    assert problem(root, anchor) is None


def test_refuses_an_older_release_another_history_and_an_ordinary_commit(repo):
    root, commit = repo
    older = commit(RELEASE + "0.1.0")
    commit(RELEASE + "0.2.0")
    ordinary = commit("fix: later")
    assert "remove last-release-sha" in problem(root, older)
    assert "not a release commit" in problem(root, ordinary)
    git(root, "switch", "-q", "--orphan", "other")
    commit("feat: unrelated")
    assert "not on this branch" in problem(root, older)


def test_refuses_anything_but_a_full_hash(repo):
    root, commit = repo
    anchor = commit(RELEASE + "0.1.0")
    for value in ("", "HEAD", "main", anchor[:7], anchor + "^0", anchor + "\n"):
        assert "full commit hash" in problem(root, value), value
