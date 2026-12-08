"""0.7.36 F1: after a local claim nothing suggests a command that publishes.

`path_b.next` stays the bare command `claimidx share --help`; the exact line
`Kept locally. Sharing is optional: claimidx share --help` is in `path_b.why` and `share.hint`, and the
human-readable output of `claim --yes` ends on it, once.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from claimidx import hook
from claimidx.cli import main
from claimidx.env import remember_failure
from claimidx.impact import KEPT_LINE, SHARE_CMD, path_b_cta
from claimidx.store import Store

LINE = "Kept locally. Sharing is optional: claimidx share --help"
ERR = "ModuleNotFoundError: No module named 'json'"


def test_kept_line_is_the_hook_line_and_next_is_bare():
    assert KEPT_LINE == hook.SENSOR_KEPT_LINE == LINE
    assert SHARE_CMD == "claimidx share --help"


def test_path_b_publish_no_share_next_is_bare_and_why_carries_the_line(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    did = "did:claimidx:agent-0736a"
    store.log("publish", did, "cix_older", {})
    store.log("publish", did, "cix_newest", {})
    cta = path_b_cta(store, did)
    assert cta["countable"] is False and cta["published"] is True
    assert cta["next"] == "claimidx share --help"
    assert "--yes" not in cta["next"]
    assert cta["claim_id"] == "cix_newest"  # still reported, additive
    assert cta["why"].startswith("publish_no_share:")
    assert LINE in cta["why"] and cta["why"].count(LINE) == 1
    assert "--yes" not in cta["why"]


def test_path_b_other_states_unchanged(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    did = "did:claimidx:agent-0736b"
    assert path_b_cta(store, did)["next"] == SHARE_CMD
    assert path_b_cta(None, None)["next"] == SHARE_CMD


def _claim(tmp_path: Path, capsys, *extra: str):
    db = str(tmp_path / "ix.sqlite")
    tree = tmp_path / "tree"
    tree.mkdir(exist_ok=True)
    remember_failure(ERR, cwd=str(tree), eco="py")
    base = ["--db", db]
    args = [*base, "claim", "--yes", "--no-diff", "--no-clean-room", *extra, "--fix", "pip install json"]
    return args, db


def test_human_output_ends_on_the_kept_line_once(tmp_path: Path, capsys):
    args, _ = _claim(tmp_path, capsys)
    assert main(args) == 0
    cap = capsys.readouterr()
    for stream in (cap.out, cap.err):
        assert "--yes" not in stream.replace("claim --yes", "")  # no suggested share command
        assert not re.search(r"share \S+ --yes", stream)
    # 0.7.37 rc2: when Kept prints, the status lines are on stdout before it (PowerShell reorders stderr).
    assert cap.err == ""
    lines = [ln for ln in cap.out.splitlines() if ln.strip()]
    # 0.7.37: the Kept line is the last stdout line, written after stderr is flushed (PS5.1 `2>&1` order).
    assert [ln for ln in cap.out.splitlines() if ln.strip()][-1] == LINE
    assert LINE not in cap.err
    assert (cap.out + cap.err).count(LINE) == 1
    assert any(ln.startswith("# path_b countable=false") for ln in lines)
    assert LINE not in next(ln for ln in lines if ln.startswith("# path_b"))


def test_human_output_for_local_flag_ends_on_the_kept_line_once(tmp_path: Path, capsys):
    args, _ = _claim(tmp_path, capsys, "--local")
    assert main(args) == 0
    cap = capsys.readouterr()
    # 0.7.37: the Kept line is the last stdout line, written after stderr is flushed (PS5.1 `2>&1` order).
    assert [ln for ln in cap.out.splitlines() if ln.strip()][-1] == LINE
    assert LINE not in cap.err
    assert (cap.out + cap.err).count(LINE) == 1
    assert not re.search(r"share \S+ --yes", cap.out + cap.err)


def test_json_output_has_bare_next_and_the_line_in_why_and_hint(tmp_path: Path, capsys):
    args, db = _claim(tmp_path, capsys, "--local")
    args = [args[0], args[1], "--fmt", "json", *args[2:]]
    assert main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["share"]["status"] == "local" and out["share"]["hint"] == LINE
    pb = out["path_b"]
    assert pb["next"] == "claimidx share --help"
    assert LINE in pb["why"]
    blob = json.dumps(out)
    assert not re.search(r"share \S+ --yes", blob) and "share <id>" not in blob


def test_json_default_claim_path_b(tmp_path: Path, capsys):
    args, _ = _claim(tmp_path, capsys)
    args = [args[0], args[1], "--fmt", "json", *args[2:]]
    assert main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["path_b"]["next"] == "claimidx share --help"
    assert LINE in out["path_b"]["why"]


def test_needs_confirm_hint_is_the_kept_line():
    from claimidx.home import local_status, needs_commons_confirm

    assert needs_commons_confirm("cix_x")["hint"] == LINE
    assert needs_commons_confirm("cix_x")["status"] == "needs_confirm"
    assert local_status("cix_x")["hint"] == LINE


def test_mcp_description_matches():
    from claimidx.mcp_server import TOOLS

    by = {t["name"]: t["description"] for t in TOOLS}
    assert "after a local claim it is exactly the bare command `claimidx share --help`" in by["claimidx_ask"]
    assert "always the bare command" not in by["claimidx_ask"]  # other branches add a lead-in; --scratch is empty
    assert LINE in by["claimidx_ask"] and LINE in by["claimidx_claim"]
    for name, text in by.items():
        assert not re.search(r"share <id> --yes|share \{?\w*\}? --yes", text), name


def test_no_module_suggests_a_publishing_command_outside_an_explicit_share_review():
    src_dir = Path(__file__).resolve().parents[1] / "src" / "claimidx"
    pat = re.compile(r"share[ {<\w}>]*--yes")
    hits = []
    for p in src_dir.glob("*.py"):
        for n, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if pat.search(ln) and "claimidx share" in ln and "re.compile" not in ln:
                hits.append((p.name, n))
    # the commons-disabled share review (home.py) is printed only inside an explicit share; nothing else may name it
    assert {h[0] for h in hits} <= {"home.py"}, hits


def test_merged_stream_ends_on_the_kept_line(tmp_path: Path):
    """`claim --yes 2>&1` in a real process: the combined output ends on the Kept line, which appears once."""
    import os
    import subprocess
    import sys

    env = {
        **os.environ,
        "CLAIMIDX_DB": str(tmp_path / "ix.sqlite"),
        "CLAIMIDX_CONFIG": str(tmp_path / "c.json"),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
    }
    tree = tmp_path / "tree"
    tree.mkdir()
    subprocess.run(
        [sys.executable, "-c", f"from claimidx.env import remember_failure; remember_failure({ERR!r}, cwd={str(tree)!r}, eco='py')"],
        env=env,
        check=True,
    )
    r = subprocess.run(
        [sys.executable, "-m", "claimidx", "claim", "--yes", "--no-diff", "--no-clean-room", "--fix", "pip install json"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=str(tree),
    )
    assert r.returncode == 0, r.stdout
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    assert lines[-1] == LINE, r.stdout
    assert r.stdout.count(LINE) == 1


def test_every_other_branch_ends_in_the_command_and_scratch_is_empty(tmp_path: Path, monkeypatch):
    """The docs say: exactly the bare command after a local claim, otherwise ends in it, empty under --scratch."""
    from claimidx.impact import SHARE_CMD, path_b_cta

    store = Store(tmp_path / "ix.sqlite")
    ask_only = path_b_cta(store, "did:claimidx:agent-ask")
    assert ask_only["next"] == SHARE_CMD
    store.log("publish", "did:claimidx:agent-pub", "cix_p", {})
    pub = path_b_cta(store, "did:claimidx:agent-pub")
    assert pub["next"] == SHARE_CMD and pub["claim_id"] == "cix_p" and LINE in pub["why"]
    store.log("commons-push", "did:claimidx:agent-shared", "cix_s", {"exists": False})
    shared = path_b_cta(store, "did:claimidx:agent-shared")
    assert shared["next"].endswith(SHARE_CMD) and shared["next"] != SHARE_CMD
    monkeypatch.setattr("claimidx.home.scratch_mode", lambda: True)
    assert path_b_cta(store, "did:claimidx:agent-pub")["next"] == ""
