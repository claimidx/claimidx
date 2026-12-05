"""With an unreadable local index, claimidx_recall/capture say so (isError), never 'no fix kept'."""

from __future__ import annotations

import pytest

from claimidx import mcp_server as m


@pytest.mark.parametrize("tool", ["claimidx_recall", "claimidx_capture", "claimidx_doctor", "claimidx_session"])
def test_unreadable_index_is_a_clean_tool_error(tool, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_CONFIG", str(tmp_path / "c.json"))
    st = m._UnreadableStore("local index unreadable (DatabaseError: x); run claimidx doctor")
    args = {"error_text": "E: boom", "fix": "a==1"} if tool in {"claimidx_recall", "claimidx_capture"} else {}
    r = m.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}, st)
    assert r["result"]["isError"] is True
    text = r["result"]["content"][0]["text"]
    assert "local index unreadable" in text and "claimidx doctor" in text and "No fix kept" not in text
