"""0.7.37 (1): capture a failure only on a nonzero exit (or a failure event), from the command's own output."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path

import pytest

from claimidx import env, hook
from claimidx.cli import main
from claimidx.hook import EXITLESS_NOTE, _first_err_line, capturable_failure, extract_hook_err, sensor
from claimidx.store import Store

KRAKEN = '{"error":"api","message":"EAPI:Invalid nonce"}'


def _payload(cmd: str, out: str, *, rc: int | None, event: str = "PostToolUse") -> str:
    resp: dict = {"stdout": out}
    if rc is not None:
        resp["exit_code"] = rc
    return json.dumps({"hook_event_name": event, "tool_name": "Bash", "cwd": "/tmp", "tool_input": {"command": cmd}, "tool_response": resp})


NOT_FAILURES = [
    ("sed -n 1,40p src/app.py", "    try:\n        run()\n    except Exception:\n        pass\n"),
    ("cargo test", "running 6 tests\ntest result: ok. 6 passed; 0 failed; 0 ignored\n"),
    ("git log --oneline -3", "a1b2c3d fix TypeError in parser\nd4e5f6a add Error handling\n"),
    ("rg -n Result src", "render_gpu/composite.rs:413: pub fn recover(&mut self) -> Result<(), GpuError> {\n"),
    ("ls", "live-errors-now.log\n"),
    ("~/trading-desk/bin/kraken open-orders -o json; echo EXIT:$?", KRAKEN + "\nEXIT:1\n"),
]


@pytest.mark.parametrize("cmd,out", NOT_FAILURES)
@pytest.mark.parametrize("event,rc", [("PostToolUse", 0), ("afterShellExecution", None), ("AfterTool", None)])
def test_passing_or_exitless_output_is_never_captured(tmp_path, monkeypatch, capsys, cmd, out, event, rc):
    raw = _payload(cmd, out, rc=rc, event=event)
    err, ev = extract_hook_err(raw)
    assert not capturable_failure(raw, ev, err)
    db = str(tmp_path / "ix.sqlite")
    monkeypatch.setattr("sys.stdin", StringIO(raw))
    assert main(["--db", db, "hook"]) == 0
    assert "CLAIMIDX verdict" not in capsys.readouterr().out
    assert env.last_failure() is None
    got = sensor(Store(db), raw)
    assert got["hit"] is False and got.get("captured") is False and "fp" not in got


def test_the_kraken_poll_is_not_captured(tmp_path, monkeypatch, capsys):
    """`...; echo EXIT:$?` exits 0 (the echo), so its JSON error body is not a failure on any path."""
    db = str(tmp_path / "ix.sqlite")
    for _ in range(5):
        monkeypatch.setattr("sys.stdin", StringIO(_payload(NOT_FAILURES[-1][0], KRAKEN + "\nEXIT:1\n", rc=0)))
        assert main(["--db", db, "hook"]) == 0
    assert env.last_failure() is None
    assert capsys.readouterr().out.strip() == ""


def test_exitless_event_gets_the_run_hint_on_mcp():
    """The MCP claimidx_hook path: no capture, no store access, a one-line `claimidx run` hint."""
    got = sensor(None, _payload("pytest", "E   TypeError: boom\n", rc=None, event="afterShellExecution"))
    assert got["captured"] is False and got["hint"] == EXITLESS_NOTE
    assert "claimidx run" in EXITLESS_NOTE and EXITLESS_NOTE.startswith("CLAIMIDX")


@pytest.mark.parametrize("event,rc", [("PostToolUse", 1), ("PostToolUseFailure", None), ("afterShellExecution", 2)])
def test_a_real_failure_is_captured_with_the_same_line_as_before(tmp_path, monkeypatch, capsys, event, rc):
    out = "Traceback (most recent call last):\n  File \"app.py\", line 1, in <module>\n    import nope\nModuleNotFoundError: No module named 'nope'\n"
    raw = _payload("python app.py", out, rc=rc, event=event)
    err, ev = extract_hook_err(raw)
    assert err == "ModuleNotFoundError: No module named 'nope'"
    assert capturable_failure(raw, ev, err)
    monkeypatch.setattr("sys.stdin", StringIO(raw))
    assert main(["--db", str(tmp_path / "ix.sqlite"), "hook"]) == 0
    assert (env.last_failure() or {}).get("err") == err


def test_raw_text_is_still_the_caller_saying_it_failed(tmp_path, capsys):
    assert main(["--db", str(tmp_path / "ix.sqlite"), "hook", "--err", "ModuleNotFoundError: No module named 'nope'"]) == 0
    assert (env.last_failure() or {}).get("err") == "ModuleNotFoundError: No module named 'nope'"


def test_code_lines_are_never_the_failure_line():
    body = "    raise SyncError(f'x')\nexcept Exception:\nSyncError: shared folder not found\n"
    assert _first_err_line(body) == "SyncError: shared folder not found"
    assert _first_err_line("test result: ok. 3 passed; 0 failed\nerror: linker `cc` not found\n") == "error: linker `cc` not found"


def test_only_the_tail_of_a_long_output_is_read():
    body = "OldError: from a file that was printed\n" + "x\n" * 500 + "RealError: the command failed\n"
    assert _first_err_line(body) == "RealError: the command failed"


def test_failing_output_stays_capped_at_280(tmp_path):
    raw = _payload("python app.py", "ValueError: " + "y" * 900 + "\n", rc=1)
    err, _ = extract_hook_err(raw)
    assert err is not None and len(err) <= 280


def test_box_corpus_genuine_lines_keep_their_selection():
    """The three genuine-looking box lines the filter skips are code, never a failure line."""
    for line in ("impl std::error::Error for BoardError {}", 'raise SyncError(f"shared folder not found: {root}")'):
        assert hook._NOT_AN_ERROR.search(line)
    for line in (
        "cat: needed_smoke_file_0733.txt: No such file or directory",
        "ModuleNotFoundError: No module named 'json'",
        "error[E0433]: failed to resolve: use of undeclared crate or module `foo`",
        "npm ERR! code ERESOLVE",
        "FAILED tests/test_x.py::test_y - AssertionError: assert 1 == 2",
        'Exception calling "Replace" with "3" argument(s): "The given path\'s format is not supported."',
    ):
        assert not hook._NOT_AN_ERROR.search(line), line


def test_cursor_install_and_doctor_carry_the_note(tmp_path, monkeypatch, capsys):
    target = tmp_path / ".cursor" / "hooks.json"
    got = hook.install_cursor_hooks(target)
    assert got["status"] == "installed" and got["note"] == EXITLESS_NOTE
    assert hook.install_cursor_hooks(target)["note"] == EXITLESS_NOTE


def test_box_corpus_noise_is_mostly_filtered(tmp_path):
    p = Path("/workspace/claimidx-value-check-20261207/box_kept_records_classified.csv")
    if not p.exists():
        pytest.skip("local value-check corpus not present")
    import csv

    rows = list(csv.DictReader(p.open(encoding="utf-8")))
    real = [r["err"] for r in rows if r["class_"] == "plausible-real"]
    skipped = [e for e in real if hook._NOT_AN_ERROR.search(e.strip())]
    assert len(skipped) <= 3
