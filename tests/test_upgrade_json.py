"""`claimidx upgrade --json`: one JSON object on stdout on every path, including --yes on POSIX."""

from __future__ import annotations

import json
import subprocess

import pytest

from claimidx import upgrade
from claimidx.cli import main


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_upgrade_json_prints_only_json(capsys, extra, monkeypatch):
    monkeypatch.setattr(upgrade, "mcp_is_running", lambda processes=None: False)
    spawned: list = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawned.append(a) or None)
    rc = main(["upgrade", "--json", *extra])
    data = json.loads(capsys.readouterr().out)
    assert rc == 0 and data["ran_pip"] is False and data["rc"] == 0 and "command" in data and "installer" in data
    assert spawned == []


def test_upgrade_yes_json_captures_pip_output(capsys, monkeypatch):
    if upgrade.os.name == "nt":
        pytest.skip("pip never runs on Windows")
    monkeypatch.setattr(upgrade, "mcp_is_running", lambda processes=None: False)
    calls: list[dict] = []

    def fake_run(argv, **kw):
        calls.append(kw)
        return subprocess.CompletedProcess(argv, 0, stdout="Successfully installed claimidx\n", stderr="")

    monkeypatch.setattr(upgrade.subprocess, "run", fake_run)
    rc = main(["upgrade", "--yes", "--json"])
    data = json.loads(capsys.readouterr().out)  # pip's text did not leak onto stdout
    assert rc == 0 and data["ran_pip"] is True and "Successfully installed" in data["stdout"]
    assert calls and calls[0].get("capture_output") is True


def test_upgrade_help_mentions_json(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "--json for JSON" in capsys.readouterr().out
