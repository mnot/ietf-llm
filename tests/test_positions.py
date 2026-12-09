"""Tests for the heuristic position extractor (`positions.py`) and
the `tally_positions` MCP tool.

The extractor's contract is high precision over high recall: it should
only return support / oppose when the canonical phrasing is present.
Sentiment-only or technical objections legitimately fall through to
no-position; the renderer surfaces the coverage % so the consumer can
see how much the heuristic missed.
"""

from __future__ import annotations
from ietf_llm import mcp

from pathlib import Path

import pytest

from ietf_llm.formats.thread_provenance import provenance_lines
from ietf_llm.people.positions import (
    _SENDER_ROLE_SUFFIX,
    ChairStatement,
    extract_chair_statements,
    extract_position,
    file_supports_tally,
    render_tally,
    tally_thread,
)
from ietf_llm.formats.mail_threads import THREAD_MSG_HEADER_RE
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_cache_file


def _sender_of(header_line: str) -> str:
    match = THREAD_MSG_HEADER_RE.search(header_line)
    assert match is not None, header_line
    return _SENDER_ROLE_SUFFIX.sub("", match.group("sender")).strip()


def test_opener_annotation_does_not_pollute_sender() -> None:
    # An issue file's opener header carries a trailing `_(opened issue)_`
    # annotation; without consuming it, "Alice _(opened issue)_" becomes a
    # distinct identity from "Alice" the commenter, splitting the tally.
    assert _sender_of("### [1] 2026-05-14 — Alice _(opened issue)_") == "Alice"
    assert (
        _sender_of("### [1] 2026-05-14 00:00 — Bob (Chair) _(opened issue)_") == "Bob"
    )
    # The existing reply-to and role-suffix handling still works.
    assert _sender_of("### [3] 2026-05-14 — Carol (reply to [1])") == "Carol"
    assert _sender_of("### [2] 2026-05-14 — Dave (Author)") == "Dave"


# --- extract_position ------------------------------------------------------


def test_bare_plus_one_counts_as_support() -> None:
    label, conf, excerpt, _poll = extract_position("+1\n")
    assert label == "support"
    assert conf == "high"
    assert "+1" in excerpt


def test_bare_minus_one_counts_as_oppose() -> None:
    label, _conf, _excerpt, _poll = extract_position("-1\n")
    assert label == "oppose"


def test_i_support_phrase() -> None:
    label, conf, _excerpt, _poll = extract_position(
        "I support adoption of this draft.\n"
    )
    assert label == "support"
    assert conf == "high"


def test_wglc_review_idioms_count_as_support() -> None:
    # A WG Last Call rarely uses +1/-1; reviewers say "ready to progress",
    # "in good shape", "looks good", "no objection". These register as
    # low-confidence support so a clearly-supportive WGLC thread is not
    # tallied at 0% coverage.
    for body in (
        "I have reviewed the document, and I think it is generally "
        "ready to progress.",
        "I think the document is in a good shape.",
        "This looks good to me.",
        "I have no objection to publishing this.",
    ):
        label, conf, _excerpt, _poll = extract_position(body)
        assert label == "support", body
        assert conf == "low", body


def test_unrelated_prose_is_no_position() -> None:
    label, _conf, _excerpt, _poll = extract_position("The weather is nice today.\n")
    assert label == "no-position"


def test_i_object_phrase() -> None:
    label, _conf, _excerpt, _poll = extract_position(
        "I object to this draft as written.\n"
    )
    assert label == "oppose"


def test_conditional_support_gets_its_own_bucket() -> None:
    label, conf, _excerpt, _poll = extract_position(
        "I support this with the change that we remove section 4.\n"
    )
    assert label == "conditional"
    assert conf == "high"


def test_lgtm_counts_as_support() -> None:
    label, _conf, _excerpt, _poll = extract_position("LGTM\n")
    assert label == "support"


def test_discuss_counts_as_oppose() -> None:
    # IESG ballot position. Treated as opposition for tally purposes —
    # a DISCUSS holds publication.
    label, _conf, _excerpt, _poll = extract_position(
        "DISCUSS\n\nThis draft has...\n"
    )
    assert label == "oppose"


def test_quoted_plus_one_does_not_count() -> None:
    # The author is quoting someone else's +1, then disagreeing.
    body = "> +1 to publishing as-is\n\nI object — premature.\n"
    label, _conf, _excerpt, _poll = extract_position(body)
    assert label == "oppose"


def test_subject_metadata_line_not_matched_as_position() -> None:
    # The thread file format puts `_Subject:_ Re: I support adoption` at
    # the top of each message section. The extractor must strip that
    # so it doesn't misread the subject as the body's position.
    body = (
        "_Subject:_ Re: I support adoption\n"
        "_Archived-At:_ https://mailarchive.ietf.org/foo/\n"
        "\n"
        "This is a technical question, not a position statement.\n"
    )
    label, _conf, _excerpt, _poll = extract_position(body)
    assert label == "no-position"


def test_technical_objection_falls_through_to_no_position() -> None:
    # The heuristic is intentionally narrow. A long technical
    # objection without "I object" / "DISCUSS" / "-1" goes to
    # no-position — that's honest, not a bug.
    body = (
        "Section 4 has an interoperability problem: the negotiation "
        "step assumes both peers advertise the extension, which my "
        "implementation can't guarantee.\n"
    )
    label, _conf, _excerpt, _poll = extract_position(body)
    assert label == "no-position"


def test_no_position_message_returns_empty_excerpt() -> None:
    _label, conf, excerpt, _poll = extract_position(
        "Just a clarifying question.\n"
    )
    assert conf == ""
    assert excerpt == ""


# --- poll-syntax detection ------------------------------------------------


def test_option_n_at_line_start_is_poll_choice() -> None:
    label, _conf, _excerpt, choice = extract_position("Option 2\n")
    assert label == "poll"
    assert choice == "2"


def test_hash_n_line_is_poll_choice() -> None:
    label, _conf, _excerpt, choice = extract_position("#3\n")
    assert label == "poll"
    assert choice == "3"


def test_i_prefer_n_is_poll_choice() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "I prefer 2 because it's simpler.\n"
    )
    assert label == "poll"
    assert choice == "2"


def test_my_vote_is_poll_choice() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "My vote is option B.\n"
    )
    assert label == "poll"
    assert choice == "B"


def test_poll_choice_preferred_over_support_when_both_match() -> None:
    # The order of precedence puts poll detection BEFORE strong
    # support, so "I prefer 2" doesn't bucket as support.
    label, _conf, _excerpt, choice = extract_position(
        "I prefer option 2.\n"
    )
    assert label == "poll"
    assert choice == "2"


def test_long_token_after_prefer_is_not_a_poll_choice() -> None:
    # "I prefer option" only looks like a poll choice if followed by a
    # short token. "I prefer brevity" must not register as choice
    # "BREVITY".
    label, _conf, _excerpt, choice = extract_position(
        "I prefer brevity in this discussion.\n"
    )
    assert label != "poll"
    assert choice is None


# --- consumer-reported misses (regression set) ---------------------------
#
# Each of these phrasings was missed by the earlier single-regex poll
# detector. The two-stage intent-plus-marker design catches them.


def test_i_want_option_n() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "I want option 2 because the threat model is cleaner.\n"
    )
    assert label == "poll"
    assert choice == "2"


def test_my_preference_would_be_option_n() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "My preference would be option 2.\n"
    )
    assert label == "poll"
    assert choice == "2"


def test_strong_preference_for_hash_n() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "Strong preference for #2.\n"
    )
    assert label == "poll"
    assert choice == "2"


def test_i_think_the_answer_is_hash_n() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "I think the answer is #1.\n"
    )
    assert label == "poll"
    assert choice == "1"


def test_definitely_with_parenthesised_hash() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "Definitely anonymous first (#1), then attested later.\n"
    )
    assert label == "poll"
    assert choice == "1"


def test_plus_one_on_hash_n_is_poll_not_bare_support() -> None:
    # Previously matched "+1" as bare strong support and missed the
    # "#1" — losing the option signal. With intent + marker, the
    # poll detection wins because it runs first AND finds the marker.
    label, _conf, _excerpt, choice = extract_position(
        "+1 on #1, focusing first on the anonymous approach.\n"
    )
    assert label == "poll"
    assert choice == "1"


def test_in_favor_of_option_n() -> None:
    # Previously misclassified as weak support; the marker was right
    # there but only the strong-support / weak-support regexes saw it.
    label, _conf, _excerpt, choice = extract_position(
        "After thinking about this, I am in favor of option 2.\n"
    )
    assert label == "poll"
    assert choice == "2"


def test_preference_is_hash_n_does_not_yield_choice_is() -> None:
    # The original parse bug: optional `(?:\s+is)?` allowed the
    # engine to capture "IS" as the choice. The current detector
    # builds the choice from a structurally-anchored marker capture
    # (`#1`), so "is" can't sneak in.
    label, _conf, _excerpt, choice = extract_position(
        "My preference is #1.\n"
    )
    assert label == "poll"
    assert choice == "1"
    assert choice != "IS"


def test_id_apostrophe_form_is_poll_choice() -> None:
    # "I'd prefer #2" (no space between I and 'd) was missing from
    # the earlier regex — fixed by handling the contraction
    # explicitly.
    label, _conf, _excerpt, choice = extract_position("I'd prefer #2.\n")
    assert label == "poll"
    assert choice == "2"


def test_id_like_form_is_poll_choice() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "I'd like option 2.\n"
    )
    assert label == "poll"
    assert choice == "2"


def test_marker_without_intent_is_not_a_vote() -> None:
    # A message that mentions an option in prose but doesn't register
    # an opinion must not be classified as a vote. Avoids
    # false-positives on chair questions / meeting summaries / etc.
    body = (
        "I see we discussed option 1 and option 2 in the last "
        "meeting, but no decision was made.\n"
    )
    label, _conf, _excerpt, choice = extract_position(body)
    assert label != "poll"
    assert choice is None


def test_intent_far_from_marker_is_not_a_vote() -> None:
    # Intent and marker must be near each other; an "I support" at
    # the top of a long message and an "option 2" 500 chars later
    # shouldn't bind into a poll vote.
    body = (
        "I support keeping the WG charter as-is.\n\n"
        + ("Some paragraph of unrelated discussion. " * 8)
        + "We could also consider option 2 in a follow-up draft.\n"
    )
    label, _conf, _excerpt, _choice = extract_position(body)
    # Should fall through to support (the "I support" intent at the top).
    assert label == "support"


# --- tally_thread + render -------------------------------------------------


def _wglc_thread() -> str:
    return (
        "# WGLC: draft-foo\n\n"
        "**Messages:** 5\n\n"
        "## Messages\n\n"
        "### [1] 2026-04-10 09:00 — Chair Person\n\n"
        "_Subject:_ WGLC: draft-foo\n\n"
        "Please send your support/objections by 2026-04-24.\n\n"
        "### [2] 2026-04-11 10:00 — Alice (Chair)\n\n"
        "+1\n\n"
        "### [3] 2026-04-12 11:00 — Bob\n\n"
        "I support adoption of this draft.\n\n"
        "### [4] 2026-04-13 12:00 — Carol\n\n"
        "I object — the threat model isn't right.\n\n"
        "### [5] 2026-04-14 13:00 — Dave\n\n"
        "I support this with the caveat that we tighten section 5.\n"
    )


def test_tally_thread_counts_each_bucket() -> None:
    positions, summary = tally_thread(_wglc_thread())
    # 5 messages: 1 chair announcement (no-position), 1 +1, 1 I support,
    # 1 I object, 1 conditional support
    assert summary["support"] == 2
    assert summary["conditional"] == 1
    assert summary["oppose"] == 1
    assert summary["no-position"] == 1
    # And the sender strings have the role suffix stripped.
    names = {p.sender for p in positions}
    assert "Alice" in names
    assert "Alice (Chair)" not in names


def _prose_thread(n: int) -> str:
    # A thread where every message argues in prose with no canonical position
    # token — the ethics-04 shape: full of opinion, zero keyword coverage.
    lines = ["# Adoption debate\n", f"**Messages:** {n}\n", "## Messages\n"]
    prose = [
        "The scope here is far too broad for our charter.",
        "The threat model in section 3 does not match deployment reality.",
        "Sixty days have elapsed and nothing has converged on this.",
        "Routing this to the meeting seems premature given the open issues.",
        "As written, the document raises more questions than it answers.",
        "This needs much more analysis before it can go anywhere.",
    ]
    for i in range(n):
        lines.append(f"### [{i + 1}] 2026-06-1{i} 09:00 — Person{i}\n")
        lines.append(f"{prose[i % len(prose)]}\n")
    return "\n".join(lines)


def _mixed_low_coverage_thread() -> str:
    # 10 messages: nine prose (no-position) + one canonical support — 10%
    # coverage, low but non-zero, so the per-side sections do render.
    lines = ["# Mixed\n", "**Messages:** 10\n", "## Messages\n"]
    for i in range(9):
        lines.append(f"### [{i + 1}] 2026-06-{i + 1:02d} 09:00 — Person{i}\n")
        lines.append("The scope here seems too broad for our charter.\n")
    lines.append("### [10] 2026-06-10 09:00 — Late Supporter\n")
    lines.append("I support adoption of this draft.\n")
    return "\n".join(lines)


def test_render_tally_partial_low_coverage_no_count_leak() -> None:
    # At low-but-non-zero coverage the summary withholds the aggregate, so the
    # section / by-author headers must not leak a quotable count either — but
    # the grounded per-author row still renders.
    positions, summary = tally_thread(_mixed_low_coverage_thread())
    assert summary["support"] == 1
    assert summary["no-position"] == 9
    out = render_tally("threads/mixed.md", positions, summary)
    assert "Low coverage (10%)" in out
    assert "withheld" in out
    assert "I support adoption of this draft." in out  # grounded row survives
    assert "Late Supporter" in out
    assert "Support: **1**" not in out  # summary withheld
    assert "## Support (1)" not in out  # header count withheld
    assert "## By author (1)" not in out
    assert "## Support" in out  # the section itself still renders


def test_coverage_banner_chair_clause_gated_on_presence() -> None:
    positions, summary = tally_thread(_prose_thread(6))
    # No chair statements: the banner must not name a section that won't render.
    out_none = render_tally("threads/a.md", positions, summary)
    assert "Chair statements** section" not in out_none
    assert "read the messages at the chunk indices" in out_none
    # With chair statements: the banner names the section.
    cs = [
        ChairStatement(
            sender="Chair P",
            chunk_idx=2,
            excerpt="we will route this to the meeting",
            matched_phrase="adoption call",
            role="Chair",
        )
    ]
    out_cs = render_tally("threads/a.md", positions, summary, chair_statements=cs)
    assert "Chair statements** section" in out_cs


def test_render_tally_withholds_counts_at_low_coverage() -> None:
    positions, summary = tally_thread(_prose_thread(6))
    assert summary["no-position"] == 6  # all prose, nothing classified
    out = render_tally("threads/adoption.md", positions, summary)
    # Prominent banner up front, counts withheld, the 0 never rendered.
    assert "classified none of the 6 messages" in out
    assert "withheld" in out
    assert "Support: **0**" not in out
    assert "Oppose: **0**" not in out
    # Coverage still reported, and the navigable chunk index survives.
    assert "Coverage: 0%" in out
    assert "No detectable position" in out
    assert "[chunks" in out


def test_render_tally_keeps_counts_at_high_coverage() -> None:
    positions, summary = tally_thread(_wglc_thread())  # 80% coverage
    out = render_tally("threads/wglc.md", positions, summary)
    assert "Support: **2**" in out
    assert "Oppose: **1**" in out
    assert "withheld" not in out
    assert "Low coverage" not in out and "classified none" not in out


def test_render_tally_small_thread_does_not_trigger_banner() -> None:
    # Below the min-message floor, a 0% tally is noise, not a signal — show
    # the (zero) counts plainly rather than a scary withheld banner.
    positions, summary = tally_thread(_prose_thread(3))
    out = render_tally("threads/small.md", positions, summary)
    assert "withheld" not in out
    assert "classified none" not in out
    assert "Support: **0**" in out


def test_tally_thread_preserves_chunk_indices() -> None:
    positions, _summary = tally_thread(_wglc_thread())
    # Chunk indices match section numbers in the file (1-based).
    by_sender = {p.sender: p.chunk_idx for p in positions}
    assert by_sender["Bob"] == 3
    assert by_sender["Carol"] == 4


def test_tally_thread_empty_file() -> None:
    positions, summary = tally_thread("# Empty\n\nNo messages here.\n")
    assert positions == []
    assert summary == {
        "support": 0, "oppose": 0, "conditional": 0,
        "poll": 0, "no-position": 0,
    }


# --- file_supports_tally ---------------------------------------------------


def test_file_supports_tally_thread_files() -> None:
    assert file_supports_tally("threads/2026-04-10-foo.md")


def test_file_supports_tally_issue_files() -> None:
    assert file_supports_tally("issues/org-repo/155.md")


def test_file_supports_tally_rejects_drafts() -> None:
    assert not file_supports_tally("drafts/draft-foo-00.txt")


def test_file_supports_tally_rejects_digests() -> None:
    assert not file_supports_tally("digests/people.md")


# --- MCP tool wiring -------------------------------------------------------


def test_extract_chair_statements_finds_consensus_call(
    isolated_home: Path,
) -> None:
    from ietf_llm.people.positions import extract_chair_statements
    text = (
        "# WGLC\n\n## Messages\n\n"
        "### [1] 2026-04-10 09:00 — Alice Chen\n\n"
        "I support adoption.\n\n"
        "### [2] 2026-04-11 10:00 — Rifaat Smith\n\n"
        "After reviewing the responses, the chairs conclude that there is "
        "rough consensus to adopt this draft. Closing this thread.\n\n"
        "### [3] 2026-04-12 09:00 — Bob\n\n"
        "Thanks for the call.\n"
    )
    # Rifaat is a chair.
    role_lookup = {"Rifaat Smith": "Chair"}
    statements = extract_chair_statements(text, role_lookup)
    assert len(statements) == 1
    assert statements[0].sender == "Rifaat Smith"
    # The matched phrase is one of the procedural patterns — either
    # `the chairs conclude` or `rough consensus` would qualify; the
    # body carries both. Any decision-language match is correct here.
    matched = statements[0].matched_phrase.lower()
    assert (
        "rough consensus" in matched
        or "conclude" in matched
        or "closing" in matched
    )
    # The excerpt carries the surrounding sentence either way.
    assert "rough consensus to adopt" in statements[0].excerpt.lower()
    # Chunk index is the message number from the section header.
    assert statements[0].chunk_idx == 2


def test_extract_chair_statements_skips_non_chairs(
    isolated_home: Path,
) -> None:
    from ietf_llm.people.positions import extract_chair_statements
    # Same procedural phrase but from a non-chair → not a statement.
    text = (
        "# T\n\n## Messages\n\n"
        "### [1] 2026-04-10 09:00 — Random Participant\n\n"
        "Is there rough consensus on this?\n"
    )
    statements = extract_chair_statements(text, {})
    assert statements == []


def test_extract_chair_statements_skips_chair_without_decision_language(
    isolated_home: Path,
) -> None:
    # Chair posts a technical question without procedural language —
    # not a chair statement. Avoids flooding the section with every
    # chair post on the list.
    from ietf_llm.people.positions import extract_chair_statements
    text = (
        "# T\n\n## Messages\n\n"
        "### [1] 2026-04-10 09:00 — Alice (Chair)\n\n"
        "What does section 4.2 mean by 'optional'?\n"
    )
    statements = extract_chair_statements(text, {"Alice": "Chair"})
    assert statements == []


def test_tool_tally_positions_renders_summary(isolated_home: Path) -> None:
    write_cache_file(
        isolated_home, "wg", "threads/2026-04-10-wglc.md", _wglc_thread(),
    )
    out = mcp.topic.tool_tally_positions(
        "wg", "threads/2026-04-10-wglc.md",
    )
    # Summary section names every bucket.
    assert "Support: **2**" in out
    assert "Conditional: **1**" in out
    assert "Oppose: **1**" in out
    # Each support / oppose entry surfaces its excerpt.
    assert "I support adoption" in out
    assert "I object" in out
    # And the coverage percentage is reported so the consumer sees
    # what the heuristic missed.
    assert "Coverage:" in out


def test_tool_tally_positions_refuses_drafts(isolated_home: Path) -> None:
    write_cache_file(
        isolated_home, "wg", "drafts/draft-foo-00.txt", "Some draft body.",
    )
    out = mcp.topic.tool_tally_positions("wg", "drafts/draft-foo-00.txt")
    # Helpful error pointing at the right file types.
    assert "threads/" in out and "issues/" in out


def test_tool_tally_positions_missing_file(isolated_home: Path) -> None:
    # Build a cache so the WG exists, then ask for a file that isn't there.
    get_wg_file_cache_dir("wg")
    out = mcp.topic.tool_tally_positions(
        "wg", "threads/nonexistent.md",
    )
    assert "not found" in out.lower()


# --- false-positive classes (issue #300) ----------------------------------


def test_discuss_prose_is_not_an_oppose_ballot() -> None:
    label, _conf, _excerpt, _poll = extract_position("Discuss this at the interim?\n")
    assert label == "no-position"


def test_agree_is_high_only_with_a_following_object_and_no_hedge() -> None:
    for body in ("I agree with the proposal.\n", "I agree to that.\n"):
        label, conf, _excerpt, _poll = extract_position(body)
        assert (label, conf) == ("support", "high"), body
    for body in (
        "I agree.\n",
        "I agree that HPACK is largely decouplable from HTTP/2.\n",
        "I agree with the goal, but the mechanism is wrong.\n",
    ):
        label, conf, _excerpt, _poll = extract_position(body)
        assert (label, conf) == ("support", "low"), body


def test_hedge_in_the_same_sentence_drops_support_to_low() -> None:
    for body in (
        "I support this, although I have concerns about section 4.\n",
        "LGTM, but maybe reorder the first paragraphs.\n",
    ):
        label, conf, _excerpt, _poll = extract_position(body)
        assert (label, conf) == ("support", "low"), body
    # A next sentence that opens with a contrast marker walks it back ...
    for body in (
        "I support adoption. However, there are nits below.\n",
        "I support adoption.\n\nThat said, section 4 needs work.\n",
    ):
        label, conf, _excerpt, _poll = extract_position(body)
        assert (label, conf) == ("support", "low"), body
    # ... but an ordinary next sentence, even one containing "but", does not.
    label, conf, _excerpt, _poll = extract_position(
        "I support adoption. We have implemented it, but only in a branch.\n"
    )
    assert (label, conf) == ("support", "high")


def test_mid_sentence_support_verb_is_not_a_vote() -> None:
    label, _conf, _excerpt, _poll = extract_position("support FTP URIs nowadays ;-)\n")
    assert label == "no-position"
    label, conf, _excerpt, _poll = extract_position("Support.\n")
    assert (label, conf) == ("support", "high")


def test_hash_cross_reference_is_not_a_poll_vote() -> None:
    label, _conf, _excerpt, choice = extract_position(
        "#12 is a duplicate of this one, closing.\n"
    )
    assert label != "poll" and choice is None
    # A bare `#N` is a vote in a mailing-list thread but not in a GitHub file.
    assert extract_position("#2\n")[0] == "poll"
    label, _conf, _excerpt, choice = extract_position("#2\n", allow_bare_hash=False)
    assert label != "poll" and choice is None
    # Intent-anchored `#N` still counts there.
    label, _conf, _excerpt, choice = extract_position(
        "I prefer #2.\n", allow_bare_hash=False
    )
    assert (label, choice) == ("poll", "2")


def test_negated_poll_intent_is_not_a_vote() -> None:
    label, _conf, _excerpt, choice = extract_position("I'm not in favor of option 2.\n")
    assert label != "poll" and choice is None


def test_poll_row_with_qualifier_is_low_confidence() -> None:
    label, conf, _excerpt, choice = extract_position(
        "Option A would be my second choice; I actually dislike both.\n"
    )
    assert (label, conf, choice) == ("poll", "low", "A")
    label, conf, _excerpt, choice = extract_position("I prefer 2 because it is simpler.\n")
    assert (label, conf, choice) == ("poll", "high", "2")


def test_negated_weak_support_is_not_support() -> None:
    for body in (
        "It is not yet ready to progress.\n",
        "The text is not in good shape.\n",
    ):
        assert extract_position(body)[0] == "no-position", body


def test_i_object_is_a_weak_oppose_that_cancels_weak_support() -> None:
    label, _conf, _excerpt, _poll = extract_position(
        "No objection to adopting, but I object to the current text.\n"
    )
    assert label == "no-position"
    label, conf, _excerpt, _poll = extract_position(
        "Thanks for the draft. Frankly, I do object to the second half.\n"
    )
    assert (label, conf) == ("oppose", "low")


def _poll_thread() -> str:
    lines = ["# Which option?\n", "## Messages\n"]
    votes = ["Option 1.", "Option 2.", "Option 2 would be my second choice, honestly."]
    for i, vote in enumerate(votes, 1):
        lines.append(f"### [{i}] 2026-06-0{i} 09:00 — Person{i}\n")
        lines.append(f"{vote}\n")
    for i in range(4, 11):
        lines.append(f"### [{i}] 2026-06-0{i % 9 + 1} 09:00 — Talker{i}\n")
        lines.append("The scope here seems too broad for our charter.\n")
    return "\n".join(lines)


def test_poll_section_carries_confidence_and_low_coverage_caveat() -> None:
    positions, summary = tally_thread(_poll_thread())
    out = render_tally("threads/poll.md", positions, summary)
    assert "Poll choices: **3**" in out
    assert "1 low confidence" in out
    assert "keyword matches" in out
    # 3 of 10 classified = 30%: no caveat. Drop to 2 of 10 and it appears.
    assert "Coverage is low" not in out
    positions, summary = tally_thread(_poll_thread().replace("Option 1.", "Hmm."))
    out = render_tally("threads/poll.md", positions, summary)
    assert "Coverage is low (20%)" in out


# --- reviewer follow-ups on #300 ------------------------------------------


def test_capitalised_support_idioms_are_low_confidence_votes() -> None:
    for body in (
        "Support for -04 as Proposed Standard.\n",
        "Support -\n",
        "support adopting this work.\n",
        "support publication of a standards-track document.\n",
        "support the draft.\n",
    ):
        label, conf, _excerpt, _poll = extract_position(body)
        assert (label, conf) == ("support", "low"), body
    # The verb uses from #300 stay out.
    for body in (
        "support FTP URIs nowadays ;-)\n",
        "support for sf-date?\n",
        "support the same use cases.\n",
        "support it. This is not equivalent to :scheme\n",
    ):
        assert extract_position(body)[0] == "no-position", body


def test_agreeing_with_something_negative_is_not_high_support() -> None:
    for body in (
        "I agree that this is a terrible idea and should be dropped.\n",
        "I agree with Martin that this is a terrible idea.\n",
        "I agree with the objections raised so far.\n",
    ):
        label, conf, _excerpt, _poll = extract_position(body)
        assert (label, conf) == ("support", "low"), body


def test_negation_between_poll_intent_and_marker() -> None:
    for body in (
        "My preference is not option 2.\n",
        "My preference isn't #2.\n",
        "Definitely not option 2 for me.\n",
    ):
        label, _conf, _excerpt, choice = extract_position(body)
        assert label != "poll" and choice is None, body
    label, conf, _excerpt, choice = extract_position(
        "My preference, however unpopular, is option 2.\n"
    )
    assert (label, conf, choice) == ("poll", "low", "2")


def test_abbreviation_does_not_end_the_hedge_scope() -> None:
    label, conf, _excerpt, _poll = extract_position(
        "I support adoption, e.g. as in 3.2, but not in 4.\n"
    )
    assert (label, conf) == ("support", "low")


def test_summary_reports_high_and_low_confidence_separately() -> None:
    text = (
        "# T\n\n## Messages\n\n"
        "### [1] 2026-05-01 10:00 — A\n\n+1\n\n"
        "### [2] 2026-05-02 10:00 — B\n\nI support adoption.\n\n"
        "### [3] 2026-05-03 10:00 — C\n\nI agree.\n\n"
        "### [4] 2026-05-04 10:00 — D\n\nI object to this.\n\n"
        "### [5] 2026-05-05 10:00 — E\n\nThis looks good to me.\n"
    )
    positions, summary = tally_thread(text)
    assert summary["support"] == 4  # the label count still folds them
    out = render_tally("threads/t.md", positions, summary)
    assert "- Support: **2** high confidence, **2** low confidence" in out
    assert "- Oppose: **1** high confidence, **0** low confidence" in out
    assert "## Support (2 high, 2 low)" in out
    assert "## Oppose (1)" in out


def test_support_phrase_reported_as_someone_elses_words_is_not_support() -> None:
    for body in (
        'Several people have said "I support adoption", which seems odd to me.\n',
        "Reading back, Bob used the words I support adoption without a reason.\n",
        "Responding to Carol saying I support this draft: the issues remain.\n",
        "Replies such as ‘I support this’ do not help the chairs.\n",
    ):
        assert extract_position(body)[0] == "no-position", body
    # The author's own statement later in the message still counts, and a
    # "that said" is a discourse marker, not a report of someone's words.
    label, conf, _excerpt, _poll = extract_position(
        "That said, I do support discussing these ideas.\n"
    )
    assert (label, conf) == ("support", "low")
    label, conf, _excerpt, _poll = extract_position(
        'Alice wrote "I object" earlier. Having read it again, I support adoption.\n'
    )
    assert (label, conf) == ("support", "low")


def test_stated_refusal_to_support_is_oppose_even_after_i_agree() -> None:
    for body in (
        "I agree with Alice on the threat model, and therefore I do not support"
        " adoption.\n",
        "I agree, and therefore I do not support adoption.\n",
        "Thanks for this. I can not support adoption.\n",
        "Thanks for this. I don’t support adoption.\n",
    ):
        label, conf, excerpt, _poll = extract_position(body)
        assert (label, conf) == ("oppose", "low"), body
        assert "support" in excerpt
    label, conf, _excerpt, _poll = extract_position("I do not support adoption.\n")
    assert (label, conf) == ("oppose", "high")
    # A capability statement is not a refusal.
    for body in (
        "Browsers don't support this header yet. I support adoption.\n",
        "Clients that use it, and do not support this, break. I support"
        " adoption.\n",
    ):
        assert extract_position(body)[0] == "support", body
    # Nor is one reported as someone else's words.
    label, _conf, _excerpt, _poll = extract_position(
        'I support adoption. Bob said "I do not support it" but gave no reason.\n'
    )
    assert label == "support"


def _two_sided_thread() -> str:
    return (
        "# T\n\n## Messages\n\n"
        "### [1] 2026-05-01 10:00 — Alice\n\nI support adoption.\n\n"
        "### [2] 2026-05-02 10:00 — Bob\n\n+1\n\n"
        "### [3] 2026-05-03 10:00 — Alice\n\nThanks. I do object to section 4.\n\n"
        "### [4] 2026-05-04 10:00 — Alice\n\nI support this.\n\n"
        "### [5] 2026-05-05 10:00 — Carol\n\nI agree.\n"
    )


def test_by_author_rows_carry_confidence_and_chunks() -> None:
    positions, summary = tally_thread(_two_sided_thread())
    out = render_tally("threads/t.md", positions, summary)
    assert "## By author (3)" in out
    assert (
        "- **Alice** — support (high) [chunks 1, 4]; oppose (low) [chunk 3]"
        "  _(in 3 message(s))_"
    ) in out
    assert "- **Bob** — support (high) [chunk 2]" in out
    assert "- **Carol** — support (low) [chunk 5]" in out


def test_by_author_block_withheld_at_low_coverage() -> None:
    positions, summary = tally_thread(_mixed_low_coverage_thread())
    out = render_tally("threads/mixed.md", positions, summary)
    by_author = out[out.index("## By author") : out.index("## Support")]
    assert "Withheld" in by_author
    assert "Late Supporter" not in by_author
    # The per-message row, with its confidence and excerpt, survives below.
    assert "**Late Supporter** — *high confidence*  [chunk 10]" in out


def test_first_person_reporting_verbs_are_not_quotation() -> None:
    for body in (
        "For the reasons Alice just stated, I support this as well.\n",
        "As I said, I support adoption.\n",
        "Needless to say, I support adoption.\n",
        "In the United States, I support adoption.\n",
        "I'm saying I support adoption.\n",
    ):
        assert extract_position(body)[0] == "support", body
    # ... and a refusal after one is not hidden as quoted.
    label, conf, _excerpt, _poll = extract_position(
        "I agree with Alice. I have to say I do not support adoption.\n"
    )
    assert (label, conf) == ("oppose", "low")
    # A reporting verb before a colon or an opening quote still marks a quote.
    for body in (
        "Earlier, Bob said: I support adoption without reading it.\n",
        "Earlier, Bob wrote, \u201cI support adoption\u201d without reading it.\n",
    ):
        assert extract_position(body)[0] == "no-position", body


def test_other_refusal_forms_are_oppose() -> None:
    for body in (
        "I agree with Alice. I would not support adoption.\n",
        "Thanks. I won't support this.\n",
        "Thanks. I wouldn\u02bct support this.\n",
        "Thanks. I can no longer support this draft.\n",
    ):
        label, conf, _excerpt, _poll = extract_position(body)
        assert (label, conf) == ("oppose", "low"), body


def test_refusal_past_the_leading_lines_does_not_override_support() -> None:
    filler = "Some detail on section 3.\n" * 12
    # A line-start support vote stands; a later refusal is about a sub-point.
    label, conf, _excerpt, _poll = extract_position(
        "I support adoption.\n" + filler + "To be clear I don't support option B.\n"
    )
    assert (label, conf) == ("support", "high")
    # Weak support and a refusal in the wider window conflict: no position.
    label, _conf, _excerpt, _poll = extract_position(
        "Hi all,\nIt is in good shape.\n" + filler + "I don't support option B.\n"
    )
    assert label == "no-position"


def test_quote_intro_does_not_backtrack_on_whitespace_runs() -> None:
    import time

    padded = "He said" + " " * 5000 + "x and I support it.\n"
    started = time.monotonic()
    extract_position(padded)
    assert time.monotonic() - started < 1.0


def test_by_author_rows_for_poll_and_conditional() -> None:
    text = (
        "# T\n\n## Messages\n\n"
        "### [1] 2026-05-01 10:00 — Alice\n\nOption 2.\n\n"
        "### [2] 2026-05-02 10:00 — Alice\n\nI support this with a fix to 5.\n\n"
        "### [3] 2026-05-03 10:00 — Alice\n\nOption 3.\n\n"
        "### [4] 2026-05-04 10:00 — Bob\n\n+1\n\n"
        "### [5] 2026-05-05 10:00 — Carol\n\nOption 2.\n"
    )
    positions, summary = tally_thread(text)
    out = render_tally("threads/t.md", positions, summary)
    assert (
        "- **Alice** — poll:2 (high) [chunk 1]; conditional (high) [chunk 2];"
        " poll:3 (high) [chunk 3]"
    ) in out


def test_poll_voters_carry_confidence_and_chunks() -> None:
    positions, summary = tally_thread(_poll_thread())  # 30%: counts shown
    out = render_tally("threads/poll.md", positions, summary)
    assert "## Poll choices (3)" in out
    assert "- **Option 1** — 1 response(s): Person1 (high) [chunk 1]" in out
    assert (
        "- **Option 2** — 2 response(s), 1 low confidence: "
        "Person2 (high) [chunk 2]; Person3 (low) [chunk 3]"
    ) in out


def test_poll_counts_withheld_at_low_coverage() -> None:
    positions, summary = tally_thread(_poll_thread().replace("Option 1.", "Hmm."))
    out = render_tally("threads/poll.md", positions, summary)
    assert "Coverage is low (20%)" in out
    assert "## Poll choices\n" in out
    assert "## Poll choices (" not in out
    assert "response(s)" not in out
    assert "Poll choices: **" not in out
    assert "Poll choices: _counts withheld" in out
    # The voters survive, each with confidence and chunk.
    assert "- **Option 2**: Person2 (high) [chunk 2]; Person3 (low) [chunk 3]" in out


def test_poll_voter_repeats_group_by_confidence() -> None:
    lines = ["# Poll\n", "## Messages\n"]
    votes = [
        ("Alice", "Option 2."),
        ("Bob", "Option 2."),
        ("Alice", "Option 2 would be my second choice, honestly."),
        ("Alice", "Option 2, again."),
        ("Carol", "I support adoption."),
    ]
    for i, (who, vote) in enumerate(votes, 1):
        lines.append(f"### [{i}] 2026-06-0{i} 09:00 — {who}\n")
        lines.append(f"{vote}\n")
    for i in range(6, 26):
        lines.append(f"### [{i}] 2026-06-0{i % 9 + 1} 09:00 — Talker{i}\n")
        lines.append("The scope here seems too broad for our charter.\n")
    positions, summary = tally_thread("\n".join(lines))
    out = render_tally("threads/poll.md", positions, summary)
    # 5 of 25 classified = 20%: low coverage, with support and poll rows.
    assert "Low coverage (20%)" in out
    assert (
        "- **Option 2**: Alice (high) [chunks 1, 4]; Alice (low) [chunk 3];"
        " Bob (high) [chunk 2]"
    ) in out
    assert "response(s)" not in out
    # The support row is still listed per message, without a count.
    assert "## Support\n" in out
    assert "**Carol** — *high confidence*  [chunk 5]" in out


# --- chair statement kinds and renamed-subject successors (issue #662) -----


def _chair_thread(*bodies: str, title: str = "WGLC", head: str = "") -> str:
    msgs = "".join(
        f"### [{i}] 2026-04-{9 + i:02d} 09:00 — Cara Chair\n\n{body}\n\n"
        for i, body in enumerate(bodies, 1)
    )
    return f"# {title}\n\n**Messages:** {len(bodies)}  \n{head}\n## Messages\n\n{msgs}"


_CALL_MSG = (
    "This message starts a two-week working group last call for draft-x. "
    "If there is rough consensus, we will send it to the IESG. As a reminder, "
    "please disclose any IPR."
)
_REMINDER_MSG = (
    "Please keep to the consensus call format: say whether you support it. "
    "A reminder that the Code of Conduct applies."
)
_OUTCOME_MSG = "Thanks all. The chairs have determined that there is consensus to publish."


def test_chair_statements_are_typed_and_reminders_sort_last() -> None:
    text = _chair_thread(_CALL_MSG, _REMINDER_MSG, _OUTCOME_MSG, "The last call ends Friday.")
    statements = extract_chair_statements(text, {"Cara Chair": "Chair"})
    assert [(cs.chunk_idx, cs.kind) for cs in statements] == [
        (1, "call"), (3, "outcome"), (4, "other"), (2, "reminder"),
    ]
    # An outcome is caught without the decision vocabulary, and its excerpt is
    # the outcome sentence.
    assert "determined that there is consensus" in statements[1].matched_phrase


def test_conditional_consensus_is_not_an_outcome() -> None:
    text = _chair_thread("We will judge whether there is rough consensus after the WGLC.")
    [statement] = extract_chair_statements(text, {"Cara Chair": "Chair"})
    assert statement.kind == "other"


def test_tool_tally_positions_shows_the_renamed_successor(isolated_home: Path) -> None:
    call, outcome = "threads/2026-04-10-wglc.md", "threads/2026-05-01-outcome-was-wglc.md"
    write_cache_file(isolated_home, "wg", "digests/people.md", (
        "| Name | Roles |\n|---|---|\n| Cara Chair | Chair |\n"
    ))
    write_cache_file(isolated_home, "wg", call, _chair_thread(
        _CALL_MSG, _REMINDER_MSG, head="\n".join(provenance_lines(None, [], None, [outcome])) + "\n",
    ))
    write_cache_file(isolated_home, "wg", outcome, _chair_thread(
        _OUTCOME_MSG, title="Outcome (was: WGLC)",
        head="\n".join(provenance_lines(None, [], call)) + "\n",
    ))
    out = mcp.topic.tool_tally_positions("wg", call)
    top = out.split("**Summary:**")[0]
    assert f"**Renamed as `{outcome}`**" in top
    successor = out.split(f"## Chair statements in `{outcome}` (1: 1 outcome)", 1)[1]
    assert "**[outcome]** **Cara Chair (Chair)**" in successor
    assert "consensus to publish" in successor
    own = out.split("## Chair statements (2: 1 call, 1 reminder)", 1)[1].split("## Chair statements in")[0]
    assert own.index("[call]") < own.index("[reminder]")

    back = mcp.topic.tool_tally_positions("wg", outcome)
    assert f"**Renamed from `{call}`**" in back.split("**Summary:**")[0]
    assert "## Chair statements in" not in back


@pytest.mark.parametrize("body", [
    "This is not a declaration that there is consensus on the text.",
    "Have we reached consensus on the last call text?",
    "We can move ahead with the WGLC provided that there is strong consensus.",
    "Who said there was consensus for that in the last call?",
    "What happens to the WGLC after this is adopted by the other WG?",
    "Although it has been adopted, the last call raised work.",
])
def test_outcome_words_that_declare_nothing_are_not_outcomes(body: str) -> None:
    statements = extract_chair_statements(_chair_thread(body), {"Cara Chair": "Chair"})
    assert [cs.kind for cs in statements] in ([], ["other"])


def test_closing_message_that_recaps_the_call_is_an_outcome() -> None:
    text = _chair_thread(
        "On 1 June we started a WGLC on draft-x. That WGLC has ended and the "
        "chairs find rough consensus to advance it."
    )
    [statement] = extract_chair_statements(text, {"Cara Chair": "Chair"})
    assert statement.kind == "outcome"


def test_call_that_recaps_earlier_decisions_is_a_call() -> None:
    text = _chair_thread(
        "This message starts a WGLC for draft-x.\n\nSince the last one, the WG "
        "agreed to mark the hybrid Recommended, and reached consensus on reuse."
    )
    [statement] = extract_chair_statements(text, {"Cara Chair": "Chair"})
    assert statement.kind == "call"


def test_low_coverage_banner_points_at_a_renamed_threads_statements() -> None:
    positions, summary = tally_thread(_prose_thread(6))
    later = [ChairStatement("Chair P", 1, "there is consensus", "there is consensus", "Chair", "outcome")]
    out = render_tally("threads/a.md", positions, summary, renamed_as=[("threads/b.md", later)])
    assert "Chair statements** section" in out


# --- sections= and max_authors= (#666) -------------------------------------


def _busy_thread() -> str:
    # Many supporters and opponents, a poll, a chair call, some unclassified.
    lines = ["# Busy\n", "## Messages\n"]
    msgs = [("Cara Chair (Chair)", "Please send support or objections; WGLC ends 2026-04-24.")]
    msgs += [(f"Pro{i}", "I support adoption of this draft.") for i in range(6)]
    msgs += [(f"Con{i}", "I object to this approach.") for i in range(4)]
    msgs += [("Voter1", "Option 1."), ("Voter2", "Option 1."), ("Voter3", "Option 2.")]
    msgs += [(f"Talker{i}", "The scope seems too broad for our charter.") for i in range(6)]
    for i, (who, body) in enumerate(msgs, 1):
        lines.append(f"### [{i}] 2026-04-{i:02d} 09:00 — {who}\n")
        lines.append(f"{body}\n")
    return "\n".join(lines)


def test_sections_default_is_the_full_output() -> None:
    from ietf_llm.people.positions import SECTIONS

    positions, summary = tally_thread(_busy_thread())
    full = render_tally("threads/b.md", positions, summary)
    every = render_tally("threads/b.md", positions, summary, sections=list(SECTIONS))
    assert every == full
    assert "Partial output" not in full


def test_sections_keeps_header_and_summary_and_drops_the_rest() -> None:
    positions, summary = tally_thread(_busy_thread())
    cs = [ChairStatement("Cara Chair", 1, "WGLC ends", "WGLC", "Chair", "call")]
    out = render_tally(
        "threads/b.md", positions, summary, chair_statements=cs, sections=["chair"]
    )
    assert "# Position tally" in out and "**Summary:**" in out
    assert "Coverage:" in out
    assert "## Chair statements" in out
    for dropped in ("## Poll choices", "## By author", "## Support", "## Oppose",
                    "## No detectable position"):
        assert dropped not in out, dropped
    assert "Partial output: polls, authors, positions, unclassified left out" in out
    # Without the chair section the low-coverage pointer must not name it.
    low, low_summary = tally_thread(_prose_thread(6))
    out = render_tally("threads/a.md", low, low_summary, chair_statements=cs, sections=["polls"])
    assert "Chair statements** section" not in out


def test_max_authors_caps_every_per_person_list() -> None:
    positions, summary = tally_thread(_busy_thread())
    out = render_tally("threads/b.md", positions, summary, max_authors=2)
    # Counts and headers still describe the whole thread.
    assert "Support: **6** high confidence" in out
    assert "## Support (6)" in out
    assert "## Oppose (4)" in out
    # By author, Support, Oppose and the unclassified list each stop at two.
    assert out.count("… and 4 more author(s) not shown (`max_authors=2`)") == 1  # Support
    assert out.count("… and 2 more author(s) not shown (`max_authors=2`)") == 1  # Oppose
    assert "Pro0" in out and "Pro1" in out and "Pro2" not in out
    assert "Talker0" in out and "Talker2" not in out
    # Poll voters per option.
    assert "Voter1 (high)" in out
    positions, summary = tally_thread(_busy_thread())
    out1 = render_tally("threads/b.md", positions, summary, max_authors=1)
    assert "… and 1 more (`max_authors=1`)" in out1  # Option 1 has two voters


def test_max_authors_shrinks_a_long_thread() -> None:
    lines = ["# Long\n", "## Messages\n"]
    for i in range(1, 201):
        lines.append(f"### [{i}] 2026-04-01 09:00 — Person{i}\n")
        lines.append("I support adoption of this draft.\n")
    positions, summary = tally_thread("\n".join(lines))
    full = render_tally("threads/l.md", positions, summary)
    capped = render_tally("threads/l.md", positions, summary, max_authors=10)
    assert len(capped) < len(full) / 5


def test_tool_rejects_bad_sections_and_max_authors(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "wg", "threads/2026-04-10-wglc.md", _wglc_thread())
    out = mcp.topic.tool_tally_positions(
        "wg", "threads/2026-04-10-wglc.md", sections=["chair", "authers"]
    )
    assert "Unknown section" in out and "`authers`" in out and "`authors`" in out
    out = mcp.topic.tool_tally_positions(
        "wg", "threads/2026-04-10-wglc.md", max_authors=0
    )
    assert "positive integer" in out
    out = mcp.topic.tool_tally_positions(
        "wg", "threads/2026-04-10-wglc.md", sections=["polls"], max_authors=1
    )
    assert "**Summary:**" in out and "## Support" not in out


def test_nothing_points_at_a_section_that_was_left_out() -> None:
    # Low coverage, with a poll vote and a chair call, but `sections` lists nothing.
    lines = ["# T\n", "## Messages\n"]
    msgs = [("Pat Chair (Chair)", "Please send support or objections; WGLC ends soon."),
            ("Voter1", "Option 2.")]
    msgs += [(f"Talker{i}", "The scope seems too broad for our charter.") for i in range(8)]
    for i, (who, body) in enumerate(msgs, 1):
        lines.append(f"### [{i}] 2026-04-{i:02d} 09:00 — {who}\n")
        lines.append(f"{body}\n")
    positions, summary = tally_thread("\n".join(lines))
    cs = [ChairStatement("Pat Chair", 1, "WGLC ends", "WGLC", "Chair", "call")]
    out = render_tally("threads/t.md", positions, summary, chair_statements=cs, sections=[])
    assert "Low coverage" in out
    for stale in ("chunk indices listed below", "Chair statements** section",
                  "Poll choices section below", "per-author tally below",
                  "see Chair statements", "verify poll rows"):
        assert stale not in out, stale
    assert "Poll choices: _counts withheld" in out
    # With polls kept, the Summary points at the section again.
    out = render_tally("threads/t.md", positions, summary, sections=["polls"])
    assert "Poll choices section below" in out
    # A normal-coverage poll line names no section when polls is left out.
    positions, summary = tally_thread(_poll_thread())
    out = render_tally("threads/p.md", positions, summary, sections=["chair"])
    assert "Poll choices: **3**" in out and "Poll choices section below" not in out


def test_renamed_banner_does_not_promise_chair_statements_that_were_dropped() -> None:
    positions, summary = tally_thread(_busy_thread())
    later = [ChairStatement("Chair P", 1, "there is consensus", "there is consensus", "Chair", "outcome")]
    out = render_tally("threads/a.md", positions, summary,
                       renamed_as=[("threads/b.md", later)], sections=["polls"])
    assert "Renamed as `threads/b.md`" in out
    assert "listed below this thread's" not in out and "including `chair`" in out
    assert "Chair statements in" not in out
    out = render_tally("threads/a.md", positions, summary,
                       renamed_as=[("threads/b.md", later)], sections=["chair"])
    assert "listed below this thread's" in out and "Chair statements in `threads/b.md`" in out


def test_chair_note_does_not_cite_a_tally_that_was_left_out() -> None:
    positions, summary = tally_thread(_busy_thread())
    cs = [ChairStatement("Cara Chair", 1, "WGLC ends", "WGLC", "Chair", "call")]
    only = render_tally("threads/b.md", positions, summary, chair_statements=cs, sections=["chair"])
    assert "per-author tally below" not in only and "the messages themselves" in only
    both = render_tally("threads/b.md", positions, summary, chair_statements=cs,
                        sections=["chair", "authors"])
    assert "per-author tally below" in both


def test_tool_arguments_are_checked_like_grep_corpus(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "wg", "threads/2026-04-10-wglc.md", _wglc_thread())
    f = "threads/2026-04-10-wglc.md"
    for bad in (0, -1, True, False, "abc", float("inf"), float("nan")):
        out = mcp.topic.tool_tally_positions("wg", f, max_authors=bad)  # type: ignore[arg-type]
        assert "positive integer" in out, bad
    assert "**Summary:**" in mcp.topic.tool_tally_positions("wg", f, max_authors="2")  # type: ignore[arg-type]
    out = mcp.topic.tool_tally_positions("wg", f, sections="chair")  # type: ignore[arg-type]
    assert "takes a list" in out


def test_a_real_tool_goes_from_the_full_reminder_to_one_line(
    isolated_home: Path, once_per_process_nudge: None
) -> None:
    write_cache_file(isolated_home, "wg", "threads/2026-04-10-wglc.md", _wglc_thread())
    first = mcp.grep.tool_grep_corpus("wg", "support")
    second = mcp.grep.tool_grep_corpus("wg", "support")
    assert "MUST call" in first and "MUST call" not in second
    assert "read_ietf_participation_norms" in second
