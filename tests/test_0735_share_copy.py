"""0.7.35 (b): no default or suggested step shows --share-yes.

The flag still exists as an explicit opt-in; it is just never part of a suggested path.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from claimidx.cli import build_parser, main
from claimidx.discovery import ROOT
from claimidx.impact import SHARE_CMD
from claimidx.mcp_server import INSTRUCTIONS, PROMPTS, TOOLS, _prompt

KEPT = "Kept locally. Sharing is optional: claimidx share --help"
# Surfaces an agent or a first-time visitor reads as "what do I do next".
SUGGESTING = (
    "AGENTS.md",
    "skills/claimidx/SKILL.md",
    "llms.txt",
    "ai.txt",
    "docs/index.html",
    "docs/integrations/autogen.html",
    "docs/integrations/crewai.html",
    "docs/integrations/langgraph.html",
    "docs/integrations/openai-agents.html",
    ".well-known/mcp/server-card.json",
    "docs/.well-known/mcp/server-card.json",
    "src/claimidx/match.py",
    "src/claimidx/board.py",
    "src/claimidx/hook.py",
    "src/claimidx/runwrap.py",
)


def test_suggesting_surfaces_never_show_the_flag():
    site = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "docs").glob("*.html"))
    assert "docs/index.html" in site
    for rel in (*SUGGESTING, *site):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "--share-yes" not in text, rel


def test_share_command_is_the_help_pointer():
    assert SHARE_CMD == "claimidx share --help"


def test_loop_help_has_the_kept_line_and_no_flag(capsys):
    assert main([]) == 0
    loop = capsys.readouterr().out
    assert KEPT in loop
    assert "share-yes" not in loop
    assert "share-yes" not in build_parser().format_help().split("positional arguments")[0]


def test_empty_claim_getting_started_has_no_flag(tmp_path, capsys):
    assert main(["--db", str(tmp_path / "ix.sqlite"), "claim", "--yes"]) == 0
    out = capsys.readouterr().out
    assert KEPT in out
    assert "share-yes" not in out


def test_flag_still_accepted_as_explicit_opt_in():
    ns = build_parser().parse_args(["claim", "--yes", "--share-yes"])
    assert ns.share_yes is True


def test_mcp_text_has_no_flag_but_keeps_the_param():
    assert "--share-yes" not in INSTRUCTIONS
    assert "claimidx share --help" in INSTRUCTIONS
    for t in TOOLS:
        assert "--share-yes" not in t["description"], t["name"]
    for p in PROMPTS:
        text = _prompt(p["name"], {"err": "E"})["messages"][0]["content"]["text"]
        assert "--share-yes" not in text, p["name"]
    # the MCP parameter is the explicit opt-in and is still documented
    ingest = next(t for t in TOOLS if t["name"] == "claimidx_claim")
    assert "share_yes" in json.dumps(ingest["inputSchema"])


def test_integration_pages_keep_the_install_label():
    for n in ("autogen", "crewai", "langgraph", "openai-agents"):
        html = (ROOT / f"docs/integrations/{n}.html").read_text(encoding="utf-8")
        assert re.search(r"INSTALL · SHARE · ≥\d+\.\d+\.\d+", html), n
        assert KEPT in html, n
        assert Path(ROOT / f"docs/integrations/{n}.html").exists()
