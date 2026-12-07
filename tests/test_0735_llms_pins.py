"""/llms.txt and its copies carry the current install pin; sync_docs.py stamps and checks every one of them."""

from __future__ import annotations

import importlib.util
import re

from claimidx import __version__
from claimidx.discovery import ROOT

PIN = re.compile(r"claimidx\[server\](?:>=|&gt;=)(\d+\.\d+\.\d+)")


def _sync():
    spec = importlib.util.spec_from_file_location("sync_docs", ROOT / "scripts" / "sync_docs.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_install_pin_in_llms_txt_is_the_package_version():
    pins = PIN.findall((ROOT / "llms.txt").read_text(encoding="utf-8"))
    assert len(pins) >= 2
    assert set(pins) == {__version__}


def test_the_site_copies_of_llms_txt_are_the_same_document():
    body = (ROOT / "llms.txt").read_text(encoding="utf-8")
    for rel in ("docs/llms.txt", "docs/.well-known/llms.txt"):
        assert (ROOT / rel).read_text(encoding="utf-8") == body, rel


def test_sync_docs_stamps_every_llms_pin_not_only_the_use_line():
    mod = _sync()
    stale = (ROOT / "llms.txt").read_text(encoding="utf-8")
    stale = PIN.sub(lambda m: m.group(0).rsplit("=", 1)[0] + "=0.0.1", stale)
    stale = re.sub(r"Use \d+\.\d+\.\d+\+", "Use 0.0.1+", stale)
    for rel, pattern in mod.VERSION_STAMPS:
        if rel == "llms.txt":
            stale = re.sub(pattern, lambda m: m.group(0)[: m.start(1) - m.start(0)] + __version__ + m.group(0)[m.end(1) - m.start(0) :], stale)
    assert "0.0.1" not in stale
    assert set(PIN.findall(stale)) == {__version__}


def test_no_current_install_command_anywhere_pins_an_older_release():
    """The class of bug behind the 0.7.31 pin: a pin the stamper did not know about. Changelog rows are history."""
    skip_dirs = {".git", "INTERNAL", "data", "tests", "scratch", "node_modules", "build", "dist"}
    bad: list[str] = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in {".md", ".txt", ".json", ".html", ".sh", ".toml"}:
            continue
        rel = path.relative_to(ROOT)
        if set(rel.parts) & skip_dirs or rel.parts[0].startswith(".git") and rel.parts[0] != ".github":
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if re.match(r"\s*-\s+v\d+\.\d+\.\d+", line):  # a changelog row: history, not a current pin
                continue
            for pin in PIN.findall(line):
                if pin != __version__:
                    bad.append(f"{rel.as_posix()}:{n}: {pin}")
    assert bad == []
