"""Tests for corpus-shape inference (_resolve_corpus_shape): a name is
classified as a Datatracker group, a synthetic (x-) corpus, an inferred
mailing-list corpus, or rejected as a typo — no --list-only flag.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm import config, datatracker_api, freshness
from ietf_llm import months as months_mod
from ietf_llm.cli import main as main_mod
from ietf_llm.datatracker_api import GroupLookup
from ietf_llm.gather import sequencer
from ietf_llm.gather.cli import parse_gather_argv
from ietf_llm.gather.options import GatherOptions
from ietf_llm.gather.lifecycle import GatherOutcome
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_cache_dir, get_wg_file_cache_dir


def _args(wg: str, **kw: Any) -> GatherOptions:
    base: Dict[str, Any] = {
        "wg": wg,
        "mailing_list": None,
        "draft": None,
        "github": None,
        "new_drafts": False,
        "author": None,
    }
    base.update(kw)
    return GatherOptions(**base)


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
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)[:2] == (False, True)


def test_synthetic_name_is_custom_no_group_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # x- short-circuits before any group/list lookup.
    monkeypatch.setattr(
        sequencer, "lookup_group",
        lambda wg: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    args = _args("x-webbotauth")
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)[:2] == (True, False)


def test_non_group_name_that_is_a_list_becomes_list_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, is_group=False, is_list=True)
    args = _args("last-call")
    shape = sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)
    assert shape is not None and shape[:2] == (False, False)
    assert shape[2].mailing_list == ["last-call"]  # defaulted to the name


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
    shape = sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)
    assert shape is not None and shape[:2] == (False, False)
    assert shape[2].mailing_list is None  # untouched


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
    shape = sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)
    assert shape is not None and shape[:2] == (False, False)
    assert shape[2].mailing_list is None


def test_author_flag_is_custom_no_group_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sequencer, "lookup_group",
        lambda wg: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    args = _args("mnot", author="Mark Nottingham")
    shape = sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)
    assert shape is not None and shape[:2] == (False, False)
    assert shape[2].mailing_list is None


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
    )[:2] == (False, False)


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
    args = parse_gather_argv(["httpbis"])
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
    args = parse_gather_argv(["httpbis"])
    pre = sequencer.preflight(args, Verbosity.QUIET)
    assert pre.outcome is GatherOutcome.SKIPPED
    forced = parse_gather_argv(["httpbis", "--force"])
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
    )[:2] == (False, False)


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
    assert sequencer._resolve_corpus_shape(args, {}, Verbosity.QUIET)[:2] == (False, True)


def _quiet_housekeeping(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "ensure_rfc_index", "ensure_rfc_corpus", "ensure_catalog_index",
        "ensure_groups_index", "sync_if_pristine",
    ):
        monkeypatch.setattr(main_mod, name, lambda *a, **k: None)


def _resolve_instead_of_gathering(
    monkeypatch: pytest.MonkeyPatch,
) -> Dict[str, GatherOptions]:
    """Run each gather only as far as resolving its options; returns them by
    corpus as they are resolved."""
    seen: Dict[str, GatherOptions] = {}

    def resolve_only(
        args: GatherOptions, verbosity: Verbosity, _progress: Any, note_fn: Any,
        pre: sequencer.Preflight,
    ) -> GatherOutcome:
        seen[args.wg] = sequencer._resolve_options(
            args, pre.persisted, pre.group_backed, verbosity, note_fn
        )
        return GatherOutcome.GATHERED

    monkeypatch.setattr(sequencer, "_gather_stages", resolve_only)
    return seen


def test_all_does_not_leak_one_corpus_settings_into_the_next(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each corpus of an --all sweep starts from the same CLI options; folding
    # aa's persisted config into them must not reach bb's run or bb's config.
    _quiet_housekeeping(monkeypatch)
    monkeypatch.setattr(main_mod.cli_list, "all_corpora", lambda: ["aa", "bb"])
    monkeypatch.setattr(sequencer, "lookup_group", lambda wg: GroupLookup(None))
    config.save(
        "aa", "gather",
        {"mailing_list": ["aa-list"], "months": 6, "include_related_drafts": True},
    )
    config.save("bb", "gather", {"mailing_list": ["bb-list"]})
    seen = _resolve_instead_of_gathering(monkeypatch)
    monkeypatch.setattr(main_mod.sys, "argv", ["ietf-llm", "--all", "--quiet"])
    main_mod.main()

    aa, bb = seen["aa"], seen["bb"]
    assert (aa.mailing_list, aa.months, aa.include_related_drafts) == (["aa-list"], 6, True)
    assert (bb.mailing_list, bb.months, bb.include_related_drafts) == (
        ["bb-list"], months_mod.DEFAULT_MONTHS, False,
    )
    saved = config.load("bb", "gather")
    assert saved["mailing_list"] == ["bb-list"]
    assert "months" not in saved and "include_related_drafts" not in saved


def test_cli_status_records_a_bare_list_corpus_list(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `ietf-llm last-call` folds the name into mailing_list during preflight;
    # the status record has to show it, as an MCP gather's does.
    _quiet_housekeeping(monkeypatch)
    _patch(monkeypatch, is_group=False, is_list=True)
    specs: List[Dict[str, Any]] = []

    def publish(*_a: Any, spec: Dict[str, Any], **_k: Any) -> GatherOutcome:
        specs.append(spec)
        return GatherOutcome.GATHERED

    monkeypatch.setattr(main_mod.lifecycle, "gather_and_publish", publish)
    monkeypatch.setattr(main_mod.sys, "argv", ["ietf-llm", "last-call", "--quiet"])
    main_mod.main()
    assert specs == [{
        "corpus": "last-call",
        "mailing_list": ["last-call"],
        "months": months_mod.DEFAULT_MONTHS,
    }]


@pytest.mark.parametrize("argv", [["aa"], ["--all"]])
def test_global_settings_are_resolved_once_per_run(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: List[str],
) -> None:
    _quiet_housekeeping(monkeypatch)
    monkeypatch.setattr(main_mod.cli_list, "all_corpora", lambda: ["aa", "bb"])
    monkeypatch.setattr(sequencer, "lookup_group", lambda wg: GroupLookup(None))
    for wg in ("aa", "bb"):
        config.save(wg, "gather", {"mailing_list": [f"{wg}-list"]})
    monkeypatch.setenv("IETF_LLM_EMBED_MODEL", "openai-embed/env")
    seen = _resolve_instead_of_gathering(monkeypatch)
    monkeypatch.setattr(
        main_mod.sys, "argv", ["ietf-llm", *argv, "--embed-model", "openai-embed/cli"]
    )
    main_mod.main()
    assert seen and all(o.embed_model == "openai-embed/env" for o in seen.values())
    assert capsys.readouterr().err.count("Ignoring --embed-model") == 1
    # Only the CLI value is remembered, not the env value or the defaults.
    assert config.load_global() == {"embed_model": "openai-embed/cli"}


def test_resolving_options_leaves_the_callers_options_alone(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        sequencer, "validate_github_repos", lambda names, verbose=None: list(names)
    )
    config.save("aa", "gather", {"github": ["o/saved"], "months": 6})
    args = parse_gather_argv(["aa", "--github", "o/cli"])
    before = copy.deepcopy(args)
    resolved = sequencer._resolve_options(
        args, config.load("aa", "gather"), False, Verbosity.QUIET, None
    )
    assert (resolved.github, resolved.months) == (["o/cli", "o/saved"], 6)
    assert resolved.global_sources is not None
    assert args == before


def test_a_saved_add_mentioned_drafts_survives_a_plain_rerun(
    isolated_home: Path,
) -> None:
    # The flag is store_true, so a run without it parses False; that must read
    # as "not given", not as turning the saved setting off.
    config.save("aa", "gather", {"mailing_list": ["aa-list"], "add_mentioned_drafts": True})
    resolved = sequencer._resolve_options(
        parse_gather_argv(["aa"]), config.load("aa", "gather"), False, Verbosity.QUIET, None
    )
    assert resolved.add_mentioned_drafts is True
    assert config.load("aa", "gather")["add_mentioned_drafts"] is True


# --- gather plan summary (shown at gather start) --------------------------


def _plan_args(**kw: Any) -> GatherOptions:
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
    return GatherOptions(wg="x", **base)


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
        _plan_args(no_embed=True, global_sources={"no_embed": "config"})
    )
    assert "embed=off (from config)" in out

    plain = sequencer._gather_plan_summary(
        _plan_args(no_embed=False, global_sources={"no_embed": "default"})
    )
    assert "embed=on" in plain and "(from" not in plain
