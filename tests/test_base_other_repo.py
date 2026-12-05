"""The failure's base commit is per fingerprint AND repo: a clone elsewhere hitting the same failure does not inherit it."""

from __future__ import annotations

import json

from claimidx.cli import main
from claimidx.env import last_failure
from tests.test_base_diff import _git, _hook, _repo


def test_same_failure_in_another_repo_gets_that_repos_own_base(tmp_path, monkeypatch, capsys):
    a = _repo(tmp_path)
    b = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(a), str(b))
    (b / "other.txt").write_text("b only", encoding="utf-8")
    _git(b, "config", "user.email", "a@b")
    _git(b, "config", "user.name", "a")
    _git(b, "add", ".")
    _git(b, "commit", "-qm", "b-only")
    head_a, head_b = _git(a, "rev-parse", "HEAD").strip(), _git(b, "rev-parse", "HEAD").strip()
    assert head_a != head_b
    db = str(tmp_path / "i.sqlite")
    _hook(db, a, False, monkeypatch, capsys)
    assert last_failure()["base"] == head_a
    monkeypatch.setattr("time.time", lambda t=__import__("time").time: t() + 10)
    _hook(db, b, False, monkeypatch, capsys)  # same fingerprint, a different repo, within the episode window
    assert last_failure()["base"] == head_b
    monkeypatch.setattr("time.time", lambda t=__import__("time").time: t() + 20)
    _hook(db, b, False, monkeypatch, capsys)  # and a retry in b keeps b's base
    assert last_failure()["base"] == head_b


def test_forget_refuses_two_selectors(tmp_path, capsys):
    db = str(tmp_path / "i.sqlite")
    assert main(["--db", db, "forget", "--all", "--repo", str(tmp_path)]) == 2
    assert "pick one" in capsys.readouterr().err
    assert main(["--db", db, "forget", "deadbeef", "--all", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "bad-input"
