"""Hook and `claimidx run` output never includes a share flag or --yes.

A miss has no share line. After a fix is kept, there is one neutral line pointing at
`claimidx share --help`. Explicit `claimidx claim` / `share` output is unchanged.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from claimidx.cli import main
from claimidx.hook import SENSOR_KEPT_LINE

BANNED = re.compile(r"share-yes|--yes\b")
ERR = "ModuleNotFoundError: No module named 'nudge_mod_cix'"


def _git(tmp_path: Path) -> Path:
    tree = tmp_path / "proj"
    tree.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=tree, check=True)
    (tree / "app.py").write_text("import nudge_mod_cix\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tree, check=True)
    return tree


def _payload(event: str, tree: Path, *, ok: bool) -> str:
    if ok:
        resp: dict = {"stdout": "ok\n", "exit_code": 0}
        return json.dumps({"hook_event_name": event, "tool_name": "Bash", "cwd": str(tree), "tool_input": {"command": "python app.py"}, "tool_response": resp})
    return json.dumps(
        {
            "hook_event_name": event,
            "tool_name": "Bash",
            "cwd": str(tree),
            "tool_input": {"command": "python app.py"},
            "tool_response": {"stderr": ERR + "\n", "exit_code": 1},
            "error": ERR,
        }
    )


def _ctx(out: str) -> str:
    if not out.strip():
        return ""
    try:
        body = json.loads(out)
    except json.JSONDecodeError:
        return out
    if "reason" in body:
        return str(body.get("reason") or "") + "\n" + json.dumps(body)
    hook = body.get("hookSpecificOutput") or {}
    return str(hook.get("additionalContext") or out)


def test_claimidx_share_help_exists_and_reads_sensibly(capsys):
    with pytest.raises(SystemExit) as ev:
        main(["share", "--help"])
    assert ev.value.code == 0
    text = capsys.readouterr().out
    assert "usage: claimidx share" in text
    assert "explicit confirm" in text
    assert "commons" in text.lower()


def test_hook_and_run_output_never_includes_a_share_flag(tmp_path, capsys, monkeypatch):
    tree = _git(tmp_path)
    db = str(tmp_path / "index.sqlite")
    chunks: list[str] = []

    def grab() -> str:
        cap = capsys.readouterr()
        chunks.append(cap.out)
        chunks.append(cap.err)
        return cap.out + cap.err

    # Miss
    assert main(["--db", db, "hook", "--err", _payload("PostToolUseFailure", tree, ok=False)]) == 0
    miss = _ctx(grab())
    assert "CLAIMIDX verdict solve" in miss
    assert "next:" not in miss
    assert "share" not in miss.lower() or "never shared" in miss.lower()  # allow "never shared" in a recall, not a share command
    # no recall on first miss, so even "share" as a word of a command should be absent
    assert "claimidx share" not in miss and "claimidx claim" not in miss

    # Fail then pass: kept
    assert main(["--db", db, "hook", "--err", _payload("PostToolUseFailure", tree, ok=False)]) == 0
    grab()
    (tree / "app.py").write_text("print('ok')\n", encoding="utf-8")
    assert main(["--db", db, "hook", "--err", _payload("PostToolUse", tree, ok=True)]) == 0
    kept = _ctx(grab())
    assert "CLAIMIDX kept this fix on this machine" in kept
    assert SENSOR_KEPT_LINE in kept
    assert kept.count("Sharing is optional") == 1

    # SessionStart and Stop after a kept fix
    assert main(["--db", db, "hook", "--err", json.dumps({"hook_event_name": "SessionStart"})]) == 0
    brief = _ctx(grab())
    assert brief.startswith("CLAIMIDX 7d:")
    assert main(["--db", db, "hook", "--err", json.dumps({"hook_event_name": "Stop"})]) == 0
    stop = _ctx(grab())
    assert "Sharing is optional: claimidx share --help" in stop

    # `claimidx run` miss + keep, in a fresh tree and a fresh index so a prior hook fix is not recalled
    tree2 = tmp_path / "run"
    tree2.mkdir()
    db2 = str(tmp_path / "run.sqlite")
    (tree2 / "app.py").write_text("import nudge_mod_cix\n", encoding="utf-8")
    assert main(["--db", db2, "run", "--cwd", str(tree2), "--", sys.executable, "app.py"]) != 0
    run_miss = grab()
    assert "CLAIMIDX verdict solve" in run_miss
    assert "next:" not in run_miss
    (tree2 / "app.py").write_text("print('ok')\n", encoding="utf-8")
    assert main(["--db", db2, "run", "--cwd", str(tree2), "--", sys.executable, "app.py"]) == 0
    run_kept = grab()
    assert SENSOR_KEPT_LINE in run_kept

    # A hit path (apply/review) still has no yes-flag
    rt = f"py@{sys.version_info.major}.{sys.version_info.minor}"
    assert (
        main(
            [
                "--db",
                db,
                "--fmt",
                "id",
                "publish",
                "--err",
                "ModuleNotFoundError: No module named 'hit_mod_cix'",
                "--eco",
                "py",
                "--rt",
                rt,
                "--fix-k",
                "constraint",
                "--fix-b",
                "hit-mod-cix",
                "--eval",
                'python -c "import hit_mod_cix"',
            ]
        )
        == 0
    )
    capsys.readouterr()  # explicit publish output may name --yes; that path is unchanged
    (tree2 / "app.py").write_text("import hit_mod_cix\n", encoding="utf-8")
    main(["--db", db, "run", "--force-retry", "--cwd", str(tree2), "--", sys.executable, "app.py"])  # isolated claim, different error
    hit = grab()
    assert "CLAIMIDX verdict" in hit

    joined = "\n".join(chunks)
    assert not BANNED.search(joined), f"banned token in hook/run output: {BANNED.findall(joined)}\n{joined}"


def test_explicit_claim_and_share_help_still_name_the_flags(tmp_path, capsys):
    """The automatic nudges changed; explicit claim and share output did not."""
    db = str(tmp_path / "index.sqlite")
    with pytest.raises(SystemExit) as ev:
        main(["--db", db, "claim", "--help"])
    assert ev.value.code == 0
    claim = capsys.readouterr().out
    assert "--share-yes" in claim and "--yes" in claim
    with pytest.raises(SystemExit) as ev:
        main(["share", "--help"])
    assert ev.value.code == 0
    assert "--yes" in capsys.readouterr().out
