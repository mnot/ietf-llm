"""Tests for faceted search and chunk_date extraction.

Index-side tests use a stub embedding model so they're fast and
deterministic — no HuggingFace, no API calls. The stub just returns
a constant 8-dim vector for every text, so cosine similarity is 1.0
between any two embeddings; that means the model can't *rank* hits,
but it's still useful for exercising the filter SQL: every chunk
either matches the WHERE clause or doesn't, and the test asserts on
which ones come back.
"""

from __future__ import annotations
from ietf_llm import mcp

from pathlib import Path
from typing import Iterable, List

from ietf_llm import embeddings
from ietf_llm.embeddings.chunking import _normalize_to_utc_iso
from ietf_llm.embeddings.search import Hit, build_index, search
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file


# --- _normalize_to_utc_iso -------------------------------------------------


def test_normalize_rfc5322_utc() -> None:
    assert _normalize_to_utc_iso("Mon, 01 Jan 2025 10:00:00 +0000") == "2025-01-01T10:00:00Z"


def test_normalize_rfc5322_other_tz_converts_to_utc() -> None:
    # 2025-01-01 10:00:00 +0500 should become 05:00:00 UTC.
    assert _normalize_to_utc_iso("Mon, 01 Jan 2025 10:00:00 +0500") == "2025-01-01T05:00:00Z"


def test_normalize_rfc5322_naive_assumed_utc() -> None:
    assert _normalize_to_utc_iso("Mon, 01 Jan 2025 10:00:00") == "2025-01-01T10:00:00Z"


def test_normalize_github_format() -> None:
    assert _normalize_to_utc_iso("2025-01-01 10:00:00 UTC") == "2025-01-01T10:00:00Z"


def test_normalize_malformed_returns_none() -> None:
    assert _normalize_to_utc_iso("not a date") is None
    assert _normalize_to_utc_iso("") is None


# --- Index-with-stub-model fixtures ----------------------------------------


class _StubModel:
    """Returns a fixed unit vector for any text. Lets search() run
    end-to-end without a real embedding backend."""

    def embed(self, _text: str) -> Iterable[float]:  # llm.EmbeddingModel API
        return [1.0] + [0.0] * 7

    def embed_multi(self, texts: List[str]) -> Iterable[List[float]]:
        return [list(self.embed(t)) for t in texts]


def _seed_stub_model(model_name: str = "stub") -> None:
    """Inject the stub into the process-level model cache so build_index
    and search both skip the real loader."""
    embeddings._MODEL_CACHE[model_name] = _StubModel()


def _build_with_stub(wg: str, isolated_home: Path) -> None:
    cache = get_wg_file_cache_dir(wg)
    _seed_stub_model("stub")
    build_index(wg, cache, model_name="stub", verbose=Verbosity.QUIET)


# --- chunk_date in indexed rows --------------------------------------------


def test_thread_chunks_get_chunk_date(isolated_home: Path) -> None:
    # Thread-file message sections carry per-message chunk_date.
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic-a.md",
        (
            "# Topic A\n\n"
            "**Span:** 2025-01-01 → 2025-01-01\n"
            "**Messages:** 1\n\n"
            "## Messages\n\n"
            "### [1] 2025-01-01 10:00 — Alice\n\n"
            "body\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    hits = search("wg", "anything", k=10, verbose=Verbosity.QUIET)
    hits_in_range = search(
        "wg", "anything", k=10,
        since="2024-01-01T00:00:00Z", until="2026-01-01T00:00:00Z",
        verbose=Verbosity.QUIET,
    )
    # Header chunk + one message chunk; only the message chunk is dated.
    assert len(hits) >= 1
    assert len(hits_in_range) >= 1


def test_windowed_chunks_have_null_chunk_date_and_are_filtered_out(
    isolated_home: Path,
) -> None:
    write_cache_file(
        isolated_home, "wg", "draft-foo-00.txt", "Body of the draft. " * 100,
    )
    _build_with_stub("wg", isolated_home)
    # No date filter: chunks show up.
    assert search("wg", "x", k=5, verbose=Verbosity.QUIET)
    # With a date filter: chunks with NULL chunk_date are excluded.
    assert (
        search(
            "wg", "x", k=5, since="2024-01-01T00:00:00Z",
            verbose=Verbosity.QUIET,
        )
        == []
    )


def test_rebuild_prunes_chunks_for_now_ineligible_draft(
    isolated_home: Path,
) -> None:
    """A draft indexed while active, then marked rfc/repl, has its chunks
    pruned on the next build even though its file is unchanged (mtime
    skip can't catch it — _eligible_files no longer returns it)."""
    from ietf_llm.embeddings.storage import chunk_counts
    from ietf_llm.formats.documents_manifest import save_documents_manifest

    write_cache_file(
        isolated_home, "wg", "drafts/draft-ietf-wg-foo-00.txt",
        "Body of the draft. " * 100,
    )
    _build_with_stub("wg", isolated_home)
    assert "drafts/draft-ietf-wg-foo-00.txt" in chunk_counts("wg")

    # Draft is now published; its revision stack should leave the index.
    save_documents_manifest(
        "wg", {"draft-ietf-wg-foo": {"expires": "", "state": "rfc"}},
    )
    _build_with_stub("wg", isolated_home)
    assert "drafts/draft-ietf-wg-foo-00.txt" not in chunk_counts("wg")


# --- Filter behaviour -------------------------------------------------------


def _seed_two_files(isolated_home: Path) -> None:
    """Seed a thread file (dated 2025-01-01) and a per-issue file
    (dated 2026-06-02). The legacy `<wg>-github-<repo>.txt` blob is
    no longer indexed — per-issue .md files cover its content with
    proper per-message chunking."""
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-mail-topic.md",
        (
            "# Mail topic\n\n"
            "**Span:** 2025-01-01 → 2025-01-01\n\n"
            "## Messages\n\n"
            "### [1] 2025-01-01 10:00 — Alice\n\nfoo body\n"
        ),
    )
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/1.md",
        (
            "# Issue #1: Issue topic\n\n"
            "**Repository:** org/repo  \n"
            "**State:** OPEN  \n"
            "**Labels:** Vocabulary, Top-Level, ready to close  \n\n"
            "## Description\n\n"
            "### [1] 2026-06-02 10:00 — Alice _(opened issue)_\n\nbody\n"
        ),
    )


def test_file_pattern_filter_restricts_to_thread_files(
    isolated_home: Path,
) -> None:
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, file_pattern="threads/%", verbose=Verbosity.QUIET,
    )
    assert all(h.file.startswith("threads/") for h in hits)
    assert len(hits) >= 1


def test_file_pattern_filter_restricts_to_github(isolated_home: Path) -> None:
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, file_pattern="issues/%", verbose=Verbosity.QUIET,
    )
    assert all(h.file.startswith("issues/") for h in hits)
    assert hits


def test_since_filter_includes_only_newer_chunks(isolated_home: Path) -> None:
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    # Thread message dated 2025-01-01; issue 2026-06-02. since=2026
    # should leave only the issue chunk.
    hits = search(
        "wg", "x", k=10, since="2026-01-01T00:00:00Z", verbose=Verbosity.QUIET,
    )
    assert all(h.file.startswith("issues/") for h in hits)
    assert hits


def test_until_filter_includes_only_older_chunks(isolated_home: Path) -> None:
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, until="2026-01-01T00:00:00Z", verbose=Verbosity.QUIET,
    )
    assert all(h.file.startswith("threads/") for h in hits)
    assert hits


def test_combined_filters_can_return_empty(isolated_home: Path) -> None:
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    # 2030+ contains nothing.
    hits = search(
        "wg", "x", k=10, since="2030-01-01T00:00:00Z", verbose=Verbosity.QUIET,
    )
    assert hits == []


def _seed_three_days(isolated_home: Path) -> None:
    write_cache_file(
        isolated_home, "wg", "threads/2026-04-09-topic.md",
        (
            "# Topic\n\n"
            "## Messages\n\n"
            "### [1] 2026-04-09 09:00 — Alice\n\nBody one.\n\n"
            "### [2] 2026-04-10 09:00 — Bob\n\nBody two.\n\n"
            "### [3] 2026-04-11 09:00 — Carol\n\nBody three.\n"
        ),
    )
    _build_with_stub("wg", isolated_home)


def _senders(hits: List[Hit]) -> List[str]:
    """Sender names of the message chunks hit, one per message (a day each:
    Alice 04-09, Bob 04-10, Carol 04-11)."""
    return sorted(n for n in ("Alice", "Bob", "Carol") if any(n in h.title for h in hits))


def test_until_date_includes_the_whole_last_day(isolated_home: Path) -> None:
    _seed_three_days(isolated_home)
    hits = search(
        "wg", "x", k=10, until="2026-04-10", verbose=Verbosity.QUIET,
    )
    assert _senders(hits) == ["Alice", "Bob"]


def test_since_and_until_on_one_date_return_that_day(
    isolated_home: Path,
) -> None:
    _seed_three_days(isolated_home)
    hits = search(
        "wg", "x", k=10, since="2026-04-10", until="2026-04-10",
        verbose=Verbosity.QUIET,
    )
    assert _senders(hits) == ["Bob"]


def test_until_day_before_excludes_that_day(isolated_home: Path) -> None:
    _seed_three_days(isolated_home)
    hits = search(
        "wg", "x", k=10, until="2026-04-09", verbose=Verbosity.QUIET,
    )
    assert _senders(hits) == ["Alice"]


def test_until_at_the_last_representable_date(isolated_home: Path) -> None:
    _seed_three_days(isolated_home)
    hits = search(
        "wg", "x", k=10, until="9999-12-31", verbose=Verbosity.QUIET,
    )
    assert _senders(hits) == ["Alice", "Bob", "Carol"]


def test_until_with_a_time_stays_an_instant_bound(isolated_home: Path) -> None:
    _seed_three_days(isolated_home)
    hits = search(
        "wg", "x", k=10, until="2026-04-10T08:00:00Z", verbose=Verbosity.QUIET,
    )
    assert _senders(hits) == ["Alice"]


# --- label filter (per-issue file labels in the chunks index) -------------


def test_issue_chunks_carry_lowercased_labels(isolated_home: Path) -> None:
    # The seed file uses mixed case in the `**Labels:**` header line;
    # the chunker lowercases + comma-normalises for predictable LIKE
    # filtering at search time.
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, file_pattern="issues/%", verbose=Verbosity.QUIET,
    )
    # Every chunk in the issue file inherits the same file-level labels.
    assert hits
    for hit in hits:
        assert hit.labels == "vocabulary,top-level,ready to close"


def test_thread_chunks_have_no_labels(isolated_home: Path) -> None:
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, file_pattern="threads/%", verbose=Verbosity.QUIET,
    )
    assert hits
    assert all(h.labels is None for h in hits)


def test_label_filter_matches_substring_case_insensitively(
    isolated_home: Path,
) -> None:
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    # Caller can pass any case; matched against the normalised column.
    hits = search(
        "wg", "x", k=10, label="Top-Level", verbose=Verbosity.QUIET,
    )
    assert hits
    assert all("top-level" in (h.labels or "") for h in hits)
    # Thread file (no labels at all) must NOT come back.
    assert all(not h.file.startswith("threads/") for h in hits)


def test_label_filter_excludes_unlabelled_chunks(isolated_home: Path) -> None:
    # A label that isn't on the seeded issue should return nothing
    # (and definitely shouldn't surface thread/draft chunks, which
    # have labels=NULL).
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, label="nonexistent", verbose=Verbosity.QUIET,
    )
    assert hits == []


def test_issue_chunks_carry_normalised_state(isolated_home: Path) -> None:
    # The seed file uses uppercase "OPEN" in the **State:** line; the
    # chunker lowercases for predictable filtering.
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, file_pattern="issues/%", verbose=Verbosity.QUIET,
    )
    assert hits
    for hit in hits:
        assert hit.state == "open"


def test_thread_chunks_have_no_state(isolated_home: Path) -> None:
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, file_pattern="threads/%", verbose=Verbosity.QUIET,
    )
    assert hits
    assert all(h.state is None for h in hits)


def test_state_filter_excludes_other_states(isolated_home: Path) -> None:
    # Seed two issues: one OPEN, one CLOSED. state="closed" should
    # return only the closed one.
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/1.md",
        (
            "# Issue #1: Open question\n\n"
            "**State:** OPEN  \n\n"
            "## Description\n\n"
            "### [1] 2026-01-01 10:00 — Alice _(opened issue)_\n\nopen body\n"
        ),
    )
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/2.md",
        (
            "# Issue #2: Resolved question\n\n"
            "**State:** CLOSED  \n\n"
            "## Description\n\n"
            "### [1] 2026-01-02 10:00 — Bob _(opened issue)_\n\nclosed body\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=20, state="closed", verbose=Verbosity.QUIET,
    )
    assert hits
    assert all(h.state == "closed" for h in hits)
    assert all(h.file.endswith("/2.md") for h in hits)


def test_state_filter_excludes_unstated_chunks(isolated_home: Path) -> None:
    # Threads and drafts have state=NULL — a state filter must not
    # return them.
    _seed_two_files(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=20, state="open", verbose=Verbosity.QUIET,
    )
    assert hits
    assert all(not h.file.startswith("threads/") for h in hits)


def test_state_and_label_filters_compose(isolated_home: Path) -> None:
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/3.md",
        (
            "# Issue #3: Closed top-level\n\n"
            "**State:** CLOSED  \n"
            "**Labels:** top-level, ready to close  \n\n"
            "## Description\n\n"
            "### [1] 2026-01-03 10:00 — Carol _(opened issue)_\n\nbody\n"
        ),
    )
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/4.md",
        (
            "# Issue #4: Closed unrelated\n\n"
            "**State:** CLOSED  \n"
            "**Labels:** something-else  \n\n"
            "## Description\n\n"
            "### [1] 2026-01-04 10:00 — Dan _(opened issue)_\n\nbody\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=20,
        state="closed", label="top-level",
        verbose=Verbosity.QUIET,
    )
    assert hits
    assert all(h.file.endswith("/3.md") for h in hits)


def test_issue_file_without_labels_line_gets_null_labels(
    isolated_home: Path,
) -> None:
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/2.md",
        (
            "# Issue #2: No labels here\n\n"
            "**Repository:** org/repo  \n"
            "**State:** OPEN  \n\n"
            "## Description\n\n"
            "### [1] 2026-06-02 10:00 — Alice _(opened issue)_\n\nbody\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=10, file_pattern="issues/%", verbose=Verbosity.QUIET,
    )
    assert hits
    assert all(h.labels is None for h in hits)


# --- mail-archive year-dump exclusion (consumer feedback #7) --------------


# --- sort="date" (chronological lens, consumer feedback #4) --------------


def _seed_chronological_issue(isolated_home: Path) -> None:
    """One issue file with four dated messages spanning Sept-Nov 2025,
    written out of order so a chronological sort has to do real work."""
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/155.md",
        (
            "# Issue #155: Category for RAG\n\n"
            "**State:** CLOSED  \n"
            "**Labels:** top-level  \n\n"
            "## Description\n\n"
            "### [1] 2025-09-15 10:00 — Alice _(opened issue)_\n\n"
            "Early objection: this overlaps with X.\n\n"
            "### [2] 2025-11-20 09:00 — Dan\n\n"
            "Settled position after chairs' resolution.\n\n"
            "### [3] 2025-10-14 14:30 — Martin Thomson\n\n"
            "IETF 124 clarification: actually the shape is Y.\n\n"
            "### [4] 2025-10-02 08:00 — Bob\n\n"
            "Mid-debate proposal.\n"
        ),
    )


def test_sort_date_returns_oldest_first(isolated_home: Path) -> None:
    # The consumer-feedback case: a debate evolving over weeks, where
    # relevance-ranking hides whether a position is early or settled.
    _seed_chronological_issue(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "anything", k=10, sort="date", verbose=Verbosity.QUIET,
    )
    # All four dated message chunks come back (the header chunk has
    # no chunk_date and is filtered out).
    titles = [h.title for h in hits]
    assert len(titles) == 4
    # Strictly ascending by the embedded YYYY-MM-DD prefix.
    assert titles[0].startswith("[1] 2025-09-15")
    assert titles[1].startswith("[4] 2025-10-02")
    assert titles[2].startswith("[3] 2025-10-14")
    assert titles[3].startswith("[2] 2025-11-20")


def test_sort_date_excludes_undated_chunks(isolated_home: Path) -> None:
    # Drafts / transcripts get NULL chunk_date; they have no place in
    # a chronological view of a debate and must be excluded.
    _seed_chronological_issue(isolated_home)
    write_cache_file(
        isolated_home, "wg", "draft-foo-00.txt",
        "draft body " * 200,  # windowed chunker, no chunk_date
    )
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "anything", k=20, sort="date", verbose=Verbosity.QUIET,
    )
    assert hits
    assert all("draft-foo" not in h.file for h in hits)


def test_sort_date_default_is_relevance(isolated_home: Path) -> None:
    # Without sort= the existing relevance behaviour is unchanged.
    # The stub model gives every chunk the same vector, so under
    # relevance ranking the result order is implementation-defined,
    # but it must NOT be ascending-by-date (since that's the new mode).
    _seed_chronological_issue(isolated_home)
    _build_with_stub("wg", isolated_home)
    hits_relevance = search(
        "wg", "anything", k=10, verbose=Verbosity.QUIET,
    )
    hits_date = search(
        "wg", "anything", k=10, sort="date", verbose=Verbosity.QUIET,
    )
    # Date-sorted result is strictly ordered; relevance result happens
    # to not be (or is by accident). The two orderings must differ for
    # the test corpus, otherwise sort="date" isn't doing any work.
    assert [h.title for h in hits_relevance] != [h.title for h in hits_date]


def test_sort_date_composes_with_file_pattern(isolated_home: Path) -> None:
    # Common use case from the docstring: scope chronological mode to
    # a single issue with file_pattern.
    _seed_chronological_issue(isolated_home)
    # Another issue we DON'T want in the result.
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/99.md",
        (
            "# Issue #99: Unrelated\n\n"
            "## Description\n\n"
            "### [1] 2025-10-10 10:00 — Eve _(opened issue)_\n\nbody\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    hits = search(
        "wg", "x", k=20, sort="date",
        file_pattern="issues/org-repo/155.md",
        verbose=Verbosity.QUIET,
    )
    assert hits
    assert all(h.file.endswith("/155.md") for h in hits)


def test_tool_search_summarises_uniform_closed_state(
    isolated_home: Path,
) -> None:
    # Consumer feedback: when every hit is from a closed issue, that's
    # the answer the user cares about. Surface it once as a result-set
    # summary instead of N times as a per-hit `[closed]` tag.

    write_cache_file(
        isolated_home, "wg", "issues/org-repo/1.md",
        (
            "# Issue #1\n\n"
            "**State:** CLOSED  \n\n"
            "## Description\n\n"
            "### [1] 2026-01-01 10:00 — Alice _(opened issue)_\n\nbody\n"
        ),
    )
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/2.md",
        (
            "# Issue #2\n\n"
            "**State:** CLOSED  \n\n"
            "## Description\n\n"
            "### [1] 2026-01-02 10:00 — Bob _(opened issue)_\n\nbody\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    out = mcp.search.tool_search("wg", "x", k=10)
    # Summary line is present and concrete about what "all closed" implies.
    assert "All " in out and "closed" in out
    assert "resolved" in out.lower()
    # And it leads the output — not buried after the hit list.
    assert out.index("All ") < out.index("score=")


def test_tool_search_no_summary_when_states_mixed(isolated_home: Path) -> None:

    write_cache_file(
        isolated_home, "wg", "issues/org-repo/1.md",
        (
            "# Issue #1\n\n**State:** OPEN  \n\n## Description\n\n"
            "### [1] 2026-01-01 10:00 — Alice _(opened issue)_\n\nbody\n"
        ),
    )
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/2.md",
        (
            "# Issue #2\n\n**State:** CLOSED  \n\n## Description\n\n"
            "### [1] 2026-01-02 10:00 — Bob _(opened issue)_\n\nbody\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    out = mcp.search.tool_search("wg", "x", k=10)
    # Mixed state → don't make claims about resolution.
    assert "All " not in out or "hits are from" not in out


def test_tool_search_surfaces_github_url_for_issue_hits(
    isolated_home: Path,
) -> None:
    # Consumer feedback (round N-1): file paths aren't citeable. For
    # issue chunks, the URL stamped on the chunk at index time should
    # surface as a `url:` row in each search hit.

    write_cache_file(
        isolated_home, "wg", "issues/org-repo/1.md",
        (
            "# Issue #1: T\n\n"
            "**Repository:** org/repo  \n"
            "**URL:** https://github.com/org/repo/issues/1  \n"
            "**State:** OPEN  \n\n"
            "## Description\n\n"
            "### [1] 2026-01-01 10:00 — Alice _(opened issue)_\n\nbody\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    out = mcp.search.tool_search("wg", "x", k=5)
    assert "url: https://github.com/org/repo/issues/1" in out


def test_tool_search_surfaces_archived_at_for_thread_hits(
    isolated_home: Path,
) -> None:
    # Consumer feedback (this round): IETF mail archive Archived-At
    # permalinks should likewise surface in thread chunks. Each message
    # has its OWN URL, so different chunks in the same file get
    # different urls.

    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        (
            "# Topic\n\n"
            "## Messages\n\n"
            "### [1] 2025-01-01 10:00 — Alice\n\n"
            "_Subject:_ Topic\n"
            "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/aaa/\n\n"
            "body one\n\n"
            "### [2] 2025-01-02 10:00 — Bob\n\n"
            "_Subject:_ Re: Topic\n"
            "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/bbb/\n\n"
            "body two\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    out = mcp.search.tool_search("wg", "x", k=10)
    # Both message URLs appear, on their respective hits — and they're
    # different from each other (per-message, not per-file).
    assert "url: https://mailarchive.ietf.org/arch/msg/wg/aaa/" in out
    assert "url: https://mailarchive.ietf.org/arch/msg/wg/bbb/" in out


def test_tool_search_group_by_file_collapses_overlapping_hits(
    isolated_home: Path,
) -> None:
    # Consumer feedback: a breadth query ("which threads discuss X")
    # used to return 15 chunks across 4 threads — 4× redundancy and
    # a lot of context burn. `group_by="file"` collapses to one row
    # per file with a hit count, so the consumer sees the four
    # distinct threads directly.

    # Three threads, each contributing multiple chunks (multiple
    # message sections). The thread file format produces a chunk per
    # message header.
    for slug, n_msgs in [
        ("topic-a", 3),
        ("topic-b", 4),
        ("topic-c", 2),
    ]:
        body = "# Topic\n\n## Messages\n\n"
        for i in range(1, n_msgs + 1):
            body += (
                f"### [{i}] 2025-01-{i:02d} 10:00 — Person{i}\n\n"
                f"body of message {i}\n\n"
            )
        write_cache_file(isolated_home, "wg", f"threads/{slug}.md", body)
    _build_with_stub("wg", isolated_home)

    out = mcp.search.tool_search("wg", "anything", k=3, group_by="file")
    # Top-level summary line names the rollup.
    assert "collapsed" in out
    # All three threads appear once (no duplicates).
    assert out.count("threads/topic-a.md") == 1
    assert out.count("threads/topic-b.md") == 1
    assert out.count("threads/topic-c.md") == 1
    # And hit counts reflect message-chunk counts per thread.
    assert "hits=" in out


def test_search_author_filter_matches_section_header(
    isolated_home: Path,
) -> None:
    # Two messages, one by Alice and one by Bob. author="Alice" must
    # return only Alice's chunk.
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        (
            "# Topic\n\n## Messages\n\n"
            "### [1] 2025-01-01 10:00 — Alice Chen\n\nbody one\n\n"
            "### [2] 2025-01-02 10:00 — Bob Smith\n\nbody two\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    hits = search("wg", "x", k=10, author="Alice", verbose=Verbosity.QUIET)
    titles = [h.title for h in hits]
    assert any("Alice" in t for t in titles)
    assert not any("Bob" in t for t in titles)


def test_search_role_filter_uses_parenthesized_tag(
    isolated_home: Path,
) -> None:
    # role="Chair" must match a section header carrying "(Chair)" but
    # NOT a body that happens to contain the word "Chair".
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        (
            "# Topic\n\n## Messages\n\n"
            "### [1] 2025-01-01 10:00 — Alice (Chair)\n\n"
            "Body one with no role word.\n\n"
            "### [2] 2025-01-02 10:00 — Bob\n\n"
            "Bob's body mentions chair but he isn't one.\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    hits = search("wg", "x", k=10, role="Chair", verbose=Verbosity.QUIET)
    titles = [h.title for h in hits]
    assert any("Alice" in t for t in titles)
    assert not any("Bob" in t for t in titles)


def test_search_role_filter_matches_any_listed_role(
    isolated_home: Path,
) -> None:
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        (
            "# Topic\n\n## Messages\n\n"
            "### [1] 2025-01-01 10:00 — Alice (Chair/Editor of 3 drafts/Author of rfc1)\n\n"
            "one\n\n"
            "### [2] 2025-01-02 10:00 — Bob (AD)\n\ntwo\n\n"
            "### [3] 2025-01-03 10:00 — Carol (Chair/AD)\n\nthree\n\n"
            "### [4] 2025-01-04 10:00 — Adjacency SID (Adj-SID)\n\nfour\n\n"
            "### [5] 2025-01-05 10:00 — HCOLON (name-addr/addr-spec)\n\nfive\n"
        ),
    )
    _build_with_stub("wg", isolated_home)

    def senders(role: str) -> set[str]:
        hits = search("wg", "x", k=10, role=role, verbose=Verbosity.QUIET)
        return {h.title.split("— ")[1].split(" ")[0] for h in hits}

    assert senders("Chair") == {"Alice", "Carol"}
    assert senders("Editor") == {"Alice"}
    assert senders("Author") == {"Alice"}
    assert senders("AD") == {"Bob", "Carol"}
    # A named document that is not last in the sender's list.
    write_cache_file(
        isolated_home, "wg", "threads/2025-02-01-two.md",
        "# Two\n\n## Messages\n\n"
        "### [1] 2025-02-01 10:00 — Dan (Author of rfc1, rfc2)\n\nsix\n",
    )
    _build_with_stub("wg", isolated_home)
    assert senders("Author of rfc1") == {"Alice", "Dan"}


def test_search_snippet_chars_overrides_default(isolated_home: Path) -> None:
    # Force a long body; the default snippet truncates it. snippet_chars
    # large enough to fit the whole body suppresses the [truncated] marker.
    long_body = "alpha " * 200
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        (
            "# Topic\n\n## Messages\n\n"
            "### [1] 2025-01-01 10:00 — Alice\n\n"
            f"{long_body}\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    big_hits = search(
        "wg", "alpha", k=1, snippet_chars=5000, verbose=Verbosity.QUIET,
    )
    assert big_hits
    assert "[truncated]" not in big_hits[0].snippet


def test_tool_search_group_by_file_caps_at_k(isolated_home: Path) -> None:
    # Even when many files match, group_by="file" returns at most `k`
    # rows (one per file). The internal fetch is wider so that the
    # rollup has enough material to rank from, but the visible output
    # respects k.

    for i in range(8):
        write_cache_file(
            isolated_home, "wg",
            f"threads/2025-01-{i + 1:02d}-topic-{i}.md",
            f"# T{i}\n\n## Messages\n\n### [1] 2025-01-01 10:00 — P\n\nbody\n",
        )
    _build_with_stub("wg", isolated_home)

    out = mcp.search.tool_search("wg", "x", k=3, group_by="file")
    # Count file references — should be at most 3.
    n_files = sum(1 for line in out.splitlines() if "file=threads/" in line)
    assert n_files <= 3


def test_tool_search_omits_url_for_unurled_chunks(isolated_home: Path) -> None:
    # Drafts / threads without Archived-At have no url — the `url:`
    # line must NOT appear.

    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        "# T\n\n### [1] 2025-01-01 10:00 — Alice\n\nbody (no archived-at)\n",
    )
    _build_with_stub("wg", isolated_home)
    out = mcp.search.tool_search("wg", "x", k=5)
    assert "url:" not in out


def test_search_hits_surface_duplicate_of(isolated_home: Path) -> None:
    # Consumer feedback: dup-of was in per-issue files and the digest,
    # but not in search hits. An LLM scanning hits should see "this
    # is a dup of #155" inline so they can skip the duplicate issues.
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/169.md",
        (
            "# Issue #169: Duplicate one\n\n"
            "**Repository:** org/repo  \n"
            "**State:** CLOSED  \n"
            "**Duplicate of:** #155\n\n"
            "## Description\n\n"
            "### [1] 2026-01-01 10:00 — Alice _(opened issue)_\n\nbody\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    out = mcp.search.tool_search("wg", "x", k=5)
    assert "duplicate of: #155" in out


def test_search_hits_surface_closing_rationale(isolated_home: Path) -> None:
    # Closed-issue chunks should preview the closing rationale on a
    # `closing:` line, saving the consumer a file read just to learn
    # WHY the issue closed. The preview strips blockquote chrome and
    # the metadata byline so the substance fits on one line.
    write_cache_file(
        isolated_home, "wg", "issues/org-repo/155.md",
        (
            "# Issue #155: Vocab decision\n\n"
            "**Repository:** org/repo  \n"
            "**State:** CLOSED  \n\n"
            "**Closing rationale:**\n\n"
            "_by Mark Nottingham (Chair) on 2026-02-01 10:00:_\n\n"
            "> Removed from the next set of drafts. This is\n"
            "> not a declaration of consensus to omit them.\n\n"
            "## Description\n\n"
            "### [1] 2026-01-01 10:00 — Alice _(opened issue)_\n\nbody\n"
        ),
    )
    _build_with_stub("wg", isolated_home)
    out = mcp.search.tool_search("wg", "x", k=5)
    # The rationale substance appears on a `closing:` line. Check the
    # specific line (not the whole output, since chunk-0's snippet
    # contains the full header text including the formatted rationale
    # block; we're only validating the inline `closing:` formatting).
    closing_lines = [
        line for line in out.splitlines() if "closing:" in line
    ]
    assert closing_lines
    rendered = closing_lines[0]
    assert "Removed from the next set of drafts" in rendered
    # Blockquote markers and byline must be stripped from the inline
    # form (they're chrome at preview size).
    assert "_by Mark Nottingham" not in rendered
    assert "> Removed" not in rendered


def test_search_hits_for_thread_chunks_omit_issue_signals(
    isolated_home: Path,
) -> None:
    # Thread chunks don't have dup-of / closing-rationale columns
    # populated — the per-hit renderer must NOT emit those lines.
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        "# T\n\n### [1] 2025-01-01 10:00 — Alice\n\nbody\n",
    )
    _build_with_stub("wg", isolated_home)
    out = mcp.search.tool_search("wg", "x", k=5)
    assert "duplicate of:" not in out
    assert "closing:" not in out


def test_mail_archive_year_dump_is_not_indexed(isolated_home: Path) -> None:
    # The legacy `<wg>-mail-archive-YYYY.txt` blob duplicates content
    # already covered by per-thread .md files. It must be excluded
    # from indexing so search hits are de-duplicated.
    write_cache_file(
        isolated_home, "wg", "raw/mail-archive-2025.txt",
        "Subject: legacy\nFrom: a\nDate: 2025-01-01\n\nbody\n",
    )
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        "# T\n\n### [1] 2025-01-01 10:00 — Alice\n\nbody\n",
    )
    _build_with_stub("wg", isolated_home)
    hits = search("wg", "anything", k=20, verbose=Verbosity.QUIET)
    assert hits
    assert all("mail-archive" not in h.file for h in hits)


# --- sub_idx fragments: writer -> chunker -> storage round-trip -------------


def _count_rows(wg: str, file: str, chunk_idx: int) -> int:
    """Raw fragment-row count for one (file, chunk_idx) in the index DB."""
    import sqlite3

    from ietf_llm.embeddings.storage import _db_path

    conn = sqlite3.connect(_db_path(wg))
    try:
        cur = conn.execute(
            "SELECT COUNT(*) FROM chunks WHERE file=? AND chunk_idx=?",
            (file, chunk_idx),
        )
        return int(cur.fetchone()[0])
    finally:
        conn.close()


def test_long_message_splits_in_db_but_reads_back_whole(
    isolated_home: Path,
) -> None:
    # A message far over the embed budget becomes several fragment rows
    # (sub_idx 0..n) in the DB, yet get_chunk returns the WHOLE message
    # and search collapses the fragments to a single hit — the
    # one-chunk-per-message contract the reader tools depend on.
    long_body = "alpha bravo charlie delta echo foxtrot " * 120  # ~4700 chars
    write_cache_file(
        isolated_home, "wg", "threads/2025-01-01-topic.md",
        (
            "# Topic\n\n## Messages\n\n"
            f"### [1] 2025-01-01 10:00 — Alice\n\n{long_body.strip()}\n"
        ),
    )
    _build_with_stub("wg", isolated_home)

    # Message [1] is chunk_idx 1; it split into >1 fragment rows.
    assert _count_rows("wg", "threads/2025-01-01-topic.md", 1) > 1

    # chunk_counts reports logical chunks (header + 1 message = 2), not rows.
    counts = embeddings.chunk_counts("wg")
    assert counts["threads/2025-01-01-topic.md"] == 2

    # get_chunk returns the full message with a clean (hint-free) title.
    result = embeddings.get_chunk("wg", "threads/2025-01-01-topic.md", 1)
    assert result is not None
    title, text, _start, _end = result
    assert "(part" not in title
    assert long_body.strip() in text

    # search collapses the fragments to a single hit for the message.
    hits = search("wg", "anything", k=20, verbose=Verbosity.QUIET)
    msg_hits = [
        h for h in hits
        if h.file == "threads/2025-01-01-topic.md" and h.chunk_idx == 1
    ]
    assert len(msg_hits) == 1


def test_issue_writer_output_splits_long_comment_and_reads_back(
    isolated_home: Path,
) -> None:
    # Drive the REAL issue writer (not a hand-built fixture): a long issue
    # description must chunk into covering fragments that share the issue's
    # metadata, and read back whole through get_chunk.
    from ietf_llm.embeddings.chunking import _chunk_file
    from ietf_llm.gather.sources.issue_files import write_issue_files
    from conftest import make_issue, write_github_archive

    long_desc = "the working group discussed cookie partitioning at length " * 90
    write_github_archive(
        isolated_home, "wg", "org/repo",
        [
            make_issue(
                7, "Long one", state="open",
                labels=["vocabulary", "top-level"],
                updated_at="2026-01-01T10:00:00Z",
                body=long_desc.strip(),
            )
        ],
    )
    cache = get_wg_file_cache_dir("wg")
    write_issue_files("wg", cache, None, Verbosity.QUIET)

    relpath = "issues/org-repo/7.md"
    path = Path(cache) / "issues" / "org-repo" / "7.md"
    assert path.exists()

    # Chunk the emitted bytes directly: message [1] (the description) splits.
    chunks = _chunk_file(str(path), relpath)
    frags = [c for c in chunks if c.chunk_idx == 1]
    assert len(frags) > 1
    for c in frags:
        assert c.state == "open"
        assert c.labels == "vocabulary,top-level"
        assert c.url == "https://github.com/org/repo/issues/7"

    # And it reads back whole via the index.
    _build_with_stub("wg", isolated_home)
    result = embeddings.get_chunk("wg", relpath, 1)
    assert result is not None
    _title, text, _s, _e = result
    assert long_desc.strip() in text
