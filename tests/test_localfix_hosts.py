"""Local fix memory in every host on one machine: Python API, MCP recall/capture, `claimidx recall`/`capture`,
the Codex hook shape, and `claimidx run` all read and write the same local index. Never a claim, never shared."""

from __future__ import annotations

import io
import os
import json
import subprocess
import sys
import time
from pathlib import Path

from claimidx import hook, localfix
from claimidx.cli import main
from claimidx.mcp_server import CORE_TOOL_NAMES, TOOLS, handle
from claimidx.store import Store

ERR = "ModuleNotFoundError: No module named 'yaml'"
SHARE_KINDS = {"commons-push", "home-push", "share-explicit", "publish", "share"}


def _store(tmp_path: Path) -> Store:
    return Store(str(tmp_path / "index.sqlite"))


def _assert_nothing_shared(tmp_path: Path, store: Store) -> None:
    assert store.all() == []  # a kept fix is not a claim
    assert not (tmp_path / "outbox.jsonl").exists()
    assert hook.unshared_claims(store) == []
    assert not any(r["kind"] in SHARE_KINDS for r in store.all_events())


def _call(store: Store, name: str, args: dict) -> dict:
    res = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, store)
    assert "error" not in res, res
    body = res["result"]
    if "structuredContent" in body:
        return body["structuredContent"]
    return json.loads(body["content"][0]["text"])


# --- Python API (any in-process host) ----------------------------------------------------------------


def test_api_capture_then_recall_round_trip(tmp_path):
    store = _store(tmp_path)
    miss = localfix.recall(ERR, cwd=str(tmp_path), store=store)
    assert miss["ok"] and not miss["hit"] and miss["reason"] == "no-match" and miss["fix"] is None
    kept = localfix.capture(ERR, command="python app.py", fix="PyYAML==6.0.2", check="python -c 'import yaml'", cwd=str(tmp_path), solve_s=300, store=store)
    assert kept["ok"] and kept["kept"] and kept["reason"] == "kept" and kept["fp"] == miss["fp"]
    hit = localfix.recall(ERR, cwd=str(tmp_path), store=store)
    assert hit["hit"] and hit["match"] == "fingerprint"
    fix = hit["fix"]
    assert fix["fix_k"] == "pin" and fix["fix_b"] == "PyYAML==6.0.2"
    assert fix["check"] == "python -c 'import yaml'" and fix["kept_at"] and fix["solve_s"] == 300
    assert "you already solved this" in hit["text"]
    json.dumps(hit)  # plain, JSON-safe dicts
    _assert_nothing_shared(tmp_path, store)


def test_api_recall_from_command_and_output(tmp_path):
    store = _store(tmp_path)
    out = f'Traceback (most recent call last):\n  File "app.py", line 1, in <module>\n{ERR}\n'
    localfix.capture(command="python app.py", output=out, fix="PyYAML==6.0.2", check="python app.py", cwd=str(tmp_path), store=store)
    assert localfix.recall(command="python app.py", output=out, cwd=str(tmp_path), store=store)["hit"]


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=path, check=True)
    return path


def test_api_same_repo_error_text_is_a_weak_match(tmp_path):
    store = _store(tmp_path)
    repo = _git_repo(tmp_path / "repo")
    a, b = repo / "a", repo / "b"
    a.mkdir()
    b.mkdir()
    localfix.capture(ERR, fix="PyYAML==6.0.2", check="python -c 'import yaml'", cwd=str(a), store=store)
    # Force a fingerprint miss with the same error text in the same repo.
    key = localfix.failure_key(ERR, cwd=str(b))
    assert key and key["fp"]
    other_fp = "ab" * 32
    assert other_fp != key["fp"]
    got = localfix.recall_fp(store, other_fp, err=ERR, cwd=str(b))
    assert got and got["match"] == "error" and got["strength"] == "weak"
    text = localfix.format_recall(got)
    assert "similar error you fixed before" in text
    assert "weaker match: same error text, not same fingerprint" in text
    pub = localfix.recall(ERR, cwd=str(b), store=store)
    # Public recall may exact-match if infer_env agrees; the weak path is covered above.
    assert pub["hit"]
    if pub["match"] == "error":
        assert pub["strength"] == "weak" and "weaker match" in pub["text"]


def test_api_cross_repo_same_error_does_not_recall_without_a_fingerprint_match(tmp_path):
    store = _store(tmp_path)
    repo_a = _git_repo(tmp_path / "one")
    repo_b = _git_repo(tmp_path / "two")
    localfix.capture(ERR, fix="PyYAML==6.0.2", check="x", cwd=str(repo_a), store=store)
    other_fp = "cd" * 32
    assert localfix.recall_fp(store, other_fp, err=ERR, cwd=str(repo_b)) is None
    # Same stored fingerprint, different repo: still a hit.
    key = localfix.failure_key(ERR, cwd=str(repo_a))
    assert key
    exact = localfix.recall_fp(store, key["fp"], err=ERR, cwd=str(repo_b))
    assert exact and exact["match"] == "fingerprint" and exact["strength"] == "exact"
    pub = localfix.recall(ERR, cwd=str(repo_b), store=store)
    assert pub["hit"] and pub["match"] == "fingerprint" and pub["strength"] == "exact"
    assert "you already solved this" in pub["text"]
    assert "weaker match" not in pub["text"]


def test_api_disabled_keeps_and_recalls_nothing(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setenv("CLAIMIDX_LOCAL_RECALL", "0")
    assert localfix.capture(ERR, fix="PyYAML==6.0.2", check="x", store=store)["reason"] == "disabled"
    assert localfix.recall(ERR, store=store)["reason"] == "disabled"
    assert store.iter_drafts("fix_") == []
    monkeypatch.delenv("CLAIMIDX_LOCAL_RECALL")
    assert not localfix.recall(ERR, store=store)["hit"]


def test_api_bad_input_is_a_result_not_an_exception(tmp_path):
    store = _store(tmp_path)
    assert localfix.recall("", store=store)["reason"] == "no-error"
    assert localfix.recall(None, command="x", output="   ", store=store)["reason"] == "no-error"
    assert localfix.capture(ERR, store=store)["reason"] == "no-fix"
    assert localfix.capture("", fix="a==1", check="x", store=store)["reason"] == "no-error"


def test_api_secret_shaped_fix_is_withheld_and_never_replaces_a_kept_fix(tmp_path):
    store = _store(tmp_path)
    secret = "TOKEN=ghp_" + "a" * 36
    first = localfix.capture("KeyError: 'API_TOKEN'", fix=secret, check="python app.py", store=store)
    assert first["kept"] and first["fix_withheld"]
    got = localfix.recall("KeyError: 'API_TOKEN'", store=store)
    assert got["hit"] and got["fix"]["fix_b"] == "" and got["fix"]["fix_withheld"]
    assert "ghp_" not in json.dumps(got)
    localfix.capture(ERR, fix="PyYAML==6.0.2", check="x", store=store)
    again = localfix.capture(ERR, fix=secret, check="x", store=store)
    assert not again["kept"] and again["reason"] == "withheld"
    assert localfix.recall(ERR, store=store)["fix"]["fix_b"] == "PyYAML==6.0.2"


def test_api_capturing_the_same_fix_again_counts_as_reuse(tmp_path):
    store = _store(tmp_path)
    localfix.capture(ERR, fix="PyYAML==6.0.2", check="x", store=store)
    again = localfix.capture(ERR, fix="PyYAML==6.0.2", check="x", store=store)
    assert again["kept"] and again["reused"] and again["reason"] == "reused"
    assert [r["kind"] for r in store.all_events()].count("local-recall-pass") == 1


# --- MCP (Claude desktop, Codex, any MCP client) ---------------------------------------------------


def test_mcp_tools_are_core_with_the_right_annotations():
    by = {t["name"]: t for t in TOOLS}
    assert {"claimidx_recall", "claimidx_capture"} <= CORE_TOOL_NAMES
    rec, cap = by["claimidx_recall"], by["claimidx_capture"]
    assert rec["annotations"]["readOnlyHint"] is True and rec["annotations"]["openWorldHint"] is False
    assert cap["annotations"]["readOnlyHint"] is False and cap["annotations"]["destructiveHint"] is False
    assert cap["annotations"]["openWorldHint"] is False
    assert "whenever a command fails" in rec["description"]
    assert "once a command that failed passes" in cap["description"]
    assert "never shared" in cap["description"]
    for t in (rec, cap):
        assert "share_yes" not in json.dumps(t["inputSchema"]) and "publish" not in json.dumps(t["inputSchema"])


def test_mcp_instructions_tell_the_model_when_to_recall_and_capture(tmp_path):
    res = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, _store(tmp_path))
    text = res["result"]["instructions"]
    assert "claimidx_recall whenever a command fails" in text and "claimidx_capture" in text


def test_mcp_capture_then_recall_hits_and_shares_nothing(tmp_path):
    store = _store(tmp_path)
    miss = _call(store, "claimidx_recall", {"error_text": ERR, "cwd": str(tmp_path)})
    assert miss["hit"] is False and miss["reason"] == "no-match"
    kept = _call(store, "claimidx_capture", {"error_text": ERR, "fix": "PyYAML==6.0.2", "check": "python -c 'import yaml'", "cwd": str(tmp_path)})
    assert kept["kept"] is True
    hit = _call(store, "claimidx_recall", {"command": "python app.py", "output": ERR + "\n", "cwd": str(tmp_path)})
    assert hit["hit"] is True and hit["fix"]["fix_b"] == "PyYAML==6.0.2"
    _assert_nothing_shared(tmp_path, store)


def test_mcp_disabled_keeps_nothing(tmp_path, monkeypatch):
    store = _store(tmp_path)
    monkeypatch.setenv("CLAIMIDX_LOCAL_RECALL", "0")
    assert _call(store, "claimidx_capture", {"error_text": ERR, "fix": "a==1", "check": "x"})["kept"] is False
    assert _call(store, "claimidx_recall", {"error_text": ERR})["reason"] == "disabled"
    assert store.iter_drafts("fix_") == []
    _assert_nothing_shared(tmp_path, store)


# --- CLI (shell-out from any language, plain shells) --------------------------------------------------------


def test_cli_recall_and_capture_json(tmp_path, capsys, monkeypatch):
    db = str(tmp_path / "index.sqlite")
    assert main(["--db", db, "recall", ERR, "--cwd", str(tmp_path), "--fmt", "json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "no-match"
    rc = main(["--db", db, "capture", ERR, "--fix", "PyYAML==6.0.2", "--check", "python -c 'import yaml'", "--cwd", str(tmp_path), "--fmt", "json"])
    assert rc == 0 and json.loads(capsys.readouterr().out)["kept"] is True
    monkeypatch.setattr(sys, "stdin", io.StringIO(ERR + "\n"))
    assert main(["--db", db, "recall", "--cwd", str(tmp_path), "--fmt", "json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["hit"] and got["fix"]["fix_b"] == "PyYAML==6.0.2"
    assert main(["--db", db, "recall", ERR, "--cwd", str(tmp_path)]) == 0
    assert "you already solved this" in capsys.readouterr().out


def test_cli_capture_reads_a_diff_file(tmp_path, capsys):
    db = str(tmp_path / "index.sqlite")
    diff = tmp_path / "fix.diff"
    diff.write_text("--- a/app.py\n+++ b/app.py\n-import yml\n+import yaml\n", encoding="utf-8")
    assert main(["--db", db, "capture", ERR, "--fix-file", str(diff), "--check", "python app.py", "--fmt", "json"]) == 0
    capsys.readouterr()
    got = localfix.recall(ERR, store=Store(db))
    assert got["fix"]["fix_k"] == "patch" and "+import yaml" in got["fix"]["fix_b"]


# --- Cross-host: what one host keeps, another recalls -------------------------------------------------


def _git_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "proj"
    tree.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=tree, check=True)
    (tree / "t.py").write_text('import json\nprint(json.loadz("{}"))\n', encoding="utf-8")
    subprocess.run(["git", "add", "t.py"], cwd=tree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tree, check=True)
    return tree


JERR = "AttributeError: module 'json' has no attribute 'loadz'"


def _codex(tree: Path, ok: bool) -> str:
    resp = {"success": True, "stdout": "{}\n"} if ok else {"success": False, "error": f'Traceback (most recent call last):\n  File "t.py", line 2\n{JERR}\n'}
    return json.dumps(
        {"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": str(tree), "tool_input": {"command": "python t.py"}, "tool_response": resp}
    )


def _hook(monkeypatch, capsys, payload: str) -> str:
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert main(["hook"]) == 0
    out = capsys.readouterr().out
    try:
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]
    except (ValueError, KeyError):
        return out


def test_codex_hook_shape_keeps_and_recalls(tmp_path, monkeypatch, capsys):
    tree = _git_tree(tmp_path)
    monkeypatch.chdir(tree)
    _hook(monkeypatch, capsys, _codex(tree, ok=False))
    (tree / "t.py").write_text('import json\nprint(json.loads("{}"))\n', encoding="utf-8")
    assert "kept this fix on this machine" in _hook(monkeypatch, capsys, _codex(tree, ok=True))
    later = time.time() + 10_000
    monkeypatch.setattr(time, "time", lambda: later)
    assert "you already solved this" in _hook(monkeypatch, capsys, _codex(tree, ok=False))


def test_fix_kept_by_a_hook_is_recalled_over_mcp_and_cli(tmp_path, monkeypatch, capsys):
    tree = _git_tree(tmp_path)
    monkeypatch.chdir(tree)
    _hook(monkeypatch, capsys, _codex(tree, ok=False))
    (tree / "t.py").write_text('import json\nprint(json.loads("{}"))\n', encoding="utf-8")
    _hook(monkeypatch, capsys, _codex(tree, ok=True))
    store = Store(str(tmp_path / "index.sqlite"))
    hit = _call(store, "claimidx_recall", {"error_text": JERR, "cwd": str(tree)})
    assert hit["hit"] and "json.loads" in hit["fix"]["fix_b"]
    assert main(["recall", JERR, "--cwd", str(tree), "--fmt", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["hit"] is True
    _assert_nothing_shared(tmp_path, store)


def test_fix_captured_over_mcp_is_recalled_by_the_hook(tmp_path, monkeypatch, capsys):
    tree = _git_tree(tmp_path)
    monkeypatch.chdir(tree)
    store = Store(str(tmp_path / "index.sqlite"))
    _call(store, "claimidx_capture", {"error_text": JERR, "fix": "use json.loads", "fix_kind": "patch", "check": "python t.py", "cwd": str(tree)})
    assert "you already solved this" in _hook(monkeypatch, capsys, _codex(tree, ok=False))


def test_run_wrapper_in_a_plain_shell_keeps_then_recalls(tmp_path, monkeypatch, capsys):
    tree = _git_tree(tmp_path)
    monkeypatch.chdir(tree)
    assert main(["run", "--cwd", str(tree), "--", sys.executable, "t.py"]) != 0
    capsys.readouterr()
    (tree / "t.py").write_text('import json\nprint(json.loads("{}"))\n', encoding="utf-8")
    assert main(["run", "--cwd", str(tree), "--", sys.executable, "t.py"]) == 0
    assert "kept this fix on this machine" in capsys.readouterr().err
    (tree / "t.py").write_text('import json\nprint(json.loadz("{}"))\n', encoding="utf-8")
    later = time.time() + 10_000
    monkeypatch.setattr(time, "time", lambda: later)
    assert main(["run", "--force-retry", "--cwd", str(tree), "--", sys.executable, "t.py"]) != 0
    assert "you already solved this" in capsys.readouterr().err
    real = subprocess.run([sys.executable, "t.py"], cwd=tree, capture_output=True, text=True)
    got = localfix.recall(command="python t.py", output=real.stderr, cwd=str(tree))
    assert got["hit"] and "json.loads" in got["fix"]["fix_b"]


def _plant_weak(store: Store, cwd: Path, err: str = ERR, fix: str = "PyYAML==6.0.2") -> str:
    fp = "ee" * 32
    payload = {
        "kind": "local_fix",
        "fp": fp,
        "err": err[:280],
        "command": "python app.py",
        "cwd": str(cwd),
        "fix_k": "pin",
        "fix_b": fix,
        "fix_withheld": False,
        "eval": "python app.py",
        "solve_s": 30,
        "ts": localfix._iso(),
    }
    store.put_draft("fix_" + fp[:24], fp, payload, payload["ts"])
    return fp


def test_mcp_and_cli_same_repo_weak_match_and_cross_repo_rules(tmp_path, capsys):
    repo = _git_repo(tmp_path / "repo")
    other = _git_repo(tmp_path / "other")
    store = _store(tmp_path)
    _plant_weak(store, repo)
    hit = _call(store, "claimidx_recall", {"error_text": ERR, "cwd": str(repo)})
    assert hit["hit"] is True and hit["match"] == "error" and hit["strength"] == "weak"
    assert "weaker match: same error text, not same fingerprint" in hit["text"]
    miss = _call(store, "claimidx_recall", {"error_text": ERR, "cwd": str(other)})
    # Planted fingerprint is not the computed one, and the repo differs: no hit.
    assert miss["hit"] is False and miss["reason"] == "no-match"
    # Cross-repo fingerprint hit: plant the *computed* fingerprint in repo, recall from other.
    key = localfix.failure_key(ERR, cwd=str(repo))
    assert key
    localfix.capture(ERR, fix="PyYAML==6.0.2", check="x", cwd=str(repo), store=store)
    exact = _call(store, "claimidx_recall", {"error_text": ERR, "cwd": str(other)})
    assert exact["hit"] is True and exact["match"] == "fingerprint" and exact["strength"] == "exact"
    assert main(["recall", ERR, "--cwd", str(other), "--fmt", "json"]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli["hit"] and cli["strength"] == "exact"


def test_capture_without_a_fix_does_not_wipe_a_kept_fix(tmp_path, capsys):
    """F1: a later check-only capture must keep the earlier fix body (41_overwrite_repro.sh)."""
    store = _store(tmp_path)
    err = "ModuleNotFoundError: No module named 'yaml'"
    first = localfix.capture(err, fix="PyYAML==6.0.2", check="python -c 'import yaml'", cwd=str(tmp_path), store=store)
    assert first["reason"] == "kept" and first["kept"]
    secret = "TOKEN=ghp_" + "a" * 36
    withheld = localfix.capture(err, fix=secret, check="x", cwd=str(tmp_path), store=store)
    assert withheld["reason"] == "withheld"
    assert localfix.recall(err, cwd=str(tmp_path), store=store)["fix"]["fix_b"] == "PyYAML==6.0.2"
    again = localfix.capture(err, check="true", cwd=str(tmp_path), store=store)
    assert again["reason"] == "reused" and again["kept"] and again["reused"]
    got = localfix.recall(err, cwd=str(tmp_path), store=store)
    assert got["hit"] and got["fix"]["fix_b"] == "PyYAML==6.0.2"
    assert got["fix"]["check"] == "python -c 'import yaml'"
    db = str(tmp_path / "index.sqlite")
    assert main(["--db", db, "capture", err, "--check", "true", "--cwd", str(tmp_path), "--fmt", "json"]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli["reason"] == "reused" and cli["reused"] is True
    assert localfix.recall(err, cwd=str(tmp_path), store=store)["fix"]["fix_b"] == "PyYAML==6.0.2"
    assert _call(store, "claimidx_capture", {"error_text": err, "check": "true", "cwd": str(tmp_path)})["reason"] == "reused"


def test_record_fix_does_not_wipe_a_kept_fix_with_an_empty_draft(tmp_path):
    store = _store(tmp_path)
    err = "ModuleNotFoundError: No module named 'yaml'"
    localfix.capture(err, fix="PyYAML==6.0.2", check="python -c 'import yaml'", cwd=str(tmp_path), store=store)
    key = localfix.failure_key(err, cwd=str(tmp_path))
    assert key
    rec = {"fp": key["fp"], "err": err, "command": "python app.py", "cwd": str(tmp_path), "ts": time.time()}
    saved = localfix.record_fix(store, rec, {"ok": False}, "python app.py")
    assert saved and saved.get("reused") and saved.get("fix_b") == "PyYAML==6.0.2"
    assert localfix.recall(err, cwd=str(tmp_path), store=store)["fix"]["fix_b"] == "PyYAML==6.0.2"


def test_recall_and_capture_reject_non_text_error_input(tmp_path):
    store = _store(tmp_path)
    bad = [123, 0, 4.2, float("nan"), ["err"], {"err": "x"}, object(), b"\xff\xfe\x00", "ok\x00no", b"ok\x00no"]
    for value in bad:
        rec = localfix.recall(value, store=store)  # type: ignore[arg-type]
        cap = localfix.capture(value, fix="PyYAML==6.0.2", check="x", store=store)  # type: ignore[arg-type]
        assert rec["reason"] == "no-error" and rec["hit"] is False, value
        assert cap["reason"] == "no-error" and cap["kept"] is False, value
        assert store.iter_drafts("fix_") == []
    # Valid UTF-8 bytes are accepted as text.
    kept = localfix.capture(b"ModuleNotFoundError: No module named 'yaml'", fix="PyYAML==6.0.2", check="x", cwd=str(tmp_path), store=store)
    assert kept["kept"] and kept["reason"] == "kept"
    hit = localfix.recall(b"ModuleNotFoundError: No module named 'yaml'", cwd=str(tmp_path), store=store)
    assert hit["hit"] and hit["fix"]["fix_b"] == "PyYAML==6.0.2"
    # A later non-text capture must not wipe it.
    assert localfix.capture(123, check="true", store=store)["reason"] == "no-error"
    assert localfix.recall("ModuleNotFoundError: No module named 'yaml'", cwd=str(tmp_path), store=store)["fix"]["fix_b"] == "PyYAML==6.0.2"


def test_cli_recall_and_capture_invalid_utf8_stdin_is_no_error(tmp_path: Path):
    """F6: invalid UTF-8 on stdin is no-error (same exit code as empty stdin), never reason:error."""
    db = str(tmp_path / "index.sqlite")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["CLAIMIDX_DB"] = db
    env["CLAIMIDX_CONFIG"] = str(tmp_path / "config.json")
    env["CLAIMIDX_OUTBOX"] = str(tmp_path / "outbox.jsonl")
    env["CLAIMIDX_LAST_FAILURE"] = str(tmp_path / "lf.json")
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir()
    base = [sys.executable, "-m", "claimidx", "--db", db, "--fmt", "json"]

    def pipe(args: list[str], blob: bytes) -> tuple[int, dict]:
        r = subprocess.run(base + args, input=blob, env=env, cwd=str(tmp_path), capture_output=True)
        assert r.returncode in (1, 2), r.stderr
        return r.returncode, json.loads(r.stdout.decode("utf-8"))

    empty_rc, empty = pipe(["recall"], b"")
    assert empty["reason"] == "no-error" and empty["ok"] is False
    rec_rc, rec = pipe(["recall"], b"\xff\xfe")
    assert rec["reason"] == "no-error" and rec["hit"] is False and rec["ok"] is False, rec
    assert rec_rc == empty_rc
    cap_rc, cap = pipe(["capture", "--fix", "X=1", "--check", "true"], b"\xff\xfe")
    assert cap["reason"] == "no-error" and cap["kept"] is False and cap["ok"] is False, cap
    assert cap_rc == 2
