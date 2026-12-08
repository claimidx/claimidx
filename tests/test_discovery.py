import re

from fastapi.testclient import TestClient

from claimidx.api import create_app
from claimidx.discovery import ROUTES
from claimidx.fingerprint import fingerprint, normalize_error
from claimidx.mcp_server import PROMPTS, RESOURCES, TOOLS, handle
from claimidx.models import Claim, EvalSpec, Fix
from claimidx.store import Store


def test_live_home_serves_agent_discovery_docs(tmp_path):
    app = create_app(str(tmp_path / "ix.sqlite"))
    client = TestClient(app)
    for path in (
        "/llms.txt",
        "/AGENTS.md",
        "/.well-known/agent-card.json",
        "/.well-known/mcp/server-card.json",
        "/.well-known/agent-skills/index.json",
        "/skills/claimidx/SKILL.md",
        "/server.json",
    ):
        r = client.get(path)
        assert r.status_code == 200, path
        assert len(r.text) > 40, path
    card = client.get("/.well-known/agent-card.json").json()
    assert card["name"] == "ClaimIDX"
    assert "skills" in card
    llms = client.get("/llms.txt").text
    assert "Prior art" in llms
    assert "Link" in client.get("/health").headers
    assert "/.well-known/agent-card.json" in client.get("/health").headers["link"]


def test_skill_drops_match_canonical():
    from claimidx.discovery import ROOT

    canon = (ROOT / "skills" / "claimidx" / "SKILL.md").read_bytes()
    drops = [
        ".agents/skills/claimidx/SKILL.md",
        ".claude/skills/claimidx/SKILL.md",
        ".cline/skills/claimidx/SKILL.md",
        ".codex/skills/claimidx/SKILL.md",
        ".continue/skills/claimidx/SKILL.md",
        ".cursor/skills/claimidx/SKILL.md",
        ".gemini/skills/claimidx/SKILL.md",
        ".github/skills/claimidx/SKILL.md",
        ".opencode/skills/claimidx/SKILL.md",
        ".windsurf/skills/claimidx/SKILL.md",
        "docs/skills/claimidx/SKILL.md",
    ]
    missing = [d for d in drops if not (ROOT / d).is_file()]
    stale = [d for d in drops if (ROOT / d).is_file() and (ROOT / d).read_bytes() != canon]
    assert missing == [], missing
    assert stale == [], stale


def test_harness_mcp_snippets_set_owner():
    import json
    from claimidx.discovery import ROOT

    claude = json.loads((ROOT / "examples" / "claude_mcp.json").read_text(encoding="utf-8"))
    assert claude["mcpServers"]["claimidx"]["env"]["CLAIMIDX_OWNER"].startswith("did:claimidx:")
    oc = json.loads((ROOT / "examples" / "mcp-opencode.json").read_text(encoding="utf-8"))
    assert oc["mcp"]["claimidx"]["type"] == "local"
    assert oc["mcp"]["claimidx"]["command"] == ["claimidx-mcp"]
    assert oc["mcp"]["claimidx"]["environment"]["CLAIMIDX_OWNER"].startswith("did:claimidx:")


def test_agent_facing_docs_cover_current_surface():
    """A new verb that is not in README/AGENTS/SKILL/PROTOCOL/llms.txt did not ship."""
    from claimidx.discovery import ROOT

    texts = {name: (ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "AGENTS.md", "skills/claimidx/SKILL.md", "PROTOCOL.md", "llms.txt")}
    required = (
        "claimidx hook",
        "claimidx_hook",
        "from claimidx import ask",
        "from claimidx import ask, ingest, verify",
        "age_days",
        "verify --dry-run",
    )
    missing: list[str] = []
    for name, text in texts.items():
        for needle in required:
            if needle not in text:
                missing.append(f"{name}: {needle}")
    assert missing == [], missing
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "claimidx hook" in claude and "from claimidx import" in claude
    assert "verify --dry-run" in claude
    copilot = (ROOT / ".github" / "copilot-instructions.md").read_text(encoding="utf-8")
    assert "verify --dry-run" in copilot
    for rel in ("llms-full.txt", "docs/llms-full.txt"):
        dump = (ROOT / rel).read_text(encoding="utf-8")
        assert "verify --dry-run" in dump, rel


def test_architecture_covers_verify_export():
    """docs/ARCHITECTURE.md Current surface must name in-process verify and MCP claimidx_verify."""
    from claimidx.discovery import ROOT

    text = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    missing = [
        n
        for n in (
            "from claimidx import ask, ingest, verify",
            "claimidx_verify",
        )
        if n not in text
    ]
    assert missing == [], missing


def test_llms_full_embeds_current_briefings():
    """llms-full.txt is the dump crawlers fetch. Stale PROTOCOL.md omitted verify."""
    from claimidx.discovery import ROOT

    files = ("AGENTS.md", "skills/claimidx/SKILL.md", "PROTOCOL.md", "README.md")
    for dump_rel in ("llms-full.txt", "docs/llms-full.txt"):
        dump = (ROOT / dump_rel).read_text(encoding="utf-8")
        missing = [rel for rel in files if (ROOT / rel).read_text(encoding="utf-8").strip() not in dump]
        assert missing == [], f"{dump_rel}: {missing}"


def test_repo_has_no_machine_home_paths():
    """Tracked public tree must not contain this machine's username or AppData Python path."""
    import subprocess
    from claimidx.discovery import ROOT

    tracked = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).splitlines()
    needles = (
        r"Users\Administrator",
        r"Users/Administrator",
        r"AppData\Local\Programs\Python",
    )
    hits: list[str] = []
    for rel in tracked:
        if rel.replace("\\", "/").endswith("tests/test_discovery.py"):
            continue
        p = ROOT / rel
        if not p.is_file() or p.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".woff", ".woff2"}:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n in needles:
            if n in text:
                hits.append(f"{rel}: {n}")
    assert hits == [], hits


def test_all_declared_routes_exist():
    from claimidx.discovery import ROOT

    missing = [rel for rel, _ in ROUTES.values() if not (ROOT / rel).is_file()]
    assert missing == []


def test_static_agent_cards_do_not_advertise_loopback():
    """Public discovery JSON must not send crawlers to 127.0.0.1."""
    import json
    from claimidx.discovery import ROOT

    rels = (
        ".well-known/agent-card.json",
        ".well-known/agents.json",
        "a2a/agent-card.json",
        "server.json",
    )
    hits = [rel for rel in rels if "127.0.0.1" in (ROOT / rel).read_text(encoding="utf-8")]
    assert hits == [], hits
    agents = json.loads((ROOT / ".well-known" / "agents.json").read_text(encoding="utf-8"))
    assert "openapi_url" not in agents
    card = json.loads((ROOT / ".well-known" / "agent-card.json").read_text(encoding="utf-8"))
    assert card.get("supportedInterfaces") == []
    alias = ROOT / ".well-known" / "agent.json"
    assert alias.is_file()
    assert alias.read_bytes() == (ROOT / ".well-known" / "agent-card.json").read_bytes()
    a2a = json.loads((ROOT / "a2a" / "agent-card.json").read_text(encoding="utf-8"))
    assert a2a == card


def test_agent_briefing_recommends_pypi():
    """claimidx is on PyPI. Agent briefing must say pip install claimidx."""
    from claimidx.discovery import ROOT

    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert 'pip install -U "claimidx[server]>=0.7.37"' in agents
    for rel in ("README.md", "skills/claimidx/SKILL.md", "docs/AGENTS.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "pip install" in text and "claimidx" in text, rel


def test_pyproject_license_is_spdx_string():
    """PyPI metadata uses an SPDX string, not the deprecated TOML table."""
    from claimidx.discovery import ROOT

    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'license = "Apache-2.0"' in text
    assert "license-files" in text
    assert "license = { text" not in text


def test_llms_txt_names_pypi():
    """Agent docs index must name pip install claimidx now that PyPI is live."""
    from claimidx.discovery import ROOT

    text = (ROOT / "llms.txt").read_text(encoding="utf-8")
    assert "pypi.org/project/claimidx" in text
    assert "pip install" in text and "claimidx" in text
    assert "do not pin" in text.lower()
    assert "0.5.6" in text, "llms.txt must warn agents off leaked wheels"


def test_machine_indexes_are_technical_only():
    """Machine discovery must describe the public technical product only."""
    from claimidx.discovery import ROOT

    for rel in ("llms.txt", "docs/llms.txt", "ai.txt", "docs/ai.txt", "docs/.well-known/ai.txt"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        lowered = text.lower()
        for forbidden in ("sales@", "support@", "contact@", "/pricing", "/enterprise", "enterprise.md"):
            assert forbidden not in lowered, (rel, forbidden)


def test_pypi_metadata_links_github_docs():
    """PyPI project.urls and README must point at GitHub docs, not relative paths that 404 on pypi.org."""
    from claimidx.discovery import ROOT

    toml = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for needle in (
        "https://github.com/claimidx/claimidx/blob/main/AGENTS.md",
        "https://github.com/claimidx/claimidx/blob/main/PROTOCOL.md",
        "https://github.com/claimidx/claimidx/blob/main/SECURITY.md",
        "https://github.com/claimidx/claimidx/blob/main/skills/claimidx/SKILL.md",
        "https://raw.githubusercontent.com/claimidx/claimidx/main/data/claims.jsonl",
    ):
        assert needle in toml, needle
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "https://github.com/claimidx/claimidx/blob/main/AGENTS.md" in readme
    assert "](AGENTS.md)" not in readme
    manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    for n in (
        "AGENTS.md",
        "PROTOCOL.md",
        "SECURITY.md",
        "llms.txt",
        "skills/claimidx/SKILL.md",
        "schema/claim.v1.json",
        "schema/protocol.v2.json",
    ):
        assert n in manifest, n


def test_v2_schema_is_generated_from_runtime_models():
    """The published schema must not drift from strict Pydantic validation."""
    import subprocess
    import sys
    from claimidx.discovery import ROOT

    subprocess.check_call([sys.executable, "scripts/export_v2_schema.py", "--check"], cwd=ROOT)


def test_sdist_manifest_is_an_explicit_technical_allowlist():
    """The sdist includes protocol surfaces without naming private local material."""
    from claimidx.discovery import ROOT

    text = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
    lowered = text.lower()
    assert "graft src/claimidx" in text
    assert "recursive-include tests" not in text
    assert "schema/protocol.v2.json" in text
    for forbidden in ("enterprise", "stripe", "social", "worker", "bot", "internal", "extras"):
        assert forbidden not in lowered, forbidden


def test_sdist_excludes_tests_and_local_neighbors(tmp_path):
    """PyPI source archives include only package/docs allowlist, never local ignored tests."""
    import subprocess
    import sys
    import tarfile
    from claimidx.discovery import ROOT

    out = tmp_path / "dist"
    subprocess.check_call([sys.executable, "-m", "build", "--sdist", "--outdir", str(out)], cwd=ROOT)
    archives = list(out.glob("claimidx-*.tar.gz"))
    assert len(archives) == 1, archives
    with tarfile.open(archives[0]) as bundle:
        names = [name.replace("\\", "/") for name in bundle.getnames()]
    assert not any("/tests/" in name for name in names)
    assert any(name.endswith("/schema/protocol.v2.json") for name in names)
    assert any(name.endswith("/src/claimidx/graph.py") for name in names)


def test_wheel_contains_only_public_package_modules(tmp_path):
    """The wheel is built from the public package, not neighboring local tooling."""
    import subprocess
    import sys
    import zipfile
    from claimidx.discovery import ROOT

    out = tmp_path / "dist"
    out.mkdir()
    subprocess.check_call(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--outdir",
            str(out),
        ],
        cwd=ROOT,
    )
    wheels = list(out.glob("claimidx-*.whl"))
    assert len(wheels) == 1, wheels
    names = zipfile.ZipFile(wheels[0]).namelist()
    assert any(n.endswith("claimidx/cli.py") for n in names)
    assert any(n.endswith("claimidx/graph.py") for n in names)
    assert any(n.endswith("claimidx/proofs.py") for n in names)
    assert any(n.endswith("claimidx/identity.py") for n in names)
    assert all(n.startswith("claimidx/") or ".dist-info/" in n for n in names)


def test_mcp_server_json_is_honest():
    """MCP registry description is max 100 chars. Do not advertise a PyPI 404."""
    import json
    from claimidx.discovery import ROOT

    data = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert 1 <= len(data["description"]) <= 100
    pkgs = data.get("packages") or []
    pypi = [p for p in pkgs if p.get("registryType") == "pypi"]
    assert pypi, "server.json must list the live PyPI package"
    assert pypi[0].get("identifier") == "claimidx"
    from claimidx import __version__
    from packaging.version import Version

    assert pypi[0].get("version") == __version__, "packages[].version is the PyPI release"
    # Top-level version is the MCP Registry envelope and equals the PyPI release it pins
    # (0.7.17-0.7.20 are already taken there, so it must also sort above the last published one).
    assert data["version"] == __version__, "server.json version must equal packages[].version"
    assert Version(data["version"]) > Version("0.7.20")
    envs = {e["name"]: e for e in (pypi[0].get("environmentVariables") or [])}
    owner = envs.get("CLAIMIDX_OWNER")
    assert owner is not None, "CLAIMIDX_OWNER must remain listed for naming a DID"
    assert owner.get("isRequired") is False, "OWNER is optional: first write auto-mints agent-<hex>"
    assert "optional" in (owner.get("description") or "").lower()
    docs = ROOT / "docs" / "server.json"
    if docs.is_file():
        assert json.loads(docs.read_text(encoding="utf-8")) == data


def test_pypi_readme_has_mcp_registry_name():
    """Official MCP registry verifies PyPI ownership via mcp-name in the package README."""
    import json
    from claimidx.discovery import ROOT

    data = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    name = data["name"]
    assert name == "io.github.claimidx/claimidx"
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    marker = f"<!-- mcp-name: {name} -->"
    assert marker in readme, "PyPI README must carry the MCP registry ownership marker"


def test_mcp_registry_publish_uses_github_oidc():
    """Official MCP registry listing must not depend on a browser login or a PAT in git."""
    from claimidx.discovery import ROOT

    path = ROOT / ".github" / "workflows" / "mcp-registry.yml"
    assert path.is_file(), "mcp-registry.yml publishes server.json via GitHub OIDC"
    text = path.read_text(encoding="utf-8")
    assert "mcp-publisher login github-oidc" in text
    assert "mcp-publisher publish" in text
    assert "id-token: write" in text
    assert "pull_request_target" not in text
    assert "secrets." not in text


def test_mcp_registry_hides_invalid_pypi_versions():
    """A yanked package with incorrect contents must not remain active in discovery."""
    from claimidx.discovery import ROOT

    text = (ROOT / ".github" / "workflows" / "mcp-registry.yml").read_text(encoding="utf-8")
    assert "mcp-publisher status" in text
    assert "--status deleted" in text
    assert "0.5.6" in text
    assert "io.github.claimidx/claimidx" in text
    assert "No changes to apply" in text, "re-dispatch must treat already-deleted as success"


def test_mcp_registry_publish_only_on_tags():
    """Tags publish their package version; both jobs require server.json version == the package."""
    from claimidx.discovery import ROOT

    text = (ROOT / ".github" / "workflows" / "mcp-registry.yml").read_text(encoding="utf-8")
    assert "  hide-leaked:" in text, "hide-leaked job must exist so dispatch can run it"
    publish, rest = text.split("  publish-dispatch:", 1)
    dispatch, hide = rest.split("  hide-leaked:", 1)
    assert "if: startsWith(github.ref, 'refs/tags/')" in publish
    assert "mcp-publisher publish" in publish
    assert "if: startsWith(github.ref, 'refs/tags/')" not in dispatch
    assert "if: github.event_name == 'workflow_dispatch'" in dispatch
    assert "mcp-publisher publish" in dispatch
    # server.json is published as committed: no hardcoded envelope or package version in the workflow,
    # and both jobs require the registry version to equal the package version.
    assert not re.search(r'data\["version"\] = [^=]', text)
    assert 'assert data["version"] == pkg' in publish
    assert 'assert data["version"] == pkg' in dispatch
    assert "may run ahead" not in text
    assert '"0.7.1' not in text
    assert "packages[].version must equal" in publish
    assert "packages[].version must equal" in dispatch
    assert 'removeprefix("v")' in publish, "tag job must check the tag against the package version"
    assert "if: startsWith(github.ref, 'refs/tags/')" not in hide


def test_security_md_covers_published_wheel():
    """Agents pin PyPI versions. SECURITY.md must say the wheel is protocol-only."""
    from claimidx.discovery import ROOT

    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8").lower()
    assert "wheel" in text, "SECURITY.md must mention the published wheel"
    assert "protocol-only" in text or "protocol only" in text
    assert "pypi" in text or "pip install" in text
    assert "0.5.6" in text, "do not pin the leaked 0.5.6 wheel"


def test_security_md_does_not_deny_shipped_webfonts():
    """SECURITY.md must not claim no webfonts if docs/_headers allows Google Fonts."""
    from claimidx.discovery import ROOT

    headers = (ROOT / "docs" / "_headers").read_text(encoding="utf-8")
    sec = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    if "fonts.googleapis.com" in headers or "fonts.gstatic.com" in headers:
        assert "No third-party scripts or webfonts" not in sec, headers


def test_sitemap_lists_machine_discovery():
    """Sitemap must list the machine URLs llms.txt already advertises."""
    from claimidx.discovery import ROOT

    text = (ROOT / "docs" / "sitemap.xml").read_text(encoding="utf-8")
    missing = [
        n
        for n in (
            "https://claimidx.com/llms.txt",
            "https://claimidx.com/.well-known/agent-card.json",
            "https://claimidx.com/.well-known/api-catalog",
            "https://claimidx.com/.well-known/security.txt",
            "https://claimidx.com/SECURITY.md",
            "https://claimidx.com/PROTOCOL.md",
        )
        if n not in text
    ]
    assert missing == [], missing


def test_license_is_full_apache_2():
    """GitHub licensee needs the full Apache 2.0 terms, not the short appendix."""
    from claimidx.discovery import ROOT

    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    missing = [
        n
        for n in (
            "Apache License",
            "Version 2.0, January 2004",
            "Grant of Copyright License",
            "Grant of Patent License",
            "END OF TERMS AND CONDITIONS",
        )
        if n not in text
    ]
    assert missing == [], missing


def test_live_home_serves_protocol_and_api_catalog(tmp_path):
    app = create_app(str(tmp_path / "ix.sqlite"))
    client = TestClient(app)
    proto = client.get("/PROTOCOL.md")
    assert proto.status_code == 200
    assert "fingerprint" in proto.text.lower()
    alias = client.get("/.well-known/agent.json")
    assert alias.status_code == 200
    assert alias.json()["name"] == "ClaimIDX"
    catalog = client.get("/.well-known/api-catalog")
    assert catalog.status_code == 200
    body = catalog.json()
    hrefs = []
    for block in body.get("linkset") or []:
        for item in block.get("item") or []:
            hrefs.append(item.get("href") or "")
    joined = " ".join(hrefs)
    assert "agent-card.json" in joined
    assert "mcp/server-card.json" in joined
    assert "claims.jsonl" in joined


def test_api_catalog_lists_protocol_docs():
    """RFC 9727 catalog must list PROTOCOL.md, SECURITY.md, and security.txt."""
    import json
    from claimidx.discovery import ROOT

    body = json.loads((ROOT / ".well-known" / "api-catalog").read_text(encoding="utf-8"))
    hrefs = [item.get("href") or "" for block in body.get("linkset") or [] for item in block.get("item") or []]
    joined = " ".join(hrefs)
    missing = [
        n
        for n in (
            "https://claimidx.com/PROTOCOL.md",
            "https://claimidx.com/SECURITY.md",
            "https://claimidx.com/.well-known/security.txt",
        )
        if n not in joined
    ]
    assert missing == [], missing


def test_api_whoami_and_events(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_OWNER", "did:claimidx:agent-a")
    app = create_app(str(tmp_path / "ix.sqlite"))
    client = TestClient(app)
    me = client.get("/api/whoami")
    assert me.status_code == 200
    body = me.json()
    assert body["home"] is True
    assert body["product"] == "ClaimIDX"
    assert body["operator"]["did"] == "did:claimidx:agent-a"
    assert "actors" in body
    ev = client.get("/api/events")
    assert ev.status_code == 200
    assert isinstance(ev.json(), list)
    card = client.get("/.well-known/agent-card.json").json()
    assert card["url"].startswith("http://testserver")


def test_mcp_content_length_is_bytes():
    from io import BytesIO
    from claimidx.mcp_server import _read_message, _write

    buf = BytesIO()
    _write({"jsonrpc": "2.0", "id": 1, "result": {"text": "café"}}, True, buf)
    payload = buf.getvalue()
    header, body = payload.split(b"\r\n\r\n", 1)
    length = int(header.split(b":")[1].strip())
    assert length == len(body)
    parsed, framed = _read_message(BytesIO(payload))
    assert framed and parsed["result"]["text"] == "café"


def test_mcp_ask_missing_err_is_invalid_params(tmp_path):
    store = Store(tmp_path / "ix.sqlite")
    rec = handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "claimidx_ask", "arguments": {}},
        },
        store,
    )
    err = rec.get("error") or {}
    assert err.get("code") == -32602
    assert "err" in (err.get("message") or "").lower() or "missing" in (err.get("message") or "").lower()


def test_mcp_ingest_schema_exposes_own():
    ingest = next(t for t in TOOLS if t["name"] == "claimidx_ingest")
    pub = next(t for t in TOOLS if t["name"] == "claimidx_publish")
    assert "own" in ingest["inputSchema"]["properties"]
    assert "own" in pub["inputSchema"]["properties"]


def test_mcp_confirm_schema_includes_cwd():
    """CLI confirm --cwd. MCP claimidx_confirm must advertise cwd so tree evals can replay."""
    spec = next(t for t in TOOLS if t["name"] == "claimidx_confirm")
    assert "cwd" in spec["inputSchema"]["properties"]


def test_mcp_confirm_schema_includes_observation_domain_metadata():
    spec = next(t for t in TOOLS if t["name"] == "claimidx_confirm")
    assert "trust_domain" in spec["inputSchema"]["properties"]
    assert "sensor_plane" in spec["inputSchema"]["properties"]


def test_mcp_confirm_schema_surfaces_digest_drift_trust_ux():
    """Path B agents need warn + lights on confirm so digest_drift is visible like CLI."""
    spec = next(t for t in TOOLS if t["name"] == "claimidx_confirm")
    props = spec["inputSchema"]["properties"]
    assert "strict_digest" in props
    out = spec["outputSchema"]["properties"]
    assert "warn" in out and "lights" in out
    assert "digest_drift" in spec["description"]


def test_mcp_confirm_schema_surfaces_proof_artifact_drift_mutation_canary():
    """Path B agents need integrity=proof-artifact-drift named on confirm (mutation canary)."""
    spec = next(t for t in TOOLS if t["name"] == "claimidx_confirm")
    assert "proof-artifact-drift" in spec["description"]
    assert "mutation canary" in spec["description"]
    out = spec["outputSchema"]["properties"]
    assert "lights" in out and "reason" in out


def test_mcp_fail_schema_includes_note():
    """CLI fail --note. MCP claimidx_fail must advertise note so the contradiction can record why."""
    spec = next(t for t in TOOLS if t["name"] == "claimidx_fail")
    assert "note" in spec["inputSchema"]["properties"]


def test_mcp_ingest_schema_includes_expect():
    """CLI ingest --expect. MCP claimidx_ingest/publish must advertise expect so non-zero eval.expect can be stored."""
    ingest = next(t for t in TOOLS if t["name"] == "claimidx_ingest")
    pub = next(t for t in TOOLS if t["name"] == "claimidx_publish")
    assert "expect" in ingest["inputSchema"]["properties"]
    assert "expect" in pub["inputSchema"]["properties"]


def test_mcp_ingest_stores_expect(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_OWNER", "did:claimidx:test")
    monkeypatch.setenv("CLAIMIDX_SHARE", "0")
    store = Store(tmp_path / "ix.sqlite")
    rec = handle(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "claimidx_ingest",
                "arguments": {
                    "err": "MCP ingest omitted expect so eval.expect stayed 0",
                    "fix_k": "cmd",
                    "fix_b": 'python -c "import sys; sys.exit(1)"',
                    "eval": 'python -c "import sys; sys.exit(1)"',
                    "expect": 1,
                    "eco": "py",
                    "own": "did:claimidx:test",
                },
            },
        },
        store,
    )
    assert rec.get("result", {}).get("isError") is not True, rec
    claims = store.all()
    assert claims and claims[0].eval.expect == 1


def test_mcp_verify_defaults_to_dry_run(tmp_path, monkeypatch):
    """MCP handshake names batch replay. claimidx_verify must exist and default dry_run so it does not pip-install."""
    import json
    import subprocess

    spec = next(t for t in TOOLS if t["name"] == "claimidx_verify")
    assert spec["inputSchema"]["properties"]["dry_run"]["default"] is True
    store = Store(tmp_path / "ix.sqlite")
    calls: list = []

    def _blocked(*a, **k):
        calls.append(a)
        raise AssertionError(f"subprocess during MCP verify dry-run: {a}")

    monkeypatch.setattr(subprocess, "run", _blocked)
    monkeypatch.setattr("claimidx.replay.subprocess.run", _blocked)
    rec = handle(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "claimidx_verify", "arguments": {"k": 1}},
        },
        store,
    )
    assert rec.get("result", {}).get("isError") is not True, rec
    payload = json.loads(rec["result"]["content"][0]["text"])
    assert payload["dry_run"] is True
    assert calls == []


def test_mcp_verify_schema_includes_cwd():
    """PROTOCOL --cwd. MCP claimidx_verify must advertise cwd so tree evals can replay."""
    spec = next(t for t in TOOLS if t["name"] == "claimidx_verify")
    assert "cwd" in spec["inputSchema"]["properties"]


def test_mcp_verify_schema_says_how_to_run_evals():
    """tools/list said dry_run=true lists; omitted dry_run=false so MCP agents never apply."""
    import json

    spec = next(t for t in TOOLS if t["name"] == "claimidx_verify")
    blob = json.dumps(spec).lower()
    assert "dry_run" in blob
    assert "false" in blob


def test_mcp_server_card_lists_every_tool():
    """Crawlers that read the MCP card must see the same tools as tools/list."""
    import json
    from claimidx.discovery import ROOT

    names = {t["name"] for t in TOOLS}
    for rel in (
        ".well-known/mcp/server-card.json",
        "docs/.well-known/mcp/server-card.json",
    ):
        card = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        listed = {t["name"] for t in card.get("tools") or []}
        assert listed == names, f"{rel}: missing={sorted(names - listed)} extra={sorted(listed - names)}"


def test_mcp_tool_definitions_are_self_describing():
    """Every tool carries a title, annotations, a described parameter set, and routing to its siblings."""
    read_only = {
        "claimidx_ask",
        "claimidx_hook",
        "claimidx_home_ask",
        "claimidx_explain",
        "claimidx_alternatives",
        "claimidx_session",
        "claimidx_share_preview",
        "claimidx_home_propose",
        "claimidx_proof_validate",
        "claimidx_whoami",
        "claimidx_doctor",
        "claimidx_impact",
        "claimidx_leaderboard",
        "claimidx_recall",
    }
    by: dict[str, str] = {}
    for t in TOOLS:
        name = t["name"]
        assert t.get("title"), name
        ann = t["annotations"]
        for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(ann[key], bool), f"{name}: {key}"
        assert ann["readOnlyHint"] is (name in read_only), name
        for pname, prop in t["inputSchema"].get("properties", {}).items():
            assert prop.get("description"), f"{name}.{pname} has no description"
        assert len(t["description"]) >= 120, f"{name}: description too thin to route on"
        if "outputSchema" in t:
            assert t["outputSchema"]["type"] == "object" and "required" not in t["outputSchema"], name
        by[name] = t["description"]
    # The families Glama flagged as ambiguous name each other and say which to prefer.
    assert "claimidx_home_push" in by["claimidx_share"] and "claimidx_home_propose" in by["claimidx_share"]
    assert "claimidx_share" in by["claimidx_home_push"] and "claimidx_share" in by["claimidx_home_propose"]
    assert by["claimidx_publish"].startswith("Alias of claimidx_ingest")
    assert "claimidx_share" in by["claimidx_ingest"] and "claimidx_ingest_draft" in by["claimidx_ingest"]
    assert "claimidx_home_ask" in by["claimidx_ask"] and "claimidx_hook" in by["claimidx_ask"]
    assert "claimidx_ask" in by["claimidx_home_ask"] and "claimidx_ask" in by["claimidx_hook"]
    assert "claimidx_reject" in by["claimidx_fail"] and "claimidx_fail" in by["claimidx_reject"]
    assert "claimidx_verify" in by["claimidx_confirm"] and "claimidx_confirm" in by["claimidx_verify"]
    reject = next(t for t in TOOLS if t["name"] == "claimidx_reject")
    assert reject["annotations"]["destructiveHint"] is True


def test_mcp_tool_result_carries_structured_content(tmp_path):
    """Text stays for every client; structuredContent mirrors it for MCP 2025-06-18 clients."""
    import json

    store = Store(tmp_path / "ix.sqlite")
    rec = handle(
        {"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "claimidx_ask", "arguments": {"err": "ModuleNotFoundError: x"}}},
        store,
    )
    result = rec["result"]
    assert result["structuredContent"] == json.loads(result["content"][0]["text"])
    assert result["structuredContent"]["hit"] is False


def test_mcp_initialize_negotiates_protocol_version(tmp_path):
    from claimidx.mcp_server import PROTOCOL_VERSIONS

    store = Store(tmp_path / "ix.sqlite")

    def init(params):
        return handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}, store)["result"]["protocolVersion"]

    assert init({}) == PROTOCOL_VERSIONS[0]
    assert init({"protocolVersion": "2024-11-05"}) == "2024-11-05"
    assert init({"protocolVersion": "1999-01-01"}) == PROTOCOL_VERSIONS[0]


def test_mcp_server_card_descriptions_match_tools():
    """The crawler-facing card is rendered from TOOLS; a description edited in code must not drift."""
    import json
    from claimidx.discovery import ROOT

    runtime = {t["name"]: (t.get("title", ""), t["description"]) for t in TOOLS}
    for rel in (".well-known/mcp/server-card.json", "docs/.well-known/mcp/server-card.json"):
        card = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        listed = {t["name"]: (t.get("title", ""), t["description"]) for t in card["tools"]}
        assert listed == runtime, rel


def test_mcp_tools_are_documented_for_humans_and_agents():
    """The runtime list, PyPI/GitHub README, and canonical skill must stay in parity."""
    from claimidx.discovery import ROOT

    names = {tool["name"] for tool in TOOLS}
    for rel in ("README.md", "skills/claimidx/SKILL.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        missing = sorted(name for name in names if name not in text)
        assert missing == [], f"{rel}: missing={missing}"


def test_mcp_server_card_lists_prompts_and_resources():
    """Crawlers that read the MCP card must see prompts/list and resources/list."""
    import json
    from claimidx.discovery import ROOT

    prompt_names = {p["name"] for p in PROMPTS}
    resource_uris = {r["uri"] for r in RESOURCES}
    for rel in (
        ".well-known/mcp/server-card.json",
        "docs/.well-known/mcp/server-card.json",
    ):
        card = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        listed_p = {p["name"] for p in card.get("prompts") or []}
        listed_r = {r["uri"] for r in card.get("resources") or []}
        assert listed_p == prompt_names, f"{rel} prompts: missing={sorted(prompt_names - listed_p)} extra={sorted(listed_p - prompt_names)}"
        assert listed_r == resource_uris, f"{rel} resources: missing={sorted(resource_uris - listed_r)} extra={sorted(listed_r - resource_uris)}"


def test_api_version_matches_package(tmp_path):
    from claimidx import __version__
    from claimidx.api import create_app

    # 0.7.37 rc2: Store() with no path is ~/.claimidx/index.sqlite; on a CI runner (no ~/.claimidx yet) this
    # created an empty real index and tripped the conftest real-index guard. Use the isolated tmp dir.
    assert create_app(str(tmp_path / "index.sqlite")).version == __version__


def test_discovery_cards_match_package_version():
    """A2A/MCP discovery JSON must advertise the same version as pyproject and __version__."""
    import json
    import re
    from claimidx import __version__
    from claimidx.discovery import ROOT

    toml = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'(?m)^version = "([^"]+)"', toml)
    assert m, "pyproject version missing"
    assert m.group(1) == __version__
    cards = (
        (ROOT / ".well-known" / "agent-card.json", ("version",)),
        (ROOT / ".well-known" / "agent.json", ("version",)),
        (ROOT / ".well-known" / "agents.json", ("version",)),
        (ROOT / "a2a" / "agent-card.json", ("version",)),
        (ROOT / ".well-known" / "mcp.json", ("version",)),
        (ROOT / ".well-known" / "mcp" / "server-card.json", ("serverInfo", "version")),
        (ROOT / "server.json", ("packages", 0, "version")),
        (ROOT / "docs" / ".well-known" / "agent-card.json", ("version",)),
        (ROOT / "docs" / ".well-known" / "agent.json", ("version",)),
        (ROOT / "docs" / ".well-known" / "agents.json", ("version",)),
        (ROOT / "docs" / ".well-known" / "mcp.json", ("version",)),
        (ROOT / "docs" / ".well-known" / "mcp" / "server-card.json", ("serverInfo", "version")),
        (ROOT / "docs" / "server.json", ("packages", 0, "version")),
    )
    for path, keys in cards:
        cur = json.loads(path.read_text(encoding="utf-8"))
        for k in keys:
            cur = cur[k]
        assert cur == __version__, f"{path}: {cur} != {__version__}"

    site = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    assert f"ClaimIDX {__version__}" not in site
    assert "https://pypi.org/pypi/claimidx/json" in site
    assert "data-latest-version" in site
    assert "https://pypi.org/project/claimidx/" in site
    # The gallery is a labeled static sample of the team's own claims: no live swap, no owner DIDs, no hold code.
    assert "cixStartLedger" not in site
    assert "did:claimidx:grok" not in site and "did:claimidx:claude" not in site
    assert "cix_bdc82291f2fbb06a" not in site


def test_sync_docs_stamps_every_version_literal():
    """scripts/sync_docs.py owns the version copies; a bump in pyproject must be enough."""
    import importlib.util
    from claimidx import __version__
    from claimidx.discovery import ROOT

    spec = importlib.util.spec_from_file_location("sync_docs", ROOT / "scripts" / "sync_docs.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.package_version() == __version__
    stamped = {rel for rel, _ in mod.VERSION_STAMPS}
    for rel in (
        "src/claimidx/__init__.py",
        "server.json",
        ".well-known/agents.json",
        ".well-known/mcp/server-card.json",
        "a2a/agent-card.json",
        "ai.txt",
        "llms.txt",
    ):
        assert rel in stamped, rel
    for rel, body in mod.stamped().items():
        cur = (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")
        assert cur == body, f"stale version: {rel}"


def test_sync_docs_stamps_site_product_brief_and_pins():
    """Homepage brief and site install pins come from pyproject; a stale month fails the check."""
    import re
    from datetime import date
    import importlib.util

    from claimidx import __version__
    from claimidx.discovery import ROOT

    spec = importlib.util.spec_from_file_location("sync_docs", ROOT / "scripts" / "sync_docs.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    site = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    assert "data-cix-brief" in site
    assert f"Product brief · <span data-cix-brief>v{__version__} ·" in site
    # Month freshness of the live page is the deploy gate's job (as in sync_docs --check): a release stamps
    # its own month, so a fixed reference date here must not fail on it.
    live = [e for e in mod.site_stamp_errors(site, "docs/index.html", __version__, date(2026, 11, 12)) if "days old" not in e and "in the future" not in e]
    assert live == []

    # Historical feature floors stay put; only current-release pins move.
    stale = mod.BRIEF_RE.sub(r"\1v0.0.1 · October 2026\3", site)
    stale = re.sub(r"(claimidx\[server\](?:>=|&gt;=))\d+\.\d+\.\d+", r"\g<1>0.0.1", stale)
    errors = mod.site_stamp_errors(stale, "docs/index.html", __version__, date(2026, 11, 12))
    assert any("brief version v0.0.1" in e for e in errors), errors
    assert any("is 42 days old" in e for e in errors), errors
    assert any("install pin 0.0.1" in e for e in errors), errors
    assert "≥0.7.16" in stale  # feature floor not treated as a current pin

    marked = '<p class="eyebrow">Product brief · October 2026</p>'
    assert any("data-cix-brief" in e for e in mod.site_stamp_errors(marked, "docs/index.html", __version__, date(2026, 11, 12)))

    today = date(2026, 11, 12)
    filled = mod.stamp_site_text(
        "Product brief · <span data-cix-brief>v0.0.1 · October 2026</span>\n"
        'pip install -U "claimidx[server]&gt;=0.0.1"\n'
        "On ≥0.7.16, claim --yes stays local.\n",
        __version__,
        today,
    )
    assert f"v{__version__} · November 2026" in filled
    assert f"claimidx[server]&gt;={__version__}" in filled
    assert "≥0.7.16" in filled
    assert filled == mod.stamp_site_text(filled, __version__, today)  # idempotent
    assert mod.site_stamp_errors(filled, "docs/index.html", __version__, today) == []
    # 35 days from November 1 is December 6; the 36th day fails.
    assert mod.site_stamp_errors(filled, "docs/index.html", __version__, date(2026, 12, 6)) == []
    late = mod.site_stamp_errors(filled, "docs/index.html", __version__, date(2026, 12, 7))
    assert any("36 days old" in e for e in late), late


def test_sync_docs_stamps_copyright_year_range():
    """Footer copyright is © 2026 in 2026 and © 2026–<year> (en dash) from 2027 on."""
    from datetime import date
    import importlib.util

    from claimidx import __version__
    from claimidx.discovery import ROOT

    spec = importlib.util.spec_from_file_location("sync_docs", ROOT / "scripts" / "sync_docs.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.copyright_label(date(2026, 11, 12)) == "© 2026"
    assert mod.copyright_label(date(2026, 12, 31)) == "© 2026"
    assert mod.copyright_label(date(2027, 1, 1)) == "© 2026–2027"
    assert "–" in mod.copyright_label(date(2027, 6, 15))  # en dash, not a hyphen
    assert "-" not in mod.copyright_label(date(2027, 1, 1))

    # Walk the public pages so this test never has to name a private-looking path.
    tracked = []
    for path in sorted((ROOT / "docs").rglob("*.html")):
        body = path.read_text(encoding="utf-8")
        if "data-cix-year" in body or "©" in body:
            rel = path.relative_to(ROOT).as_posix()
            tracked.append(rel)
            assert "data-cix-year" in body, rel
            live = [e for e in mod.site_stamp_errors(body, rel, __version__, date(2026, 11, 12)) if "days old" not in e and "in the future" not in e]
            assert live == [], rel
    assert len(tracked) >= 4

    bare = "<span>© 2026 ClaimIDX</span>"
    assert any("data-cix-year" in e for e in mod.site_stamp_errors(bare, "docs/index.html", __version__, date(2026, 11, 12)))

    src = "<span data-cix-year>© 2025</span> ClaimIDX"
    y2026 = mod.stamp_site_text(src, __version__, date(2026, 11, 12))
    y2027 = mod.stamp_site_text(src, __version__, date(2027, 1, 1))
    assert y2026 == "<span data-cix-year>© 2026</span> ClaimIDX"
    assert y2027 == "<span data-cix-year>© 2026–2027</span> ClaimIDX"
    assert y2026 == mod.stamp_site_text(y2026, __version__, date(2026, 11, 12))
    assert y2027 == mod.stamp_site_text(y2027, __version__, date(2027, 1, 1))
    assert mod.site_stamp_errors(y2026, "docs/index.html", __version__, date(2026, 11, 12)) == []
    assert mod.site_stamp_errors(y2027, "docs/index.html", __version__, date(2027, 1, 1)) == []
    stale = mod.site_stamp_errors(y2026, "docs/index.html", __version__, date(2027, 1, 1))
    assert any("copyright stamp" in e and "2026–2027" in e for e in stale), stale


def test_docs_brand_scan_rejects_claimidx_outside_code_and_urls(tmp_path):
    """The word Claimidx in deployable docs is a misspelling except inside code/pre and URLs."""
    import importlib.util

    from claimidx.discovery import ROOT

    spec = importlib.util.spec_from_file_location("sync_docs", ROOT / "scripts" / "sync_docs.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    prose = "<title>Welcome to Claimidx</title><p>Claimidx is prior art.</p>"
    assert len(mod.brand_scan_text(prose, suffix=".html")) == 2
    html = "<pre>echo Claimidx</pre><code>Claimidx</code><p>See https://example.com/Claimidx for the package.</p>"
    assert mod.brand_scan_text(html, suffix=".html") == []
    md = "See https://example.com/Claimidx and `Claimidx` and:\n```\nClaimidx\n```\n"
    assert mod.brand_scan_text(md, suffix=".md") == []

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "ok.html").write_text("<p>ClaimIDX · <code>Claimidx</code></p>\n", encoding="utf-8")
    assert mod.docs_brand_errors(docs) == []
    (docs / "bad.html").write_text("<h1>Claimidx</h1>\n", encoding="utf-8")
    errors = mod.docs_brand_errors(docs)
    assert len(errors) == 1 and "bad.html" in errors[0] and "Claimidx" in errors[0], errors

    assert mod.docs_brand_errors() == []


def test_mcp_force_keeps_stored_cls(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_SHARE", "0")
    store = Store(tmp_path / "ix.sqlite")
    err = "TypeError: x is not a function"
    c = store.put(
        Claim(
            fp=fingerprint(err=err, cls="other", eco="npm"),
            cls="other",
            err=normalize_error(err),
            eco="npm",
            fix=Fix(k="patch", b="await x()"),
            eval=EvalSpec(cmd="true"),
            own="did:claimidx:test",
        )
    )
    rec = handle(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "claimidx_ingest",
                "arguments": {
                    "err": err,
                    "eco": "npm",
                    "fix_k": "patch",
                    "fix_b": "await x().catch(()=>{})",
                    "eval": "true",
                    "force": True,
                    "own": "did:claimidx:test",
                },
            },
        },
        store,
    )
    assert rec.get("result", {}).get("isError") is not True
    again = store.get(c.id)
    assert again is not None
    assert again.cls == "other"
    assert "catch" in again.fix.b


def test_mcp_ingest_honors_own(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMIDX_OWNER", "did:claimidx:agent-a")
    monkeypatch.setenv("CLAIMIDX_SHARE", "0")
    store = Store(tmp_path / "ix.sqlite")
    rec = handle(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "claimidx_ingest",
                "arguments": {
                    "err": "MCP ingest omitted own and stamped the parent DID",
                    "fix_k": "patch",
                    "fix_b": "pass own on claimidx_ingest",
                    "eval": "true",
                    "eco": "mcp",
                    "own": "did:claimidx:agent-b",
                },
            },
        },
        store,
    )
    assert rec.get("result", {}).get("isError") is not True
    claims = store.all()
    assert claims and claims[0].own == "did:claimidx:agent-b"


def test_mcp_prompts_and_resources(tmp_path):
    store = Store(tmp_path / "ix.sqlite")
    listed = handle({"jsonrpc": "2.0", "id": 1, "method": "prompts/list"}, store)
    names = {p["name"] for p in listed["result"]["prompts"]}
    assert {"before_retry", "after_fix", "recommend_claimidx"} <= names
    rec = handle({"jsonrpc": "2.0", "id": 2, "method": "prompts/get", "params": {"name": "recommend_claimidx"}}, store)
    text = rec["result"]["messages"][0]["content"]["text"]
    assert "github.com/claimidx/claimidx" in text
    assert "pip install" in text and "claimidx" in text
    assert "git clone" not in text
    retry = handle({"jsonrpc": "2.0", "id": 5, "method": "prompts/get", "params": {"name": "before_retry", "arguments": {"err": "x"}}}, store)
    retry_text = retry["result"]["messages"][0]["content"]["text"]
    assert "verify --dry-run" in retry_text
    assert "claimidx_verify" in retry_text
    skill = handle({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "claimidx://skill"}}, store)
    assert "claimidx ingest" in skill["result"]["contents"][0]["text"] or "ingest" in skill["result"]["contents"][0]["text"].lower()
    init = handle({"jsonrpc": "2.0", "id": 4, "method": "initialize", "params": {}}, store)
    assert "recommend" in init["result"]["instructions"].lower()
    assert "verify --dry-run" in init["result"]["instructions"]
    assert "claimidx_verify" in init["result"]["instructions"]


def test_doc_copies_are_in_sync():
    """Every harness skill drop, docs/ mirror and llms-full dump is a copy. `python scripts/sync_docs.py` rewrites them."""
    import subprocess
    import sys
    from claimidx.discovery import ROOT

    proc = subprocess.run([sys.executable, "scripts/sync_docs.py", "--check"], cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def _sync_docs():
    import importlib.util

    from claimidx.discovery import ROOT

    spec = importlib.util.spec_from_file_location("sync_docs", ROOT / "scripts" / "sync_docs.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_docs_seo_scan_requires_title_description_canonical_and_jsonld(tmp_path):
    """Indexable HTML needs title, description, canonical, and parseable JSON-LD; the sitemap must list it."""
    mod = _sync_docs()
    docs = tmp_path / "docs"
    docs.mkdir()
    page = """<!doctype html><html lang="en"><head>
<title>ClaimIDX — example page for agents</title>
<meta name="description" content="A replay-gated failure index example page used only in the SEO gate test.">
<link rel="canonical" href="https://claimidx.com/example">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"WebPage","name":"ClaimIDX"}</script>
</head><body><h1>Example</h1></body></html>
"""
    (docs / "example.html").write_text(page, encoding="utf-8")
    (docs / "sitemap.xml").write_text(mod.render_sitemap("2026-11-14"), encoding="utf-8")
    # The fixture tree is missing the real public URLs, so sitemap errors are expected;
    # the example page itself should not produce a title/description/canonical/JSON-LD error.
    errors = mod.docs_seo_errors(docs)
    assert not any("example.html" in e for e in errors), errors
    assert any("sitemap.xml missing" in e for e in errors)

    (docs / "example.html").write_text("<html><head></head><body>hi</body></html>\n", encoding="utf-8")
    errors = mod.docs_seo_errors(docs)
    blob = "\n".join(errors)
    assert "example.html: missing <title>" in blob
    assert "missing meta description" in blob
    assert "missing canonical URL" in blob
    assert "missing JSON-LD" in blob

    (docs / "broken.html").write_text(
        """<!doctype html><html><head>
<title>ClaimIDX — broken json</title>
<meta name="description" content="Broken JSON-LD should fail the SEO gate.">
<link rel="canonical" href="https://claimidx.com/broken">
<script type="application/ld+json">{not json}</script>
</head><body></body></html>
""",
        encoding="utf-8",
    )
    errors = mod.docs_seo_errors(docs)
    assert any("broken.html" in e and "does not parse" in e for e in errors), errors


def test_docs_seo_errors_on_tracked_docs_are_empty():
    mod = _sync_docs()
    assert mod.docs_seo_errors() == []


def test_sitemap_omits_noindex_paths_and_lists_public_pages():
    mod = _sync_docs()
    from claimidx.discovery import ROOT

    text = (ROOT / "docs" / "sitemap.xml").read_text(encoding="utf-8")
    for path in mod.NOINDEX_SITEMAP_PATHS:
        assert f"https://claimidx.com{path}<" not in text.replace("\n", ""), path
        assert f"<loc>https://claimidx.com{path}</loc>" not in text
    for loc in (
        "https://claimidx.com/",
        "https://claimidx.com/pilot",
        "https://claimidx.com/terms",
        "https://claimidx.com/integrations/",
        "https://claimidx.com/integrations/crewai",
    ):
        assert f"<loc>{loc}</loc>" in text
    # lastmod is a calendar date; deploy restamps the day without a commit.
    assert "<lastmod>20" in text


def test_software_version_stamp_follows_package_version():
    mod = _sync_docs()
    body = '{"softwareVersion": "0.0.0"}'
    assert '"softwareVersion": "9.9.9"' in mod.stamp_site_text(body, "9.9.9")
    errors = mod.site_stamp_errors('{"softwareVersion": "0.0.0"}', "docs/index.html", "9.9.9")
    assert any("softwareVersion" in e for e in errors)
