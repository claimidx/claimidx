"""A fresh install is not a failure: doctor reports warnings and exits 0; a real fault still exits 2."""

from __future__ import annotations

import json

import pytest

from claimidx.cli import main


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_COMMONS", "0")
    monkeypatch.delenv("CLAIMIDX_HOME_API", raising=False)
    monkeypatch.delenv("CLAIMIDX_HOME", raising=False)
    monkeypatch.delenv("CLAIMIDX_OWNER", raising=False)
    from claimidx import hook, home

    monkeypatch.setattr(home, "fetch_ledger", lambda *_a, **_k: ([], [], "test"))
    monkeypatch.setattr(hook.Path, "home", staticmethod(lambda: tmp_path))


def test_empty_home_is_ok_with_warnings(tmp_path, capsys):
    rc = main(["--db", str(tmp_path / "ix.sqlite"), "--fmt", "json", "doctor"])
    body = json.loads(capsys.readouterr().out)
    assert rc == 0 and body["ok"] is True
    assert "claims" in body["warnings"]
    claims = next(c for c in body["checks"] if c["name"] == "claims")
    assert claims["ok"] is True and claims["warn"] is True and "claimidx init" in claims["detail"]
    assert all(c["ok"] for c in body["checks"])


def test_an_unreachable_home_api_you_configured_still_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAIMIDX_HOME_API", "http://127.0.0.1:9")
    rc = main(["--db", str(tmp_path / "ix.sqlite"), "--fmt", "json", "doctor"])
    body = json.loads(capsys.readouterr().out)
    assert rc == 2 and body["ok"] is False
    assert [c["name"] for c in body["checks"] if not c["ok"]] == ["home-api"]
    assert "claims" in body["warnings"]  # still reported, but not the cause


def test_unreadable_index_still_fails(tmp_path, capsys):
    db = tmp_path / "ix.sqlite"
    db.write_bytes(b"not a database" * 100)
    assert main(["--db", str(db), "--fmt", "json", "doctor"]) == 1
