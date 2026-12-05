"""F5: the loop guard's tree digest uses the recipe binding (`ProofBinding.source="loop"`), not only git."""

from __future__ import annotations

import json
import typing
from pathlib import Path

import pytest
from pydantic import ValidationError

from claimidx import graph, loopkey
from claimidx.binding import compute_binding
from claimidx.graph import ProofBinding

ROOT = Path(__file__).resolve().parents[1]


def test_loop_source_is_accepted_and_others_are_not():
    arts = [{"path": "app.py", "hex": "0" * 64}]
    assert ProofBinding(artifacts=arts, source="loop").source == "loop"
    assert ProofBinding(artifacts=arts).source == "ingest"
    with pytest.raises(ValidationError):
        ProofBinding(artifacts=arts, source="replay")
    assert typing.get_args(graph.ProofBinding.model_fields["source"].annotation) == ("ingest", "first-replay", "loop")


def test_compute_binding_with_loop_source(tmp_path):
    (tmp_path / "app.py").write_text("print(1)\n", encoding="utf-8")
    b = compute_binding("python app.py", tmp_path, source="loop")
    assert b is not None and b.source == "loop" and [a.path for a in b.artifacts] == ["app.py"]


def test_artifact_digest_tracks_bound_file_without_git(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("print(1)\n", encoding="utf-8")
    monkeypatch.setattr(loopkey, "_git_artifact", lambda cwd: "git-fallback")
    d1 = loopkey.artifact_digest("python app.py", str(tmp_path))
    assert d1 and d1 != "git-fallback"  # before F5 the ValidationError was swallowed and this fell back to git
    assert loopkey.artifact_digest("python app.py", str(tmp_path)) == d1
    (tmp_path / "app.py").write_text("print(2)\n", encoding="utf-8")
    assert loopkey.artifact_digest("python app.py", str(tmp_path)) != d1


def test_checked_in_schema_lists_loop_and_is_fresh():
    schema = json.loads((ROOT / "schema" / "protocol.v2.json").read_text(encoding="utf-8"))
    enum = schema["$defs"]["ProofBinding"]["properties"]["source"]["enum"]
    assert enum == ["ingest", "first-replay", "loop"]
