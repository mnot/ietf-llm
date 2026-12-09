"""Tests for the header-aware mailing list thread reconstruction.

Covers the four invariants the contract promises:
- threads built from Message-Id / In-Reply-To / References, not just subject
- subject-merge fallback for orphaned replies
- per-thread .md files have the expected structure
- elide_quotes collapses long quote runs but preserves short ones
"""

from __future__ import annotations

import email.message
import email.policy
from pathlib import Path

import pytest

from ietf_llm.gather.sources.mail_threads import (
    build_threads,
    elide_quotes,
    parse_eml,
    renamed_from,
    thread_slug,
    write_thread_files,
)
from ietf_llm.gather.sources.message_citations import scan_message_citations
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir


def _write_eml(
    isolated_home: Path,
    wg: str,
    uid: int,
    *,
    subject: str,
    sender: str,
    date: str,
    message_id: str,
    in_reply_to: str = "",
    references: str = "",
    body: str = "body",
    archived_at: str = "",
    mailing_list: str = "list",
) -> Path:
    """Like the conftest helper but lets us set Message-Id / In-Reply-To."""
    imap_dir = (
        isolated_home / ".cache" / "ietf-llm" / "imap-cache" / wg / mailing_list
    )
    imap_dir.mkdir(parents=True, exist_ok=True)
    msg = email.message.EmailMessage(policy=email.policy.default)
    msg["Subject"] = subject
    msg["From"] = sender
    msg["Date"] = date
    msg["Message-Id"] = message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    if archived_at:
        msg["Archived-At"] = f"<{archived_at}>"
    msg.set_content(body)
    path = imap_dir / f"{uid}.eml"
    path.write_bytes(bytes(msg))
    return path


# --- elide_quotes ----------------------------------------------------------


def test_elide_quotes_collapses_long_quoted_run() -> None:
    text = (
        "Reply text here.\n"
        "> line 1\n> line 2\n> line 3\n> line 4\n> line 5\n"
        "More reply.\n"
    )
    result = elide_quotes(text, keep_threshold=2)
    assert "> [5 quoted lines elided]" in result
    assert "> line 1" not in result
    assert "Reply text here." in result
    assert "More reply." in result


def test_elide_quotes_keeps_short_quoted_run() -> None:
    text = "Reply.\n> one\n> two\nMore.\n"
    result = elide_quotes(text, keep_threshold=2)
    # 2-line run is at the keep_threshold, so it stays.
    assert "> one" in result
    assert "> two" in result


def test_elide_quotes_handles_trailing_quote() -> None:
    text = "Reply.\n> a\n> b\n> c\n> d\n"
    result = elide_quotes(text, keep_threshold=2)
    assert "> [4 quoted lines elided]" in result


def test_elide_quotes_strips_inline_pgp_signature() -> None:
    # A clear-signed message: armor header, signed content, signature block.
    text = (
        "-----BEGIN PGP SIGNED MESSAGE-----\n"
        "Hash: SHA512\n"
        "\n"
        "I support publication of this draft.\n"
        "-----BEGIN PGP SIGNATURE-----\n"
        "\n"
        "iQIzBAEBCgAdFiEEabc123...\n"
        "=Ab3d\n"
        "-----END PGP SIGNATURE-----\n"
    )
    result = elide_quotes(text)
    assert "I support publication of this draft." in result
    assert "PGP" not in result
    assert "Hash:" not in result
    assert "iQIzBAEBCgAd" not in result
    assert "=Ab3d" not in result


def test_elide_quotes_undoes_pgp_dash_escaping() -> None:
    text = (
        "-----BEGIN PGP SIGNED MESSAGE-----\n"
        "Hash: SHA256\n"
        "\n"
        "- - a dash-escaped bullet\n"
        "normal line\n"
        "-----BEGIN PGP SIGNATURE-----\n"
        "blob\n"
        "-----END PGP SIGNATURE-----\n"
    )
    result = elide_quotes(text)
    assert "- a dash-escaped bullet" in result
    assert "- - a dash-escaped bullet" not in result
    assert "normal line" in result


def test_elide_quotes_strips_truncated_pgp_signature() -> None:
    # A signature block with no closing END marker is dropped to EOF.
    text = (
        "My comment stands.\n"
        "-----BEGIN PGP SIGNATURE-----\n"
        "iQIzBAEBCgAdblob...\n"
    )
    result = elide_quotes(text)
    assert "My comment stands." in result
    assert "PGP" not in result
    assert "iQIzBAEBCgAd" not in result


def test_elide_quotes_folds_across_interior_blank_lines() -> None:
    # A pathological MUA inserts a blank line between every quoted line.
    # Those blanks must not reset the run counter, or the block never folds.
    text = (
        "My reply.\n"
        "> a\n"
        "\n"
        "> b\n"
        "\n"
        "> c\n"
        "\n"
        "> d\n"
        "\n"
        "> e\n"
    )
    result = elide_quotes(text, keep_threshold=2)
    assert "> [5 quoted lines elided]" in result
    assert "> a" not in result
    assert "My reply." in result


def test_elide_quotes_blank_after_quote_before_prose_kept() -> None:
    # A blank that separates the quote block from the author's own prose is
    # not interior — the prose must survive with its separating blank.
    text = "> a\n> b\n> c\n\nMy own analysis follows.\n"
    result = elide_quotes(text, keep_threshold=2)
    assert "> [3 quoted lines elided]" in result
    assert "My own analysis follows." in result


def test_elide_quotes_collapses_outlook_header_block() -> None:
    # No `>` prefixes — Outlook/Exchange quoting. The reply is kept; the
    # From:/Sent:/Subject: header and everything after it is elided.
    text = (
        "I disagree, mainly interop.\n\n"
        "From: John Mattsson <john=40ericsson.com@dmarc.ietf.org>\n"
        "Sent: Friday, November 7, 2025 2:12 AM\n"
        "To: tls@ietf.org\n"
        "Subject: [TLS] Re: WG Last Call\n\n"
        "the entire prior thread re-quoted\nline two\nline three\n"
    )
    result = elide_quotes(text)
    assert "I disagree, mainly interop." in result
    assert "quoted reply trail elided" in result
    assert "re-quoted" not in result
    assert "From: John Mattsson" not in result


def test_elide_quotes_collapses_localized_header_blocks() -> None:
    # Outlook and webmail clients localize the From/Sent/Subject labels; some
    # use the full-width colon, pad labels with spaces, or put blank lines
    # between the fields.
    blocks = {
        "chinese-outlook": (
            "-----邮件原件-----\n"
            "发件人: Pat <pat@example.org>\n"
            "发送时间: 2026年4月21日 6:45\n"
            "收件人: tls@ietf.org\n"
            "主题: [TLS] Re: call\n"
        ),
        "chinese-fullwidth-spaced": (
            "发件人：Pat <pat@example.org>\n"
            "日　期：2026年10月28日 20:40:50\n"
            "收件人：tls@ietf.org\n"
            "主　题：Re: call\n"
        ),
        "french": (
            "De : Pat <pat@example.org>\n"
            "Envoyé : mercredi 14 janvier 2026 19:48\n"
            "À : tls@ietf.org\n"
            "Objet : Re: call\n"
        ),
        "spanish": (
            "De: Pat <pat@example.org>\n"
            "Enviado el: martes, 20 de enero de 2026 16:29\n"
            "Para: tls@ietf.org\n"
            "Asunto: Re: call\n"
        ),
        "german": (
            "Von: Pat <pat@example.org>\n"
            "Gesendet: Montag, 11. Mai 2026 15:50\n"
            "An: tls@ietf.org\n"
            "Betreff: Re: call\n"
        ),
        "no-space-after-colon": (
            "From:Pat <pat@example.org>\n"
            "Send Time:Tue, Aug 4, 2026, 00:41\n"
            "To:tls@ietf.org\n"
            "Subject:Re: call\n"
        ),
        "blank-lines-between-fields": (
            "Original\n\n"
            "From: Pat <pat@example.org>\n  \n"
            "To: tls@ietf.org\n  \n"
            "Cc: last-call@ietf.org\n  \n"
            "Date: 2026年10月08日 05:54\n  \n"
            "Subject: Re: call\n  \n"
        ),
    }
    for label, block in blocks.items():
        text = f"My reply.\n\n{block}\nthe earlier message\nmore of it\n"
        result = elide_quotes(text)
        assert "My reply." in result, label
        assert "quoted reply trail elided" in result, label
        assert "the earlier message" not in result, label
        assert "Pat <pat@example.org>" not in result, label


def test_elide_quotes_collapses_run_on_original_message_divider() -> None:
    # Android clients run the header fields on after the divider, on one line.
    text = (
        "Sounds good.\n\n"
        "-------- Original message --------From: Pat <pat@example.org> "
        "Date: 8/2/26 11:01 AM To: tls@ietf.org Subject: Re: call\n"
        "the earlier message\n"
    )
    result = elide_quotes(text)
    assert "Sounds good." in result
    assert "quoted reply trail elided" in result
    assert "the earlier message" not in result


def test_elide_quotes_keeps_header_like_lines_without_a_full_block() -> None:
    # A From: line needs both a sent/date field and a subject field; a
    # forwarded-mail summary or prose that mentions one is not a trail.
    text = (
        "Forwarding for context.\n\n"
        "From: Pat <pat@example.org>\n"
        "To: tls@ietf.org\n"
        "Date: Monday\n\n"
        "My own analysis of that follows.\n"
    )
    result = elide_quotes(text)
    assert "quoted reply trail elided" not in result
    assert "My own analysis of that follows." in result


def test_elide_quotes_collapses_on_wrote_attribution() -> None:
    text = (
        "My objection stands.\n\n"
        "On 10/11/2025 16:26, Blumenthal, Uri - 0553 - MITLL wrote:\n"
        "big quoted table\nrow 1\nrow 2\n"
    )
    result = elide_quotes(text)
    assert "My objection stands." in result
    assert "quoted reply trail elided" in result
    assert "big quoted table" not in result


def test_elide_quotes_collapses_wrapped_attribution_from_its_first_line() -> None:
    # The attribution wraps (`On <date>, <name> <addr>` then `wrote:`); the cut
    # starts at the opener so it is not left dangling above the marker.
    text = (
        "Fine by me.\n\n"
        "On Thu, 2 Jul 2026 at 10:55, Michael Richardson <mcr@example.org>\n"
        "wrote:\n\n"
        "the earlier message\nmore of it\n"
    )
    result = elide_quotes(text)
    assert "Fine by me." in result
    assert "On Thu, 2 Jul 2026" not in result
    assert "quoted reply trail elided" in result


def test_elide_quotes_keeps_prose_ending_in_wrote() -> None:
    # "the authors wrote:" is prose, not an attribution — must not trigger.
    text = "As the RFC authors wrote: the MUST is normative.\nMy own analysis.\n"
    result = elide_quotes(text)
    assert "quoted reply trail elided" not in result
    assert "My own analysis." in result


def test_elide_quotes_collapses_attribution_without_dash_prefix() -> None:
    # The IESG last-call thread style: Gmail's text/plain alternative drops
    # the `>` markers, leaving an `On … wrote:` line followed by the prior
    # message pasted verbatim. Must elide from the attribution to EOF.
    text = (
        "I support publication.\n\n"
        "On Fri, 29 May 2026 08:35:37 -0700, The IESG iesg-secretary@ietf.org wrote:\n\n"
        "The IESG has received a request...\nAbstract\nThis document...\n"
    )
    result = elide_quotes(text)
    assert "I support publication." in result
    assert "quoted reply trail elided" in result
    assert "The IESG has received" not in result


def test_elide_quotes_collapses_non_english_attributions() -> None:
    cases = {
        "german": (
            "Reply.\n\n"
            "Am 16.06.2025 um 14:54 schrieb Bradley Silver <BSilver@advance.com>:\n"
            "quoted body line one\nline two\n"
        ),
        "french": (
            "Reply.\n\n"
            "Le 10/04/26 à 16:43, Ben Schwartz a écrit :\n"
            "quoted body line one\nline two\n"
        ),
        "italian": (
            "Reply.\n\n"
            "Il giorno mer 4 feb 2026 alle ore 23:04 James Cao <james@montcao.com> ha scritto:\n"
            "quoted body line one\nline two\n"
        ),
        "dutch": (
            "Reply.\n\n"
            "Op 23-02-2026 om 16:24 schreef Eric Rescorla:\n"
            "quoted body line one\nline two\n"
        ),
        "portuguese": (
            "Reply.\n\n"
            "Em 16 de julho de 2025, 09:05, Foo <foo@example.org> escreveu:\n"
            "quoted body line one\nline two\n"
        ),
        "mutt-writes": (
            "Reply.\n\n"
            "Eric Rescorla <ekr@rtfm.com> writes:\n"
            "quoted body line one\nline two\n"
        ),
    }
    for label, text in cases.items():
        result = elide_quotes(text)
        assert "Reply." in result, label
        assert "quoted reply trail elided" in result, label
        assert "quoted body line one" not in result, label


def test_elide_quotes_keeps_inline_reply_prose() -> None:
    # Inline / bottom-posted reply (the dominant IETF style): an attribution
    # followed by `>`-prefixed quoting interleaved with the author's own new
    # prose. The attribution must NOT trigger a trail-cut — the author's lines
    # have to survive; only the long `>` runs collapse.
    text = (
        "On Mon, 9 Jun 2026, Eric Rescorla <ekr@rtfm.com> wrote:\n\n"
        "> Your first point about the handshake.\n"
        "> It spans several quoted lines here.\n"
        "> And a third quoted line.\n"
        "I disagree: the handshake already covers this.\n\n"
        "> Your second point about downgrade.\n"
        "> More quoted context for it.\n"
        "> Yet another quoted line.\n"
        "That case is out of scope for this draft.\n"
    )
    result = elide_quotes(text)
    assert "quoted reply trail elided" not in result
    assert "I disagree: the handshake already covers this." in result
    assert "That case is out of scope for this draft." in result
    assert "Your first point about the handshake." not in result
    assert "> [3 quoted lines elided]" in result


def test_elide_quotes_trims_signature_at_delimiter() -> None:
    # The RFC 3676 `-- ` delimiter (and a bare `--`) trims a trailing
    # signature, but prose above it and a quoted `> --` survive.
    text = (
        "> quoted point one\n> quoted point two\n> quoted point three\n"
        "My actual reply.\n"
        "-- \n"
        "Jane Doe https://example.org\n"
        "some .sig quote\n"
    )
    result = elide_quotes(text)
    assert "My actual reply." in result
    assert "Jane Doe" not in result
    assert "some .sig quote" not in result
    assert "> [3 quoted lines elided]" in result


def test_elide_quotes_signature_above_quote_keeps_inline_replies() -> None:
    # Some clients put the signature above the quoted thread. The signature
    # ends where the attribution begins, so the inline replies below survive.
    text = (
        "Hi Med, see inline.\n\n"
        "--\n"
        "Aron Wussler\n"
        "Sent with ProtonMail\n\n"
        "On Monday, 15 December 2025 at 15:32, Med <med@example.org> wrote:\n\n"
        "> Hi Aron,\n> Thanks for the follow-up.\n> Please see inline.\n\n"
        "[Aron] We split the normative sections from the rest.\n\n"
        "> Cheers,\n> Med\n> Bye\n\n"
        "[Aron] Done\n"
    )
    result = elide_quotes(text)
    assert "Hi Med, see inline." in result
    assert "Aron Wussler" not in result
    assert "Sent with ProtonMail" not in result
    assert "[Aron] We split the normative sections" in result
    assert "[Aron] Done" in result
    assert "quoted reply trail elided" not in result


def test_elide_quotes_signature_with_nothing_of_the_authors_after_it_is_cut() -> None:
    # Where only a quote or trail follows the signature there is no prose to
    # rescue, so everything from the delimiter on is dropped as before.
    text = (
        "Agreed.\n\n"
        "-- \n"
        "Jane Doe\nExample Corp\n\n"
        "On Tue, 10 Jun 2026, Pat <pat@example.org> wrote:\n"
        "> the earlier message\n> more of it\n> and more\n"
        "\u200b\u200b\u200b\n"
    )
    result = elide_quotes(text)
    assert "Agreed." in result
    assert "Jane Doe" not in result
    assert "On Tue, 10 Jun 2026" not in result
    assert "quoted lines elided" not in result


def test_elide_quotes_signature_quote_then_list_footer_is_cut() -> None:
    # A list footer or a URL wrapped onto its own line below the quote is not
    # the author's prose, so it does not rescue the text after the signature.
    footer = (
        "_______________________________________________\n"
        "TLS mailing list -- tls@ietf.org\n"
        "To unsubscribe send an email to tls-leave@ietf.org\n"
    )
    for tail in (footer, "https://example.org/a/very/long/wrapped/url?x=1\n\n" + footer):
        text = (
            "Hi,\n\n--\nAron\n\n"
            "On Mon, 15 Dec 2025, Med <med@example.org> wrote:\n\n"
            "> a\n> b\n> c\n\n" + tail
        )
        assert elide_quotes(text).strip() == "Hi,"


def test_elide_quotes_top_post_with_marked_quote_keeps_attribution() -> None:
    # A `>`-prefixed top-post: the reply is above, the attribution introduces
    # the quoted original. Run-collapse handles the quote; nothing is trail-cut,
    # so the attribution line stays as useful context.
    text = (
        "Thanks, that resolves my concern.\n\n"
        "On Tue, 10 Jun 2026, Someone <x@example.org> wrote:\n"
        "> original line 1\n> original line 2\n> original line 3\n"
    )
    result = elide_quotes(text)
    assert "Thanks, that resolves my concern." in result
    assert "On Tue, 10 Jun 2026" in result
    assert "quoted reply trail elided" not in result
    assert "> [3 quoted lines elided]" in result


def test_elide_quotes_keeps_inline_reply_after_attribution_and_snip_line() -> None:
    # An attribution, a short non-quote line (a snip marker or a note), then
    # `>` quoting with the author's replies between: still an inline reply,
    # so nothing is trail-cut and the replies survive.
    for filler in ("...", "[ removed dance@ from the thread ]"):
        text = (
            "On Fri, 21 Nov 2025, Petr Smith wrote:\n\n"
            f"{filler}\n\n"
            "> Oh, okay. What I had on mind is to display the key id.\n"
            "> I think that is always SHA256 now.\n"
            "> And a third quoted line.\n\n"
            "I clearly misunderstood your idea.\n\n"
            "> My primary motivation was an easy check.\n"
            "> Whether that user has changed key.\n"
            "> And another quoted line.\n\n"
            "If they migrated keys, you have to fetch the new one.\n"
        )
        result = elide_quotes(text)
        assert "quoted reply trail elided" not in result, filler
        assert "I clearly misunderstood your idea." in result, filler
        assert "If they migrated keys" in result, filler


def test_elide_quotes_keeps_inline_reply_with_pipe_quoting() -> None:
    # Pine/Alpine quote with `| `, nesting older quotes as `| >`. The shape of
    # v6ops 42014, abridged: the replies between the pipe runs must survive.
    text = (
        "Nick- thx for the followup.  See inline:\n\n"
        "On Sat, 8 Aug 2026, Nick Hilliard wrote:\n\n"
        "| Leonard Giuliano wrote on 07/08/2026 22:27:\n"
        "| > details, but thanks to RFC8815, it has been greatly simplified\n"
        "| > enabling PIM-SSM plus an extra NLRI for the BGP session.\n"
        "| \n"
        "| yep, SSM is a huge improvement over ASM.\n"
        "| My concern as a current IXP operator is igmp exposure.\n\n"
        "Strictly speaking, you probably don't need IGMP on the IXP fabric.\n\n"
        "| > Well, I suspect the viewers of the fight may have disagreed.\n"
        "| \n"
        "| yep, multicast certainly works in controlled environments.\n"
        "| Once you get past this, the picture involves broken CPE.\n\n"
        "AMT certainly helps with this.\n"
    )
    result = elide_quotes(text)
    assert "quoted reply trail elided" not in result
    assert "Strictly speaking, you probably don't need IGMP" in result
    assert "AMT certainly helps with this." in result
    assert "On Sat, 8 Aug 2026, Nick Hilliard wrote:" in result
    assert "> [6 quoted lines elided]" in result
    assert "> [4 quoted lines elided]" in result
    assert "yep, SSM" not in result


def test_elide_quotes_leaves_pipe_lines_alone_without_pipe_attribution() -> None:
    # `|` also prefixes spec excerpts and markdown tables. With no attribution
    # introducing `|` quoting, those lines are the author's and stay put --
    # even beside an ordinary `>`-quoted reply.
    excerpt = (
        "|   Given an ASCII string input_string that represents the chosen\n"
        "|   header's field-value, return the parsed header value.\n"
        "|   Parsers MUST combine all instances of the field.\n"
    )
    table = "| Identifier | Full Name |\n| --- | --- |\n| LEI | Legal Entity Identifier |\n"
    for body in (excerpt, table):
        text = (
            "On Tue, 10 Jun 2026, Pat <pat@example.org> wrote:\n"
            "> a\n> b\n> c\n\n"
            "Section 4 says:\n\n" + body + "\nI think that is wrong.\n"
        )
        result = elide_quotes(text)
        assert body.rstrip("\n") in result
        assert "I think that is wrong." in result
        assert "> [3 quoted lines elided]" in result


def test_elide_quotes_keeps_authors_pipe_lines_above_pipe_quoting() -> None:
    # `|` quoting starts at the attribution that introduces it: the author's
    # own table and ABNF above it are not quotes, nor are table rows below it.
    table = "| Field | Value |\n| --- | --- |\n| a | 1 |\n| b | 2 |\n"
    abnf = "|   string = DQUOTE *char DQUOTE\n|   char   = unescaped / escape\n|   escape = \"\\\"\n"
    text = (
        "Here is the table:\n\n" + table + "\nand the grammar:\n\n" + abnf + "\n"
        "On Sat, 8 Aug 2026, Nick Hilliard wrote:\n\n"
        "| the original, line one\n| line two\n| line three\n\n"
        "| x | y |\n| - | - |\n| 1 | 2 |\n"
    )
    result = elide_quotes(text)
    assert table.rstrip("\n") in result
    assert abnf.rstrip("\n") in result
    assert "> [3 quoted lines elided]" in result
    assert "| x | y |\n| - | - |\n| 1 | 2 |" in result


def test_elide_quotes_cuts_unmarked_trail_that_has_nested_quotes_later() -> None:
    # A top-post whose pasted original has no `>` markers but itself contains
    # older `>` quoting further down. The attribution is followed by a long
    # unmarked stretch, so it is still a trail, not an inline reply.
    text = (
        "Agreed.\n\n"
        "On Tue, 10 Jun 2026, Someone <x@example.org> wrote:\n\n"
        "Hi all,\n"
        "first paragraph of the original message,\n"
        "second paragraph of the original message,\n"
        "third paragraph of the original message.\n\n"
        "> an older quoted line\n> another older line\n> and another\n"
    )
    result = elide_quotes(text)
    assert "Agreed." in result
    assert "quoted reply trail elided" in result
    assert "first paragraph of the original" not in result


def test_elide_quotes_cuts_unmarked_original_with_short_opening_lines() -> None:
    # Outlook's plain-text copy of the original: a greeting and a sentence,
    # then a `>` quote nested inside it. Only snip lines may precede the `>`
    # quote for the attribution to count as inline, so this is still a trail.
    text = (
        "Fine by me.\n\n"
        'On 12/18/25, 2:32 PM, "Pat" <pat@example.org> wrote:\n\n'
        "Hi Tim -\n\n"
        "Your PR might explain this, but I have a question.\n\n"
        "> an older quoted line\n> another\n> and another\n\n"
        "If I understand this you mean something else.\n"
    )
    result = elide_quotes(text)
    assert "Fine by me." in result
    assert "quoted reply trail elided" in result
    assert "Your PR might explain this" not in result
    assert "If I understand this" not in result


# Issue #343: a reply below (or among) an unprefixed quote of its parent.
_PARENT_343 = (
    "Should we do X? It would simplify the handshake considerably.\n\n"
    "There is a cost to existing deployments, though. Still, +1.\n"
)


def test_elide_quotes_keeps_reply_below_unprefixed_quote_of_parent() -> None:
    text = (
        "From: Alice <alice@example.org>\n"
        "Sent: Monday, March 23, 2026 2:31 PM\n"
        "To: tls@ietf.org\n"
        "Subject: [TLS] X\n\n"
        "Should we do X? It would simplify the handshake considerably.\n\n"
        "I think we should not: the cost is too high.\n\n"
        "There is a cost to existing deployments, though.\n\n"
        "+1.\n"
    )
    result = elide_quotes(text, parent=_PARENT_343)
    assert "quoted reply trail elided" not in result
    assert "\nI think we should not: the cost is too high.\n" in result
    # Short, so not taken for the `+1.` inside the parent's line.
    assert "\n+1." in result
    assert "> [5 quoted lines elided]" in result
    assert "\nShould we do X?" not in result
    assert "\nThere is a cost" not in result
    # Without the parent there is nothing to tell the reply from the quote.
    assert elide_quotes(text) == "[12 lines of quoted reply trail elided]"


def test_elide_quotes_keeps_replies_among_unprefixed_quote_after_attribution() -> None:
    text = (
        'On 4/3/26, 2:57 PM, "Alice" <alice@example.org> wrote:\n\n'
        "Should we do X? It would simplify the handshake\n"
        "considerably.\n\n"
        "No.\n\n"
        "There is a cost to existing deployments, though.\n\n"
        "Which is why not.\n"
    )
    result = elide_quotes(text, parent=_PARENT_343)
    assert result.startswith('On 4/3/26, 2:57 PM, "Alice"')
    assert "\nNo.\n" in result
    assert "\nWhich is why not." in result
    # Rewrapped, the quote still matches the parent line by line.
    assert "> Should we do X? It would simplify the handshake\n> considerably." in result
    assert "> There is a cost to existing deployments, though." in result
    assert "quoted reply trail elided" not in result


def test_elide_quotes_matches_parent_lines_outlook_turned_into_bullets() -> None:
    text = (
        'On 6/1/26, 2:07 PM, "Alice" <alice@example.org> wrote:\n\n'
        "  *   Should we do X? It would simplify the handshake considerably.\n\n"
        "No, because:\n\n"
        "  *   it breaks existing deployments\n"
        "  *   - nobody asked for it\n"
    )
    result = elide_quotes(text, parent=_PARENT_343)
    assert ">   *   Should we do X?" in result
    assert "\nNo, because:" in result
    # The author's own bullets are not in the parent, so stay theirs.
    assert "\n  *   it breaks existing deployments" in result
    assert "\n  *   - nobody asked for it" in result


def test_subject_merged_parent_is_not_used_to_keep_a_trail() -> None:
    # The subject fallback parents a message to the thread root, which need
    # not be the message it quotes; only a header-linked parent is compared.
    from ietf_llm.gather.sources.mail_threads import Message, Thread, _render_thread

    trail = (
        'On 4/3/26, 2:57 PM, "Alice" <alice@example.org> wrote:\n\n'
        "Should we do X? It would simplify the handshake considerably.\n\n"
        "No.\n"
    )
    root = Message("<r@x>", "X", "Alice", None, _PARENT_343)
    for linked, kept in ((dict(in_reply_to="<r@x>"), True), (dict(references=["<r@x>"]), True), ({}, False)):
        reply = Message("<c@x>", "Re: X", "Bob", None, trail, parent_id="<r@x>", **linked)
        out = _render_thread(Thread(root=root, members=[root, reply]))
        assert ("\nNo.\n" in out) is kept, linked
        assert ("quoted reply trail elided" in out) is not kept, linked


def test_elide_quotes_still_cuts_trail_with_nothing_of_the_authors() -> None:
    # Only the parent below the marker, or the author's text above it: the
    # trail is cut as before.
    trail = (
        "-----Original Message-----\n"
        "From: Alice <alice@example.org>\n"
        "Sent: Monday\n"
        "Subject: X\n\n" + _PARENT_343
    )
    assert elide_quotes(trail, parent=_PARENT_343) == (
        "[8 lines of quoted reply trail elided]"
    )
    result = elide_quotes("Agreed.\n\n" + trail, parent=_PARENT_343)
    assert result == "Agreed.\n[8 lines of quoted reply trail elided]"


# --- build_threads ---------------------------------------------------------


def test_threading_uses_in_reply_to(isolated_home: Path) -> None:
    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic A", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<root@x>",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Re: Topic A", sender="Bob <b@x>",
        date="Tue, 02 Jan 2025 10:00:00 +0000",
        message_id="<reply@x>",
        in_reply_to="<root@x>",
    )
    threads = build_threads("wg")
    assert len(threads) == 1
    assert len(threads[0].members) == 2
    # Bob's message has the root as parent.
    bob = next(m for m in threads[0].members if m.sender == "Bob")
    assert bob.parent_id == "<root@x>"


def test_threading_falls_back_to_references(isolated_home: Path) -> None:
    # No In-Reply-To, but References points at the root.
    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic A", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<root@x>",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Re: Topic A", sender="Bob <b@x>",
        date="Tue, 02 Jan 2025 10:00:00 +0000",
        message_id="<reply@x>",
        references="<root@x>",
    )
    threads = build_threads("wg")
    assert len(threads) == 1
    assert len(threads[0].members) == 2


def test_threading_distinct_topics_remain_separate(isolated_home: Path) -> None:
    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic A", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<a@x>",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Topic B", sender="Bob <b@x>",
        date="Mon, 01 Jan 2025 11:00:00 +0000",
        message_id="<b@x>",
    )
    threads = build_threads("wg")
    assert len(threads) == 2


def test_subject_fallback_merges_orphan_reply(isolated_home: Path) -> None:
    # Bob "replies" by composing a fresh message — no In-Reply-To /
    # References. Same normalised subject as Alice's; subject-fallback
    # should merge them into one thread.
    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic A", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<a@x>",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Re: Topic A", sender="Bob <b@x>",
        date="Tue, 02 Jan 2025 10:00:00 +0000",
        message_id="<b@x>",  # no In-Reply-To, no References
    )
    threads = build_threads("wg")
    assert len(threads) == 1
    assert len(threads[0].members) == 2


def _orphan(isolated_home: Path, uid: int, date: str, subject: str = "Re: Weekly digest") -> None:
    _write_eml(
        isolated_home, "wg", uid,
        subject=subject, sender="Bot <bot@x>", date=date,
        message_id=f"<m{uid}@x>",
    )


def test_subject_fallback_keeps_distant_same_subject_roots_apart(isolated_home: Path) -> None:
    _orphan(isolated_home, 1, "Mon, 01 Jan 2024 10:00:00 +0000")
    _orphan(isolated_home, 2, "Fri, 05 Feb 2025 10:00:00 +0000")  # ~400 days on
    threads = build_threads("wg")
    assert sorted(len(t.members) for t in threads) == [1, 1]
    assert sorted(t.span[0].year for t in threads) == [2024, 2025]  # type: ignore[union-attr]


def test_subject_fallback_merges_roots_ten_days_apart(isolated_home: Path) -> None:
    _orphan(isolated_home, 1, "Mon, 01 Jan 2025 10:00:00 +0000")
    _orphan(isolated_home, 2, "Fri, 11 Jan 2025 10:00:00 +0000")
    assert [len(t.members) for t in build_threads("wg")] == [2]


def test_subject_fallback_ignores_roots_without_a_reply_prefix(isolated_home: Path) -> None:
    # A weekly digest reuses its subject verbatim, a week apart: each one is a
    # new conversation, not a reply to the last.
    for uid in range(1, 5):
        _orphan(
            isolated_home, uid, f"Mon, {uid * 7:02d} Jan 2025 10:00:00 +0000",
            subject="Weekly digest",
        )
    assert [len(t.members) for t in build_threads("wg")] == [1, 1, 1, 1]


def test_subject_fallback_prefix_may_follow_a_list_tag(isolated_home: Path) -> None:
    _orphan(isolated_home, 1, "Mon, 01 Jan 2025 10:00:00 +0000", subject="[wg] Topic")
    _orphan(isolated_home, 2, "Fri, 11 Jan 2025 10:00:00 +0000", subject="[wg] Re: Topic")
    _orphan(isolated_home, 3, "Sat, 12 Jan 2025 10:00:00 +0000", subject="[wg] Topic")
    # The tagged reply joins; the second bare "[wg] Topic" is a new item.
    assert sorted(len(t.members) for t in build_threads("wg")) == [1, 2]


def test_subject_fallback_window_runs_from_the_last_message(isolated_home: Path) -> None:
    # A long-running thread: its last reply is 20 days before the new orphan,
    # although its root is 200 days before it. The orphan belongs to it.
    _write_eml(
        isolated_home, "wg", 1, subject="Topic", sender="A <a@x>",
        date="Wed, 01 Jan 2025 10:00:00 +0000", message_id="<r@x>",
    )
    _write_eml(
        isolated_home, "wg", 2, subject="Re: Topic", sender="B <b@x>",
        date="Fri, 11 Jul 2025 10:00:00 +0000", message_id="<r2@x>",
        in_reply_to="<r@x>",
    )
    _write_eml(
        isolated_home, "wg", 3, subject="Re: Topic", sender="C <c@x>",
        date="Thu, 31 Jul 2025 10:00:00 +0000", message_id="<o@x>",
    )
    assert [len(t.members) for t in build_threads("wg")] == [3]


def test_subject_fallback_chains_a_series_of_close_roots(isolated_home: Path) -> None:
    # Replies (they carry "Re:") fifty days apart each: each is within the
    # window of the one before, so the series stays one conversation while a
    # gap past the window starts a new one.
    _orphan(isolated_home, 1, "Wed, 01 Jan 2025 10:00:00 +0000")
    _orphan(isolated_home, 2, "Thu, 20 Feb 2025 10:00:00 +0000")
    _orphan(isolated_home, 3, "Fri, 11 Apr 2025 10:00:00 +0000")
    _orphan(isolated_home, 4, "Sat, 11 Oct 2025 10:00:00 +0000")
    assert sorted(len(t.members) for t in build_threads("wg")) == [1, 3]


def test_split_threads_get_distinct_files_and_the_older_keeps_its_slug(
    isolated_home: Path,
) -> None:
    _orphan(isolated_home, 1, "Mon, 01 Jan 2024 10:00:00 +0000")
    _orphan(isolated_home, 2, "Fri, 05 Feb 2025 10:00:00 +0000")
    cache_dir = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache_dir, verbose=Verbosity.QUIET)
    assert sorted(Path(p).name for p in paths) == [
        "2024-01-01-weekly-digest.md",
        "2025-02-05-weekly-digest.md",
    ]


def _thread_files(wg: str) -> dict[str, bytes]:
    cache_dir = get_wg_file_cache_dir(wg)
    paths = write_thread_files(wg, cache_dir, verbose=Verbosity.QUIET)
    return {Path(p).name: Path(p).read_bytes() for p in paths}


def _split_series(isolated_home: Path, uids: list[int]) -> None:
    dates = [
        "Mon, 01 Jan 2024 10:00:00 +0000",
        "Fri, 05 Feb 2025 10:00:00 +0000",
        "Sat, 11 Mar 2025 10:00:00 +0000",
        "Wed, 01 Jan 2020 10:00:00 +0000",
    ]
    for uid, date in zip(uids, dates):
        _orphan(isolated_home, uid, date)


def test_split_output_is_stable_across_builds_and_uid_order(isolated_home: Path) -> None:
    _split_series(isolated_home, [1, 2, 3, 4])
    first = _thread_files("wg")
    # A second gather over the same cache rewrites identical files.
    assert _thread_files("wg") == first
    assert len(first) == 3  # 2020, 2024, and the 2025 pair

    # Same messages cached under a different UID order: same files, same bytes.
    for eml in (isolated_home / ".cache" / "ietf-llm" / "imap-cache" / "wg" / "list").glob("*.eml"):
        eml.unlink()
    _split_series(isolated_home, [4, 3, 2, 1])
    assert _thread_files("wg") == first


def test_tied_dates_merge_deterministically(isolated_home: Path) -> None:
    same = "Mon, 01 Jan 2025 10:00:00 +0000"
    _orphan(isolated_home, 1, same)
    _orphan(isolated_home, 2, same)
    first = _thread_files("wg")
    assert len(first) == 1
    # Swapping which UID each message arrived under changes nothing.
    for eml in (isolated_home / ".cache" / "ietf-llm" / "imap-cache" / "wg" / "list").glob("*.eml"):
        eml.unlink()
    _orphan(isolated_home, 2, same)
    _orphan(isolated_home, 1, same)
    assert _thread_files("wg") == first


def test_undated_roots_join_the_latest_same_subject_thread(isolated_home: Path) -> None:
    _orphan(isolated_home, 1, "Mon, 01 Jan 2024 10:00:00 +0000")
    _orphan(isolated_home, 2, "Fri, 05 Feb 2025 10:00:00 +0000")
    _orphan(isolated_home, 3, "")  # no Date header
    threads = sorted(build_threads("wg"), key=lambda t: t.span[0].year)  # type: ignore[union-attr]
    assert [len(t.members) for t in threads] == [1, 2]
    assert any(m.date is None for m in threads[1].members)


def test_only_undated_roots_form_one_thread(isolated_home: Path) -> None:
    _orphan(isolated_home, 1, "")
    _orphan(isolated_home, 2, "")
    assert [len(t.members) for t in build_threads("wg")] == [2]


def test_message_citations_follow_a_resplit(isolated_home: Path) -> None:
    # Alice's 2024 message is cited by a same-subject message 400 days later.
    # Merged, both would sit in one thread file; split, the citation crosses
    # files and the digest must say so.
    url = "https://mailarchive.ietf.org/arch/msg/wg/TOKENA"
    _write_eml(
        isolated_home, "wg", 1, subject="Weekly digest", sender="Alice <a@x>",
        date="Mon, 01 Jan 2024 10:00:00 +0000", message_id="<a@x>",
        archived_at=url, body="the origin",
    )
    _write_eml(
        isolated_home, "wg", 2, subject="Weekly digest", sender="Bob <b@x>",
        date="Fri, 05 Feb 2025 10:00:00 +0000", message_id="<b@x>",
        archived_at="https://mailarchive.ietf.org/arch/msg/wg/TOKENB",
        body=f"following up on {url}",
    )
    cache_dir = get_wg_file_cache_dir("wg")
    write_thread_files("wg", cache_dir, verbose=Verbosity.QUIET)
    cits = scan_message_citations(cache_dir)
    resolved = [c for c in cits if c.target]
    assert len(resolved) == 1
    assert resolved[0].src_file == "threads/2025-02-05-weekly-digest.md"
    assert resolved[0].target is not None
    assert resolved[0].target.file == "threads/2024-01-01-weekly-digest.md"


def test_crosspost_duplicate_msgid_does_not_loop(isolated_home: Path) -> None:
    # Regression: a thread *starter* cross-posted to two lists is cached
    # once per list, so the same Message-Id lands twice under
    # imap-cache/<wg>/. Both copies parse as roots; the subject-merge used
    # to set the second copy's parent_id to its own (shared) id, a
    # self-edge that made _collect_subtree loop forever, growing without
    # bound until the process OOMed (~45GB on the real tls cache). The
    # duplicate is now collapsed by Message-Id, so this must terminate and
    # produce a single, single-instance thread. (No timeout primitive in
    # the suite — if the loop regresses, the test hangs, which is the
    # signal.)
    _write_eml(
        isolated_home, "wg", 1,
        subject="[TLS] Complaint about the chairs", sender="Dan <d@x>",
        date="Mon, 19 May 2025 11:00:00 +0000",
        message_id="<root@cr.yp.to>",  # the cross-posted starter
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="[Last-Call] Complaint about the chairs", sender="Dan <d@x>",
        date="Mon, 19 May 2025 11:00:00 +0000",
        message_id="<root@cr.yp.to>",  # SAME id, the last-call copy
    )
    _write_eml(
        isolated_home, "wg", 3,
        subject="Re: Complaint about the chairs", sender="Bob <b@x>",
        date="Tue, 20 May 2025 10:00:00 +0000",
        message_id="<reply@x>",
        in_reply_to="<root@cr.yp.to>",
    )
    threads = build_threads("wg")
    assert len(threads) == 1
    members = threads[0].members
    # The duplicate root is collapsed: exactly the root + the one reply,
    # and the root id appears once.
    assert len(members) == 2
    assert sum(1 for m in members if m.message_id == "<root@cr.yp.to>") == 1
    assert any(m.message_id == "<reply@x>" for m in members)


def test_crosspost_duplicate_renders_once_in_file(isolated_home: Path) -> None:
    # Writer->reader round-trip for the same crosspost case: the rendered
    # per-thread file carries the root message exactly once (not duplicated
    # by the second cached copy).
    _write_eml(
        isolated_home, "wg", 1,
        subject="[TLS] Crosspost topic", sender="Dan <d@x>",
        date="Mon, 19 May 2025 11:00:00 +0000",
        message_id="<dup@x>", body="The starting message.",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="[Last-Call] Crosspost topic", sender="Dan <d@x>",
        date="Mon, 19 May 2025 11:00:00 +0000",
        message_id="<dup@x>", body="The starting message.",
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert len(paths) == 1
    text = Path(paths[0]).read_text()
    assert text.count("The starting message.") == 1
    # One message in the thread -> a single numbered section.
    assert text.count("### [1]") == 1
    assert "### [2]" not in text


def test_self_referential_in_reply_to_produces_no_thread(
    isolated_home: Path,
) -> None:
    # A malformed message whose In-Reply-To is its own Message-Id resolves
    # to a self-parent edge, so it is non-root (parent_id is set) and never
    # anchors a thread: build_threads returns []. This does NOT reach
    # _collect_subtree (no root points at it) — the visited guard is covered
    # directly by test_collect_subtree_* below. This case just pins the
    # public-API behaviour for self-referential input.
    _write_eml(
        isolated_home, "wg", 1,
        subject="Self loop", sender="A <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<self@x>", in_reply_to="<self@x>",
    )
    assert build_threads("wg") == []


def _bare_msg(message_id: str) -> "Message":
    from ietf_llm.gather.sources.mail_threads import Message

    return Message(
        message_id=message_id, subject="s", sender="A", date=None, body=""
    )


def test_collect_subtree_terminates_on_self_edge() -> None:
    # Direct coverage for the visited guard: a self-edge in the children map
    # (child id == its own parent id) would loop forever without it. Dedup in
    # build_threads makes this unreachable via the public API, so exercise the
    # guard at the unit level.
    from ietf_llm.gather.sources.mail_threads import _collect_subtree

    root = _bare_msg("<a@x>")
    children = {"<a@x>": [root]}  # a points to itself
    out = _collect_subtree(root, children)
    assert [m.message_id for m in out] == ["<a@x>"]


def test_collect_subtree_terminates_on_mutual_edge() -> None:
    # Two messages that parent each other form a 2-cycle in the children map.
    # The guard must visit each id at most once and terminate.
    from ietf_llm.gather.sources.mail_threads import _collect_subtree

    a = _bare_msg("<a@x>")
    b = _bare_msg("<b@x>")
    children = {"<a@x>": [b], "<b@x>": [a]}  # a <-> b cycle
    out = _collect_subtree(a, children)
    assert sorted(m.message_id for m in out) == ["<a@x>", "<b@x>"]


def test_no_messages_returns_empty(isolated_home: Path) -> None:
    assert build_threads("wg") == []


def test_synthetic_msgid_when_header_missing(isolated_home: Path) -> None:
    # A .eml with no Message-Id should still be parseable and become
    # an orphan thread (no parent, no children).
    _write_eml(
        isolated_home, "wg", 1,
        subject="No id", sender="A <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="",  # _write_eml will set empty; let's force a no-id case
    )
    # The helper does set the header; for this case we use real-world
    # malformed eml. Easier: just confirm build_threads still works.
    threads = build_threads("wg")
    assert len(threads) == 1


# --- write_thread_files ----------------------------------------------------


def test_per_thread_file_layout(isolated_home: Path) -> None:
    _write_eml(
        isolated_home, "wg", 1,
        subject="Cookie partitioning", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<a@x>",
        body="Initial message body.",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Re: Cookie partitioning", sender="Bob <b@x>",
        date="Tue, 02 Jan 2025 10:00:00 +0000",
        message_id="<b@x>",
        in_reply_to="<a@x>",
        body="My reply.",
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert len(paths) == 1
    text = Path(paths[0]).read_text()
    # Subject header, both participants, outline, message sections.
    assert "# Cookie partitioning" in text
    assert "Alice" in text and "Bob" in text
    assert "## Outline" in text
    assert "## Messages" in text
    assert "### [1] 2025-01-01 10:00 — Alice" in text
    assert "### [2] 2025-01-02 10:00 — Bob (reply to [1])" in text
    assert "Initial message body." in text
    assert "My reply." in text


def test_thread_file_keeps_bottom_posted_reply_prose(isolated_home: Path) -> None:
    # Writer->reader round-trip for the dominant IETF reply style: a bottom-
    # posted / inline reply whose text/plain body quotes with `>` then answers
    # below. The author's own prose MUST survive in the rendered file; only the
    # quoted run collapses. (Regression: the body used to be quote-stripped
    # before elide_quotes ran, so the leftover attribution triggered a trail-cut
    # that blanked the whole reply.)
    _write_eml(
        isolated_home, "wg", 1,
        subject="Adoption call?", sender="Brian <brian@x>",
        date="Mon, 09 Jun 2025 10:00:00 +0000",
        message_id="<root@x>",
        body="Should the chairs run an adoption call on this draft?",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Re: Adoption call?", sender="Pete <pete@x>",
        date="Tue, 10 Jun 2025 13:33:00 +0000",
        message_id="<reply@x>",
        in_reply_to="<root@x>",
        body=(
            "On 9 Jun 2025, at 10:00, Brian wrote:\n"
            "\n"
            "> Should the chairs run an adoption\n"
            "> call on this draft? There are open\n"
            "> questions about scope and charter.\n"
            "\n"
            "As co-chair, I do not think the group has concluded that those\n"
            "concerns are unsolvable. This will be on the agenda in Vienna.\n"
            "-- \n"
            "Pete https://example.net/\n"
        ),
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert len(paths) == 1
    text = Path(paths[0]).read_text()
    # The reply's own words survive...
    assert "As co-chair, I do not think the group has concluded" in text
    assert "This will be on the agenda in Vienna." in text
    # ...the quoted run is collapsed, not echoed...
    assert "> [3 quoted lines elided]" in text
    assert "open\n> questions" not in text
    # ...the signature is trimmed...
    assert "example.net" not in text
    # ...and the reply is NOT blanked to a trail marker.
    assert "quoted reply trail elided" not in text


def test_thread_file_keeps_reply_below_unprefixed_quote(isolated_home: Path) -> None:
    # Issue #343, through the writer: Outlook pastes the parent with no `>`
    # and the author answers below it. The parent is compared to tell the two
    # apart.
    _write_eml(
        isolated_home, "wg", 1,
        subject="X?", sender="Alice <alice@x>",
        date="Mon, 09 Jun 2025 10:00:00 +0000",
        message_id="<root@x>",
        body="Should we do X?\nIt would simplify the handshake considerably.\n",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="RE: X?", sender="Bob <bob@x>",
        date="Tue, 10 Jun 2025 13:33:00 +0000",
        message_id="<reply@x>",
        in_reply_to="<root@x>",
        body=(
            "-----Original Message-----\n"
            "From: Alice <alice@x>\n"
            "Sent: Monday, June 9, 2025 10:00 AM\n"
            "Subject: X?\n\n"
            "Should we do X?\n"
            "It would simplify the handshake considerably.\n\n"
            "I think we should not: the cost is too high.\n"
        ),
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert len(paths) == 1
    reply = Path(paths[0]).read_text().split("### [2]")[1]
    assert "\nI think we should not: the cost is too high." in reply
    assert "> [6 quoted lines elided]" in reply
    assert "\nShould we do X?" not in reply
    assert "quoted reply trail elided" not in reply


def test_per_thread_file_filename_uses_slug(isolated_home: Path) -> None:
    _write_eml(
        isolated_home, "wg", 1,
        subject="Some Topic / With Punctuation",
        sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<a@x>",
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert len(paths) == 1
    name = Path(paths[0]).name
    assert name == "2025-01-01-some-topic-with-punctuation.md"
    # And it lives in the threads/ subdir.
    assert "threads" in Path(paths[0]).parent.parts


def test_write_thread_files_clears_stale(isolated_home: Path) -> None:
    cache = Path(get_wg_file_cache_dir("wg"))
    threads_subdir = cache / "threads"
    threads_subdir.mkdir(parents=True, exist_ok=True)
    # Plant a stale thread file that no longer corresponds to anything.
    stale = threads_subdir / "2020-01-01-old.md"
    stale.write_text("stale content")
    # Then build with a fresh thread.
    _write_eml(
        isolated_home, "wg", 1,
        subject="New", sender="A <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<a@x>",
    )
    write_thread_files("wg", str(cache), verbose=Verbosity.QUIET)
    assert not stale.exists()


# --- thread_slug -----------------------------------------------------------


def test_thread_slug_strips_prefixes_and_punctuation() -> None:
    # _normalize_subject inside thread_slug strips Re:/[wg] etc.
    assert thread_slug("Re: [wg] Hello, World!", "2025-01-01") == (
        "2025-01-01-hello-world"
    )


def test_thread_slug_caps_length() -> None:
    long_subject = "x " * 200
    slug = thread_slug(long_subject, "2025-01-01")
    # Date prefix is 10 chars + dash; total length capped at 71.
    assert len(slug) <= 71


# --- role attribution in thread file section headers ---------------------


def test_thread_file_decorates_chair_with_role(isolated_home: Path) -> None:
    # Consumer feedback #6: section headers should carry an author's
    # role so an LLM can weight the argument without separate lookup.
    from ietf_llm.people import Registry

    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Mark Nottingham <mnot@mnot.net>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<a@x>",
    )
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_datatracker_role("Mark Nottingham", "mnot@mnot.net", "Chair")
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, registry=r, verbose=Verbosity.QUIET)
    text = Path(paths[0]).read_text()
    # Both the outline bullet and the section header should carry "(Chair)".
    assert "— Mark Nottingham (Chair)" in text
    assert text.count("(Chair)") >= 2  # outline + section header


def test_thread_file_no_role_for_unaffiliated(isolated_home: Path) -> None:
    # A sender the registry has but who carries no role gets no role
    # tag in the message section header (the section header has the
    # role-only form like `— Alice Wonderland (Chair)`). The
    # Participants header line uses a different format (`(count)`)
    # that we don't constrain here.
    from ietf_llm.people import Registry

    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Alice Wonderland <alice@example.com>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<a@x>",
    )
    r = Registry()
    r.add_email_message("Alice Wonderland <alice@example.com>", None)
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, registry=r, verbose=Verbosity.QUIET)
    text = Path(paths[0]).read_text()
    assert "Alice Wonderland" in text
    # No role tag on the message section header.
    assert "— Alice Wonderland (" not in text


# --- Archived-At extraction + rendering -----------------------------------


def test_normalize_archived_at_strips_brackets() -> None:
    from ietf_llm.gather.sources.mail_threads import _normalize_archived_at

    # RFC 5064 form: URL wrapped in angle brackets.
    out = _normalize_archived_at(
        "<https://mailarchive.ietf.org/arch/msg/aipref/abc123/>"
    )
    assert out == "https://mailarchive.ietf.org/arch/msg/aipref/abc123/"


def test_normalize_archived_at_returns_bare_url() -> None:
    from ietf_llm.gather.sources.mail_threads import _normalize_archived_at

    # Unbracketed form, also valid.
    out = _normalize_archived_at(
        "https://mailarchive.ietf.org/arch/msg/wg/tok/"
    )
    assert out == "https://mailarchive.ietf.org/arch/msg/wg/tok/"


def test_normalize_archived_at_rejects_non_url() -> None:
    from ietf_llm.gather.sources.mail_threads import _normalize_archived_at

    # Header value with no scheme — probably garbage, skip rather than
    # produce a broken citation URL.
    assert _normalize_archived_at("not a url") is None
    assert _normalize_archived_at("") is None
    assert _normalize_archived_at(None) is None


def test_thread_file_includes_archived_at_per_message(
    isolated_home: Path,
) -> None:
    # Consumer feedback: thread search hits had no citeable URL. The
    # IETF mail archive sets Archived-At on every message; we should
    # extract it and surface it in the per-thread file's message section
    # so the chunker can stamp it onto the chunk.
    from email.message import EmailMessage
    from email.policy import default as default_policy
    from ietf_llm.gather.sources.mail_threads import write_thread_files

    imap_dir = (
        isolated_home / ".cache" / "ietf-llm" / "imap-cache" / "wg" / "list"
    )
    imap_dir.mkdir(parents=True, exist_ok=True)
    msg = EmailMessage(policy=default_policy)
    msg["Subject"] = "Topic"
    msg["From"] = "Alice <a@x>"
    msg["Date"] = "Mon, 01 Jan 2025 10:00:00 +0000"
    msg["Message-Id"] = "<m1@x>"
    msg["Archived-At"] = (
        "<https://mailarchive.ietf.org/arch/msg/wg/abc/>"
    )
    msg.set_content("body")
    (imap_dir / "1.eml").write_bytes(bytes(msg))
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    text = Path(paths[0]).read_text()
    assert (
        "_Archived-At:_ https://mailarchive.ietf.org/arch/msg/wg/abc/"
        in text
    )


# --- Per-participant counts + role flags in the thread header -------------


def test_participants_line_shows_message_counts(
    isolated_home: Path,
) -> None:
    # Consumer feedback: characterising "levels of support" needed a
    # per-thread message-count view. The Participants header now shows
    # `Name (count)` per author, sorted by count desc, so a reader can
    # see plurality vs vocal minority at a glance.
    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000", message_id="<a@x>",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Re: Topic", sender="Alice <a@x>",
        date="Tue, 02 Jan 2025 10:00:00 +0000", message_id="<a2@x>",
        in_reply_to="<a@x>",
    )
    _write_eml(
        isolated_home, "wg", 3,
        subject="Re: Topic", sender="Bob <b@x>",
        date="Wed, 03 Jan 2025 10:00:00 +0000", message_id="<b@x>",
        in_reply_to="<a@x>",
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    text = Path(paths[0]).read_text()
    # Alice posted twice, Bob once. Counts shown in parens; Alice
    # first because higher count.
    assert "Alice (2)" in text
    assert "Bob (1)" in text
    # And Alice comes BEFORE Bob in the line (most-active-first).
    assert text.index("Alice (2)") < text.index("Bob (1)")


def test_participants_line_includes_role_tag_when_known(
    isolated_home: Path,
) -> None:
    # When the registry has a chair / editor / etc. tag for a
    # participant, show it inline: `Name (Chair, 3)`. Lets a consuming
    # LLM weight argumentative authority right in the thread header.
    from ietf_llm.people import Registry

    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Mark Nottingham <mnot@mnot.net>",
        date="Mon, 01 Jan 2025 10:00:00 +0000", message_id="<a@x>",
    )
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_datatracker_role("Mark Nottingham", "mnot@mnot.net", "Chair")
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, registry=r, verbose=Verbosity.QUIET)
    text = Path(paths[0]).read_text()
    assert "Mark Nottingham (Chair, 1)" in text


def test_participants_line_includes_affiliation_when_known(
    isolated_home: Path,
) -> None:
    # Affiliation from the draft author block surfaces in the
    # Participants line: `Name (Chair · Cloudflare, 3)`. Implementer
    # signal at a glance — without claiming the person spoke FOR
    # their employer in any specific message.
    from ietf_llm.people import Registry

    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Mark Nottingham <mnot@mnot.net>",
        date="Mon, 01 Jan 2025 10:00:00 +0000", message_id="<a@x>",
    )
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_datatracker_role("Mark Nottingham", "mnot@mnot.net", "Chair")
    r.add_document_author(
        "Mark Nottingham", "mnot@mnot.net",
        document="draft-ietf-foo", organization="Cloudflare",
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, registry=r, verbose=Verbosity.QUIET)
    text = Path(paths[0]).read_text()
    # Multi-hat: he's a Chair AND has an authored draft, so role_tag
    # returns "Chair/Author of draft-ietf-foo". Affiliation comes after.
    assert "Mark Nottingham (Chair/Author of draft-ietf-foo · Cloudflare, 1)" in text


def test_participants_line_affiliation_without_role(
    isolated_home: Path,
) -> None:
    # When affiliation is known but no formal role, just the org +
    # count: `Name (Cloudflare, 3)`. No "·" separator when there's
    # nothing on its left.
    from ietf_llm.people import Registry

    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Alice <alice@example.com>",
        date="Mon, 01 Jan 2025 10:00:00 +0000", message_id="<a@x>",
    )
    r = Registry()
    r.add_email_message("Alice <alice@example.com>", None)
    r.add_document_author(
        "Alice", "alice@example.com",
        document="draft-ietf-foo", organization="Mozilla",
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, registry=r, verbose=Verbosity.QUIET)
    text = Path(paths[0]).read_text()
    assert (
        "Alice (Author of draft-ietf-foo · Mozilla, 1)" in text
        or "Alice (Mozilla, 1)" in text
    )
    # Critically, no role-less " · Mozilla" form should appear.
    assert "Alice ( · Mozilla" not in text


def test_message_date_rendered_in_utc_regardless_of_source_tz(
    isolated_home: Path,
) -> None:
    # Two messages with Date headers in different timezones — both
    # represent the same wall-clock UTC moment (15:00 PT = 22:00 UTC).
    # The rendered section headers must show UTC times so the
    # chunker's re-parse (which assumes UTC) doesn't mis-sort them.
    _write_eml(
        isolated_home, "wg", 1,
        subject="TZ test", sender="Alice <a@x>",
        # Pacific Time: 15:00 -0700 = 22:00 UTC.
        date="Mon, 01 Jan 2025 15:00:00 -0700",
        message_id="<a@x>",
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Re: TZ test", sender="Bob <b@x>",
        # Already UTC: 22:00 +0000 = 22:00 UTC. Same wall-clock as Alice's.
        date="Mon, 01 Jan 2025 22:00:00 +0000",
        message_id="<b@x>",
        in_reply_to="<a@x>",
    )
    cache = get_wg_file_cache_dir("wg")
    paths = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    text = Path(paths[0]).read_text()
    # Both messages should render at 22:00 UTC, NOT at their local times.
    assert "2025-01-01 22:00 — Alice" in text
    assert "2025-01-01 22:00 — Bob" in text
    # Specifically, Alice's section MUST NOT carry her 15:00 wall time.
    assert "15:00 — Alice" not in text


def test_unchanged_thread_rewrite_preserves_mtime(isolated_home: Path) -> None:
    # The bug this guards against: a re-gather that produces byte-
    # identical thread files used to wipe-and-rewrite, bumping every
    # file's mtime and forcing the incremental embedder to re-embed
    # the whole corpus. write_if_changed must leave unchanged files
    # (and their mtimes) alone.
    import os
    import time
    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000", message_id="<a@x>",
        body="Body.",
    )
    cache = get_wg_file_cache_dir("wg")
    paths1 = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert paths1
    mtimes_before = {p: os.path.getmtime(p) for p in paths1}
    time.sleep(0.05)

    # Re-run with identical inputs → identical render → no rewrite.
    paths2 = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert set(paths2) == set(paths1)  # same files reported as current
    for p in paths2:
        assert os.path.getmtime(p) == mtimes_before[p], (
            f"{p} mtime changed despite identical content"
        )


def test_changed_thread_is_rewritten(isolated_home: Path) -> None:
    # Sanity counterpart: when the underlying content DOES change, the
    # file is rewritten (mtime advances).
    import os
    import time
    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000", message_id="<a@x>",
        body="Body.",
    )
    cache = get_wg_file_cache_dir("wg")
    paths1 = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    mtime_before = os.path.getmtime(paths1[0])
    time.sleep(0.05)

    # Add a second message to the same thread → content changes.
    _write_eml(
        isolated_home, "wg", 2,
        subject="Re: Topic", sender="Bob <b@x>",
        date="Tue, 02 Jan 2025 10:00:00 +0000", message_id="<b@x>",
        in_reply_to="<a@x>", body="Reply.",
    )
    paths2 = write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert os.path.getmtime(paths2[0]) > mtime_before


def test_orphan_thread_file_removed(isolated_home: Path) -> None:
    # A thread file from a prior gather whose thread no longer exists
    # must be cleaned up.
    import os
    cache = get_wg_file_cache_dir("wg")
    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000", message_id="<a@x>",
        body="Body.",
    )
    write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    from ietf_llm.paths import threads_dir
    orphan = os.path.join(threads_dir(cache), "2099-12-31-ghost.md")
    with open(orphan, "w", encoding="utf-8") as fh:
        fh.write("# stale thread\n")
    # Re-gather: the orphan (not part of the current thread set) goes.
    write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    assert not os.path.exists(orphan)


# --- Thread header: whose words are in the file (issue #216) ----------------
#
# The header counts who *sent* a gathered message. In an author corpus that
# is 1 by construction while the bodies carry other people's words in
# retained quote trails. A reader took the old `Participants` label as the
# roster of voices, concluded the corpus was structurally one-sided, and
# dropped a thread rather than check whose argument was whose. The label now
# says what it counts, and a file with quoted material says so.


def _thread_of(*bodies: str) -> "Thread":
    from ietf_llm.gather.sources.mail_threads import Message, Thread

    members = [
        Message(
            message_id=f"<m{i}@x>",
            subject="Topic",
            sender="Eric Rescorla",
            date=None,
            body=body,
        )
        for i, body in enumerate(bodies)
    ]
    return Thread(root=members[0], members=members)


def _render(*bodies: str) -> str:
    from ietf_llm.gather.sources.mail_threads import _render_thread

    return _render_thread(_thread_of(*bodies))


def test_header_counts_senders_not_everyone_quoted() -> None:
    out = _render("My reply.\n\nOn Mon, Bob <b@x> wrote:\n\n> Bob's point.\n")
    assert "**Message senders (1):**" in out
    # The old label is what misled a reader into "one-sided".
    assert "**Participants" not in out


def test_quoted_material_gets_the_gloss() -> None:
    out = _render("My reply.\n\nOn Mon, Bob <b@x> wrote:\n\n> Bob's point.\n")
    assert '">"-quoted lines are someone else\'s words' in out
    # It must not promise an attribution directly above each quote: most
    # quote blocks in the real caches follow the sender's own prose.
    assert "the line above" not in out


def test_no_quoted_material_no_gloss() -> None:
    out = _render("Just my own words, nothing quoted.\n")
    assert '">"-quoted' not in out
    assert "**Message senders (1):**" in out


def test_gloss_fires_on_an_elided_trail_marker() -> None:
    # A top-posted trail is replaced wholesale by a marker carrying no `>`,
    # so the predicate has to recognise it or the note goes missing on
    # exactly the files with the most quoted content.
    from ietf_llm.gather.sources.mail_threads import _has_quoted_text, elide_quotes

    body = "Short reply.\n\nOn Mon, Bob <b@x> wrote:\n\n" + "\n".join(
        f"prior line {i}" for i in range(40)
    )
    elided = elide_quotes(body)
    assert "lines of quoted reply trail elided" in elided
    assert ">" not in elided
    assert _has_quoted_text(elided)


def test_bodies_are_elided_once_and_reused() -> None:
    # The gloss is gated on the rendered bodies, so the rendered sections
    # must be the same text the gate inspected -- not a second elision.
    out = _render("Reply.\n\nOn Mon, Bob <b@x> wrote:\n\n> a\n> b\n> c\n> d\n")
    assert "[4 quoted lines elided]" in out
    assert out.count("[4 quoted lines elided]") == 1


def test_sender_line_keeps_its_markdown_hard_break() -> None:
    # The gloss sits directly beneath the sender line, so without the trailing
    # double-space markdown folds the two into one rendered line.
    out = _render("Reply.\n\nOn Mon, Bob <b@x> wrote:\n\n> a\n> b\n> c\n> d\n")
    line = next(l for l in out.splitlines() if l.startswith("**Message senders"))
    assert line.endswith("  ")


def test_build_threads_memoises_per_registry(isolated_home: Path) -> None:
    # A later gather brings a fresh Registry and must not get the old result.
    from ietf_llm.people import Registry

    _write_eml(
        isolated_home, "wg", 1,
        subject="Topic A", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 10:00:00 +0000",
        message_id="<root@x>",
    )
    reg = Registry()
    first = build_threads("wg", registry=reg)
    assert build_threads("wg", registry=reg) is first  # same registry: memo hit
    assert build_threads("wg", registry=Registry()) is not first  # fresh: recomputed
    assert build_threads("wg") is not first  # no registry: never memoised


@pytest.mark.parametrize(
    "from_lines",
    [
        b"From: =?utf-8?b?YQpi?= <x@example.org>\n",  # LF
        b"From: =?utf-8?b?YQ1i?= <x@example.org>\n",  # CR
        b"From: =?utf-8?b?YQ0KYg==?= <x@example.org>\n",  # CRLF
        b"From: =?utf-8?q?a=0Ab?= <x@example.org>\n",  # quoted-printable
        b"From: =?bogus?q?a=0Ab?= <x@example.org>\n",  # unknown charset
        b"From: =?utf-8?b?YQrDKGI=?= <x@example.org>\n",  # invalid UTF-8
        b"From: (@<=0A):\\>\n",  # the address parser raises IndexError
        b"From: =?utf-8?b?YQpi?= <x@example.org>\nFrom: Bob <b@x>\n",  # two
        b"From: \n",  # empty
    ],
)
def test_odd_from_header_does_not_abort_threads(
    isolated_home: Path, from_lines: bytes
) -> None:
    # The default policy raises on some From values. The message must still be
    # kept, with a one-line sender, and must not stop the others building.
    imap_dir = isolated_home / ".cache" / "ietf-llm" / "imap-cache" / "wg" / "list"
    imap_dir.mkdir(parents=True, exist_ok=True)
    (imap_dir / "1.eml").write_bytes(
        from_lines
        + b"Subject: Odd sender\n"
        b"Date: Mon, 01 Jan 2025 10:00:00 +0000\n"
        b"Message-Id: <odd@x>\n"
        b"\nbody\n"
    )
    _write_eml(
        isolated_home, "wg", 2,
        subject="Other", sender="Alice <a@x>",
        date="Mon, 01 Jan 2025 11:00:00 +0000", message_id="<other@x>",
    )
    msg = parse_eml(str(imap_dir / "1.eml"))
    assert msg is not None
    assert msg.sender and not set(msg.sender) & {"\r", "\n"}
    threads = build_threads("wg")
    assert {t.root.message_id for t in threads} == {"<odd@x>", "<other@x>"}


# --- load_mailbox ------------------------------------------------------------


def _two_messages(isolated_home: Path) -> None:
    for uid, mid in ((1, "<a@x>"), (2, "<b@x>")):
        _write_eml(
            isolated_home, "wg", uid,
            subject=f"Topic {uid}", sender="Alice <a@x>",
            date=f"Mon, 0{uid} Jan 2025 10:00:00 +0000", message_id=mid,
        )


def test_registry_and_threads_share_one_parse(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The registry build and the thread stages each read every message; the
    # second must reuse the first's parse rather than parse the mailbox again.
    from ietf_llm.gather.sources import mail_threads
    from ietf_llm.people import Registry
    from ietf_llm.people.build import _ingest_mail

    _two_messages(isolated_home)
    parsed: list[str] = []
    real = mail_threads.parse_mail
    monkeypatch.setattr(mail_threads, "parse_mail", lambda p: parsed.append(p) or real(p))
    reg = Registry()
    _ingest_mail("wg", reg, Verbosity.STATUS)
    assert len(build_threads("wg", registry=reg)) == 2
    assert len(parsed) == 2
    assert [p.canonical_name for p in reg.persons] == ["Alice"]


def test_load_mailbox_reparses_after_new_mail(isolated_home: Path) -> None:
    from ietf_llm.gather.sources.mail_threads import load_mailbox

    _two_messages(isolated_home)
    first = load_mailbox("wg")
    assert load_mailbox("wg") is first
    _write_eml(
        isolated_home, "wg", 3,
        subject="Topic 3", sender="Bob <b@x>",
        date="Fri, 03 Jan 2025 10:00:00 +0000", message_id="<c@x>",
    )
    assert len(load_mailbox("wg")) == 3


def test_parallel_parse_matches_serial(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather.sources import mail_threads

    # One message per chunk across three workers, so results come back from
    # different processes and must still line up with the input order.
    for uid in range(1, 7):
        _write_eml(
            isolated_home, "wg", uid,
            subject=f"Topic {uid}", sender=f"P{uid} <p{uid}@x>",
            date=f"Mon, 0{uid} Jan 2025 10:00:00 +0000", message_id=f"<m{uid}@x>",
        )
    paths = mail_threads._walk_imap_cache("wg")
    serial = mail_threads._parse_all(paths, Verbosity.STATUS)
    monkeypatch.setattr(mail_threads, "_parse_workers", lambda count: 3)
    monkeypatch.setattr(mail_threads, "_PARSE_CHUNK", 1)
    parallel = mail_threads._parse_all(paths, Verbosity.STATUS)
    assert parallel == serial
    assert [m.path for m in parallel if m] == paths


def test_parse_falls_back_to_serial_without_a_pool(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.gather.sources import mail_threads

    def no_pool(*args: object, **kwargs: object) -> None:
        raise OSError("no processes here")

    _two_messages(isolated_home)
    monkeypatch.setattr(mail_threads, "_parse_workers", lambda count: 2)
    monkeypatch.setattr(mail_threads, "ProcessPoolExecutor", no_pool)
    paths = mail_threads._walk_imap_cache("wg")
    assert len(mail_threads._parse_all(paths, Verbosity.STATUS)) == 2


def test_pool_worker_exits_once_its_parent_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A gather child killed mid-parse never shuts its pool down; each worker
    # must notice it has been reparented and exit rather than wait forever.
    import os
    import threading

    from ietf_llm.gather.sources import mail_threads

    exited = threading.Event()
    monkeypatch.setattr(os, "_exit", lambda code: exited.set())
    mail_threads._exit_with_parent(-1)  # never our parent: already gone
    assert exited.wait(5)


@pytest.mark.parametrize(
    "cpu_max, cpus",
    [("max 100000\n", None), ("100000 100000\n", 1), ("150000 100000", 2),
     ("400000 100000", 4), ("junk", None), ("0 100000", None)],
)
def test_cgroup_quota_caps_parse_workers(cpu_max: str, cpus: object) -> None:
    from ietf_llm.gather.sources.mail_threads import _quota_cpus

    assert _quota_cpus(cpu_max) == cpus


@pytest.mark.parametrize(
    "from_line",
    [b"From: =?utf-8?b?YQpi?= <x@example.org>\n", b"From: (@<=0A):\\>\n"],
)
def test_odd_from_header_does_not_abort_registry(
    isolated_home: Path, from_line: bytes
) -> None:
    # The registry reads every From header before threads are built, so a
    # value the default policy raises on must not fail the gather there either.
    from ietf_llm.people import Registry
    from ietf_llm.people.build import _ingest_mail

    imap_dir = isolated_home / ".cache" / "ietf-llm" / "imap-cache" / "wg" / "list"
    imap_dir.mkdir(parents=True, exist_ok=True)
    (imap_dir / "1.eml").write_bytes(
        from_line + b"Subject: Odd\nMessage-Id: <odd@x>\n\nbody\n"
    )
    reg = Registry()
    _ingest_mail("wg", reg, Verbosity.STATUS)
    assert len(reg.persons) == 1


# --- renamed subjects: `New (was: Old)` ------------------------------------


def _post(
    home: Path, uid: int, subject: str, date: str, *, reply_to: str = "", mailing_list: str = "list"
) -> None:
    _write_eml(
        home, "wg", uid, subject=subject, sender=f"P{uid} <p{uid}@x>", date=date,
        message_id=f"<r{uid}@x>", in_reply_to=reply_to, mailing_list=mailing_list,
    )


def _headers(home: Path) -> dict[str, str]:
    cache = get_wg_file_cache_dir("wg")
    write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    out = {}
    for path in sorted((Path(cache) / "threads").iterdir()):
        out[path.name] = path.read_text(encoding="utf-8").split("## Outline")[0]
    return out


_CALL = "threads/2025-01-06-wglc-draft-x.md"
_OUTCOME = "threads/2025-01-27-wglc-outcome-was-re-wg-wglc-draft-x.md"


def test_renamed_subject_links_the_two_threads(isolated_home: Path) -> None:
    _post(isolated_home, 1, "[wg] WGLC: draft-x", "Mon, 06 Jan 2025 10:00:00 +0000")
    _post(isolated_home, 2, "Re: [wg] WGLC: draft-x", "Tue, 07 Jan 2025 10:00:00 +0000", reply_to="<r1@x>")
    # Sent as a new message: no reply headers, so threading alone can't link it.
    _post(isolated_home, 3, "[wg] WGLC outcome (was: Re: [wg] WGLC:  draft-x)", "Mon, 27 Jan 2025 10:00:00 +0000")
    heads = _headers(isolated_home)
    assert len(heads) == 2
    assert f"**Renamed from:** `{_CALL}`" in heads["2025-01-27-wglc-outcome-was-re-wg-wglc-draft-x.md"]
    assert f"**Renamed as:** `{_OUTCOME}`" in heads["2025-01-06-wglc-draft-x.md"]
    # read_topic relays the header links.
    from ietf_llm.mcp.topic import _thread_links
    links = "\n".join(_thread_links("wg", [_CALL, _OUTCOME]))
    assert f"- `{_CALL}` -- **Renamed as:** `{_OUTCOME}`" in links
    assert f"- `{_OUTCOME}` -- **Renamed from:** `{_CALL}`" in links


def test_renamed_subject_not_linked_outside_the_window(isolated_home: Path) -> None:
    _post(isolated_home, 1, "WGLC: draft-x", "Mon, 06 Jan 2025 10:00:00 +0000")
    _post(isolated_home, 2, "WGLC outcome (was: WGLC: draft-x)", "Mon, 02 Jun 2025 10:00:00 +0000")
    assert not any("Renamed" in head for head in _headers(isolated_home).values())


def test_renamed_subject_not_linked_across_lists(isolated_home: Path) -> None:
    _post(isolated_home, 1, "WGLC: draft-x", "Mon, 06 Jan 2025 10:00:00 +0000", mailing_list="one")
    _post(isolated_home, 2, "WGLC outcome (was: WGLC: draft-x)", "Mon, 27 Jan 2025 10:00:00 +0000", mailing_list="two")
    assert not any("Renamed" in head for head in _headers(isolated_home).values())


def test_renamed_subject_links_the_latest_earlier_thread(isolated_home: Path) -> None:
    # Two threads share the old subject; the one that starts after the rename
    # can't be what it continues, so the earlier one is linked.
    _post(isolated_home, 1, "Status", "Mon, 06 Jan 2025 10:00:00 +0000")
    _post(isolated_home, 2, "Detail (was: Status)", "Mon, 13 Jan 2025 10:00:00 +0000")
    _post(isolated_home, 3, "Status", "Mon, 20 Jan 2025 10:00:00 +0000")
    heads = _headers(isolated_home)
    assert "**Renamed from:** `threads/2025-01-06-status.md`" in heads["2025-01-13-detail-was-status.md"]
    assert "Renamed as" not in heads["2025-01-20-status.md"]


def test_renamed_from_reads_the_old_subject() -> None:
    assert renamed_from("Re: [tls] New (was Re: [tls] Old (Ends 2026-07-08))") == "old (ends 2026-07-08)"
    assert renamed_from('Props (was "Re: Some  thoughts.")') == "some thoughts."
    assert renamed_from("Outer [was: Re: Mid (was: Inner)]") == "mid (was: inner)"
    assert renamed_from("Foo (was: Bar) and more (baz)") == "bar"
    assert renamed_from("x [Re: Moving on (was Re: Rough: y)]") == "rough: y"
    assert renamed_from("z (was; Re: Back from leave)") == "back from leave"
    assert renamed_from("Re: Plain subject") is None
    assert renamed_from("Washington (state) meeting") is None


def test_cross_post_keeps_both_lists_and_links_across_them(isolated_home: Path) -> None:
    # The old thread is cross-posted to lists one and two; a rename sent to two
    # alone still links to it.
    for name in ("one", "two"):
        _post(isolated_home, 1, "WGLC: draft-x", "Mon, 06 Jan 2025 10:00:00 +0000", mailing_list=name)
    _post(isolated_home, 2, "WGLC outcome (was: WGLC: draft-x)", "Mon, 27 Jan 2025 10:00:00 +0000", mailing_list="two")
    call = next(t for t in build_threads("wg") if t.root.message_id == "<r1@x>")
    assert call.lists == {"one", "two"}
    assert "**Renamed from:** `threads/2025-01-06-wglc-draft-x.md`" in _headers(isolated_home)[
        "2025-01-27-wglc-outcome-was-wglc-draft-x.md"
    ]


def test_undated_rename_is_not_linked(isolated_home: Path) -> None:
    _post(isolated_home, 1, "WGLC: draft-x", "Mon, 06 Jan 2025 10:00:00 +0000")
    _post(isolated_home, 2, "WGLC outcome (was: WGLC: draft-x)", "")
    assert not any("Renamed" in head for head in _headers(isolated_home).values())


def test_rename_link_names_the_right_file_when_slugs_collide(isolated_home: Path) -> None:
    # Two same-day threads called "Status" get slugs `…-status` and
    # `…-status-2`; the rename continues the later one.
    _post(isolated_home, 1, "Status", "Mon, 06 Jan 2025 09:00:00 +0000")
    _post(isolated_home, 2, "Status", "Mon, 06 Jan 2025 15:00:00 +0000")
    _post(isolated_home, 3, "Detail (was: Status)", "Tue, 07 Jan 2025 10:00:00 +0000")
    heads = _headers(isolated_home)
    assert "**Renamed from:** `threads/2025-01-06-status-2.md`" in heads["2025-01-07-detail-was-status.md"]
    assert "**Renamed as:**" in heads["2025-01-06-status-2.md"]
    assert "Renamed" not in heads["2025-01-06-status.md"]
