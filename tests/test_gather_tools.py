"""Tests for the MCP gather tools and their opt-in gate
(ietf_llm.mcp.gather.tool_start_gather / tool_gather_status /
gather_enabled / status formatting). The runner itself is stubbed.
"""

from __future__ import annotations
from ietf_llm import mcp

from typing import Any, Dict, List, Tuple

import pytest

from ietf_llm.config import service as service_config
from ietf_llm.gather import runner as gather_runner


# --- gather_enabled ------------------------------------------------------


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_gather_enabled_truthy(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", value)
    assert service_config.gather_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_gather_enabled_explicit_falsy(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # An explicit falsy value forces gather off regardless of the default.
    monkeypatch.setattr(service_config, "_GATHER_DEFAULT", True)
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", value)
    assert service_config.gather_enabled() is False


def test_gather_enabled_unset_follows_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # With the env unset, the result is whatever default was last resolved
    # (the MCP server sets it from the transport at startup).
    monkeypatch.delenv("IETF_LLM_ENABLE_GATHER", raising=False)
    monkeypatch.setattr(service_config, "_GATHER_DEFAULT", True)
    assert service_config.gather_enabled() is True
    monkeypatch.setattr(service_config, "_GATHER_DEFAULT", False)
    assert service_config.gather_enabled() is False


def test_gather_enabled_unrecognised_follows_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A value that is neither truthy nor falsy is treated as unset.
    monkeypatch.setattr(service_config, "_GATHER_DEFAULT", True)
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "maybe")
    assert service_config.gather_enabled() is True


def test_explicit_truthy_overrides_off_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # The env is an override in both directions: on, even when default is off.
    monkeypatch.setattr(service_config, "_GATHER_DEFAULT", False)
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "1")
    assert service_config.gather_enabled() is True


def test_set_gather_default_flows_to_gather_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With the env unset, the resolved default set at startup is what
    # gather_enabled() reports.
    monkeypatch.delenv("IETF_LLM_ENABLE_GATHER", raising=False)
    saved = service_config._GATHER_DEFAULT
    try:
        service_config.set_gather_default(True)
        assert service_config.gather_enabled() is True
        service_config.set_gather_default(False)
        assert service_config.gather_enabled() is False
    finally:
        service_config.set_gather_default(saved)


def test_import_default_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # Baseline for the CLI / import contexts that never call set_gather_default:
    # gather stays off until the MCP server resolves a transport.
    monkeypatch.delenv("IETF_LLM_ENABLE_GATHER", raising=False)
    assert service_config._GATHER_DEFAULT is False
    assert service_config.gather_enabled() is False


def test_gather_hint_phrasing_follows_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # Drift guard: the "go gather" hint and the registration gate read the
    # same resolved flag, so the hint names start_gather iff gather is enabled.
    monkeypatch.delenv("IETF_LLM_ENABLE_GATHER", raising=False)
    monkeypatch.setattr(service_config, "_GATHER_DEFAULT", True)
    assert "start_gather" in service_config.gather_suggestion("tls")
    monkeypatch.setattr(service_config, "_GATHER_DEFAULT", False)
    assert "ietf-llm gather tls" in service_config.gather_suggestion("tls")


# --- tool_start_gather ----------------------------------------------------


def test_start_gather_forwards_spec_and_reports_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: Dict[str, Any] = {}

    def fake_start(spec: gather_runner.GatherSpec) -> Dict[str, Any]:
        captured["spec"] = spec
        return {"started": True, "corpus": spec.corpus}

    monkeypatch.setattr(gather_runner, "start", fake_start)
    out = mcp.gather.tool_start_gather(
        "tls", mailing_list=["tls@ietf.org"], github=["o/r"], months=6, wait=0
    )
    assert "Started gathering 'tls'" in out
    assert "gather_status" in out
    spec = captured["spec"]
    assert spec.corpus == "tls"
    assert spec.mailing_list == ["tls@ietf.org"]
    assert spec.github == ["o/r"]
    assert spec.months == 6


def test_start_gather_still_running_names_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # When the bounded wait expires with the gather still going, the reply must
    # name the stage it is on (surfaced from the status the poll already read),
    # so the caller isn't left guessing between "still working" and "stuck".
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": True, "corpus": spec.corpus},
    )
    monkeypatch.setattr(
        mcp.gather, "_await_gather",
        lambda corpus, budget: {"corpus": corpus, "state": "running",
                                "stage_index": 18, "stage_total": 19,
                                "stage": "embedding index"},
    )
    out = mcp.gather.tool_start_gather("tls", wait=1)
    assert "still gathering" in out
    assert "18/19" in out and "embedding index" in out
    assert "slow part" in out


def test_start_gather_already_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": False, "reason": "already running"},
    )
    out = mcp.gather.tool_start_gather("tls", wait=0)
    assert "already running" in out


def test_start_gather_refuses_zero_months_without_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def fake_start(spec: gather_runner.GatherSpec) -> Dict[str, Any]:
        nonlocal called
        called = True
        return {"started": True, "corpus": spec.corpus}

    monkeypatch.setattr(gather_runner, "start", fake_start)
    out = mcp.gather.tool_start_gather("tls", months=0)
    assert "force" in out
    assert called is False  # refused before a slot is spent


def test_start_gather_allows_zero_months_with_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": True, "corpus": spec.corpus},
    )
    out = mcp.gather.tool_start_gather("tls", months=0, force=True, wait=0)
    assert "Started gathering 'tls'" in out


def test_start_gather_cautions_on_large_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": True, "corpus": spec.corpus},
    )
    out = mcp.gather.tool_start_gather("tls", months=36, wait=0)
    assert "Started gathering 'tls'" in out
    assert "36-month window" in out


def test_start_gather_surfaces_stop_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": True, "corpus": spec.corpus, "cancel_token": "tok123"},
    )
    out = mcp.gather.tool_start_gather("tls", wait=0)
    assert "stop_gather" in out and "tok123" in out


# --- tool_stop_gather -----------------------------------------------------


def test_stop_gather_forwards_and_reports_requested(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: Dict[str, Any] = {}

    def fake_stop(corpus: str, token: str) -> Dict[str, Any]:
        captured["args"] = (corpus, token)
        return {"stopped": True, "corpus": corpus}

    monkeypatch.setattr(gather_runner, "request_stop", fake_stop)
    out = mcp.gather.tool_stop_gather("tls", "tok123")
    assert captured["args"] == ("tls", "tok123")
    assert "Requested stop for 'tls'" in out and "gather_status" in out


def test_stop_gather_bad_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gather_runner, "request_stop",
        lambda corpus, token: {"stopped": False, "reason": "bad token"},
    )
    out = mcp.gather.tool_stop_gather("tls", "wrong")
    assert "does not match" in out


def test_stop_gather_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gather_runner, "request_stop",
        lambda corpus, token: {"stopped": False, "reason": "not running", "state": "done"},
    )
    out = mcp.gather.tool_stop_gather("tls", "tok")
    assert "nothing to stop" in out and "done" in out


def test_stop_gather_contended(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gather_runner, "request_stop",
        lambda corpus, token: {"stopped": False, "reason": "contended", "corpus": corpus},
    )
    out = mcp.gather.tool_stop_gather("tls", "tok")
    assert "not recorded" in out and "stop_gather" in out


def test_stop_gather_rejects_unsafe_name(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def fake_stop(corpus: str, token: str) -> Dict[str, Any]:
        nonlocal called
        called = True
        return {"stopped": True}

    monkeypatch.setattr(gather_runner, "request_stop", fake_stop)
    out = mcp.gather.tool_stop_gather("../etc", "tok")
    assert "not a valid corpus name" in out
    assert called is False


def test_start_gather_forwards_force(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: Dict[str, Any] = {}

    def fake_start(spec: gather_runner.GatherSpec) -> Dict[str, Any]:
        captured["spec"] = spec
        return {"started": True, "corpus": spec.corpus}

    monkeypatch.setattr(gather_runner, "start", fake_start)
    mcp.gather.tool_start_gather("tls", force=True, wait=0)
    assert captured["spec"].force is True


def test_start_gather_similar_exists_steers_to_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {
            "started": False,
            "reason": "similar exists",
            "detail": "'x-new' overlaps an existing corpus: 'x-old' already "
            "covers draft:draft-foo.",
            "corpus": "x-new",
        },
    )
    out = mcp.gather.tool_start_gather("x-new", draft=["draft-foo"])
    # Names the existing corpus, steers to reuse, and offers force as the out.
    assert "x-old" in out
    assert "near-duplicate" in out
    assert "force=True" in out


def test_start_gather_fresh_is_reported_as_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {
            "started": False,
            "reason": "fresh",
            "detail": "tls was gathered 5m ago, within the 6h window — skipped.",
            "corpus": "tls",
        },
    )
    out = mcp.gather.tool_start_gather("tls")
    # Surfaces the skip detail, frames it as success, and points at force=True.
    assert "skipped" in out
    assert "success" in out
    assert "force=True" in out
    assert "already running" not in out


def test_start_gather_rejects_blank_corpus() -> None:
    out = mcp.gather.tool_start_gather("   ")
    assert "corpus name" in out


@pytest.mark.parametrize("name", ["../evil", "a/b", "/etc", "-flag", ".hidden"])
def test_start_gather_rejects_unsafe_name_without_calling_runner(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    def boom(_spec: Any) -> Any:
        raise AssertionError("runner.start must not be reached for unsafe names")

    monkeypatch.setattr(gather_runner, "start", boom)
    out = mcp.gather.tool_start_gather(name)
    assert "not a valid corpus name" in out


# --- tool_gather_status ---------------------------------------------------


def test_gather_status_one_corpus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gather_runner, "read_status",
        lambda corpus: {
            "corpus": corpus, "state": "running", "stage": "github issues",
            "stage_index": 7, "stage_total": 17,
            "started": "2026-06-03T12:00:00Z", "finished": None,
        },
    )
    out = mcp.gather.tool_gather_status("tls")
    assert "**tls**" in out and "running" in out
    assert "stage 7/17 (github issues)" in out


def test_gather_status_renders_stage_detail() -> None:
    out = mcp.gather._format_gather_status(
        {
            "corpus": "httpbis", "state": "running", "stage": "mailing list",
            "stage_index": 3, "stage_total": 17,
            "stage_detail": "ietf-http-wg: 1200/8000 messages downloaded",
            "started": "2026-06-03T12:00:00Z", "finished": None,
        }
    )
    assert "stage 3/17 (mailing list)" in out
    assert "1200/8000 messages downloaded" in out


def test_gather_status_running_notes_stop_requested() -> None:
    out = mcp.gather._format_gather_status(
        {
            "corpus": "tls", "state": "running", "stage": "mailing list",
            "stage_index": 3, "stage_total": 17, "cancel_requested": True,
            "started": "2026-06-03T12:00:00Z", "finished": None,
        }
    )
    assert "stop requested" in out


def test_gather_status_renders_cancelled() -> None:
    out = mcp.gather._format_gather_status(
        {
            "corpus": "tls", "state": "cancelled",
            "started": "2026-06-03T12:00:00Z", "finished": "2026-06-03T12:01:00Z",
        }
    )
    assert "**tls**" in out and "cancelled" in out
    assert "re-run to retry" in out


def _backend_stop_texts(monkeypatch: pytest.MonkeyPatch, backend: str) -> Tuple[str, str]:
    """(stop_gather reply, cancelled status line) under `backend`."""
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", backend)
    monkeypatch.setattr(
        gather_runner, "request_stop", lambda c, t: {"stopped": True, "corpus": c}
    )
    reply = mcp.gather.tool_stop_gather("tls", "tok")
    line = mcp.gather._format_gather_status({"corpus": "tls", "state": "cancelled"})
    return reply, line


def test_stop_and_cancelled_text_differ_by_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Local: the gather wrote into the live cache, so a stop leaves those files.
    # Cloud: nothing was published, so the corpus is as it was. Each backend's
    # text must not make the other's claim.
    local_reply, local_line = _backend_stop_texts(monkeypatch, "local")
    cloud_reply, cloud_line = _backend_stop_texts(monkeypatch, "cloud")
    for text in (local_reply, local_line):
        assert "stay in place" in text
        assert "discarded" not in text and "previous contents" not in text
    for text in (cloud_reply, cloud_line):
        assert "in place" not in text
    assert "not published" in cloud_reply and "previous contents" in cloud_reply
    assert "discarded" in cloud_line
    assert local_reply != cloud_reply and local_line != cloud_line


def test_gather_status_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gather_runner, "read_status", lambda corpus: None)
    out = mcp.gather.tool_gather_status("ghost")
    assert "No gather has been recorded for 'ghost'" in out


def test_gather_status_rejects_unsafe_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_corpus: str) -> Any:
        raise AssertionError("read_status must not see an unsafe name")

    monkeypatch.setattr(gather_runner, "read_status", boom)
    out = mcp.gather.tool_gather_status("../etc/passwd")
    assert "not a valid corpus name" in out


def test_gather_status_all(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: List[Dict[str, Any]] = [
        {"corpus": "tls", "state": "done", "started": "2026-06-03T12:00:00Z",
         "finished": "2026-06-03T12:03:20Z"},
        {"corpus": "quic", "state": "failed", "error": "boom",
         "started": "2026-06-03T12:00:00Z", "finished": "2026-06-03T12:00:05Z"},
    ]
    monkeypatch.setattr(gather_runner, "all_statuses", lambda: rows)
    out = mcp.gather.tool_gather_status(None)
    assert "**tls** — done" in out
    assert "**quic** — failed" in out and "error: boom" in out


def test_gather_status_all_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gather_runner, "all_statuses", lambda: [])
    assert "No gathers" in mcp.gather.tool_gather_status(None)


# --- formatting helpers ---------------------------------------------------


def test_format_done_includes_elapsed() -> None:
    out = mcp.gather._format_gather_status(
        {"corpus": "tls", "state": "done",
         "started": "2026-06-03T12:00:00Z", "finished": "2026-06-03T12:03:20Z"}
    )
    assert "**tls** — done" in out
    assert "3m20s" in out


def test_format_failed_includes_error() -> None:
    out = mcp.gather._format_gather_status(
        {"corpus": "quic", "state": "failed", "error": "network down",
         "started": "2026-06-03T12:00:00Z", "finished": "2026-06-03T12:00:09Z"}
    )
    assert "error: network down" in out
    assert "9s" in out


def test_elapsed_handles_missing_timestamps() -> None:
    assert mcp.session.gather_elapsed({}) == ""


def test_format_done_renders_pipeline_notes() -> None:
    out = mcp.gather._format_gather_status(
        {
            "corpus": "httpbis", "state": "done",
            "started": "2026-06-03T12:00:00Z", "finished": "2026-06-03T12:03:20Z",
            "notes": ["Auto-tracked 1 GitHub repo(s) from discovery: httpwg/http-extensions."],
        }
    )
    assert "**httpbis** — done" in out
    # Notes render on their own indented line below the status line.
    assert "\n  - Auto-tracked 1 GitHub repo(s)" in out
    assert "httpwg/http-extensions" in out


def test_format_interrupted_omits_growing_elapsed() -> None:
    out = mcp.gather._format_gather_status(
        {"corpus": "tls", "state": "interrupted",
         "started": "2026-06-03T12:00:00Z", "finished": None}
    )
    assert "**tls** — interrupted" in out
    assert "re-run" in out
    # No elapsed token (it would grow on every poll); elapsed always has a
    # digit, and nothing else in an interrupted line does.
    assert not any(ch.isdigit() for ch in out)


# --- tool_suggest_github_repos --------------------------------------------


def test_suggest_github_repos_empty_corpus() -> None:
    assert "Provide a Working Group shortname" in mcp.gather.tool_suggest_github_repos("")


def test_suggest_github_repos_invalid_name() -> None:
    out = mcp.gather.tool_suggest_github_repos("../etc")
    assert "not a valid corpus name" in out


def test_suggest_github_repos_renders_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ietf_llm.gather.sources.repo_discovery as rd

    cand = rd.RepoCandidate("httpwg/http-extensions", True, 101, "", False, False)
    cand.draft_files = ["draft-ietf-httpbis-x.md"]
    cand.wg_draft_matches = ["draft-ietf-httpbis-x"]
    cand.issues_active = True
    monkeypatch.setattr(
        rd,
        "discover_group_repos",
        lambda wg, verbose=None: rd.DiscoveryResult(
            wg=wg, candidates=[cand], high_confidence=["httpwg/http-extensions"]
        ),
    )
    out = mcp.gather.tool_suggest_github_repos("httpbis")
    assert "httpwg/http-extensions" in out
    assert 'github=["httpwg/http-extensions"]' in out


# --- start_gather wait/blocking ------------------------------------------


def test_gather_wait_budget_defaults_and_clamps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IETF_LLM_TOOL_TIMEOUT", "120")
    monkeypatch.delenv("IETF_LLM_GATHER_MAX_WAIT", raising=False)
    cap = mcp.env._GATHER_WAIT_MAX_DEFAULT
    # None -> the default budget (block up to the cap); 0/negative -> no wait.
    assert mcp.gather._gather_wait_budget(None) == cap
    assert mcp.gather._gather_wait_budget(0) == 0.0
    assert mcp.gather._gather_wait_budget(-5) == 0.0
    # A request under the cap is honoured as-is (strictly below it, so this
    # distinguishes "honoured" from "clamped to the cap").
    assert mcp.gather._gather_wait_budget(cap - 2) == cap - 2
    # Any larger request is clamped to the cap, well under the deadline headroom.
    assert mcp.gather._gather_wait_budget(10_000) == cap
    # The cap applies even with the deadline disabled.
    monkeypatch.setenv("IETF_LLM_TOOL_TIMEOUT", "0")
    assert mcp.gather._gather_wait_budget(10_000) == cap


def test_gather_wait_budget_clamps_against_elapsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Time already spent in the call (e.g. a slow cloud `start()`) shrinks the
    # budget so the wait can't outlive the offload deadline — even below the max.
    monkeypatch.setenv("IETF_LLM_TOOL_TIMEOUT", "120")
    # 120 - 100 elapsed - 15 margin = 5 headroom, below the 10s cap -> 5.
    assert mcp.gather._gather_wait_budget(None, elapsed=100) == 5
    # No headroom left -> don't wait at all (rather than overshoot the deadline).
    assert mcp.gather._gather_wait_budget(None, elapsed=200) == 0.0


def test_gather_max_wait_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # One knob for both tools, from IETF_LLM_GATHER_MAX_WAIT.
    monkeypatch.setenv("IETF_LLM_TOOL_TIMEOUT", "120")
    default = mcp.env._GATHER_WAIT_MAX_DEFAULT
    # Unset -> the built-in default; unparseable -> the default too.
    monkeypatch.delenv("IETF_LLM_GATHER_MAX_WAIT", raising=False)
    assert mcp.env.gather_max_wait() == default
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_WAIT", "not-a-number")
    assert mcp.env.gather_max_wait() == default
    # A positive value re-caps both tools (request clamped; default block == cap).
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_WAIT", "5")
    assert mcp.env.gather_max_wait() == 5.0
    assert mcp.gather._gather_wait_budget(30) == 5
    assert mcp.gather._gather_wait_budget(None) == 5
    # Negative clamps to 0.
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_WAIT", "-3")
    assert mcp.env.gather_max_wait() == 0.0


def test_gather_max_wait_zero_disables_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    # 0 makes both tools return immediately, whatever wait is requested.
    monkeypatch.setenv("IETF_LLM_TOOL_TIMEOUT", "120")
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_WAIT", "0")
    assert mcp.gather._gather_wait_budget(None) == 0.0
    assert mcp.gather._gather_wait_budget(30) == 0.0
    assert mcp.gather._gather_wait_budget(0) == 0.0


def test_gather_status_call_hint_respects_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    # The poll hint carries wait= at the cap, and drops it entirely when 0.
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_WAIT", "10")
    assert "wait=10" in mcp.session.gather_status_call("tls")
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_WAIT", "0")
    hint = mcp.session.gather_status_call("tls")
    assert "wait" not in hint
    assert 'gather_status(corpus="tls")' in hint
    # A sub-second (but non-zero) cap still blocks, so the hint shows wait>=1
    # rather than a contradictory "wait=0".
    monkeypatch.setenv("IETF_LLM_GATHER_MAX_WAIT", "0.5")
    assert "wait=1" in mcp.session.gather_status_call("tls")


def test_start_gather_wait_returns_done(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": True, "corpus": spec.corpus},
    )
    monkeypatch.setattr(
        gather_runner, "read_status",
        lambda corpus: {"corpus": corpus, "state": "done"},
    )
    out = mcp.gather.tool_start_gather("tls")  # blocks by default
    assert "done" in out
    assert "Ready" in out and "query 'tls'" in out


def test_start_gather_wait_times_out_reports_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": True, "corpus": spec.corpus, "cancel_token": "tok"},
    )
    monkeypatch.setattr(
        gather_runner, "read_status",
        lambda corpus: {"corpus": corpus, "state": "running"},
    )
    out = mcp.gather.tool_start_gather("tls", wait=0.05)
    assert "still gathering" in out
    # Falls back to the start reply, so the poll hint + stop token survive.
    assert "gather_status" in out and "tok" in out


def test_start_gather_wait_zero_does_not_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": True, "corpus": spec.corpus},
    )

    def boom(corpus: str) -> Any:
        raise AssertionError("read_status must not be polled when wait=0")

    monkeypatch.setattr(gather_runner, "read_status", boom)
    out = mcp.gather.tool_start_gather("tls", wait=0)
    assert "Started gathering 'tls'" in out


def test_start_gather_wait_polls_already_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A gather already in flight (here or another host) is still waited on.
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": False, "reason": "already running"},
    )
    monkeypatch.setattr(
        gather_runner, "read_status",
        lambda corpus: {"corpus": corpus, "state": "done"},
    )
    out = mcp.gather.tool_start_gather("tls", wait=5)
    assert "done" in out and "Ready" in out


def test_start_gather_wait_does_not_poll_when_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # "fresh, skipped" is already current — nothing to wait on.
    monkeypatch.setattr(
        gather_runner, "start",
        lambda spec: {"started": False, "reason": "fresh", "detail": "skipped.", "corpus": "tls"},
    )

    def boom(corpus: str) -> Any:
        raise AssertionError("a fresh corpus must not be polled")

    monkeypatch.setattr(gather_runner, "read_status", boom)
    out = mcp.gather.tool_start_gather("tls")
    assert "skipped" in out


# --- gather_status wait ---------------------------------------------------


def test_gather_status_immediate_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # Default is "report now": a running gather is reported as running, not
    # waited on (read_status is consulted exactly once).
    calls = {"n": 0}

    def one_read(corpus: str) -> Dict[str, Any]:
        calls["n"] += 1
        return {"corpus": corpus, "state": "running"}

    monkeypatch.setattr(gather_runner, "read_status", one_read)
    out = mcp.gather.tool_gather_status("tls")
    assert "running" in out
    assert calls["n"] == 1


def test_gather_status_wait_blocks_to_done(monkeypatch: pytest.MonkeyPatch) -> None:
    states = iter(["running", "done"])

    def progressing(corpus: str) -> Dict[str, Any]:
        return {"corpus": corpus, "state": next(states, "done")}

    monkeypatch.setattr(gather_runner, "read_status", progressing)
    out = mcp.gather.tool_gather_status("tls", wait=5)
    assert "done" in out


def test_gather_status_wait_skips_when_already_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A terminal state returns at once even with a wait set (no extra polling).
    calls = {"n": 0}

    def one_read(corpus: str) -> Dict[str, Any]:
        calls["n"] += 1
        return {"corpus": corpus, "state": "done"}

    monkeypatch.setattr(gather_runner, "read_status", one_read)
    out = mcp.gather.tool_gather_status("tls", wait=5)
    assert "done" in out
    assert calls["n"] == 1


def test_gather_status_unknown_corpus_does_not_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gather_runner, "read_status", lambda corpus: None)
    out = mcp.gather.tool_gather_status("tls", wait=5)
    assert "No gather has been recorded" in out
