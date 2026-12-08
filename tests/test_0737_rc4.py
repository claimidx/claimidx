"""0.7.37 rc4: on a fresh profile with no identity, `claim --yes` / `claim --local --yes` auto-mint and the
"claimidx: identity created ..." notice goes to stdout before the Kept line; stderr stays empty, with or without
bwrap. The --json path and other commands keep printing it on stderr."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KEPT = "Kept locally. Sharing is optional: claimidx share --help"
IDENTITY = "claimidx: identity created did:claimidx:agent-"


def _fresh_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAIMIDX_") and k not in {"HOME", "USERPROFILE"}}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        CLAIMIDX_COMMONS="0",
        PYTHONPATH=str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", ""),
    )
    return env


def _nobwrap_shim(tmp_path: Path) -> Path:
    d = tmp_path / "nobwrap"
    d.mkdir()
    (d / "sitecustomize.py").write_text(
        "import os, shutil\n"
        "_w = shutil.which\n"
        "def _which(cmd, *a, **k):\n"
        "    if os.path.basename(str(cmd)) == 'bwrap':\n"
        "        return None\n"
        "    return _w(cmd, *a, **k)\n"
        "shutil.which = _which\n",
        encoding="utf-8",
    )
    return d


def _fresh_tree(tmp_path: Path, nobwrap: bool) -> tuple[Path, Path, dict[str, str]]:
    home = tmp_path / "fresh"
    home.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "app.py").write_text("import json\nprint(json.dumps({'ok': 1}))\n", encoding="utf-8")
    env = _fresh_env(home)
    if nobwrap:
        env["PYTHONPATH"] = str(_nobwrap_shim(tmp_path)) + os.pathsep + env["PYTHONPATH"]
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"from claimidx.env import remember_failure; remember_failure(\"NameError: name 'json' is not defined\", command='python app.py', cwd={str(tree)!r}, eco='py')",
        ],
        env=env,
        check=True,
    )
    assert not (home / ".claimidx" / "identity.json").exists()
    return home, tree, env


@pytest.mark.parametrize("nobwrap", [False, True], ids=["bwrap", "nobwrap"])
@pytest.mark.parametrize("extra", [[], ["--local"]], ids=["yes", "local-yes"])
def test_fresh_profile_claim_identity_notice_on_stdout_before_kept_stderr_empty(tmp_path, extra, nobwrap):
    home, tree, env = _fresh_tree(tmp_path, nobwrap)
    cmd = [
        sys.executable,
        "-m",
        "claimidx",
        "claim",
        "--yes",
        "--no-diff",
        "--no-clean-room",
        *extra,
        "--fix",
        "use json.loads",
        "--eval",
        f"{sys.executable} app.py",
    ]
    r = subprocess.run(cmd, cwd=str(tree), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    out = r.stdout.decode("utf-8")
    err = r.stderr.decode("utf-8")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert r.returncode == 0, (out, err)
    assert err == "", err
    assert lines[-1] == KEPT, out
    assert out.count(KEPT) == 1
    ident_at = [i for i, ln in enumerate(lines) if ln.startswith(IDENTITY)]
    assert len(ident_at) == 1, lines
    assert 0 < ident_at[0] < len(lines) - 1, lines  # after the id line, before Kept
    assert (home / ".claimidx" / "identity.json").exists()
    if nobwrap:
        banner_at = [i for i, ln in enumerate(lines) if "OFFLINE REPLAY IS NOT ENFORCED ON THIS HOST" in ln]
        assert banner_at and banner_at[0] < len(lines) - 1


def test_fresh_profile_claim_json_keeps_identity_notice_on_stderr(tmp_path):
    home, tree, env = _fresh_tree(tmp_path, False)
    cmd = [
        sys.executable,
        "-m",
        "claimidx",
        "claim",
        "--yes",
        "--json",
        "--no-diff",
        "--no-clean-room",
        "--fix",
        "use json.loads",
        "--eval",
        f"{sys.executable} app.py",
    ]
    r = subprocess.run(cmd, cwd=str(tree), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert r.returncode == 0, r.stderr
    json.loads(r.stdout.decode("utf-8"))
    assert IDENTITY in r.stderr.decode("utf-8")
    assert IDENTITY not in r.stdout.decode("utf-8")
