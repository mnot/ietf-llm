"""HTTP-transport serve knobs: the configurable Host/Origin allow-list for
DNS-rebinding protection (#41). The validation itself lives in the MCP
library; these tests cover that our env knobs wire it on and off correctly,
plus an end-to-end check that a disallowed Host is rejected.
"""

from __future__ import annotations
from ietf_llm import mcp

import json
from typing import Callable

import pytest
from mcp.server.mcpserver import MCPServer
from starlette.testclient import TestClient

from ietf_llm import __version__, freshness


_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}


_MODERN_HEADERS = {
    **_HEADERS,
    "MCP-Protocol-Version": "2026-07-28",
    "Mcp-Method": "server/discover",
}
_DISCOVER = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "server/discover",
    "params": {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    },
}


def test_csv_env_splits_and_strips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_X", " a.example , , b.example:* ")
    assert mcp.serve._csv_env("IETF_LLM_X") == ["a.example", "b.example:*"]
    monkeypatch.delenv("IETF_LLM_X", raising=False)
    assert mcp.serve._csv_env("IETF_LLM_X") == []


def test_transport_security_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unset must EXPLICITLY disable protection, overriding the MCP library's
    # loopback-only default (which 421s a fronted public-hostname deployment).
    monkeypatch.delenv("IETF_LLM_MCP_ALLOWED_HOSTS", raising=False)
    settings = mcp.serve._transport_security_settings()
    assert settings is not None
    assert settings.enable_dns_rebinding_protection is False


def test_any_host_accepted_when_unset_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With no allow-list, an arbitrary Host (what a proxy may forward) must not
    # be rejected — the regression this guards against is a silent 421.
    monkeypatch.delenv("IETF_LLM_MCP_ALLOWED_HOSTS", raising=False)
    # Built through `_http_app`: in the 2.x SDK the security settings are
    # arguments to `streamable_http_app()`, so dropping them there 421s every
    # fronted deployment while the settings function itself still passes.
    app = mcp.serve._http_app(MCPServer("ietf-llm", instructions="x"))
    with TestClient(app) as client:
        resp = client.post(
            "/mcp", json=_INITIALIZE, headers={**_HEADERS, "Host": "public.example.org"}
        )
    assert resp.status_code == 200


def test_transport_security_on_when_hosts_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_MCP_ALLOWED_HOSTS", "mcp.example.org, localhost:*")
    monkeypatch.setenv("IETF_LLM_MCP_ALLOWED_ORIGINS", "https://app.example.org")
    settings = mcp.serve._transport_security_settings()
    assert settings is not None
    assert settings.enable_dns_rebinding_protection is True
    assert settings.allowed_hosts == ["mcp.example.org", "localhost:*"]
    assert settings.allowed_origins == ["https://app.example.org"]


def test_posture_reports_host_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_MCP_ALLOWED_HOSTS", "mcp.example.org")
    assert mcp.serve._serve_posture("0.0.0.0", 8000)["host_allowlist"] == (
        "mcp.example.org"
    )
    monkeypatch.delenv("IETF_LLM_MCP_ALLOWED_HOSTS", raising=False)
    assert mcp.serve._serve_posture("0.0.0.0", 8000)["host_allowlist"] == "off"
    monkeypatch.setenv("IETF_LLM_MCP_ALLOWED_HOSTS", "loopback")
    loopback = mcp.serve._serve_posture("127.0.0.1", 8000)["host_allowlist"]
    assert "localhost:8000" in loopback.split(",")


def test_stateless_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_MCP_STATELESS", raising=False)
    assert mcp.serve._stateless_http_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_stateless_can_be_disabled(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("IETF_LLM_MCP_STATELESS", value)
    assert mcp.serve._stateless_http_enabled() is False


def test_stateless_setting_reaches_the_http_app(monkeypatch: pytest.MonkeyPatch) -> None:
    # Observable on the wire: a stateful server hands out an Mcp-Session-Id.
    def session_id() -> "str | None":
        app = mcp.serve._http_app(MCPServer("ietf-llm", instructions="x"))
        with TestClient(app) as client:
            resp = client.post("/mcp", json=_INITIALIZE, headers=_HEADERS)
        assert resp.status_code == 200
        return resp.headers.get("mcp-session-id")

    monkeypatch.delenv("IETF_LLM_MCP_STATELESS", raising=False)
    assert session_id() is None
    monkeypatch.setenv("IETF_LLM_MCP_STATELESS", "0")
    assert session_id() is not None


def test_log_verbosity_default_quiet_on_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_LOG_LEVEL", raising=False)
    monkeypatch.delenv("IETF_LLM_MCP_TRANSPORT", raising=False)
    assert mcp.common._log_verbosity() is mcp.common.Verbosity.QUIET


def test_log_verbosity_default_status_on_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_LOG_LEVEL", raising=False)
    monkeypatch.setenv("IETF_LLM_MCP_TRANSPORT", "http")
    assert mcp.common._log_verbosity() is mcp.common.Verbosity.STATUS


@pytest.mark.parametrize(
    "value,expected",
    [
        ("quiet", "QUIET"),
        ("status", "STATUS"),
        ("verbose", "VERBOSE"),
        ("progress", "VERBOSE"),
        ("2", "VERBOSE"),
        ("  Status  ", "STATUS"),
    ],
)
def test_log_verbosity_explicit_override(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: str
) -> None:
    # An explicit level overrides the transport default in either direction.
    monkeypatch.setenv("IETF_LLM_MCP_TRANSPORT", "http")
    monkeypatch.setenv("IETF_LLM_LOG_LEVEL", value)
    assert mcp.common._log_verbosity().name == expected


def test_log_verbosity_unrecognised_falls_back_to_transport_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_LOG_LEVEL", "loud")
    monkeypatch.setenv("IETF_LLM_MCP_TRANSPORT", "http")
    assert mcp.common._log_verbosity() is mcp.common.Verbosity.STATUS
    monkeypatch.delenv("IETF_LLM_MCP_TRANSPORT", raising=False)
    assert mcp.common._log_verbosity() is mcp.common.Verbosity.QUIET


def test_posture_reports_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_LOG_LEVEL", "verbose")
    assert mcp.serve._serve_posture("0.0.0.0", 8000)["log_level"] == "verbose"


def test_posture_reports_stateless(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_MCP_STATELESS", raising=False)
    assert mcp.serve._serve_posture("0.0.0.0", 8000)["stateless"] == "yes"
    monkeypatch.setenv("IETF_LLM_MCP_STATELESS", "0")
    assert mcp.serve._serve_posture("0.0.0.0", 8000)["stateless"] == "no"


@pytest.mark.parametrize(
    "transport_env,expected",
    [(None, True), ("stdio", True), ("http", False), ("streamable-http", False)],
)
def test_startup_gather_default_tracks_transport(
    monkeypatch: pytest.MonkeyPatch, transport_env: "str | None", expected: bool
) -> None:
    # main() seeds the in-session gather default from this before the
    # registration gate: stdio on, http off.
    monkeypatch.delenv("IETF_LLM_INDEX_IMMUTABLE", raising=False)
    if transport_env is None:
        monkeypatch.delenv("IETF_LLM_MCP_TRANSPORT", raising=False)
    else:
        monkeypatch.setenv("IETF_LLM_MCP_TRANSPORT", transport_env)
    assert mcp.server._startup_gather_default() is expected


def test_startup_gather_default_off_when_index_immutable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A read-only mount must not default a writer on, even on stdio.
    monkeypatch.delenv("IETF_LLM_MCP_TRANSPORT", raising=False)  # stdio
    monkeypatch.setenv("IETF_LLM_INDEX_IMMUTABLE", "1")
    assert mcp.server._startup_gather_default() is False


def test_posture_reports_gather(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IETF_LLM_ENABLE_GATHER", raising=False)
    saved = freshness._GATHER_DEFAULT
    try:
        freshness.set_gather_default(True)
        assert mcp.serve._serve_posture("0.0.0.0", 8000)["gather"] == "on"
        freshness.set_gather_default(False)
        assert mcp.serve._serve_posture("0.0.0.0", 8000)["gather"] == "off"
    finally:
        freshness.set_gather_default(saved)


def test_handshake_reports_ietf_llm_version() -> None:
    # serverInfo.version must be ietf-llm's own version, not the mcp SDK
    # version MCPServer falls back to when `version` is left unset.
    server = MCPServer("ietf-llm", version=__version__)
    opts = server._lowlevel_server.create_initialization_options()
    assert opts.server_version == __version__


def test_capability_footer_names_version_and_every_feature() -> None:
    footer = mcp.server._capability_footer()
    assert __version__ in footer
    for flag in mcp.server.SERVER_FEATURES:
        assert flag in footer


def test_disallowed_host_is_rejected_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_MCP_ALLOWED_HOSTS", "good.example.org")
    app = mcp.serve._http_app(MCPServer("ietf-llm", instructions="x"))
    # The session manager validates inside its lifespan task group, so drive
    # the app as a context manager (which runs the lifespan).
    with TestClient(app) as client:
        bad = client.post(
            "/mcp", json=_INITIALIZE, headers={**_HEADERS, "Host": "evil.example.org"}
        )
        good = client.post(
            "/mcp", json=_INITIALIZE, headers={**_HEADERS, "Host": "good.example.org"}
        )
    assert bad.status_code == 421  # Misdirected Request: Invalid Host header
    assert good.status_code == 200  # reaches the handler (a real Host)


def test_2026_07_28_discover_end_to_end() -> None:
    # The request Claude clients open with, and the one mcp 1.x answered with a
    # 400 (#259). The version and routing brain must arrive without `initialize`.
    app = mcp.serve._http_app(
        MCPServer("ietf-llm", instructions="ROUTING-BRAIN", version=__version__)
    )
    with TestClient(app) as client:
        resp = client.post(
            "/mcp", json=_DISCOVER, headers={**_MODERN_HEADERS, "Host": "any.example.org"}
        )
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["instructions"] == "ROUTING-BRAIN"
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["version"] == __version__


def test_disallowed_host_is_rejected_on_the_2026_07_28_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IETF_LLM_MCP_ALLOWED_HOSTS", "good.example.org")
    app = mcp.serve._http_app(MCPServer("ietf-llm", instructions="x"))
    with TestClient(app) as client:
        bad = client.post(
            "/mcp", json=_DISCOVER, headers={**_MODERN_HEADERS, "Host": "evil.example.org"}
        )
        good = client.post(
            "/mcp", json=_DISCOVER, headers={**_MODERN_HEADERS, "Host": "good.example.org"}
        )
    assert bad.status_code == 421
    assert good.status_code == 200


@pytest.fixture
def _env(monkeypatch: pytest.MonkeyPatch) -> "Callable[..., None]":
    """Set the bind host and allow-lists, from a clean slate and the default port."""
    for var in (
        "IETF_LLM_MCP_ALLOWED_HOSTS",
        "IETF_LLM_MCP_ALLOWED_ORIGINS",
        "IETF_LLM_MCP_PORT",
    ):
        monkeypatch.delenv(var, raising=False)

    def env(bind: str, hosts: str = "", origins: str = "") -> None:
        monkeypatch.setenv("IETF_LLM_MCP_HOST", bind)
        if hosts:
            monkeypatch.setenv("IETF_LLM_MCP_ALLOWED_HOSTS", hosts)
        if origins:
            monkeypatch.setenv("IETF_LLM_MCP_ALLOWED_ORIGINS", origins)

    return env


def test_loopback_bind_unchecked_without_configuration(
    _env: "Callable[..., None]",
) -> None:
    _env("127.0.0.1")
    assert mcp.serve._transport_security_settings().enable_dns_rebinding_protection is False


@pytest.mark.parametrize("bind", ["127.0.0.1", "localhost", "::1", "0.0.0.0"])
def test_loopback_keyword_expands_to_loopback_names(
    _env: "Callable[..., None]", bind: str
) -> None:
    _env(bind, hosts="loopback")
    settings = mcp.serve._transport_security_settings()
    assert settings.enable_dns_rebinding_protection is True
    assert set(settings.allowed_hosts) == {
        "localhost:8000",
        "127.0.0.1:8000",
        "[::1]:8000",
    }
    assert "http://localhost:*" in settings.allowed_origins
    assert all("example" not in o for o in settings.allowed_origins)


def test_loopback_keyword_adds_another_loopback_bind_address(
    _env: "Callable[..., None]",
) -> None:
    _env("127.0.0.2", hosts="loopback")
    assert "127.0.0.2:8000" in mcp.serve._transport_security_settings().allowed_hosts


def test_loopback_keyword_combines_with_names_and_origins(
    _env: "Callable[..., None]",
) -> None:
    _env("127.0.0.1", hosts="mcp.example.org, loopback", origins="https://app.example.org")
    settings = mcp.serve._transport_security_settings()
    assert "mcp.example.org" in settings.allowed_hosts
    assert "localhost:8000" in settings.allowed_hosts
    assert "loopback" not in settings.allowed_hosts
    assert settings.allowed_origins == ["https://app.example.org"]


def test_loopback_keyword_refuses_foreign_host_and_origin_end_to_end(
    _env: "Callable[..., None]",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # DNS rebinding: a page on attacker.example resolves its name to 127.0.0.1,
    # so the browser sends the attacker's Host and Origin to this server.
    _env("127.0.0.1", hosts="loopback")
    monkeypatch.setenv("IETF_LLM_MCP_TRANSPORT", "http")
    monkeypatch.setenv("IETF_LLM_LOG_FORMAT", "json")
    app = mcp.serve._http_app(MCPServer("ietf-llm", instructions="x"))

    def post(**headers: str) -> int:
        resp = client.post("/mcp", json=_INITIALIZE, headers={**_HEADERS, **headers})
        return resp.status_code

    with TestClient(app) as client:
        capsys.readouterr()
        assert post(Host="attacker.example", Origin="http://attacker.example") == 421
        assert post(Host="localhost:8000", Origin="http://attacker.example") == 403
        assert post(Host="localhost:8000") == 200
        assert post(Host="127.0.0.1:8000", Origin="http://localhost:8000") == 200
        assert post(Host="localhost:8000", Origin="http://localhost:6274") == 200
        assert post(Host="localhost:8000", Origin="https://localhost:8000") == 403
        assert post(Host="[::1]:8000") == 200
    records = [
        json.loads(line)
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("{")
    ]
    refused = [r for r in records if r.get("event") == "request_refused"]
    assert [(r["status"], r["header"], r["value"]) for r in refused] == [
        (421, "host", "attacker.example"),
        (403, "origin", "http://attacker.example"),
        (403, "origin", "https://localhost:8000"),
    ]
    assert "replaces the whole list" in refused[0]["msg"]
    assert "IETF_LLM_MCP_ALLOWED_HOSTS" in refused[0]["msg"]
    assert "IETF_LLM_MCP_ALLOWED_ORIGINS" in refused[1]["msg"]


def test_allowed_origins_without_hosts_warns(_env: "Callable[..., None]") -> None:
    _env("127.0.0.1", origins="https://app.example.org")
    for bind in ("127.0.0.1", "0.0.0.0"):
        warnings = mcp.serve._serve_config_problems(bind)[1]
        assert any("IETF_LLM_MCP_ALLOWED_ORIGINS" in w for w in warnings)
    _env("127.0.0.1", hosts="loopback", origins="https://app.example.org")
    warnings = mcp.serve._serve_config_problems("127.0.0.1")[1]
    assert not any("IETF_LLM_MCP_ALLOWED_ORIGINS" in w for w in warnings)


@pytest.mark.parametrize(
    "bind,hosts,noted",
    [("127.0.0.1", "", True), ("127.0.0.1", "loopback", False), ("0.0.0.0", "", False)],
)
def test_boot_notes_the_loopback_setting_once(
    _env: "Callable[..., None]",
    capsys: pytest.CaptureFixture[str],
    isolated_home: object,
    bind: str,
    hosts: str,
    noted: bool,
) -> None:
    _env(bind, hosts=hosts)
    mcp.serve._validate_serve_config(bind, 8000)
    err = capsys.readouterr().err
    assert err.count("IETF_LLM_MCP_ALLOWED_HOSTS=loopback") == (1 if noted else 0)


def test_loopback_keyword_uses_the_port_an_ephemeral_bind_got(
    _env: "Callable[..., None]", monkeypatch: pytest.MonkeyPatch
) -> None:
    # IETF_LLM_MCP_PORT=0 binds whatever port the OS hands out; the lists are
    # built before that, so they must pick it up from the requests.
    _env("127.0.0.1", hosts="loopback")
    monkeypatch.setenv("IETF_LLM_MCP_PORT", "0")
    app = mcp.serve._http_app(MCPServer("ietf-llm", instructions="x"))

    def post(**headers: str) -> int:
        resp = client.post("/mcp", json=_INITIALIZE, headers={**_HEADERS, **headers})
        return resp.status_code

    with TestClient(app, base_url="http://127.0.0.1:51593") as client:
        # The first request names another port; the lists must still follow
        # the listening socket (scope["server"]), not the client's Host.
        assert post(Host="localhost:6666") == 421
        assert post(Host="localhost:51593", Origin="http://localhost:51593") == 200
        assert post(Host="[::1]:51593") == 200
        assert post(Host="localhost:0") == 421
