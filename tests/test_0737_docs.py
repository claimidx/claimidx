"""0.7.37 release docs: one v0.7.37 row in every copy, the MCP never-mint wording, and >=0.7.37 pins."""

from __future__ import annotations

from claimidx import __version__
from claimidx.discovery import ROOT


def test_the_0737_row_is_in_every_copy():
    assert __version__ == "0.7.37"
    rows = []
    for rel in ("README.md", "llms-full.txt", "docs/llms-full.txt"):
        got = [ln for ln in (ROOT / rel).read_text(encoding="utf-8").splitlines() if ln.startswith("- v0.7.37 ")]
        assert len(got) == 1, rel
        rows.append(got[0])
    assert rows[0] == rows[1] == rows[2]
    row = rows[0]
    for needle in ('match: "alias"', "claimidx stats", "CLAIMIDX_USAGE_LOG=0", "never mint", "Additive only", "`v: 1`"):
        assert needle in row, needle
    assert "Claimidx" not in row


def test_mcp_docs_no_longer_promise_auto_mint():
    for rel in ("server.json", "glama.json", "llms.txt"):
        body = (ROOT / rel).read_text(encoding="utf-8")
        assert "auto-mint" not in body, rel
    assert 'pip install -U "claimidx[server]>=0.7.37"' in (ROOT / "AGENTS.md").read_text(encoding="utf-8")
