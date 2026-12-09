"""diff_draft: what changed between two revisions of a draft.

Fixtures are laid out the way xml2rfc paginates text output -- a running
footer, a form feed and a running header at every page break, paragraphs split
across pages -- because pagination is where a diff of draft text goes wrong:
an edit early in the document moves every later page break, and a diff that
sees the furniture reports the whole document as changed.
"""

from __future__ import annotations

import re
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import requests

from ietf_llm import live_lookup
from ietf_llm.live_lookup import draft_text
from ietf_llm.mcp.draft_diff import _paragraphs, _parse, render_diff, tool_diff_draft

from conftest import write_cache_file

BASE = "draft-ietf-xtest-foo"

INTRO = (
    "This document describes a protocol for exchanging widgets between a "
    "client and a server, where each widget carries a name, a size and a "
    "colour, and where the server keeps a record of every widget it has seen "
    "so that it can refuse a duplicate without asking the client again."
)
CLIENT = (
    "A client MUST send the widget name in the first message, followed by "
    "the size and the colour, and a client that has no colour to send leaves "
    "that field empty rather than inventing one, because the server treats "
    "an invented colour as a different widget."
)
SERVER = (
    "A server receiving a widget it has already recorded answers with the "
    "record it holds, and otherwise stores the widget and answers with the "
    "new record, so that a client can always tell which of the two happened "
    "from the answer alone without a second round trip."
)
SECURITY = (
    "Widgets carry no secrets, but a server that records every widget can be "
    "made to store an unbounded number of them, so a server limits how many "
    "it keeps for each client and forgets the oldest first."
)

LISTED = [
    "name: the widget's name, which is unique within the server that holds it "
    "and is compared octet by octet, without any case folding or other kind "
    "of normalisation",
    "size: the widget's size in octets, as a decimal integer with no leading "
    "zeros, which a server that cannot store a widget that large refuses",
]
CODE = [
    "widget = name size colour",
    "name   = 1*64( ALPHA / DIGIT )",
    "size   = 1*DIGIT",
    "colour = *ALPHA",
]

#: A paragraph: prose (a string), a hanging-indent list item (`("*", text)`),
#: or laid-out lines (a list) such as code.
Item = Any
Section = Tuple[str, List[Item]]


def _layout(rev: str, sections: List[Section], page: int, day: int) -> str:
    """A draft's text as xml2rfc lays it out, `page` lines to a page."""
    body = [
        f"XTEST                                                       A. Author",
        f"Internet-Draft                                           Example Corp",
        f"Intended status: Standards Track                      {day} March 2026",
        f"Expires: {day} September 2026",
        "",
        "",
        "                            The Widget Protocol",
        f"                         {BASE}-{rev}",
        "",
        "Abstract",
        "",
        "   This document defines widgets.",
        "",
        f"   This Internet-Draft will expire on {day} September 2026.",
        "",
    ]
    for heading, paras in sections:
        body += [heading, ""]
        for para in paras:
            if isinstance(para, list):
                body += [f"      {line}" for line in para]
            elif isinstance(para, tuple):
                body += textwrap.wrap(
                    para[1], 69, initial_indent="   *  ", subsequent_indent="      "
                )
            else:
                body += textwrap.wrap(para, 69, initial_indent="   ", subsequent_indent="   ")
            body.append("")
    out: List[str] = []
    number = 1
    for start in range(0, len(body), page):
        chunk = body[start : start + page]
        out += chunk + [""] * (page - len(chunk) + 2)
        out.append(f"Author                  Expires {day} September 2026          [Page {number}]")
        if start + page < len(body):
            out.append("\f")
            out.append("Internet-Draft            The Widget Protocol                March 2026")
            out += ["", ""]
        number += 1
    return "\n".join(out) + "\n"


SECTIONS: List[Section] = [
    ("1.  Introduction", [INTRO]),
    ("2.  Protocol", []),
    ("2.1.  Client", [CLIENT]),
    ("2.2.  Server", [SERVER]),
    ("2.3.  Syntax", [
        "A widget has the following fields, sent in this order and separated "
        "from one another by a single space character:",
        ("*", LISTED[0]),
        ("*", LISTED[1]),
        "Its syntax is as follows:",
        CODE,
    ]),
    ("3.  Security Considerations", [SECURITY]),
]


def _diff(old: str, new: str, section: Optional[str] = None) -> str:
    return render_diff(BASE, _parse(old, BASE, "01"), _parse(new, BASE, "02"), section)


def _with(sections: List[Section], label: str, paras: List[str]) -> List[Section]:
    return [(h, paras if h.startswith(label) else p) for h, p in sections]


@pytest.mark.parametrize("page", range(8, 30))
def test_pagination_and_dates_alone_are_no_change(page: int) -> None:
    """The same text paginated differently, with a different date and expiry
    -- what every revision differs by -- has nothing to report."""
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", SECTIONS, page, 9))
    assert "No changes to the text" in out, out


def test_a_changed_word_is_a_word_diff_under_its_section() -> None:
    edited = _with(SECTIONS, "2.1.", [CLIENT.replace("MUST send", "SHOULD send")])
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", edited, 15, 9))
    assert "1 modified, 0 added, 0 removed" in out, out
    assert "## §2.1 Client" in out, out
    assert "[-MUST-] {+SHOULD+}" in out, out
    # Only the edit: the rest of the document is not repeated.
    assert SERVER[:40] not in out, out


def test_a_new_section_is_named_and_section_narrows() -> None:
    added = [*SECTIONS[:4], ("2.3.  Proxy", ["A proxy forwards widgets unchanged."]),
             SECTIONS[4]]
    edited = _with(added, "1.", [INTRO.replace("widgets", "gadgets", 1)])
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", edited, 20, 1))
    assert "**New in -02:** §2.3 Proxy" in out, out
    assert "+ A proxy forwards widgets unchanged." in out, out
    assert "Sections with changes:** §1, §2.3" in out, out

    narrowed = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", edited, 20, 1), "2")
    assert "section 2" in narrowed.splitlines()[0], narrowed
    assert "gadgets" not in narrowed, narrowed
    assert "A proxy forwards" in narrowed, narrowed


def test_an_unchanged_section_says_so() -> None:
    edited = _with(SECTIONS, "1.", [INTRO.replace("widgets", "gadgets", 1)])
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", edited, 20, 1), "3")
    assert "No changes to section 3" in out, out


def test_an_unknown_section_is_refused() -> None:
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", SECTIONS, 20, 1), "9")
    assert "has a section 9" in out, out
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", SECTIONS, 20, 1), "??")
    assert "not a section label" in out, out


def test_a_moved_paragraph_is_counted_not_shown() -> None:
    moved = _with(_with(SECTIONS, "2.1.", [CLIENT, SECURITY]), "3.", [])
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", moved, 20, 1))
    assert "1 paragraph(s) moved unchanged, and no other changes" in out, out
    edited = _with(moved, "1.", [INTRO.replace("widgets", "gadgets", 1)])
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", edited, 20, 1))
    assert "1 moved unchanged (not shown)" in out, out
    assert SECURITY[:40] not in out, out


def test_code_is_a_line_diff() -> None:
    code = [line.replace("64", "128") for line in CODE]
    edited = [(h, [*p[:-1], code] if h.startswith("2.3.") else p) for h, p in SECTIONS]
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", edited, 20, 1))
    assert "-name   = 1*64( ALPHA / DIGIT )" in out, out
    assert "+name   = 1*128( ALPHA / DIGIT )" in out, out


def test_a_column_0_figure_line_is_not_a_heading() -> None:
    """Figures put short capitalised lines at column 0; taken as a heading,
    one would carry the changes after it out of their section."""
    figure = ["SETTINGS", "", "   ENABLE_WIDGETS = 1"]

    def doc(server: str) -> List[Section]:
        return _with(SECTIONS, "2.2.", [SERVER, "For example:", figure, server])

    def lay(sections: List[Section]) -> str:
        # The figure's first line at column 0, as some drafts have it.
        return _layout("01", sections, 40, 1).replace("      SETTINGS", "SETTINGS")

    out = _diff(lay(doc(SECURITY)), lay(doc(SECURITY.replace("oldest", "newest"))), "2.2")
    assert "1 modified" in out, out
    assert "## §2.2 Server" in out and "## SETTINGS" not in out, out


def test_a_modification_counts_where_it_now_is() -> None:
    """A new §2 renumbers the rest; `section` follows the new numbering."""
    renumbered = [
        (h, p) for h, p in [("1.  Introduction", [INTRO]), ("2.  Overview", ["New text."])]
    ] + [
        (f"{int(h[0]) + 1}{h[1:]}", p)
        for h, p in _with(SECTIONS[1:], "3.", [SECURITY.replace("oldest", "newest")])
    ]
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", renumbered, 20, 1), "3")
    assert "newest" not in out, out
    out = _diff(_layout("01", SECTIONS, 20, 1), _layout("02", renumbered, 20, 1), "4")
    assert "[-oldest-] {+newest+}" in out, out


def test_a_long_diff_is_cut_between_changes() -> None:
    many = [f"Paragraph {n} of a long rewrite, {CLIENT}" for n in range(400)]
    out = _diff(
        _layout("01", SECTIONS, 20, 1),
        _layout("02", _with(SECTIONS, "1.", [INTRO, *many, ["x", "y"] * 3]), 20, 1),
    )
    assert out.startswith("**PARTIAL RESULT"), out[:200]
    assert out.rstrip().endswith("**"), out[-200:]
    assert out.count("```") % 2 == 0
    assert len(out) <= 40_000


@pytest.mark.parametrize("page", range(8, 30))
def test_a_heading_at_the_top_of_a_page_is_kept(page: int) -> None:
    """A heading ending in a year looks like a running header; one that
    follows the real header is a heading."""
    sections = [*SECTIONS, ("4.  Changes since RFC 7235", ["Rewritten."])]
    rev = _parse(_layout("01", sections, page, 1), BASE, "01")
    assert ("4", "Changes since RFC 7235") in [(n, t) for n, t, _l in rev.headings]


def test_respacing_alone_is_no_change() -> None:
    """Prose that wraps after a semicolon is still prose, and laid-out text is
    compared on its words, so a run of spaces is layout, not an edit."""
    listy = "Each widget is one of: " + "; ".join(f"a kind{n} widget" for n in range(20))
    address = ["Example Corp", "1 Main Street", "Springfield, CA  95110"]

    def doc(spaced: str, prose: str = listy) -> List[Section]:
        return _with(SECTIONS, "3.", [SECURITY, prose, [*address[:2], spaced]])

    out = _diff(
        _layout("01", doc(address[2]), 20, 1),
        _layout("02", doc("Springfield, CA 95110"), 20, 1),
    )
    assert "No changes to the text" in out, out
    out = _diff(
        _layout("01", doc(address[2]), 20, 1),
        _layout("02", doc(address[2], listy.replace("kind7", "sort7")), 20, 1),
    )
    assert "[-kind7-] {+sort7+}" in out and "```" not in out, out


def test_changes_under_an_unnumbered_section_are_filed_there() -> None:
    refs = ("Normative References", ["[RFC9110] Fielding, R., HTTP Semantics, 2022."])
    edited = ("Normative References", ["[RFC9110] Fielding, R., HTTP Semantics, June 2022."])
    out = _diff(_layout("01", [*SECTIONS, refs], 20, 1), _layout("02", [*SECTIONS, edited], 20, 1))
    assert "## Normative References" in out, out


def test_an_oversized_change_is_shortened_not_the_end() -> None:
    """A change bigger than the budget is cut, and the changes after it are
    still shown."""
    big = [f"line {n} of a very large figure that the new revision adds" for n in range(900)]
    new = _with(
        _with(_with(SECTIONS, "2.2.", [SERVER, big]), "3.", [SECURITY.replace("oldest", "newest")]),
        "1.", [INTRO.replace("widgets", "gadgets", 1)],
    )
    out = render_diff(
        BASE, _parse(_layout("01", SECTIONS, 2000, 1), BASE, "01"),
        _parse(_layout("02", new, 2000, 1), BASE, "02"), reserve=500,
    )
    assert "3 of 3 changes, 1 of them shortened" in out, out[:400]
    assert "{+newest+}" in out and "{+gadgets+}" in out
    assert out.count("```") % 2 == 0
    assert len(out) <= 40_000 - 500


def test_a_bar_line_separates_an_aside_s_paragraphs() -> None:
    paras = _paragraphs(["   | One thought.", "   |", "   | Another thought."], {})
    assert [p.text for p in paras] == ["One thought.", "Another thought."]


# --- The tool: which revisions, and where their text comes from ------------

OLD = _layout("01", SECTIONS, 20, 1)
NEW = _layout("02", _with(SECTIONS, "2.1.", [CLIENT.replace("MUST", "SHOULD", 1)]), 20, 9)


@pytest.fixture(autouse=True)
def _clean_caches(isolated_home: Path):
    live_lookup._reset_cache()
    draft_text._reset_texts()
    yield
    live_lookup._reset_cache()
    draft_text._reset_texts()


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """The archive as a dict of URL to text; records every fetch."""
    state: Dict[str, Any] = {"texts": {}, "fetched": [], "down": False}

    def fetch(url: str) -> Optional[str]:
        state["fetched"].append(url)
        if state["down"]:
            raise requests.ConnectionError("simulated outage")
        return state["texts"].get(url)

    monkeypatch.setattr(draft_text, "_fetch_text", fetch)
    return state


def _datatracker(monkeypatch: pytest.MonkeyPatch, rev: Optional[str]) -> None:
    def fetch(url: str, timeout: Any = None) -> Optional[Dict[str, Any]]:
        if rev is None:
            raise requests.ConnectionError("simulated outage")
        if f"/doc/document/{BASE}/" in url:
            return {"name": BASE, "rev": rev, "states": [], "expires": "2026-09-09"}
        return None

    monkeypatch.setattr(live_lookup.cache, "_fetch_json", fetch)


def test_cached_revisions_are_read_without_the_archive(
    isolated_home: Path, archive: Dict[str, Any]
) -> None:
    write_cache_file(isolated_home, "xtest", f"drafts/{BASE}-01.txt", OLD)
    write_cache_file(isolated_home, "xtest", f"drafts/{BASE}-02.txt", NEW)
    out = tool_diff_draft(BASE, "1", "02")
    assert f"# {BASE}: -01 → -02" in out, out
    assert "[-MUST-] {+SHOULD+}" in out, out
    assert archive["fetched"] == []


def test_an_uncached_revision_is_fetched_once(
    isolated_home: Path, archive: Dict[str, Any]
) -> None:
    write_cache_file(isolated_home, "xtest", f"drafts/{BASE}-02.txt", NEW)
    archive["texts"][draft_text.archive_url(BASE, "01")] = OLD
    for _ in range(2):
        assert "[-MUST-] {+SHOULD+}" in tool_diff_draft(BASE, to_rev="2")
    assert archive["fetched"] == [f"https://www.ietf.org/archive/id/{BASE}-01.txt"]


def test_to_rev_defaults_to_the_current_revision(
    isolated_home: Path, archive: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _datatracker(monkeypatch, "02")
    archive["texts"][draft_text.archive_url(BASE, "01")] = OLD
    archive["texts"][draft_text.archive_url(BASE, "02")] = NEW
    out = tool_diff_draft(BASE)
    assert f"# {BASE}: -01 → -02" in out, out
    assert "-02 is the current revision" in out, out


def test_a_version_suffix_sets_to_rev(archive: Dict[str, Any]) -> None:
    archive["texts"][draft_text.archive_url(BASE, "01")] = OLD
    archive["texts"][draft_text.archive_url(BASE, "02")] = NEW
    out = tool_diff_draft(f"{BASE}-02")
    assert f"# {BASE}: -01 → -02" in out, out
    assert "current revision" not in out, out


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ((f"{BASE}-00",), "is the first revision"),
        ((BASE, "3", "2"), "must be earlier than"),
        ((BASE, "x", "2"), "is not a revision number"),
        (("rfc9110",), "is not a draft name"),
        (("",), "Provide a draft name"),
    ],
)
def test_revisions_that_cannot_be_diffed(args: Tuple[str, ...], expected: str) -> None:
    assert expected in tool_diff_draft(*args)


def test_a_revision_the_archive_lacks(archive: Dict[str, Any]) -> None:
    out = tool_diff_draft(BASE, "1", "2")
    assert f"The IETF archive has no `{BASE}-01`" in out, out


def test_an_empty_archive_body_is_not_a_missing_revision(archive: Dict[str, Any]) -> None:
    archive["texts"][draft_text.archive_url(BASE, "01")] = ""
    out = tool_diff_draft(BASE, "1", "2")
    assert "Could not fetch" in out and "has no" not in out, out


def test_an_archive_outage_is_not_a_missing_revision(archive: Dict[str, Any]) -> None:
    archive["down"] = True
    out = tool_diff_draft(BASE, "1", "2")
    assert "Could not fetch" in out, out
    assert re.search(r"tried at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z\)", out), out
    assert "has no" not in out, out


def test_a_datatracker_outage_suggests_to_rev(
    archive: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _datatracker(monkeypatch, None)
    out = tool_diff_draft(BASE)
    assert "Could not reach Datatracker" in out, out
    assert "`to_rev`" in out, out
