"""0.7.37 (3): quoted and unquoted spellings of one failure meet at lookup (q1); no stored fp changes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claimidx import localfix, privsync
from claimidx.fingerprint import (
    classify,
    fingerprint,
    fingerprint_accepted,
    fingerprint_q1,
    fingerprints,
    same_fingerprint,
    same_fingerprint_alias,
)
from claimidx.match import annotate, similarity
from claimidx.models import Claim, EvalSpec, Fix
from claimidx.store import Store

PLAIN = "Exception calling Replace with 3 argument(s): The path is not of a legal form."
QUOTED = 'Exception calling "Replace" with "3" argument(s): "The path is not of a legal form."'


def _fp(err: str, **env) -> str:
    return fingerprint(err=err, cls=classify(err), eco=env.get("eco", "other"), rt=env.get("rt", ""), dep=env.get("dep", []))


def test_the_pc_pair_shares_one_q1_and_keeps_both_fingerprints():
    # Golden: the two kept fixes on Joe's PC (pc_kept_fixes.csv) keep their fingerprints byte for byte.
    assert _fp(PLAIN)[:12] == "f71de0a92bd4"
    assert _fp(QUOTED)[:12] == "6acecff4f69e"
    qa = fingerprint_q1(err=PLAIN, cls=classify(PLAIN), eco="other")
    qb = fingerprint_q1(err=QUOTED, cls=classify(QUOTED), eco="other")
    assert qa == qb and qa[:12] == "a5b135bd87aa"
    assert not same_fingerprint(query_err=PLAIN, query_cls=classify(PLAIN), query_eco="other", claim_err=QUOTED, claim_cls=classify(QUOTED), claim_eco="other")
    assert same_fingerprint_alias(
        query_err=PLAIN, query_cls=classify(PLAIN), query_eco="other", claim_err=QUOTED, claim_cls=classify(QUOTED), claim_eco="other"
    )


def test_q1_never_enters_the_accepted_set():
    for err in (PLAIN, QUOTED):
        cls = classify(err)
        q1 = fingerprint_q1(err=err, cls=cls, eco="other")
        assert q1 not in fingerprints(err=err, cls=cls, eco="other")
        assert not fingerprint_accepted(q1, err=err, cls=cls, eco="other")
    other_q1 = fingerprint_q1(err=PLAIN, cls=classify(PLAIN), eco="other")
    assert not fingerprint_accepted(other_q1, err=QUOTED, cls=classify(QUOTED), eco="other")


@pytest.mark.parametrize(
    "a,b",
    [
        ("No module named 'alpha'", "No module named 'beta'"),
        ("ModuleNotFoundError: No module named 'a'", "ModuleNotFoundError: No module named 'b'"),
        ('KeyError: "x"', 'KeyError: "y"'),
        ("TypeError: boom", "TypeError: boom"),  # no quotes at all: q1 adds nothing
    ],
)
def test_different_quoted_words_never_alias(a, b):
    assert not same_fingerprint_alias(query_err=a, query_cls=classify(a), claim_err=b, claim_cls=classify(b))


def test_another_env_never_aliases():
    assert not same_fingerprint_alias(
        query_err=PLAIN, query_cls=classify(PLAIN), query_eco="py", claim_err=QUOTED, claim_cls=classify(QUOTED), claim_eco="other"
    )


def _keep(st: Store, err: str, *, synced: bool = False, cwd: str = "/tmp/a") -> dict:
    rec = {"fp": _fp(err), "err": err, "command": "pwsh ./build.ps1", "cwd": cwd, "first_ts": 1}
    got = localfix.record_fix(st, rec, {"ok": True, "fix_k": "patch", "fix_b": "+fixed", "eval": "pwsh ./build.ps1"}, "pwsh ./build.ps1", now=10)
    assert got
    if synced:
        row = st.get_draft(localfix._rid(rec["fp"]))
        st.put_draft(localfix._rid(rec["fp"]), rec["fp"], {**row, "synced": True, "cwd": ""}, row["ts"])
    return got


@pytest.mark.parametrize("kept,asked", [(PLAIN, QUOTED), (QUOTED, PLAIN)])
@pytest.mark.parametrize("synced", [False, True])
def test_a_kept_fix_recalls_on_the_other_spelling(tmp_path: Path, kept, asked, synced):
    st = Store(tmp_path / "ix.sqlite")
    _keep(st, kept, synced=synced)
    env = {"eco": "other", "rt": "", "dep": []}
    got = localfix.recall_fp(st, _fp(asked), err=asked, cwd="/tmp/b", env=env)
    assert got and got["match"] == "alias" and got["strength"] == "exact"
    assert got["fp"] == _fp(kept)  # the kept record is unchanged
    # Without the env (old callers) there is no alias.
    assert localfix.recall_fp(st, _fp(asked), err=asked, cwd="/tmp/b") is None
    # Another env never aliases.
    assert localfix.recall_fp(st, _fp(asked, eco="py"), err=asked, cwd="/tmp/b", env={**env, "eco": "py"}) is None


def _claim(err: str) -> Claim:
    from claimidx.fingerprint import normalize_error

    return Claim(
        fp=_fp(err),
        cls=classify(err),
        err=normalize_error(err),
        eco="other",
        rt="",
        dep=[],
        fix=Fix(k="config", b="use a full path"),
        eval=EvalSpec(cmd='python -c "import json"', expect=0),
        own="did:claimidx:test",
    )


def test_a_claim_hit_is_marked_alias_and_ranks_as_a_hit():
    claim = _claim(PLAIN)  # stored text keeps the words: an unquoted original
    q = {"err": QUOTED, "cls": classify(QUOTED), "eco": "other", "rt": "", "dep": [], "fp": _fp(QUOTED)}
    sim = similarity(q, claim)
    assert sim == 1.0
    assert annotate(q, claim, sim)["match"] == "alias"
    exact_q = {**q, "err": PLAIN, "cls": classify(PLAIN), "fp": _fp(PLAIN)}
    assert annotate(exact_q, claim, similarity(exact_q, claim))["match"] == "exact"


def test_stored_claim_bytes_and_fp_are_unchanged():
    claim = _claim(QUOTED)
    before = claim.model_dump_json()
    q = {"err": PLAIN, "cls": classify(PLAIN), "eco": "other", "rt": "", "dep": [], "fp": _fp(PLAIN)}
    similarity(q, claim)
    annotate(q, claim, 1.0)
    assert claim.model_dump_json() == before
    assert claim.fp == _fp(QUOTED)


def test_private_sync_payload_is_unchanged():
    assert privsync._FIELDS == ("fp", "err", "command", "fix_k", "fix_b", "eval", "solve_s", "ts", "fix_withheld")
    src = Path(privsync.__file__).read_text(encoding="utf-8")
    assert '"v": 1' in src and "q1" not in src


def test_commons_snapshot_fingerprints_are_unchanged():
    p = Path("/workspace/plan-0737/data/commons-claims.json")
    if not p.exists():
        pytest.skip("local commons copy not present")
    rows = json.loads(p.read_text(encoding="utf-8"))
    accepted = sum(
        fingerprint_accepted(c["fp"], err=c["err"], cls=c.get("cls", ""), eco=c.get("eco", ""), rt=c.get("rt", ""), dep=c.get("dep") or []) for c in rows
    )
    assert accepted == len(rows) - 1  # cix_23fb9d61fa06544d was not reproducible before 0.7.37 either
