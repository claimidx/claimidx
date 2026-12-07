"""0.7.36 (F3): `sync-private join <file>` says it is a file and shows the --code-file form (exit 2)."""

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


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    shared = tmp_path / "shared"
    shared.mkdir()
    return tmp_path, shared


def test_existing_file_gets_the_hint_and_exit_2(cfg, capsys):
    tmp_path, shared = cfg
    f = tmp_path / "code.txt"
    f.write_text(CODE)
    assert main(["sync-private", "join", str(f), "--folder", str(shared)]) == 2
    err = capsys.readouterr().err
    assert f"`{f}` is a file, not a join code" in err
    assert f"claimidx sync-private join --code-file {f} --folder {shared}" in err
    assert not privsync.enabled()
    assert not (tmp_path / "config.json").exists()  # nothing written


def test_existing_file_without_a_path_shape(cfg, capsys, monkeypatch):
    tmp_path, shared = cfg
    (tmp_path / "joincode").write_text(CODE)
    monkeypatch.chdir(tmp_path)
    assert main(["sync-private", "join", "joincode", "--folder", str(shared)]) == 2
    assert "--code-file joincode" in capsys.readouterr().err


@pytest.mark.parametrize("arg", ["C:\\x\\code.txt", "./code.txt", "code.txt", "x/y.code", "~\\Desktop\\join"])
def test_path_shaped_but_missing_gets_the_same_hint(cfg, capsys, arg):
    _, shared = cfg
    assert main(["sync-private", "join", arg, "--folder", str(shared)]) == 2
    err = capsys.readouterr().err
    assert f"`{arg}` is a file, not a join code" in err
    assert f"--code-file {arg} --folder {shared}" in err
    assert not privsync.enabled()


def test_paths_with_spaces_are_quoted(cfg, capsys):
    tmp_path, _ = cfg
    folder = tmp_path / "my shared"
    folder.mkdir()
    assert main(["sync-private", "join", "C:\\My Docs\\code.txt", "--folder", str(folder)]) == 2
    err = capsys.readouterr().err
    assert f'claimidx sync-private join --code-file "C:\\My Docs\\code.txt" --folder "{folder}"' in err


def test_garbage_word_keeps_the_old_message(cfg, capsys):
    _, shared = cfg
    assert main(["sync-private", "join", "hello", "--folder", str(shared)]) == 2
    err = capsys.readouterr().err
    assert "not a private-sync join code" in err and "--code-file" not in err


def test_the_hint_stays_out_of_privsync():
    import inspect

    src = inspect.getsource(privsync)
    assert "is a file, not a join code" not in src and "share --help" not in src


def test_real_code_dash_and_code_file_still_join(cfg, monkeypatch):
    tmp_path, shared = cfg
    assert main(["sync-private", "join", CODE, "--folder", str(shared)]) == 0
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "c2.json"))
    monkeypatch.setattr(sys, "stdin", _stdin((CODE + "\r\n").encode("utf-16")))
    assert main(["sync-private", "join", "-", "--folder", str(shared)]) == 0
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "c3.json"))
    f = tmp_path / "code.txt"
    f.write_bytes(CODE.encode())
    assert main(["sync-private", "join", "--code-file", str(f), "--folder", str(shared)]) == 0
