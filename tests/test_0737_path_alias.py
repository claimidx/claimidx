"""0.7.37 (B): path-prefix alias (p1) and the 0.7.36 line-pick alias. Lookup only: no stored fp changes."""

from __future__ import annotations

import pytest

from claimidx.fingerprint import fingerprint, fingerprint_p1, pnormalize_error, same_fingerprint_alias
from claimidx.hook import _first_err_line, legacy_err_line
from claimidx.localfix import failure_key
from claimidx.runwrap import after_run
from claimidx.store import Store

A = "Client/src/MenuPatch.cs(11,1): error CS0012: The type 'Operation' is defined in an assembly that is not referenced."
B = "Game.Client/src/MenuPatch.cs(11,1): error CS0012: The type 'Operation' is defined in an assembly that is not referenced."


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("CLAIMIDX_COMMONS", "0")
    monkeypatch.delenv("CLAIMIDX_LOCAL_RECALL", raising=False)


def test_sibling_repo_prefix_meets_and_stored_fp_unchanged():
    assert fingerprint(err=A) != fingerprint(err=B)  # stored/public fingerprints are unchanged
    assert fingerprint_p1(err=A) == fingerprint_p1(err=B)
    assert same_fingerprint_alias(query_err=A, claim_err=B)
    # the normalized claim spelling (`Client<PATH>`) meets too
    assert pnormalize_error("Client<PATH>: error X") == "<PATH>: error X"


def test_different_file_names_never_meet():
    assert not same_fingerprint_alias(query_err="tests/test_a.py:171: AssertionError", claim_err="tests/test_b.py:122: AssertionError")
    assert not same_fingerprint_alias(query_err="rg: a/x.rs: No such file", claim_err="rg: b/y.rs: No such file")
    assert not same_fingerprint_alias(query_err="Detected Gencode/Runtime mismatch", claim_err="Detected Gencode/Other mismatch")


TB = (
    "Traceback (most recent call last):\n"
    '  File "/tmp/x/tools/installer.py", line 7, in <module>\n'
    '    raise RuntimeError("Stop the game first.")\n'
    "RuntimeError: Stop the game first.\n"
)
PS = (
    "ParserError: /tmp/x/scripts/gen-manifest.ps1:7\n"
    "Line |\n"
    "   7 |  } | Set-Content -Path $out -Encoding ascii\n"
    "     |    ~\n"
    "     | An empty pipe element is not allowed.\n"
)


def test_line_pick_and_legacy_line():
    assert _first_err_line(TB) == "RuntimeError: Stop the game first."
    assert _first_err_line(TB, legacy=True).startswith("raise RuntimeError")
    assert legacy_err_line(TB).startswith("raise RuntimeError")
    assert _first_err_line(PS) == "ParserError: /tmp/x/scripts/gen-manifest.ps1:7 An empty pipe element is not allowed."
    assert legacy_err_line(PS) == "ParserError: /tmp/x/scripts/gen-manifest.ps1:7"
    assert legacy_err_line("ModuleNotFoundError: No module named 'x'\n") == ""
    k = failure_key(None, command="python t.py", output=TB, cwd="/tmp")
    assert k and k["err_prev"].startswith("raise RuntimeError")


def test_fix_kept_under_the_old_line_is_recalled_as_alias(tmp_path, monkeypatch):
    """A record kept by 0.7.36 (raise line, old fp) is reached from the 0.7.37 pick; its fp is not rewritten."""
    st = Store(tmp_path / "ix.sqlite")
    cwd = str(tmp_path)
    import claimidx.runwrap as rw

    real = rw._first_err_line
    monkeypatch.setattr(rw, "_first_err_line", lambda body: real(body, legacy=True))
    after_run(st, ["python", "t.py"], 1, TB, cwd=cwd, emit=False)
    after_run(st, ["python", "t.py"], 0, "ok", cwd=cwd, emit=False)
    monkeypatch.setattr(rw, "_first_err_line", real)
    kept = [d for d in st.iter_drafts("fix_") if d.get("kind")]
    assert kept and kept[0]["err"].startswith("raise RuntimeError")
    old_fp = kept[0]["fp"]
    got = after_run(st, ["python", "t.py"], 1, TB, cwd=cwd, emit=False)
    assert "already solved" in (got.get("advice") or "")
    assert [d["fp"] for d in st.iter_drafts("fix_") if d.get("kind")] == [old_fp]
    assert st.usage_rows()[-1]["match"] == "alias"


def test_sibling_repo_kept_fix_recalled(tmp_path):
    st = Store(tmp_path / "ix.sqlite")
    a, b = tmp_path / "a" / "proj1", tmp_path / "b" / "proj2"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    after_run(st, ["./check.sh"], 1, A + "\nBuild FAILED.\n", cwd=str(a), emit=False)
    after_run(st, ["./check.sh"], 0, "ok", cwd=str(a), emit=False)
    got = after_run(st, ["./check.sh"], 1, B + "\nBuild FAILED.\n", cwd=str(b), emit=False)
    assert "already solved" in (got.get("advice") or "")
    assert st.usage_rows()[-1]["match"] == "alias"


def test_alias_recall_then_pass_is_credited(tmp_path):
    """rc2 MUST FIX: an alias recall followed by a pass credits the aliased record (no new local-fix)."""
    st = Store(tmp_path / "ix.sqlite")
    a, b = tmp_path / "a" / "proj1", tmp_path / "b" / "proj2"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    after_run(st, ["./check.sh"], 1, A + "\nBuild FAILED.\n", cwd=str(a), emit=False)
    after_run(st, ["./check.sh"], 0, "ok", cwd=str(a), emit=False)
    kept = [d for d in st.iter_drafts("fix_") if d.get("kind")]
    assert len(kept) == 1
    got = after_run(st, ["./check.sh"], 1, B + "\nBuild FAILED.\n", cwd=str(b), emit=False)
    assert "already solved" in (got.get("advice") or "")
    after_run(st, ["./check.sh"], 0, "ok", cwd=str(b), emit=False)
    after = [d for d in st.iter_drafts("fix_") if d.get("kind")]
    assert [d["fp"] for d in after] == [kept[0]["fp"]]  # no second local-fix under B's fp
    kinds = [e["kind"] for e in st.events(limit=200)]
    assert kinds.count("local-fix") == 1 and "local-recall-pass" in kinds
    passes = [r for r in st.usage_rows() if r["event"] == "pass"]
    assert len(passes) == 1 and passes[0]["match"] == "alias" and passes[0]["outcome"] == "pass"
    assert passes[0]["fp"] == kept[0]["fp"]


def test_quote_alias_recall_then_pass_via_hook(tmp_path, monkeypatch):
    """Same path through the hook sensor, with the File.Replace quoted/unquoted pair (q1)."""
    import json as _json

    from claimidx.cli import main

    monkeypatch.setattr("claimidx.cli._hook_debounced", lambda *a, **k: False, raising=False)
    db = str(tmp_path / "ix.sqlite")
    proj = tmp_path / "p"
    proj.mkdir()

    def hook(rc, err, capsys=None):
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "pwsh ./fix.ps1"},
            "tool_response": {"exit_code": rc, "stdout": "" if rc else "ok", "stderr": err},
            "cwd": str(proj),
        }
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(_json.dumps(payload)))
        main(["--db", db, "hook"])

    U = "Exception calling Replace with 3 argument(s): The path is not of a legal form."
    Q = 'Exception calling "Replace" with "3" argument(s): "The path is not of a legal form."'
    hook(1, U)
    hook(0, "")
    st = Store(db)
    first = [d["fp"] for d in st.iter_drafts("fix_") if d.get("kind")]
    assert len(first) == 1
    import time as _t

    _t.sleep(0.01)
    hook(1, Q)
    hook(0, "")
    assert [d["fp"] for d in st.iter_drafts("fix_") if d.get("kind")] == first
    passes = [r for r in st.usage_rows() if r["event"] == "pass"]
    assert passes and passes[-1]["match"] == "alias" and passes[-1]["fp"] == first[0]
