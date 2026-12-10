"""Tests for `get_draft(name, section="authors")`.

The author *parser* is covered in `test_draft_authors.py`; here we test the
tool that locates the newest cached revision across corpora and renders it.
The corpus is seeded in the sandboxed local cache, so the locator runs against
the real store.
"""

from __future__ import annotations
from ietf_llm import mcp

from pathlib import Path

import pytest

from conftest import write_cache_file


def _authors(name: str) -> str:
    return mcp.drafts.tool_get_draft(name, section="authors")


_DRAFT = """\
Internet-Draft                                              Example Draft
Intended status: Standards Track

Body of the draft goes here.

Authors' Addresses

   Alice Example (editor)
   Example Corp
   Email: alice@example.com

   Bob Builder
   Email: bob@builder.example
"""


@pytest.fixture
def _seeded(isolated_home: Path) -> Path:
    """A cache with two revisions of one draft; -02 is newest."""
    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-foo-01.txt", "old rev\n")
    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-foo-02.txt", _DRAFT)
    return isolated_home


def test_draft_authors_picks_newest_revision_and_roles(_seeded):
    out = _authors("draft-ietf-xtest-foo")
    assert "draft-ietf-xtest-foo-02.txt" in out  # newest, not -01
    assert "**Alice Example** (editor), Example Corp — alice@example.com" in out
    assert "**Bob Builder** (author) — bob@builder.example" in out


def test_draft_authors_accepts_versioned_name(_seeded):
    out = _authors("draft-ietf-xtest-foo-01")
    # The version suffix is stripped; still resolves to the newest (-02).
    assert "draft-ietf-xtest-foo-02.txt" in out


def test_draft_authors_unknown_draft(monkeypatch):
    monkeypatch.setattr(mcp.drafts, "list_wgs", lambda: [])
    out = _authors("draft-ietf-xtest-missing")
    assert "No cached draft" in out


@pytest.mark.parametrize(
    "section",
    ["authors", "Author", "Authors' Addresses", "Author's Address", "Authors’ Address"],
)
def test_author_section_spellings(_seeded, section):
    out = mcp.drafts.tool_get_draft("draft-ietf-xtest-foo", section=section)
    assert out.startswith("# Authors of")


def test_a_missing_draft_names_the_group_to_gather(isolated_home, monkeypatch):
    monkeypatch.setenv("IETF_LLM_ENABLE_GATHER", "0")
    assert "`ietf-llm gather xtest`" in _authors("draft-ietf-xtest-missing")
    individual = _authors("draft-someone-missing-thing")
    assert "ietf-llm gather" not in individual and "`draft=`" in individual
    monkeypatch.setattr(
        mcp.drafts.group_mirror, "load_groups", lambda: [{"acronym": "x-wg"}]
    )
    assert "`ietf-llm gather x-wg`" in _authors("draft-ietf-x-wg-missing")


def test_draft_authors_empty_name():
    assert "Provide a draft name" in _authors("")


def test_draft_corpus_none_when_absent(isolated_home):
    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-bar-00.txt")
    assert mcp.drafts._draft_corpus("draft-ietf-xtest-foo") is None


def test_revision_beats_a_lexically_larger_name(isolated_home):
    """-10 is newer than -9 (an int compare, not a string one)."""
    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-foo-9.txt")
    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-foo-10.txt")
    assert "draft-ietf-xtest-foo-10.txt" in _authors("draft-ietf-xtest-foo")


def test_draft_held_by_a_non_owning_corpus_is_still_found(isolated_home):
    """The name implies a WG, but the draft may be cached only under another
    corpus (an individual-draft or topic corpus)."""
    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-other-00.txt")
    write_cache_file(isolated_home, "xother", "drafts/draft-ietf-xtest-foo-03.txt")
    assert mcp.drafts._draft_corpus("draft-ietf-xtest-foo") == "xother"


def test_individual_draft_has_no_owner_but_is_found(isolated_home):
    write_cache_file(isolated_home, "xtest", "drafts/draft-someone-foo-01.txt")
    assert mcp.drafts._draft_corpus("draft-someone-foo") == "xtest"


def test_owner_candidates_handle_hyphenated_acronyms():
    owners = mcp.drafts._owner_candidates
    corpora = ["dns-sd", "dns", "tls"]
    assert owners("draft-ietf-dns-sd-foo", corpora) == ["dns-sd", "dns"]
    assert owners("draft-irtf-tls-foo", corpora) == ["tls"]
    assert owners("draft-someone-tls-foo", corpora) == []
    # The draft's own name keeps at least one token, so a corpus named for it
    # is not mistaken for the owner.
    assert owners("draft-ietf-tls", corpora) == []


_DRAFT_TOOLS = [_authors, mcp.drafts.tool_get_draft]


@pytest.mark.parametrize("tool", _DRAFT_TOOLS)
def test_a_draft_tool_refuses_during_the_corpus_first_gather(_seeded, monkeypatch, tool):
    from ietf_llm.gather import runner as gather_runner

    monkeypatch.setattr(
        gather_runner, "local_inflight",
        lambda wg: {"state": "running", "stage_index": 5, "stage_total": 19}
        if wg == "xtest" else None,
    )
    out = tool("draft-ietf-xtest-foo")
    assert "First gather of 'xtest' is still in progress" in out, out
    assert "alice@example.com" not in out


@pytest.mark.parametrize("tool", _DRAFT_TOOLS)
def test_an_owner_mid_first_gather_yields_to_a_gathered_copy(isolated_home, monkeypatch, tool):
    from ietf_llm.gather import runner as gather_runner

    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-foo-01.txt", _DRAFT)
    write_cache_file(isolated_home, "xother", "drafts/draft-ietf-xtest-foo-00.txt", _DRAFT)
    monkeypatch.setattr(
        gather_runner, "local_inflight",
        lambda wg: {"state": "running", "stage_index": 5, "stage_total": 19}
        if wg == "xtest" else None,
    )
    out = tool("draft-ietf-xtest-foo")
    assert "draft-ietf-xtest-foo-00.txt" in out, out
    assert "First gather" not in out


@pytest.mark.parametrize("tool", _DRAFT_TOOLS)
def test_a_draft_lost_after_the_sweep_is_read_from_another_corpus(
    isolated_home, monkeypatch, tool
):
    """The corpus picked loses the draft before the pinned read (a re-gather in
    place); the tool asks the others again rather than calling it uncached."""
    lost = write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-foo-01.txt", _DRAFT)
    write_cache_file(isolated_home, "xother", "drafts/draft-ietf-xtest-foo-00.txt", _DRAFT)
    real = mcp.drafts._draft_corpus

    def _then_lose(*args, **kwargs):
        picked = real(*args, **kwargs)
        if picked == "xtest":
            Path(lost).unlink()
        return picked

    monkeypatch.setattr(mcp.drafts, "_draft_corpus", _then_lose)
    out = tool("draft-ietf-xtest-foo")
    assert "draft-ietf-xtest-foo-00.txt" in out, out


@pytest.mark.parametrize("tool", _DRAFT_TOOLS)
def test_a_draft_tool_stamps_access_on_the_corpus_it_read(isolated_home, monkeypatch, tool):
    """Only the corpus the draft was read from counts as used, not every
    corpus the lookup listed."""
    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-bar-00.txt")
    write_cache_file(isolated_home, "xother", "drafts/draft-ietf-xtest-foo-03.txt", _DRAFT)
    noted: list[str] = []
    monkeypatch.setattr(mcp.guards, "note_access", noted.append)
    out = tool("draft-ietf-xtest-foo")
    assert "draft-ietf-xtest-foo-03.txt" in out, out
    assert noted == ["xother"]


def test_a_failing_corpus_does_not_fail_the_lookup(isolated_home, monkeypatch):
    """One corpus whose listing raises (an S3 error, a bad manifest) is treated
    as holding nothing, for the owner and the non-owner sweep alike."""
    write_cache_file(isolated_home, "xother", "drafts/draft-ietf-xtest-foo-03.txt")
    write_cache_file(isolated_home, "xtest", "drafts/draft-ietf-xtest-bar-00.txt")
    write_cache_file(isolated_home, "xbad", "drafts/draft-ietf-xtest-foo-09.txt")
    real = mcp.drafts.list_corpus_files

    def _flaky(wg: str, subdir: str):
        if wg in ("xbad", "xtest"):
            raise RuntimeError("boom")
        return real(wg, subdir)

    monkeypatch.setattr(mcp.drafts, "list_corpus_files", _flaky)
    assert mcp.drafts._draft_corpus("draft-ietf-xtest-foo") == "xother"
