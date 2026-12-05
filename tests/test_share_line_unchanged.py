"""Regression: the line after a kept fix is exactly 0.7.33's, with no show-once logic and no new off switch."""

from __future__ import annotations

import re
from pathlib import Path

from claimidx import hook, privsync
from claimidx.hook import SENSOR_KEPT_LINE, _record_claim_hint

LINE = "Kept locally. Sharing is optional: claimidx share --help"


def test_kept_line_is_byte_identical_to_0733():
    assert SENSOR_KEPT_LINE == LINE
    assert _record_claim_hint() == LINE
    assert _record_claim_hint() == LINE  # every time, not once


def test_no_show_once_or_new_switch_around_the_kept_line(monkeypatch):
    for k in ("CLAIMIDX_SHARE_HINT", "CLAIMIDX_SHARE_HINT_ONCE", "CLAIMIDX_NO_SHARE_HINT", "CLAIMIDX_QUIET"):
        monkeypatch.setenv(k, "0")
    assert _record_claim_hint() == LINE
    src = Path(hook.__file__).read_text(encoding="utf-8")
    assert not re.search(r"CLAIMIDX_[A-Z_]*SHARE_HINT", src)
    assert not re.search(r"(?i)hint[_ ]?(shown|once|seen)", src)


def test_private_sync_never_prints_a_share_line():
    src = Path(privsync.__file__).read_text(encoding="utf-8")
    assert "share --help" not in src and "share-yes" not in src
