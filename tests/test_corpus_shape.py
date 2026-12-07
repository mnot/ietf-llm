"""Tests for corpus-shape inference (_resolve_corpus_shape): a name is
classified as a Datatracker group, a synthetic (x-) corpus, an inferred
mailing-list corpus, or rejected as a typo — no --list-only flag.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm import config, datatracker_api, freshness
from ietf_llm.cli import main as main_mod
from ietf_llm.datatracker_api import GroupLookup
from ietf_llm.gather import sequencer
from ietf_llm.gather.lifecycle import GatherOutcome
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_cache_dir, get_wg_file_cache_dir


def _args(wg: str, **kw: Any) -> argparse.Namespace:
    base: Dict[str, Any] = {
        "wg": wg,
        "mailing_list": None,
        "draft": None,
        "github": None,
        "new_drafts": False,
        "author": None,
    }
    base.update(kw)
    return argparse.Namespace(**base)


def _patch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_group: bool,
    is_list: bool,
) -> None:
    monkeypatch.setattr(
        sequencer,
        "lookup_group",
        lambda wg: GroupLookup({"id": 1} if is_group else None),
    )
    monkeypatch.setattr(
        sequencer,
        "validate_list_names",
        lambda names, verbose: list(names) if is_list else [],
    )


def test_group_name_is_group_backed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, is_group=True, is_list=False)
    args = _args("httpbis")
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET) == (False, True)


def test_synthetic_name_is_custom_no_group_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # x- short-circuits before any group/list lookup.
    monkeypatch.setattr(
        sequencer, "lookup_group",
        lambda wg: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    args = _args("x-webbotauth")
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET) == (True, False)


def test_non_group_name_that_is_a_list_becomes_list_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, is_group=False, is_list=True)
    args = _args("last-call")
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET) == (False, False)
    assert args.mailing_list == ["last-call"]  # defaulted to the name


def test_typo_name_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, is_group=False, is_list=False)
    args = _args("htpbis")
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET) is None


def test_explicit_sources_make_a_custom_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A non-group name with explicit --draft is a deliberate custom
    # corpus; the name is not validated as a list and not rejected.
    _patch(monkeypatch, is_group=False, is_list=False)
    args = _args("mywatch", draft=["draft-foo-bar"])
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET) == (False, False)
    assert args.mailing_list is None  # untouched


def test_new_drafts_flag_is_custom_no_group_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A generative flag short-circuits to a custom corpus before any
    # group/list lookup, and doesn't default the list to the name.
    monkeypatch.setattr(
        sequencer, "lookup_group",
        lambda wg: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    args = _args("new-ids", new_drafts=True)
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET) == (False, False)
    assert args.mailing_list is None


def test_author_flag_is_custom_no_group_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sequencer, "lookup_group",
        lambda wg: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    args = _args("mnot", author="Mark Nottingham")
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET) == (False, False)
    assert args.mailing_list is None


def test_persisted_sources_count_on_rerun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bare re-run of a custom corpus: no CLI sources, but persisted ones
    # exist → not rejected, list not re-defaulted.
    _patch(monkeypatch, is_group=False, is_list=False)
    args = _args("mywatch")
    persisted: Dict[str, Any] = {"mailing_list": ["somelist"]}
    assert sequencer._resolve_corpus_shape(
        args, persisted, Verbosity.QUIET
    ) == (False, False)


class _Resp:
    def json(self) -> Dict[str, Any]:
        return {"objects": [{"id": 1, "acronym": "httpbis"}], "meta": {}}


def _datatracker(monkeypatch: pytest.MonkeyPatch, *, up: List[bool]) -> None:
    """Stub the group endpoint: a response while `up[0]`, else a failed fetch
    (`fetch_resource` returns None for a 5xx, a timeout or a block alike)."""
    datatracker_api.clear_group_caches()
    monkeypatch.setattr(
        datatracker_api, "fetch_resource", lambda *a, **k: _Resp() if up[0] else None
    )


def test_group_lookup_outage_is_not_a_custom_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A failed group lookup used to read as "no such group": a real WG was
    # classified custom, its name persisted as a mailing list, and the gather
    # went on to stamp it fresh.
    _datatracker(monkeypatch, up=[False])
    monkeypatch.setattr(
        sequencer,
        "validate_list_names",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("list probe ran")),
    )
    args = _args("httpbis")
    with pytest.raises(sequencer.GroupLookupUnavailable):
        sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)
    assert args.mailing_list is None


class _BodyResp:
    def __init__(self, body: Dict[str, Any]) -> None:
        self._body = body

    def json(self) -> Dict[str, Any]:
        return self._body


@pytest.mark.parametrize(
    "body", [{"detail": "throttled"}, {"objects": None, "meta": {}}, {"objects": []}]
)
def test_malformed_group_reply_is_not_a_custom_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, body: Dict[str, Any]
) -> None:
    datatracker_api.clear_group_caches()
    monkeypatch.setattr(datatracker_api, "fetch_resource", lambda *a, **k: _BodyResp(body))
    monkeypatch.setattr(
        sequencer,
        "validate_list_names",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("list probe ran")),
    )
    args = _args("httpbis")
    with pytest.raises(sequencer.GroupLookupUnavailable):
        sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)
    assert args.mailing_list is None


def test_preflight_reports_unavailable_and_persists_nothing(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _datatracker(monkeypatch, up=[False])
    config.save("httpbis", "gather", {"github": ["httpwg/http-extensions"]})
    before = config.load("httpbis", "gather")
    args = main_mod.build_parser().parse_args(["httpbis"])
    pre = sequencer.preflight(args, Verbosity.QUIET)
    assert pre.outcome is GatherOutcome.UNAVAILABLE
    assert config.load("httpbis", "gather") == before
    assert not os.path.exists(os.path.join(get_cache_dir(), "httpbis"))


def test_preflight_skips_a_fresh_corpus_during_an_outage(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Datatracker being down only matters when a gather is due: a corpus inside
    # the freshness window skips (exit 0) as it would with Datatracker up.
    _datatracker(monkeypatch, up=[False])
    freshness.record_gather("httpbis")
    args = main_mod.build_parser().parse_args(["httpbis"])
    pre = sequencer.preflight(args, Verbosity.QUIET)
    assert pre.outcome is GatherOutcome.SKIPPED
    forced = main_mod.build_parser().parse_args(["httpbis", "--force"])
    assert (
        sequencer.preflight(forced, Verbosity.QUIET).outcome
        is GatherOutcome.UNAVAILABLE
    )


def _gathered(wg: str, *, group_md: bool) -> None:
    freshness.record_gather(wg)
    files = get_wg_file_cache_dir(wg)
    if group_md:
        Path(files, "group.md").write_text("# group\n")


def test_gathered_custom_corpus_proceeds_during_an_outage(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gathered before, persisted sources, no group.md: never a group, so an
    # outage need not stop it.
    _datatracker(monkeypatch, up=[False])
    _gathered("last-call", group_md=False)
    persisted = {"mailing_list": ["last-call"]}
    assert sequencer._resolve_corpus_shape(
        _args("last-call"), persisted, Verbosity.QUIET
    ) == (False, False)


@pytest.mark.parametrize(
    ("gathered", "group_md", "persisted"),
    [
        (True, True, {"github": ["httpwg/http-extensions"]}),  # a WG: has group.md
        (False, False, {"mailing_list": ["last-call"]}),  # never gathered
        (True, False, {}),  # no persisted sources
    ],
)
def test_outage_still_stops_a_corpus_that_may_be_a_group(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    gathered: bool,
    group_md: bool,
    persisted: Dict[str, Any],
) -> None:
    _datatracker(monkeypatch, up=[False])
    if gathered:
        _gathered("httpbis", group_md=group_md)
    with pytest.raises(sequencer.GroupLookupUnavailable):
        sequencer._resolve_corpus_shape(_args("httpbis"), persisted, Verbosity.QUIET)


def test_group_lookup_failure_is_not_memoised(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = [False]
    _datatracker(monkeypatch, up=up)
    args = _args("httpbis")
    with pytest.raises(sequencer.GroupLookupUnavailable):
        sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)
    up[0] = True  # Datatracker recovers within the same process
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET) == (False, True)


def test_all_isolates_args_per_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: `--all` must give each corpus its own args object. _gather_one
    # -> config.merge mutates args in place (folding a corpus's persisted
    # sources onto it), so a shared Namespace would leak corpus A's repos into
    # corpus B's merge. Simulate that mutation and assert B starts clean.
    monkeypatch.setattr(main_mod.cli_list, "all_corpora", lambda: ["aa", "bb"])
    monkeypatch.setattr(main_mod, "ensure_rfc_index", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "ensure_catalog_index", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "sync_if_pristine", lambda *a, **k: None)
    seen: List[tuple] = []

    def fake_gather_one(args: argparse.Namespace, _verbosity: Any, **_kw: Any) -> GatherOutcome:
        seen.append((args.wg, list(args.github or [])))
        # Stand in for config.merge folding this corpus's persisted repos.
        args.github = list(args.github or []) + [f"{args.wg}/repo"]
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod, "_gather_one", fake_gather_one)
    monkeypatch.setattr(
        main_mod,
        "preflight",
        lambda *a, **k: sequencer.Preflight(None, {}, False, True),
    )
    monkeypatch.setattr(main_mod.sys, "argv", ["ietf-llm", "--all"])
    main_mod.main()
    # Under the bug, bb would arrive carrying ["aa/repo"].
    assert seen == [("aa", []), ("bb", [])]


# --- gather plan summary (shown at gather start) --------------------------


def _plan_args(**kw: Any) -> argparse.Namespace:
    base: Dict[str, Any] = {
        "months": 12,
        "new_drafts": False,
        "author": None,
        "draft": None,
        "mailing_list": None,
        "github": None,
        "add_mentioned_drafts": False,
        "include_related_drafts": False,
        "github_label": None,
        "exclude_github_label": None,
        "no_embed": False,
        "summarize": False,
    }
    base.update(kw)
    return argparse.Namespace(**base)


def test_gather_plan_summary_lists_sources_and_scope() -> None:
    out = sequencer._gather_plan_summary(
        _plan_args(months=6, github=["httpwg/http-core"], mailing_list=["last-call"])
    )
    assert "months=6" in out
    assert "github: httpwg/http-core" in out
    assert "lists: last-call" in out
    assert "embed=on" in out


def test_gather_plan_summary_author_and_new_drafts() -> None:
    assert "author=mnot@mnot.net" in sequencer._gather_plan_summary(
        _plan_args(author="mnot@mnot.net")
    )
    assert "new-drafts" in sequencer._gather_plan_summary(_plan_args(new_drafts=True))


def test_gather_plan_summary_caps_long_lists() -> None:
    out = sequencer._gather_plan_summary(_plan_args(draft=["a", "b", "c", "d", "e"]))
    assert "a, b, c (+2 more)" in out


def test_gather_plan_summary_flags_no_embed() -> None:
    assert "embed=off" in sequencer._gather_plan_summary(_plan_args(no_embed=True))


def test_gather_plan_summary_annotates_config_source() -> None:
    # A surprising embed=off the user didn't ask for this run is traceable
    # to the global config; cli / default sources are left unannotated.
    out = sequencer._gather_plan_summary(
        _plan_args(no_embed=True, _global_sources={"no_embed": "config"})
    )
    assert "embed=off (from config)" in out

    plain = sequencer._gather_plan_summary(
        _plan_args(no_embed=False, _global_sources={"no_embed": "default"})
    )
    assert "embed=on" in plain and "(from" not in plain
