"""A Windows working directory is one loop task whatever its case or separators (the file system ignores case)."""

from __future__ import annotations

import os
import types
from pathlib import Path

import pytest

from claimidx import loopkey
from claimidx.loopkey import canon_path, loop_key, loop_task
from claimidx.store import Store

VARIANTS = [
    r"c:\users\administrator\proj",
    r"C:\Users\Administrator\proj",
    "C:/Users/Administrator/proj",
    "c:/USERS/administrator/proj/",
    r"C:\Users\Administrator\proj\\",
    r"C:\Users\Administrator\other\..\proj",
]


@pytest.fixture(autouse=True)
def _no_task_env(monkeypatch):
    monkeypatch.delenv("CLAIMIDX_TASK", raising=False)
    monkeypatch.delenv("CLAIMIDX_SESSION", raising=False)


def test_every_spelling_of_a_windows_cwd_is_one_task():
    assert len({loop_task(v) for v in VARIANTS}) == 1
    assert len({canon_path(v) for v in VARIANTS}) == 1
    assert loop_task(r"C:\Users\Administrator\proj") != loop_task(r"C:\Users\Administrator\proj2")
    assert loop_task(r"D:\Users\Administrator\proj") != loop_task(r"C:\Users\Administrator\proj")


def test_the_try_counter_does_not_reset_when_the_cwd_case_changes(tmp_path: Path):
    store = Store(tmp_path / "ix.sqlite")
    key = loop_key("ModuleNotFoundError: x", "py t.py", 1, "ModuleNotFoundError: x")
    seen = []
    for cwd in (VARIANTS[0], VARIANTS[1], VARIANTS[0], VARIANTS[2]):
        got = store.loop_bump(key, task=loop_task(cwd), fp="fp", command="py t.py", artifact="a")
        seen.append(got["tries"])
    assert seen == [1, 2, 3, 4]  # the COO run saw 1, 1, 2 before: lower-case cwd was a separate loop


def test_same_repo_ignores_windows_case_and_never_probes_the_posix_cwd():
    from claimidx.localfix import same_repo, work_root

    assert same_repo(VARIANTS[0], VARIANTS[1])
    assert not same_repo(r"C:\a\x", r"D:\b\y")  # used to be True from any non-Windows OS
    assert work_root(r"C:\a\x") == r"C:\a\x"


def test_on_windows_the_path_is_resolved_then_case_folded(monkeypatch):
    shim = types.SimpleNamespace(
        name="nt",
        path=types.SimpleNamespace(**{k: getattr(os.path, k) for k in dir(os.path) if not k.startswith("__")}),
        environ=os.environ,
        getcwd=lambda: r"C:\Users\Administrator\proj",
    )
    shim.path.realpath = lambda p: p.replace("PROGRA~1", "Program Files")
    monkeypatch.setattr(loopkey, "os", shim)
    assert canon_path(r"c:\PROGRA~1\App") == canon_path(r"C:\program files\app")
    assert loop_task(None) == loop_task(r"c:\USERS\administrator\PROJ")  # the process cwd, as COO's lower-case run
    assert canon_path("c:\\") == "c:\\"
    assert canon_path(r"\\Server\Share\Dir") == canon_path(r"\\SERVER\share\dir")


def test_posix_paths_keep_their_case():
    assert canon_path("/tmp/A/b") != canon_path("/tmp/a/b")
    assert canon_path("/tmp/a/b/") == canon_path("/tmp/a/b")
