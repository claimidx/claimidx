"""`sync-private join` takes the code however a Windows shell delivers it."""

from __future__ import annotations

import io
import sys
import types

import pytest

from claimidx import privsync
from claimidx.cli import main

CODE = privsync.make_code(bytes(range(16)).hex(), bytes([251, 255, 62, 63] * 8))


def _stdin(raw: bytes):
    return types.SimpleNamespace(buffer=io.BytesIO(raw), read=lambda: raw.decode("latin-1"), isatty=lambda: False)


ENCODINGS = {
    "plain": CODE.encode(),
    "lf": (CODE + "\n").encode(),
    "crlf": (CODE + "\r\n").encode(),
    "trailing-cr": (CODE + "\r").encode(),
    "spaces": ("  " + CODE + "  \r\n\r\n").encode(),
    "utf8-bom": b"\xef\xbb\xbf" + (CODE + "\r\n").encode(),
    "utf16-bom": (CODE + "\r\n").encode("utf-16"),  # PowerShell 5 `>` and Out-File default
    "utf16le-no-bom": (CODE + "\r\n").encode("utf-16-le"),
    "utf16be-bom": b"\xfe\xff" + (CODE + "\r\n").encode("utf-16-be"),
    "quoted": ('"' + CODE + '"\r\n').encode(),
    "labelled": ("Join code: " + CODE + "\r\n").encode(),
}


@pytest.mark.parametrize("name", sorted(ENCODINGS))
def test_extract_code_from_every_shell_encoding(name):
    assert privsync.extract_code(ENCODINGS[name]) == CODE


@pytest.mark.parametrize("name", sorted(ENCODINGS))
def test_join_reads_the_code_from_stdin_bytes(name, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setattr(sys, "stdin", _stdin(ENCODINGS[name]))
    shared = tmp_path / "shared"
    shared.mkdir()
    assert main(["sync-private", "join", "-", "--folder", str(shared), "--machine", "hub"]) == 0
    assert privsync.enabled()


def test_join_accepts_the_code_as_an_argument_with_stray_characters(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    shared = tmp_path / "shared"
    shared.mkdir()
    assert main(["sync-private", "join", CODE + "\r", "--folder", str(shared)]) == 0


def test_join_code_file_and_default_stdin(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    f = tmp_path / "code.txt"
    f.write_bytes((CODE + "\r\n").encode("utf-16"))
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "c1.json"))
    assert main(["sync-private", "join", "--code-file", str(f), "--folder", str(shared)]) == 0
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "c2.json"))
    monkeypatch.setattr(sys, "stdin", _stdin(CODE.encode()))
    assert main(["sync-private", "join", "--folder", str(shared)]) == 0  # no positional: stdin


def test_bad_input_still_fails_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr(sys, "stdin", _stdin(b""))
    assert main(["sync-private", "join", "-", "--folder", str(shared)]) == 2
    assert "no join code on stdin" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", _stdin(b"hello\r\n"))
    assert main(["sync-private", "join", "-", "--folder", str(shared)]) == 2
    assert "not a private-sync join code" in capsys.readouterr().err
    assert main(["sync-private", "join", "--code-file", str(tmp_path / "nope.txt"), "--folder", str(shared)]) == 2
    assert not privsync.enabled()
    tampered = CODE[:-1] + ("0" if CODE[-1] != "0" else "1")
    monkeypatch.setattr(sys, "stdin", _stdin(tampered.encode()))
    assert main(["sync-private", "join", "-", "--folder", str(shared)]) == 2
    assert not privsync.enabled()


@pytest.mark.parametrize("enc", ["utf-16", "utf-8-sig", "utf-16-le"])
def test_a_real_process_reads_the_code_piped_in_by_a_windows_shell(enc, tmp_path):
    """The PowerShell 5.1 case, through a real pipe: `Get-Content code.txt | claimidx sync-private join -`."""
    import os
    import subprocess

    shared = tmp_path / "shared"
    shared.mkdir()
    env = {**os.environ, "CLAIMIDX_CONFIG": str(tmp_path / "config.json"), "CLAIMIDX_HOME": str(tmp_path / "home")}
    res = subprocess.run(
        [sys.executable, "-m", "claimidx", "sync-private", "join", "-", "--folder", str(shared), "--machine", "hub"],
        input=(CODE + "\r\n").encode(enc),
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")
    assert b"private-sync on for this machine" in res.stdout
