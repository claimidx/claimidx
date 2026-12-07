"""What the agent should never have to type: ecosystem, runtime, and the last failure.

`infer_env(cwd)` reads tree markers and the executing interpreters so `eco`
and `rt` default correctly. `remember_failure` / `last_failure` let the hook
leave the error behind for `claimidx claim`, so the claim can be drafted
without re-pasting anything. Both are best-effort and fail open.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_ECO_MARKERS: list[tuple[str, tuple[str, ...]]] = [
    ("npm", ("package.json",)),
    ("py", ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile", "uv.lock")),
    ("go", ("go.mod", "go.work")),
    ("rust", ("Cargo.toml",)),
    ("java", ("pom.xml", "build.gradle", "build.gradle.kts")),
    ("php", ("composer.json",)),
    ("ruby", ("Gemfile",)),
]
_ECO_BY_ERR = {
    "npm": ("npm err", "cannot find module '", "node_modules", "eresolve", "typeerror: cannot read propert"),  # node quotes the module
    "py": ("traceback (most recent call last)", "modulenotfounderror", "no module named", "importerror", "pip "),
    "go": ("go: ", "go.mod", "undefined:", "no required module provides package", "cannot find package"),
    "rust": ("cargo", "error[e", "unresolved import", "can't find crate", "undeclared crate", "cannot find module or crate", "cannot find crate"),
    "java": ("error: package ", "could not find artifact", "failed to execute goal", "could not resolve dependencies", "required by:", "gradle", "maven"),
}


def _tree_eco(cwd: Path) -> str:
    found: list[str] = []
    for eco, names in _ECO_MARKERS:
        if any((cwd / n).exists() for n in names):
            found.append(eco)
    if not found:
        return ""
    # Mixed trees: prefer the ecosystem whose lockfile is present.
    if "py" in found and "npm" in found:
        return "npm" if (cwd / "package-lock.json").exists() or (cwd / "pnpm-lock.yaml").exists() else "py"
    return found[0]


def _err_eco(err: str) -> str:
    low = (err or "").lower()
    for eco, needles in _ECO_BY_ERR.items():
        if any(n in low for n in needles):
            return eco
    return ""


def _py_rt() -> str:
    v = sys.version_info
    return f"py@{v.major}.{v.minor}"


def _node_rt() -> str:
    exe = shutil.which("node")
    if not exe:
        return ""
    from .sandbox import _observe_node

    return _observe_node(exe)


def infer_env(cwd: str | os.PathLike[str] | None = None, *, err: str = "") -> dict[str, str]:
    """Best guess for eco and rt. Empty strings when nothing is knowable."""
    root = Path(cwd or os.getcwd())
    # The error text outranks the tree: an npm error in a python monorepo is still npm.
    eco = _err_eco(err) or _tree_eco(root)
    rt = ""
    if eco == "py":
        rt = _py_rt()
    elif eco == "npm":
        rt = _node_rt()
    elif eco == "go":
        rt = _go_rt()
    elif eco == "rust":
        rt = _rust_rt()
    elif eco == "java":
        rt = _java_rt()
    return {"eco": eco, "rt": rt, "cwd": str(root)}


def _tool_version(argv: list[str], pattern: str, label: str) -> str:
    """`label@X.Y` from a toolchain's version banner (stdout or stderr), "" when absent."""
    if not shutil.which(argv[0]):
        return ""
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    m = re.search(pattern, (proc.stdout or "") + "\n" + (proc.stderr or ""))
    return f"{label}@{m.group(1)}" if m else ""


def _go_rt() -> str:
    return _tool_version(["go", "version"], r"go(\d+\.\d+)", "go")


def _rust_rt() -> str:
    return _tool_version(["rustc", "--version"], r"rustc (\d+\.\d+)", "rust")


def _java_rt() -> str:
    return _tool_version(["java", "-version"], r"version \"(\d+)", "java")


_SITE_FRAME = re.compile(r"""[\\/]site-packages[\\/]([A-Za-z0-9_]+)[\\/]""")
_NODE_FRAME = re.compile(r"""[\\/]node_modules[\\/](@[A-Za-z0-9_.-]+[\\/][A-Za-z0-9_.-]+|[A-Za-z0-9_.-]+)[\\/]""")
_RUNNER_PKGS = {"_pytest", "pytest", "pluggy", "unittest", "nose", "coverage", "pip", "setuptools", "importlib_metadata", "typing_extensions"}


def deps_from_traceback(text: str, cwd: str | os.PathLike[str] | None = None, eco: str = "") -> list[str]:
    """The package the deepest traceback frame lives in, as an installed `name@ver` pin.

    Only the raising package: an error surfacing through pytest and pluggy
    frames is not about pytest. Empty when no third-party frame raised.
    """
    if not text:
        return []
    root = Path(cwd or os.getcwd())
    if eco in {"npm", "node"}:
        names = [m.group(1) for m in _NODE_FRAME.finditer(text)]
        for name in reversed(names):
            pkg = root / "node_modules" / name / "package.json"
            try:
                ver = json.loads(pkg.read_text(encoding="utf-8")).get("version")
            except (OSError, ValueError):
                continue
            if ver:
                return [f"{name}@{ver}"]
        return []
    names = [m.group(1) for m in _SITE_FRAME.finditer(text) if m.group(1) not in _RUNNER_PKGS]
    if not names:
        return []
    deepest = names[-1]
    from .sandbox import project_python

    py = project_python(root) or sys.executable
    code = (
        "import json,sys\nfrom importlib.metadata import packages_distributions, version\n"
        "n=sys.argv[1]; out=''\n"
        "for d in (packages_distributions().get(n) or []):\n"
        "    try: out=d+'@'+version(d); break\n"
        "    except Exception: pass\n"
        "print(out)"
    )
    try:
        proc = subprocess.run([py, "-c", code, deepest], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    pin = (proc.stdout or "").strip()
    return [pin] if proc.returncode == 0 and pin else []


def tree_eval(cwd: str | os.PathLike[str] | None, eco: str = "") -> str:
    """The tree's own check, when it has one: npm test, pytest, tsc, go build, cargo check. "" otherwise."""
    root = Path(cwd or os.getcwd())
    pkg = root / "package.json"
    if pkg.exists():
        try:
            scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError):
            scripts = {}
        if (root / "tsconfig.json").exists() and (root / "node_modules" / ".bin" / "tsc").exists():
            return "npx tsc --noEmit"
        if "test" in scripts and "no test specified" not in str(scripts.get("test")):
            return "npm test"
        if "build" in scripts:
            return "npm run build"
    if eco in ("", "py"):
        if (
            any((root / m).exists() for m in ("pytest.ini", "conftest.py", "tests", "test"))
            or (root / "pyproject.toml").exists()
            and "pytest" in (root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
        ):
            return "python -m pytest -q"  # the interpreter puts cwd on sys.path; a bare `pytest` in an uninstalled tree does not
    if (root / "go.mod").exists():
        return "go build ./..."
    if (root / "Cargo.toml").exists():
        return "cargo check"
    if (root / "pom.xml").exists():
        return "mvn -q compile"
    if (root / "build.gradle").exists() or (root / "build.gradle.kts").exists():
        return "gradle -q compileJava"
    return ""


def installed_version(name: str, eco: str = "", cwd: str | os.PathLike[str] | None = None) -> str:
    """`name@ver` for an installed dependency, or "" when unknown.

    Python versions are read from the tree's own venv when it has one — that
    is the interpreter the claim is about — and only then from this process.
    """
    if not name:
        return ""
    root = Path(cwd or os.getcwd())
    if eco in {"npm", "node"} or name.startswith("@"):
        pkg = root / "node_modules" / name / "package.json"
        try:
            ver = json.loads(pkg.read_text(encoding="utf-8")).get("version")
        except (OSError, ValueError):
            return ""
        return f"{name}@{ver}" if ver else ""
    if eco == "go":
        return _go_module_version(name, root)
    if eco == "rust":
        return _cargo_lock_version(name, root)
    if eco == "java":
        return _java_coordinate_version(name, root)
    from .sandbox import project_python

    own = project_python(root)
    if own:
        try:
            proc = subprocess.run(
                [own, "-c", _DIST_VERSION_CODE, name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return _dist_version(name)


def _go_module_version(pkg: str, root: Path) -> str:
    """`module@version` providing a Go package path, via the tree's `go list`. "" when unknown or std."""
    pkg = pkg.split("@", 1)[0]
    if not shutil.which("go") or not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_./~-]*$", pkg):
        return ""
    try:
        proc = subprocess.run(
            ["go", "list", "-f", "{{if .Module}}{{.Module.Path}}@{{.Module.Version}}{{end}}", pkg],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    out = (proc.stdout or "").strip()
    return out if proc.returncode == 0 and "@" in out and not out.endswith("@") else ""


def _cargo_lock_version(crate: str, root: Path) -> str:
    """`crate@version` from Cargo.lock. "" when the lockfile lacks it."""
    import tomllib

    crate = crate.split("@", 1)[0]
    try:
        data = tomllib.loads((root / "Cargo.lock").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    for pkg in data.get("package") or []:
        if isinstance(pkg, dict) and pkg.get("name") == crate and pkg.get("version"):
            return f"{crate}@{pkg['version']}"
    return ""


_POM_DEP = re.compile(r"<dependency>(.*?)</dependency>", re.S)


def _java_coordinate_version(coord: str, root: Path) -> str:
    """`group:artifact@version` as pinned in pom.xml or build.gradle(.kts). "" when absent or a property."""
    coord = coord.split("@", 1)[0]
    if coord.count(":") != 1:
        return ""
    group, artifact = coord.split(":")
    pom = root / "pom.xml"
    if pom.is_file():
        try:
            text = pom.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        for block in _POM_DEP.findall(text):
            g = re.search(r"<groupId>\s*([^<\s]+)\s*</groupId>", block)
            a = re.search(r"<artifactId>\s*([^<\s]+)\s*</artifactId>", block)
            v = re.search(r"<version>\s*([^<\s]+)\s*</version>", block)
            if g and a and g.group(1) == group and a.group(1) == artifact and v and not v.group(1).startswith("$"):
                return f"{coord}@{v.group(1)}"
    for name in ("build.gradle.kts", "build.gradle"):
        f = root / name
        if not f.is_file():
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = re.search(r"[\"']" + re.escape(coord) + r":([^\"'\s:]+)[\"']", text)
        if m and not m.group(1).startswith("$"):
            return f"{coord}@{m.group(1)}"
    return ""


# `import yaml` is provided by PyYAML: a pin names what pip installs, not the module.
# Try the name as a distribution first, then map it as an import name.
_DIST_VERSION_CODE = (
    "import sys\n"
    "from importlib.metadata import packages_distributions, version\n"
    "n = sys.argv[1]\n"
    "try:\n"
    "    print(n + '@' + version(n))\n"
    "except Exception:\n"
    "    for d in packages_distributions().get(n) or []:\n"
    "        try:\n"
    "            print(d + '@' + version(d)); break\n"
    "        except Exception:\n"
    "            pass\n"
)


def _dist_version(name: str) -> str:
    """`Dist@ver` from this interpreter: `name` as a distribution, else as an import name."""
    from importlib.metadata import packages_distributions, version

    try:
        return f"{name}@{version(name)}"
    except Exception:
        pass
    try:
        dists = packages_distributions().get(name) or []
    except Exception:
        return ""
    for d in dists:
        try:
            return f"{d}@{version(d)}"
        except Exception:
            continue
    return ""


# --- last failure ---------------------------------------------------------


def last_failure_path() -> Path:
    override = os.environ.get("CLAIMIDX_LAST_FAILURE")
    if override:
        return Path(override)
    from .config import config_path

    return config_path().parent / "last_failure.json"


_PY_EXE = re.compile(r"(?i)(?:^|[/\\])(?:python(?:\d+(?:\.\d+)*)?|pythonw)(?:\.exe)?$")


def is_lang_interpreter(path: str) -> bool:
    """True when `path` is a python or node executable, not cargo/mvn/etc."""
    raw = (path or "").strip()
    if not raw:
        return False
    base = os.path.basename(raw).lower()
    return bool(_PY_EXE.search(raw) or base.startswith("python") or base in {"node", "node.exe", "nodejs"})


def is_uv_managed_interpreter(path: str) -> bool:
    """True when `path` looks like a uv-managed interpreter or a uv venv python.

    Used when the captured binary is already gone, so we inspect the path
    (and a leftover pyvenv.cfg, if readable) rather than running the interpreter.
    """
    raw = (path or "").strip()
    if not raw:
        return False
    lower = raw.replace("\\", "/").lower()
    if "/uv/python/" in lower or "/share/uv/" in lower or "/uv/venvs/" in lower or "/uv/tools/" in lower:
        return True
    try:
        from pathlib import Path as _P

        p = _P(raw)
        for cfg in (p.parent / "pyvenv.cfg", p.parent.parent / "pyvenv.cfg"):
            if cfg.is_file() and "uv" in cfg.read_text(encoding="utf-8", errors="replace").lower():
                return True
    except OSError:
        return False
    return False


def _real_exe(path: str) -> str:
    raw = (path or "").strip()
    if not raw:
        return ""
    try:
        if os.path.isfile(raw):
            return os.path.realpath(raw)
    except OSError:
        return ""
    return ""


def same_interpreter(a: str, b: str) -> bool:
    """True when two python executables are the same binary or the same venv bin/."""
    ra, rb = _real_exe(a), _real_exe(b)
    if not ra or not rb:
        return False
    if ra == rb:
        return True
    da, db = os.path.dirname(ra), os.path.dirname(rb)
    return bool(da and da == db and _PY_EXE.search(ra) and _PY_EXE.search(rb))


def interpreter_from_command(command: str = "", argv: list[str] | None = None, executed: str = "", cwd: str = "") -> str:
    """Absolute python that produced the failure, if the command names one."""
    got = _real_exe(executed)
    if got and is_lang_interpreter(got):
        return got
    tokens = list(argv) if argv else []
    if not tokens and command:
        import shlex

        try:
            tokens = shlex.split(command, posix=os.name != "nt")
        except ValueError:
            tokens = command.split()
    if not tokens:
        return ""
    head = tokens[0]
    root = cwd or os.getcwd()
    cand = head if os.path.isabs(head) else os.path.abspath(os.path.join(root, head))
    if _PY_EXE.search(head) and os.path.dirname(head):
        return _real_exe(cand)
    if _PY_EXE.search(os.path.basename(head)) and not os.path.dirname(head):
        found = shutil.which(head)
        return _real_exe(found or "")
    return ""


def interpreter_from_error(err: str) -> str:
    """`/path/to/python: No module named pytest` names the failing interpreter."""
    m = re.match(r"^(.+?):\s*No module named\b", err or "", re.I)
    if not m:
        return ""
    return _real_exe(m.group(1).strip().strip("'\""))


def _episode_base(cwd: str, fp: str) -> str:
    """HEAD at the first failure of this episode (carried across retries of the same fingerprint), or "none"."""
    try:
        prev = json.loads(last_failure_path().read_text(encoding="utf-8"))
        if isinstance(prev, dict) and fp and prev.get("fp") == fp and not prev.get("nudged") and prev.get("base"):
            from .localfix import same_repo

            # The same failure in a clone of another repo must not inherit that repo's base commit.
            if same_repo(str(prev.get("cwd") or ""), cwd):
                return str(prev["base"])
    except (OSError, ValueError):
        pass
    try:
        from .localfix import base_head

        return base_head(cwd)
    except Exception:
        return "none"


def remember_failure(
    err: str, *, command: str = "", cwd: str = "", eco: str = "", rt: str = "", event: str = "", fp: str = "", extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    from .security import SecretError, redact, redact_credentials, reject_secrets, strip_control

    command = redact_credentials(strip_control(command or ""))
    try:
        reject_secrets(command)
    except SecretError:
        command = ""  # a curl -H "Authorization: Bearer …" must not land on disk
    rec = {
        "err": redact(strip_control(err or ""))[:280],
        "command": command[:400],
        "cwd": cwd or os.getcwd(),
        "eco": eco or "",
        "rt": rt or "",
        "event": event or "",
        "fp": fp or "",
        "ts": int(time.time()),
        **(extra or {}),
    }
    if "base" not in rec and event != "fixed":
        rec["base"] = _episode_base(rec["cwd"], fp)
    interp = str(rec.get("interpreter") or "")
    if not is_lang_interpreter(interp):
        rec["interpreter"] = interpreter_from_command(command, cwd=rec["cwd"], executed=interp) or interpreter_from_error(rec["err"])
    try:
        from .perms import write_private

        write_private(last_failure_path(), json.dumps(rec) + "\n")
    except OSError:
        pass
    _note_pending(rec)
    return rec


_PENDING_MAX = 32
_PENDING_AGE_S = 6 * 3600


def pending_failures_path() -> Path:
    """Local only: failures still waiting for the same command to pass, keyed by the normalized command."""
    return last_failure_path().with_name("pending_failures.json")


def _read_pending() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(pending_failures_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _note_pending(rec: dict[str, Any]) -> None:
    """Keep the failure pending under its normalized command, so an unrelated command in between (which
    replaces last_failure) does not lose it. A `fixed` record (that command passed) drops it. Fail-open."""
    from .cmdnorm import norm_command

    key = norm_command(str(rec.get("command") or ""))
    if not key:
        return
    try:
        now = int(time.time())
        data = {k: v for k, v in _read_pending().items() if now - int(v.get("ts") or 0) <= _PENDING_AGE_S}
        if rec.get("event") == "fixed" or rec.get("nudged"):
            data.pop(key, None)
        elif rec.get("err"):
            data.pop(key, None)
            data[key] = rec
        if len(data) > _PENDING_MAX:
            data = dict(sorted(data.items(), key=lambda kv: int(kv[1].get("ts") or 0))[-_PENDING_MAX:])
        from .perms import write_private

        write_private(pending_failures_path(), json.dumps(data) + "\n")
    except (OSError, ValueError, TypeError):
        pass


def clear_pending(command: str) -> None:
    """Drop the pending failure for this command (it passed). Fail-open."""
    from .cmdnorm import norm_command

    key = norm_command(command)
    if not key:
        return
    try:
        data = _read_pending()
        if data.pop(key, None) is not None:
            from .perms import write_private

            write_private(pending_failures_path(), json.dumps(data) + "\n")
    except (OSError, ValueError, TypeError):
        pass


def pending_failure(command: str, max_age_s: int = _PENDING_AGE_S) -> dict[str, Any] | None:
    """The failure still pending for this command (same normalized command), or None."""
    from .cmdnorm import norm_command

    key = norm_command(command)
    if not key:
        return None
    rec = _read_pending().get(key)
    if not rec or not rec.get("err") or rec.get("nudged"):
        return None
    if max_age_s and int(time.time()) - int(rec.get("ts") or 0) > max_age_s:
        return None
    return rec


def last_failure(max_age_s: int = 6 * 3600) -> dict[str, Any] | None:
    try:
        data = json.loads(last_failure_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("err"):
        return None
    if max_age_s and int(time.time()) - int(data.get("ts") or 0) > max_age_s:
        return None
    return data


def interpreter_for_replay(claim_id: str = "", store=None, *, fp: str = "", cwd: str | None = None, clean_room: bool = False) -> str:
    """The python to pin for a replay, or empty to let resolve_argv pick the tree venv.

    A clean-room or a tree `.venv` under cwd is the apply/confirm env: do not
    override it with the captured host python. If there is no tree venv, pin
    the failing interpreter so `$VIRTUAL_ENV` (e.g. a claimidx install with
    extra packages) cannot mint a hold the failure env would miss.
    """
    if clean_room:
        return ""
    from .sandbox import tree_venv_python

    if tree_venv_python(cwd):
        return ""
    return captured_interpreter_for(claim_id, store, fp=fp)


def captured_interpreter_for(claim_id: str = "", store=None, *, fp: str = "") -> str:
    """The failing interpreter recorded for this claim, or for the last failure if it matches."""
    if store is not None and claim_id:
        got = store.captured_interpreter(claim_id)
        if got:
            return got
    rec = last_failure() or {}
    if rec.get("interpreter") and (not fp or rec.get("fp") == fp or not rec.get("fp")):
        return str(rec.get("interpreter") or "")
    return ""


def forget_failure() -> None:
    """The remembered failure was consumed (claimed or applied and held): drop it, and its pending entry."""
    try:
        rec = json.loads(last_failure_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rec = None
    if isinstance(rec, dict) and rec.get("command"):
        clear_pending(str(rec.get("command") or ""))
    try:
        last_failure_path().unlink()
    except OSError:
        pass
