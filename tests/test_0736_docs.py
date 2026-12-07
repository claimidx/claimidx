"""0.7.36 (F2): the v0.7.35 changelog row no longer claims loop rows travel over private sync."""

from __future__ import annotations

from claimidx.discovery import ROOT

WRONG = ("private-sync merge", "never lowers", "both end at")


def _row(rel: str) -> str:
    rows = [ln for ln in (ROOT / rel).read_text(encoding="utf-8").splitlines() if ln.startswith("- v0.7.35 ")]
    assert len(rows) == 1, (rel, len(rows))
    return rows[0]


def test_v0735_row_is_corrected_everywhere():
    for rel in ("README.md", "llms-full.txt", "docs/llms-full.txt"):
        row = _row(rel)
        for bad in WRONG:
            assert bad not in row, (rel, bad)
        assert "Loop rows stay on this machine and do not travel over private sync" in row, rel
        assert "the higher tries are kept" in row, rel
        assert "`join` takes the code or `-`" in row and "`--code-file PATH` reads a file" in row, rel


def test_the_three_copies_carry_the_same_row():
    assert _row("README.md") == _row("llms-full.txt") == _row("docs/llms-full.txt")


def test_llms_txt_carries_one_version_in_both_places():
    """A file with two version stamps keeps both (sync_docs once let the second discard the first)."""
    import re

    from claimidx import __version__

    for rel in ("llms.txt", "docs/llms.txt", "docs/.well-known/llms.txt"):
        body = (ROOT / rel).read_text(encoding="utf-8")
        assert set(re.findall(r"claimidx\[server\]>=(\d+\.\d+\.\d+)", body)) == {__version__}, rel
        assert set(re.findall(r"Use (\d+\.\d+\.\d+)\+", body)) == {__version__}, rel


def test_the_0736_row_is_in_every_copy_and_names_what_shipped():
    from claimidx import __version__

    assert tuple(int(x) for x in __version__.split(".")[:3]) >= (0, 7, 36)
    for rel in ("README.md", "llms-full.txt", "docs/llms-full.txt"):
        rows = [ln for ln in (ROOT / rel).read_text(encoding="utf-8").splitlines() if ln.startswith("- v0.7.36 ")]
        assert len(rows) == 1, rel
        row = rows[0]
        for needle in (
            "Kept locally. Sharing is optional: claimidx share --help",
            "`path_b.next`",
            "stale",
            "`--code-file`",
            "`--reason TEXT`",
            "Additive only",
        ):
            assert needle in row, (rel, needle)
        assert "Claimidx" not in row
