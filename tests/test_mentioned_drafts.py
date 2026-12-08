"""Tests for --add-mentioned-drafts (the mentioned-draft derivation)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, List

import pytest

from ietf_llm.gather import sequencer as main_mod
from ietf_llm import config
from ietf_llm.paths import drafts_dir
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

Q = Verbosity.QUIET


def _seed_drafts(cache: str, *files: str) -> None:
    d = drafts_dir(cache)
    os.makedirs(d, exist_ok=True)
    for f in files:
        with open(os.path.join(d, f), "w", encoding="utf-8") as fh:
            fh.write("x\n")


def test_present_draft_names(tmp_path: Path) -> None:
    cache = str(tmp_path)
    _seed_drafts(cache, "draft-foo-bar-00.txt", "draft-foo-bar-01.txt", "rfc9.txt")
    assert main_mod._present_draft_names(cache) == {"draft-foo-bar"}


def test_mentioned_adds_new_valid_drafts_and_persists(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = get_wg_file_cache_dir("rswg")
    _seed_drafts(cache, "draft-already-here-00.txt")  # present → excluded

    fetched: List[str] = []
    # Stub validation (drop the garbage token) and the fetch.
    monkeypatch.setattr(
        main_mod, "confirm_draft_names",
        lambda names, verbose, **_k: [n for n in names if n != "draft-trunc-ate"],
    )
    monkeypatch.setattr(
        main_mod, "process_extra_drafts",
        lambda names, dest, verbose, **_k: fetched.extend(names) or list(names),
    )

    args = argparse.Namespace(wg="rswg", add_mentioned_drafts=True)
    mentioned = [
        "draft-already-here",   # present → skipped
        "draft-new-thing",      # new, valid → added
        "draft-trunc-ate",      # new, invalid → dropped by validation
    ]
    main_mod._gather_mentioned_drafts(args, cache, mentioned, {}, Q)

    assert fetched == ["draft-new-thing"]
    persisted = config.load("rswg", "gather").get("mentioned_drafts")
    assert persisted == ["draft-new-thing"]


def test_mentioned_is_sticky_no_recheck(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = get_wg_file_cache_dir("rswg")
    calls: List[Any] = []
    monkeypatch.setattr(
        main_mod, "confirm_draft_names",
        lambda names, verbose, **_k: calls.append(names) or list(names),
    )
    monkeypatch.setattr(
        main_mod, "process_extra_drafts", lambda names, dest, verbose, **_k: list(names),
    )
    args = argparse.Namespace(wg="rswg", add_mentioned_drafts=True)
    # Everything mentioned is already in the persisted set → no candidates,
    # so validation is never called (no per-gather re-check / churn).
    main_mod._gather_mentioned_drafts(
        args, cache, ["draft-x", "draft-y"], {"mentioned_drafts": ["draft-x", "draft-y"]}, Q
    )
    assert calls == []


def test_mentioned_not_persisted_when_datatracker_unavailable(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The scan's candidates include garbage tokens, so an outage must not
    # pass them as "valid": nothing is persisted (later gathers skip persisted
    # names) and the next gather validates them again.
    import requests
    from types import SimpleNamespace

    def boom(url: str, **_kwargs: object) -> object:
        raise requests.ConnectionError("network down")

    monkeypatch.setattr(
        "ietf_llm.net.transport.http_session",
        lambda retrying=True: SimpleNamespace(get=boom),
    )
    fetched: List[str] = []
    monkeypatch.setattr(
        main_mod, "process_extra_drafts",
        lambda names, dest, verbose, **_k: fetched.extend(names) or list(names),
    )
    cache = get_wg_file_cache_dir("rswg")
    args = argparse.Namespace(wg="rswg", add_mentioned_drafts=True)
    main_mod._gather_mentioned_drafts(
        args, cache, ["draft-real-thing", "draft-trunc-ate"], {}, Q
    )
    assert fetched == []
    assert config.load("rswg", "gather").get("mentioned_drafts") is None


def test_mentioned_candidates_are_looked_up_once(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ietf_llm.gather.sources import drafts

    lookups: List[List[str]] = []

    def fake_revs(names: List[str]) -> Any:
        lookups.append(list(names))
        return {n: (None if n == "draft-trunc-ate" else 3) for n in names}

    monkeypatch.setattr(main_mod, "fetch_current_revs", fake_revs)
    monkeypatch.setattr(drafts, "fetch_current_revs", fake_revs)
    downloaded: List[str] = []
    monkeypatch.setattr(
        drafts, "_download_all_revisions",
        lambda name, rev, out, v: downloaded.append(f"{name}-{rev}") or [],
    )
    cache = get_wg_file_cache_dir("rswg")
    args = argparse.Namespace(wg="rswg", add_mentioned_drafts=True)
    main_mod._gather_mentioned_drafts(
        args, cache, ["draft-new-thing", "draft-trunc-ate"], {}, Q
    )
    assert len(lookups) == 1
    assert downloaded == ["draft-new-thing-3"]
