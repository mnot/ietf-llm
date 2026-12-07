"""An upstream failure must never delete what a gather already holds.

The gather sources that decide what a corpus keeps (the draft listing, new-draft
and author discovery, transcript sync, the mail year dumps) call the network,
read an empty or short answer as "nothing there", then write or prune. Each
test seeds a corpus, makes the upstream fail in one way, runs the entry point,
and asserts nothing seeded was lost or emptied. The functions' return types are
not asserted: only what is on disk afterwards.

`xfail(strict=True)` marks a known violation and names the issue that fixes
it; the fixing change removes the marker.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from dulwich import porcelain

from conftest import write_eml
from ietf_llm.gather.sequencer import _gather_dynamic_drafts
from ietf_llm.gather.sources import drafts, mbox, transcripts
from ietf_llm.gather.sources.documents_manifest import (
    load_documents_manifest,
    save_documents_manifest,
)
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_cache_dir
from upstream_fake import Upstream, files_dir, forget_groups, install, page

Q = Verbosity.QUIET
DT = "https://datatracker.ietf.org/api/v1"

#: The three ways a failed Datatracker request reads: refused, HTTP 503, and a
#: 200 carrying an HTML maintenance page.
OUTAGES = ["connection", "http_503", "garbage"]


@pytest.fixture
def upstream(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Upstream]:
    yield install(monkeypatch)
    forget_groups()


def _xfail(reason: str) -> Any:
    """A known violation of an invariant. Only an assertion failure counts: a
    TypeError or fixture error must not hide behind the marker."""
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)


def _outages_xfail(reason: str) -> List[Any]:
    """One parameter per outage kind, each a known violation."""
    return [pytest.param(how, marks=_xfail(reason)) for how in OUTAGES]


def _tree(root: str) -> Dict[str, bytes]:
    """Every file under `root`, by relative path."""
    out: Dict[str, bytes] = {}
    for base, _dirs, names in os.walk(root):
        for name in names:
            path = os.path.join(base, name)
            with open(path, "rb") as fh:
                out[os.path.relpath(path, root)] = fh.read()
    return out


def _assert_nothing_lost(before: Dict[str, bytes], after: Dict[str, bytes]) -> None:
    for rel, content in before.items():
        assert rel in after, f"{rel} was deleted"
        assert after[rel] == content, f"{rel} was rewritten"


def _write(path: str, text: str = "body\n") -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _attempt(upstream: Upstream, needle: str, fn: Any, *args: Any, **kwargs: Any) -> None:
    """Run an entry point, tolerating a raised error: the invariant is about
    what is left on disk, not whether the stage reports the failure by raising
    or by returning. It must have reached the failing upstream first, so an
    entry point that breaks before asking cannot pass."""
    try:
        fn(*args, **kwargs)
    except Exception:  # noqa: BLE001
        pass
    assert upstream.requested(needle), f"the entry point never requested {needle}"


# --- process_documents: the draft listing and documents.json -----------------

WG = "wg1"
SEED_MANIFEST = {
    "draft-ietf-wg1-a": {"expires": "2027-01-01T00:00:00Z", "state": "active"},
    "draft-ietf-wg1-b": {"expires": "", "state": "rfc"},
    "rfc9999": {"expires": "", "state": "rfc"},
}


def _seed_documents() -> None:
    save_documents_manifest(WG, SEED_MANIFEST)
    _write(os.path.join(files_dir(WG), "drafts", "draft-ietf-wg1-a-01.txt"), "A\n")
    _write(os.path.join(files_dir(WG), "drafts", "rfc9999.txt"), "RFC\n")


def _group_ok(up: Upstream, type_slug: str = "wg") -> None:
    up.route("/group/group/", page([{"type": f"{DT}/name/grouptypename/{type_slug}/"}]))


def _states_ok(up: Upstream) -> None:
    up.route(
        "/doc/state/",
        page([{"resource_uri": f"{DT}/doc/state/1/", "slug": "active"}]),
    )


def _draft_listing(name: str, rev: str = "01", **extra: Any) -> Dict[str, Any]:
    return {
        "name": name,
        "rev": rev,
        "expires": "2027-01-01T00:00:00Z",
        "states": [f"{DT}/doc/state/1/"],
        **extra,
    }


def _assert_documents_intact() -> None:
    assert load_documents_manifest(WG) == SEED_MANIFEST
    assert _tree(os.path.join(files_dir(WG), "drafts")) == {
        "draft-ietf-wg1-a-01.txt": b"A\n",
        "rfc9999.txt": b"RFC\n",
    }


@pytest.mark.parametrize(
    "how", _outages_xfail("#435: a failed listing overwrites the manifest")
)
def test_documents_listing_down_keeps_manifest_and_files(
    upstream: Upstream, how: str
) -> None:
    _seed_documents()
    upstream.down("datatracker.ietf.org", how)

    _attempt(upstream, "group__acronym", drafts.process_documents, WG, files_dir(WG), Q)

    _assert_documents_intact()


@_xfail("#435: a failed later page truncates the manifest")
def test_documents_second_page_down_keeps_the_later_documents(
    upstream: Upstream,
) -> None:
    _seed_documents()
    _group_ok(upstream)
    _states_ok(upstream)
    upstream.route("page2", 503)
    upstream.route(
        "type=draft",
        page(
            [_draft_listing("draft-ietf-wg1-a")],
            next_url=f"{DT}/doc/document/?page2=1",
        ),
    )
    upstream.route("type=rfc", page([{"name": "rfc9999"}]))

    _attempt(upstream, "group__acronym", drafts.process_documents, WG, files_dir(WG), Q)

    # `draft-ietf-wg1-b` would have been on the page that failed.
    assert "draft-ietf-wg1-b" in load_documents_manifest(WG)


@_xfail("#435: a failed state map rewrites every state to None")
def test_documents_state_map_down_keeps_previous_states(upstream: Upstream) -> None:
    _seed_documents()
    _group_ok(upstream)
    upstream.route("/doc/state/", 503)
    upstream.route("type=draft", page([_draft_listing("draft-ietf-wg1-a")]))
    upstream.route("type=rfc", page([{"name": "rfc9999"}]))

    _attempt(upstream, "group__acronym", drafts.process_documents, WG, files_dir(WG), Q)

    assert load_documents_manifest(WG)["draft-ietf-wg1-a"]["state"] == "active"


@pytest.mark.parametrize(
    "body",
    [{"detail": "throttled"}, {"meta": {}}, {"objects": None}],
    ids=["detail", "meta", "null"],
)
@_xfail(
    "unfiled: a 200 JSON body without `objects` reads as an empty listing "
    "(still true with #483 applied)"
)
def test_documents_listing_without_objects_keeps_manifest_and_files(
    upstream: Upstream, body: Dict[str, Any]
) -> None:
    _seed_documents()
    _group_ok(upstream)
    _states_ok(upstream)
    upstream.route("type=draft", body)
    upstream.route("type=rfc", body)

    _attempt(upstream, "type=draft", drafts.process_documents, WG, files_dir(WG), Q)

    _assert_documents_intact()


@_xfail(
    "#483: a failed group lookup reads as an IETF group, so a research group's "
    "draft-irtf-<rg>- drafts fail the prefix test and drop out"
)
def test_documents_group_lookup_down_keeps_research_group_drafts(
    upstream: Upstream,
) -> None:
    manifest = {"draft-irtf-wg1-a": {"expires": "2027-01-01T00:00:00Z", "state": "active"}}
    save_documents_manifest(WG, manifest)
    upstream.route("/group/group/", 503)
    _states_ok(upstream)
    upstream.route("type=draft", page([_draft_listing("draft-irtf-wg1-a")]))
    upstream.route("type=rfc", page([]))

    _attempt(upstream, "group__acronym", drafts.process_documents, WG, files_dir(WG), Q)

    assert load_documents_manifest(WG) == manifest


# --- _gather_dynamic_drafts: new-draft and author discovery, then the prune ---

NEW_WG = "wgnew"


def _args(**overrides: Any) -> argparse.Namespace:
    fields: Dict[str, Any] = {
        "wg": NEW_WG,
        "author": None,
        "new_drafts": True,
        "months": 12,
        "draft": None,
    }
    fields.update(overrides)
    return argparse.Namespace(**fields)


def _run_dynamic(args: argparse.Namespace, persisted: Dict[str, Any] | None = None) -> None:
    _gather_dynamic_drafts(args, files_dir(NEW_WG), persisted or {}, Q)


def _seed_new_drafts(*names: str) -> Dict[str, bytes]:
    base = os.path.join(files_dir(NEW_WG), "drafts")
    for name in names:
        _write(os.path.join(base, f"{name}-00.txt"), f"{name}\n")
    return _tree(base)


def _submissions(*names: str, next_url: str | None = None) -> Dict[str, Any]:
    return page([{"name": n} for n in names], next_url=next_url)


@pytest.mark.parametrize(
    "how", _outages_xfail("#436: a failed discovery prunes the corpus")
)
def test_new_drafts_lookup_down_prunes_nothing(upstream: Upstream, how: str) -> None:
    before = _seed_new_drafts("draft-a-one", "draft-b-two", "draft-c-three")
    upstream.down("/submit/submission/", how)

    _attempt(upstream, "/submit/submission/", _run_dynamic, _args())

    _assert_nothing_lost(before, _tree(os.path.join(files_dir(NEW_WG), "drafts")))


@_xfail("#436: a failed later page shortens the keep list")
def test_new_drafts_second_page_down_prunes_nothing(upstream: Upstream) -> None:
    before = _seed_new_drafts("draft-a-one", "draft-b-two", "draft-on-page-two")
    upstream.route("page2", 503)
    upstream.route(
        "/submit/submission/",
        _submissions("draft-a-one", "draft-b-two", next_url=f"{DT}/submit/submission/?page2=1"),
    )

    _attempt(upstream, "/submit/submission/", _run_dynamic, _args())

    _assert_nothing_lost(before, _tree(os.path.join(files_dir(NEW_WG), "drafts")))


@pytest.mark.parametrize("how", OUTAGES)
@_xfail("#436: a failed author lookup drops the author's drafts from the keep list")
def test_author_drafts_lookup_down_keeps_the_authors_drafts(
    upstream: Upstream, how: str
) -> None:
    before = _seed_new_drafts("draft-mine-one", "draft-mine-two")
    upstream.route("/person/person/42/", {"name": "A. Author"})
    upstream.down("/doc/documentauthor/", how)
    upstream.route("/submit/submission/", _submissions("draft-new-thing"))

    _attempt(upstream, "/doc/documentauthor/", _run_dynamic, _args(author="42"))

    after = _tree(os.path.join(files_dir(NEW_WG), "drafts"))
    assert {"draft-mine-one-00.txt", "draft-mine-two-00.txt"} <= set(after)
    _assert_nothing_lost(before, after)


@_xfail("#436: an unresolvable author drops the author's drafts from the keep list")
def test_unresolvable_author_keeps_the_authors_drafts(upstream: Upstream) -> None:
    before = _seed_new_drafts("draft-mine-one")
    upstream.down("/person/person/42/", "http_503")
    upstream.route("/submit/submission/", _submissions("draft-new-thing"))

    _attempt(upstream, "/person/person/42/", _run_dynamic, _args(author="42"))

    _assert_nothing_lost(before, _tree(os.path.join(files_dir(NEW_WG), "drafts")))


def test_unbounded_window_prunes_nothing(upstream: Upstream) -> None:
    """A stored --new-drafts meeting a forced `--months 0`: the empty window
    would prune everything, so discovery is skipped."""
    before = _seed_new_drafts("draft-a-one", "draft-b-two")

    _run_dynamic(_args(months=0))

    assert _tree(os.path.join(files_dir(NEW_WG), "drafts")) == before
    assert upstream.requests == []


# --- process_extra_drafts: --draft and discovered drafts ---------------------


@pytest.mark.parametrize("how", OUTAGES)
def test_extra_drafts_lookup_down_deletes_and_writes_nothing(
    upstream: Upstream, how: str
) -> None:
    base = os.path.join(files_dir(WG), "drafts")
    _write(os.path.join(base, "draft-x-y-00.txt"), "00\n")
    _write(os.path.join(base, "draft-x-y-01.txt"), "01\n")
    before = _tree(base)
    upstream.down("datatracker.ietf.org", how)

    written = drafts.process_extra_drafts(["draft-x-y-01"], files_dir(WG), Q)

    assert upstream.requested("datatracker.ietf.org")
    assert written == []
    assert _tree(base) == before


def test_extra_drafts_archive_down_keeps_files_and_writes_no_empty_ones(
    upstream: Upstream,
) -> None:
    base = os.path.join(files_dir(WG), "drafts")
    _write(os.path.join(base, "draft-x-y-00.txt"), "00\n")
    before = _tree(base)
    upstream.route("/doc/document/draft-x-y/", {"rev": "02"})
    upstream.route("draft-x-y-01.txt", "")  # a 200 with no body
    upstream.down("www.ietf.org/archive")

    written = drafts.process_extra_drafts(["draft-x-y"], files_dir(WG), Q)

    assert upstream.requested("www.ietf.org/archive")
    assert written == []
    assert _tree(base) == before


@_xfail("#445: a Datatracker outage drops a correctly named --draft")
def test_validate_keeps_a_draft_name_when_datatracker_is_down(upstream: Upstream) -> None:
    upstream.down("datatracker.ietf.org", "http_503")

    kept = drafts.validate_draft_names(["draft-ietf-foo-bar-07"], Q)

    assert upstream.requested("datatracker.ietf.org")
    assert kept == ["draft-ietf-foo-bar-07"]


# --- process_transcripts: the shared clone of the transcripts data repo ------

TWG = "twg"
TRANSCRIPT = "IETF125-TWG-20260316-0330.md"


def _repo_dir() -> str:
    return os.path.join(get_cache_dir(), "transcripts-repo")


def _seed_transcript() -> Dict[str, bytes]:
    _write(
        os.path.join(files_dir(TWG), "meetings", "ietf124", "transcripts", "202511030900.md"),
        "kept\n",
    )
    return _tree(files_dir(TWG))


def _plant_repo(**names: str) -> None:
    for name, text in names.items():
        _write(os.path.join(_repo_dir(), "transcripts", name), text)


def _run_transcripts() -> List[str]:
    return transcripts.process_transcripts(TWG, files_dir(TWG), Q)


def test_transcripts_clone_failure_keeps_corpus_and_leaves_no_partial_clone(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _seed_transcript()

    def clone(_url: str, target: str, **_kw: Any) -> None:
        os.makedirs(os.path.join(target, "transcripts"))  # a partial checkout
        raise OSError("network down")

    monkeypatch.setattr(porcelain, "clone", clone)

    assert _run_transcripts() == []

    assert _tree(files_dir(TWG)) == before
    assert not os.path.exists(_repo_dir())


def test_transcripts_failed_pull_uses_the_cached_clone(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _seed_transcript()
    _plant_repo(**{TRANSCRIPT: "fresh\n"})

    def pull(*_a: Any, **_kw: Any) -> None:
        raise OSError("network down")

    monkeypatch.setattr(porcelain, "pull", pull)

    written = _run_transcripts()

    assert [os.path.basename(p) for p in written] == ["202603160330.md"]
    _assert_nothing_lost(before, _tree(files_dir(TWG)))


def test_transcripts_diverged_branch_with_failed_reclone_keeps_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _seed_transcript()
    _plant_repo(**{TRANSCRIPT: "stale\n"})

    def pull(*_a: Any, **_kw: Any) -> None:
        raise porcelain.DivergedBranches(b"a", b"b")

    def clone(*_a: Any, **_kw: Any) -> None:
        raise OSError("network down")

    monkeypatch.setattr(porcelain, "pull", pull)
    monkeypatch.setattr(porcelain, "clone", clone)

    assert _run_transcripts() == []

    assert _tree(files_dir(TWG)) == before


def test_transcripts_checkout_without_a_transcripts_dir_keeps_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _seed_transcript()
    os.makedirs(_repo_dir())
    monkeypatch.setattr(porcelain, "pull", lambda *_a, **_kw: None)

    assert _run_transcripts() == []

    assert _tree(files_dir(TWG)) == before


@_xfail("#406: a symlink in the data repo is followed and its target copied")
def test_transcripts_symlink_in_repo_is_not_copied(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = isolated_home / "secret.txt"
    secret.write_text("AWS_SECRET_ACCESS_KEY=hunter2\n")
    os.makedirs(os.path.join(_repo_dir(), "transcripts"))
    os.symlink(secret, os.path.join(_repo_dir(), "transcripts", TRANSCRIPT))
    monkeypatch.setattr(porcelain, "pull", lambda *_a, **_kw: None)

    _run_transcripts()

    assert b"hunter2" not in b"".join(_tree(files_dir(TWG)).values())


# --- sync_mailing_list: the merged year dumps --------------------------------

MWG = "mwg"


def _mail_dump(year: int = 2026) -> str:
    path = os.path.join(files_dir(MWG), "raw", f"mail-archive-{year}.txt")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _sync_lists(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path, arrivals: Dict[str, Any]
) -> None:
    """Run `sync_mailing_list` over lists a and b. `arrivals` maps a list name
    to the messages `(uid, subject)` its IMAP sync delivers this run, or to an
    exception its sync raises."""

    def attempt(list_name: str, _months: Any, _cache_dir: str, *_rest: Any) -> Any:
        outcome = arrivals[list_name]
        if isinstance(outcome, Exception):
            raise outcome
        for uid, subject in outcome:
            write_eml(
                isolated_home, MWG, list_name, uid, subject,
                "who@example.org", "Mon, 02 Mar 2026 10:00:00 +0000",
            )
        return [str(uid) for uid, _ in outcome], len(outcome), None

    monkeypatch.setattr(mbox, "_imap_sync_attempt", attempt)
    mbox.sync_mailing_list(
        MWG, files_dir(MWG), extra_lists=["a", "b"], auto_discover=False, verbose=Q
    )


def test_mail_outage_with_no_new_mail_keeps_the_year_dumps(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sync_lists(monkeypatch, isolated_home, {"a": [(1, "alpha thread")], "b": [(1, "beta thread")]})
    before = _mail_dump()

    _sync_lists(monkeypatch, isolated_home, {"a": OSError("down"), "b": OSError("down")})

    assert _mail_dump() == before


@_xfail(
    "#512: when one list's sync fails and another brings new mail, the "
    "rewritten year dump drops the failed list's cached messages"
)
def test_mail_one_list_down_while_another_has_new_mail_keeps_the_dump_whole(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sync_lists(monkeypatch, isolated_home, {"a": [(1, "alpha thread")], "b": [(1, "beta thread")]})

    _sync_lists(
        monkeypatch,
        isolated_home,
        {"a": OSError("down"), "b": [(1, "beta thread"), (2, "beta again")]},
    )

    dump = _mail_dump()
    assert "alpha thread" in dump
    assert "beta again" in dump
