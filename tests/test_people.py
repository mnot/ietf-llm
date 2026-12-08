"""Tests for identity normalisation (ietf_llm.people).

Specifically covers the cases the contract promises:
- DMARC-rewritten From addresses ungrey-listed back to local@domain
- Datatracker/mailman relay addresses ignored in favour of display name
- Display-name suffix stripping (" via Datatracker", "(IETF)")
- Multi-email same display name → one Person with both emails
- GitHub login matching an email local-part → linked to the same Person,
  but only when exactly one Person matches
- Each digest output looks structurally right
"""

from __future__ import annotations

import itertools
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pytest

from ietf_llm.people import Registry
from ietf_llm.people.build import build_registry
from ietf_llm.people.digest import write_people_digest
from ietf_llm.people.registry import (
    _normalise_email,
    _normalise_name,
    parse_from_header,
)
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from conftest import write_eml, write_github_archive, make_issue


# --- low-level normalisers --------------------------------------------------


def test_normalise_email_passes_plain() -> None:
    assert _normalise_email("mnot@mnot.net") == "mnot@mnot.net"


def test_normalise_email_lowercases() -> None:
    assert _normalise_email("Mnot@MNOT.net") == "mnot@mnot.net"


def test_normalise_email_unmunges_dmarc() -> None:
    assert _normalise_email("mnot=40mnot.net@dmarc.ietf.org") == "mnot@mnot.net"


def test_normalise_email_strips_pure_relay() -> None:
    # The relay address tells us nothing about who actually sent the
    # message; callers should fall back to display-name identity.
    assert _normalise_email("noreply@ietf.org") is None
    assert _normalise_email("noreply@datatracker.ietf.org") is None


def test_normalise_name_strips_via_suffix() -> None:
    assert _normalise_name("Mark Nottingham via Datatracker") == "Mark Nottingham"


def test_normalise_name_strips_ietf_paren() -> None:
    assert _normalise_name("Mirja Kuehlewind (IETF)") == "Mirja Kuehlewind"


def test_parse_from_header_extracts_components() -> None:
    name, addr = parse_from_header(
        "Mark Nottingham via Datatracker <mnot=40mnot.net@dmarc.ietf.org>"
    )
    assert name == "Mark Nottingham"
    assert addr == "mnot@mnot.net"


# --- Registry merging ------------------------------------------------------


def test_dmarc_variant_merges_with_plain(isolated_home: Path) -> None:
    r = Registry()
    when = datetime(2025, 1, 1, tzinfo=timezone.utc)
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", when)
    r.add_email_message(
        "Mark Nottingham via Datatracker <mnot=40mnot.net@dmarc.ietf.org>", when
    )
    assert len(r.persons) == 1
    person = r.persons[0]
    assert person.canonical_name == "Mark Nottingham"
    # Both forms normalise to the same email; we capture the raw From
    # values in `raw_from_headers` for traceability.
    assert "mnot@mnot.net" in person.emails
    assert person.message_count == 2


def test_two_emails_same_name_merge(isolated_home: Path) -> None:
    r = Registry()
    when = datetime(2025, 6, 1, tzinfo=timezone.utc)
    r.add_email_message("James Rosewell <james@rosewell.me>", when)
    r.add_email_message("James Rosewell <james@51degrees.com>", when)
    assert len(r.persons) == 1
    person = r.persons[0]
    assert person.canonical_name == "James Rosewell"
    assert person.emails == {"james@rosewell.me", "james@51degrees.com"}


def test_relay_address_keyed_by_display_name(isolated_home: Path) -> None:
    # When the From address is a pure relay, identity has to come from
    # the display name. A subsequent real-email message with the same
    # name should merge.
    r = Registry()
    r.add_email_message(
        "Mark Nottingham via Datatracker <noreply@ietf.org>", None
    )
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    assert len(r.persons) == 1
    assert r.persons[0].emails == {"mnot@mnot.net"}


def test_distinct_names_stay_separate(isolated_home: Path) -> None:
    r = Registry()
    r.add_email_message("Alice Foo <alice@x>", None)
    r.add_email_message("Bob Bar <bob@x>", None)
    assert len(r.persons) == 2


def test_github_login_links_via_email_local_part(isolated_home: Path) -> None:
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_github_author("mnot")
    assert len(r.persons) == 1
    person = r.persons[0]
    assert person.canonical_name == "Mark Nottingham"
    assert person.github_logins == {"mnot"}


def test_github_login_with_ambiguous_local_part_stays_unlinked(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_email_message("Jim Smith <jim@a.example>", None)
    r.add_email_message("Jimmy Jones <jim@b.example>", None)
    person = r.add_github_author("jim")
    assert person is not None
    assert person.canonical_name == "jim"
    assert person.github_logins == {"jim"}
    assert len(r.persons) == 3
    assert all(not p.github_logins for p in r.persons[:2])


def test_github_login_local_part_on_two_emails_of_one_person_links(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_email_message("Jim Smith <jim@a.example>", None)
    r.add_email_message("Jim Smith <jim@b.example>", None)
    assert len(r.persons) == 1
    r.add_github_author("jim")
    assert len(r.persons) == 1
    assert r.persons[0].github_logins == {"jim"}


def test_github_only_actor_stays_separate(isolated_home: Path) -> None:
    r = Registry()
    r.add_github_author("randomuser")
    assert len(r.persons) == 1
    assert r.persons[0].canonical_name == "randomuser"


# --- link_github_identity (external-resolution linking) --------------------


def test_link_github_identity_merges_by_email(isolated_home: Path) -> None:
    # The login doesn't match the email local-part, so the ingest-time
    # heuristic leaves them separate; an externally-resolved verified
    # email links them.
    r = Registry()
    r.add_email_message("Roberto Polli <robipolli@gmail.com>", None)
    r.add_github_author("ioggstream")
    assert len(r.persons) == 2
    outcome = r.link_github_identity(
        "ioggstream", "Roberto Polli", ["robipolli@gmail.com"]
    )
    assert outcome == "linked"
    assert len(r.persons) == 1
    person = r.persons[0]
    assert person.canonical_name == "Roberto Polli"
    assert person.github_logins == {"ioggstream"}
    assert person.emails == {"robipolli@gmail.com"}
    assert person.message_count == 1
    assert person.issue_count == 1
    assert r.canonical_for_github("ioggstream") == "Roberto Polli"


def test_link_github_identity_resolves_ambiguous_local_part(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_email_message("Jim Smith <jim@a.example>", None)
    r.add_email_message("Jimmy Jones <jim@b.example>", None)
    r.add_github_author("jim")
    outcome = r.link_github_identity("jim", "Jimmy Jones", ["jim@b.example"])
    assert outcome == "linked"
    assert len(r.persons) == 2
    by_name = {p.canonical_name: p for p in r.persons}
    assert by_name["Jimmy Jones"].github_logins == {"jim"}
    assert not by_name["Jim Smith"].github_logins


def test_link_github_identity_merges_by_name(isolated_home: Path) -> None:
    # No verified email available (GitHub-API path), but the resolved
    # display name matches a mailing-list Person exactly.
    r = Registry()
    r.add_email_message("Roy T. Fielding <fielding@gbiv.com>", None)
    r.add_github_author("royfielding")
    assert len(r.persons) == 2
    outcome = r.link_github_identity("royfielding", "Roy T. Fielding", [])
    assert outcome == "linked"
    assert len(r.persons) == 1
    assert r.persons[0].github_logins == {"royfielding"}
    assert r.persons[0].canonical_name == "Roy T. Fielding"


def test_link_github_identity_names_without_match(isolated_home: Path) -> None:
    # No mailing-list identity matches: upgrade the bare login to the real
    # name, but do NOT attach the resolved email — the actor never posted
    # to the list and must stay in the github-only bucket.
    r = Registry()
    r.add_github_author("kmadhavan-msft")
    outcome = r.link_github_identity(
        "kmadhavan-msft", "Kannan Madhavan", ["kmadhavan@microsoft.com"]
    )
    assert outcome == "named"
    assert len(r.persons) == 1
    person = r.persons[0]
    assert person.canonical_name == "Kannan Madhavan"
    assert person.github_logins == {"kmadhavan-msft"}
    assert person.emails == set()
    assert person.message_count == 0


def test_link_github_identity_unmatched_without_name(isolated_home: Path) -> None:
    r = Registry()
    r.add_github_author("ghost")
    outcome = r.link_github_identity("ghost", None, [])
    assert outcome == "unmatched"
    assert r.persons[0].canonical_name == "ghost"


def test_link_github_identity_unknown_login(isolated_home: Path) -> None:
    r = Registry()
    assert r.link_github_identity("nobody", "Someone", []) == "unmatched"
    assert r.persons == []


def test_link_github_identity_already_linked(isolated_home: Path) -> None:
    # The ingest-time local-part heuristic already linked them; a later
    # external pass must report "already" and change nothing.
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_github_author("mnot")
    assert len(r.persons) == 1
    outcome = r.link_github_identity(
        "mnot", "Mark Nottingham", ["mnot@mnot.net"]
    )
    assert outcome == "already"
    assert len(r.persons) == 1


def test_merge_preserves_counts_dates_and_affiliation(
    isolated_home: Path,
) -> None:
    early = datetime(2020, 1, 1, tzinfo=timezone.utc)
    late = datetime(2024, 6, 1, tzinfo=timezone.utc)
    r = Registry()
    r.add_email_message("Roberto Polli <robipolli@gmail.com>", early)
    r.add_github_author("ioggstream", late)
    r.add_github_company("ioggstream", "Par-Tec")  # affiliation on gh actor
    outcome = r.link_github_identity(
        "ioggstream", "Roberto Polli", ["robipolli@gmail.com"]
    )
    assert outcome == "linked"
    person = r.persons[0]
    # The github-only actor's affiliation, issue count, and date span all
    # fold into the surviving mailing-list Person.
    assert person.affiliations == {"github": "Par-Tec"}
    assert person.issue_count == 1
    assert person.message_count == 1
    assert person.first_seen == early
    assert person.last_seen == late


def test_link_by_name_skips_signal_less_stub(isolated_home: Path) -> None:
    # A name match must carry mail signal. A draft-author-only stub (no
    # email, no messages) with the same name must NOT swallow the github
    # actor — that would be a false merge onto someone who never posted.
    r = Registry()
    r.add_document_author("Foo Bar", None, document="draft-foo")
    r.add_github_author("foobar")
    assert len(r.persons) == 2
    outcome = r.link_github_identity("foobar", "Foo Bar", [])
    assert outcome == "named"  # upgraded, not linked
    assert len(r.persons) == 2


def test_canonical_for_email_resolves_all_forms(isolated_home: Path) -> None:
    r = Registry()
    when = datetime(2025, 1, 1, tzinfo=timezone.utc)
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", when)
    assert (
        r.canonical_for_email(
            "Mark Nottingham via Datatracker <mnot=40mnot.net@dmarc.ietf.org>"
        )
        == "Mark Nottingham"
    )


def test_canonical_for_github_resolves(isolated_home: Path) -> None:
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_github_author("mnot")
    assert r.canonical_for_github("mnot") == "Mark Nottingham"
    # Unknown logins pass through unchanged.
    assert r.canonical_for_github("unknown") == "unknown"


# --- build_registry end-to-end on a synthetic cache ------------------------


def test_build_registry_aggregates_mail_and_github(isolated_home: Path) -> None:
    write_eml(
        isolated_home, "wg", "list", 1,
        "Topic A", "Mark Nottingham <mnot@mnot.net>",
        "Mon, 01 Jan 2025 10:00:00 +0000",
    )
    write_eml(
        isolated_home, "wg", "list", 2,
        "Re: Topic A",
        "Mark Nottingham via Datatracker "
        "<mnot=40mnot.net@dmarc.ietf.org>",
        "Tue, 02 Jan 2025 10:00:00 +0000",
    )
    write_github_archive(
        isolated_home, "wg", "org/repo",
        [make_issue(1, "Hi", author="mnot")],
    )
    registry = build_registry("wg", verbose=Verbosity.QUIET)
    # Mark across mail (2) + 1 GitHub issue → one Person.
    assert len(registry.persons) == 1
    person = registry.persons[0]
    assert person.canonical_name == "Mark Nottingham"
    assert person.message_count == 2
    assert person.issue_count == 1
    assert person.emails == {"mnot@mnot.net"}
    assert person.github_logins == {"mnot"}


def test_build_registry_links_github_via_datatracker(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # End-to-end: a mailing-list participant and a GitHub issue author with
    # a non-matching login, linked only through the person's self-reported
    # `github_username` on Datatracker (joined by verified email).
    write_eml(
        isolated_home, "wg", "list", 1,
        "Topic", "Roberto Polli <robipolli@gmail.com>",
        "Mon, 01 Jan 2024 10:00:00 +0000",
    )
    write_github_archive(
        isolated_home, "wg", "org/repo",
        [make_issue(1, "Hi", author="ioggstream")],
    )

    from ietf_llm.gather.sources import datatracker_github as dtg

    def fake_get_json(
        path_or_url: str, timeout: float = 10.0,  # noqa: ARG001
    ) -> Optional[dict[str, Any]]:
        if "personextresource" in path_or_url:
            return {
                "objects": [
                    {"value": "ioggstream",
                     "person": "/api/v1/person/person/1/"},
                ],
                "meta": {"next": None},
            }
        if "/email/" in path_or_url:
            return {"objects": [{"address": "robipolli@gmail.com"}], "meta": {}}
        if "/person/person/1/" in path_or_url:
            return {"name": "Roberto Polli"}
        return None

    monkeypatch.setattr(dtg, "_get_json", fake_get_json)
    registry = build_registry("wg", verbose=Verbosity.QUIET)
    assert len(registry.persons) == 1
    person = registry.persons[0]
    assert person.canonical_name == "Roberto Polli"
    assert person.github_logins == {"ioggstream"}
    assert person.emails == {"robipolli@gmail.com"}
    assert person.message_count == 1
    assert person.issue_count == 1


def test_build_registry_reconciles_mail_via_datatracker_person(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two messages from one human under unrelated addresses and different
    # name spellings — the name-string merge can't link them, but
    # Datatracker maps both addresses to the same person id.
    write_eml(
        isolated_home, "wg", "list", 1,
        "Topic", "M. Nottingham <mnot@fastly.com>",
        "Mon, 01 Jan 2024 10:00:00 +0000",
    )
    write_eml(
        isolated_home, "wg", "list", 2,
        "Re: Topic", "Mark Nottingham <mnot@mnot.net>",
        "Tue, 02 Jan 2024 10:00:00 +0000",
    )

    from ietf_llm.gather.sources import datatracker_people as dtp
    from urllib.parse import unquote

    def fake_get_json(
        path_or_url: str, timeout: float = 10.0,  # noqa: ARG001
    ) -> Optional[dict[str, Any]]:
        joined = path_or_url.split("address__in=", 1)[1].split("&", 1)[0]
        objects = [
            {"address": unquote(raw).lower(), "person": "/api/v1/person/person/1/"}
            for raw in joined.split(",")
        ]
        return {"objects": objects, "meta": {}}

    monkeypatch.setattr(dtp, "_get_json", fake_get_json)
    registry = build_registry("wg", verbose=Verbosity.QUIET)
    assert len(registry.persons) == 1
    person = registry.persons[0]
    assert person.emails == {"mnot@fastly.com", "mnot@mnot.net"}
    assert person.message_count == 2
    # Survivor keeps a real (non-email-ish) name; both messages count, so the
    # tie breaks on canonical name -> "M. Nottingham" sorts before "Mark ...".
    assert person.canonical_name == "M. Nottingham"


# --- write_people_digest layout --------------------------------------------


def test_people_digest_buckets_actors_correctly(isolated_home: Path) -> None:
    write_eml(
        isolated_home, "wg", "list", 1,
        "Topic", "Mark Nottingham <mnot@mnot.net>",
        "Mon, 01 Jan 2025 10:00:00 +0000",
    )
    write_eml(
        isolated_home, "wg", "list", 2,
        "Topic2", "Alice <alice@x>",
        "Mon, 01 Jan 2025 11:00:00 +0000",
    )
    write_github_archive(
        isolated_home, "wg", "org/repo",
        [
            make_issue(1, "Linked one", author="mnot"),
            make_issue(2, "Github only", author="ghOnly"),
        ],
    )
    registry = build_registry("wg", verbose=Verbosity.QUIET)
    path = write_people_digest(
        "wg", get_wg_file_cache_dir("wg"), registry, verbose=Verbosity.QUIET,
    )
    assert path is not None
    text = Path(path).read_text()
    # Mark appears in the "linked" section.
    assert "Active on both mailing list and GitHub" in text
    assert "Mark Nottingham" in text
    assert "mnot@mnot.net" in text
    # Alice is mail-only.
    assert "Mailing list only" in text
    assert "alice@x" in text
    # ghOnly is github-only.
    assert "GitHub only" in text
    assert "ghOnly" in text


def test_people_digest_returns_none_for_empty(isolated_home: Path) -> None:
    registry = Registry()
    assert (
        write_people_digest(
            "wg",
            get_wg_file_cache_dir("wg"),
            registry,
            verbose=Verbosity.QUIET,
        )
        is None
    )


# --- Datatracker roles ----------------------------------------------------


def test_add_datatracker_role_merges_with_existing_email(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_datatracker_role("Mark Nottingham", "mnot@mnot.net", "Chair")
    assert len(r.persons) == 1
    assert r.persons[0].roles == {"Chair"}


def test_add_datatracker_role_creates_new_when_unknown(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_datatracker_role("Mike Bishop", "mbishop@example.com", "Area Director")
    assert len(r.persons) == 1
    assert r.persons[0].canonical_name == "Mike Bishop"
    assert r.persons[0].roles == {"Area Director"}
    # And future mail from them gets merged.
    r.add_email_message("Mike Bishop <mbishop@example.com>", None)
    assert len(r.persons) == 1


def test_leadership_orders_chairs_before_ads(isolated_home: Path) -> None:
    r = Registry()
    r.add_datatracker_role("Mike Bishop", "mbishop@x", "Area Director")
    r.add_datatracker_role("Mark Nottingham", "mnot@x", "Chair")
    r.add_datatracker_role("Suresh Krishnan", "suresh@x", "Chair")
    leaders = r.leadership()
    assert [p.canonical_name for p in leaders] == [
        "Mark Nottingham",
        "Suresh Krishnan",
        "Mike Bishop",
    ]


def test_leadership_ranks_multi_role_person_by_highest(isolated_home: Path) -> None:
    # A Chair who is also an Area Director must rank with the chairs (their
    # most senior role), not be demoted by the alphabetically-first role
    # "Area Director".
    r = Registry()
    r.add_datatracker_role("Plain Chair", "pc@x", "Chair")
    r.add_datatracker_role("Dual Hat", "dh@x", "Area Director")
    r.add_datatracker_role("Dual Hat", "dh@x", "Chair")
    r.add_datatracker_role("Pure AD", "ad@x", "Area Director")
    leaders = [p.canonical_name for p in r.leadership()]
    assert leaders == ["Dual Hat", "Plain Chair", "Pure AD"]


def test_people_digest_includes_leadership_section(isolated_home: Path) -> None:
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_datatracker_role("Mark Nottingham", "mnot@mnot.net", "Chair")
    r.add_datatracker_role("Mike Bishop", "mbishop@x", "Area Director")
    path = write_people_digest(
        "wg", get_wg_file_cache_dir("wg"), r, verbose=Verbosity.QUIET,
    )
    assert path is not None
    text = Path(path).read_text()
    assert "## Working Group leadership" in text
    # Chairs listed before ADs.
    chair_pos = text.find("Mark Nottingham")
    ad_pos = text.find("Mike Bishop")
    assert 0 < chair_pos < ad_pos


def test_add_document_author_records_authorship(isolated_home: Path) -> None:
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_document_author(
        "Mark Nottingham", "mnot@mnot.net",
        document="draft-ietf-aipref-vocab", is_editor=False,
    )
    assert len(r.persons) == 1
    person = r.persons[0]
    assert person.authored_documents == {"draft-ietf-aipref-vocab"}
    assert person.edited_documents == set()


def test_add_document_editor_separates_role(isolated_home: Path) -> None:
    r = Registry()
    r.add_document_author(
        "Martin Thomson", "mt@lowentropy.net",
        document="draft-ietf-aipref-vocab", is_editor=True,
    )
    person = r.persons[0]
    assert person.edited_documents == {"draft-ietf-aipref-vocab"}
    assert person.authored_documents == set()


def test_people_digest_includes_document_authors(isolated_home: Path) -> None:
    r = Registry()
    r.add_document_author(
        "Paul Keller", "paul@openfuture.eu",
        document="draft-ietf-aipref-vocab", is_editor=False,
    )
    r.add_document_author(
        "Martin Thomson", "mt@lowentropy.net",
        document="draft-ietf-aipref-vocab", is_editor=True,
    )
    path = write_people_digest(
        "wg", get_wg_file_cache_dir("wg"), r, verbose=Verbosity.QUIET,
    )
    assert path is not None
    text = Path(path).read_text()
    assert "## Document authors / editors" in text
    assert "draft-ietf-aipref-vocab (ed.)" in text  # Martin's editor mark
    assert "Paul Keller" in text


def test_add_document_author_records_affiliation(isolated_home: Path) -> None:
    r = Registry()
    r.add_document_author(
        "Mark Nottingham", "mnot@mnot.net",
        document="draft-ietf-foo", organization="Cloudflare",
    )
    person = r.persons[0]
    # Keys are source-tagged: drafts go under "draft:<doc-id>" so the
    # renderer can distinguish from "github" / future sources.
    assert person.affiliations == {"draft:draft-ietf-foo": "Cloudflare"}


def test_affiliation_can_vary_across_drafts(isolated_home: Path) -> None:
    # User-raised case: same person ships under different orgs on
    # different drafts. The registry must preserve both so the
    # renderer can show "Cloudflare; Independent" rather than collapse
    # to whichever happens to be added last.
    r = Registry()
    r.add_document_author(
        "Mark Nottingham", "mnot@mnot.net",
        document="draft-ietf-foo", organization="Cloudflare",
    )
    r.add_document_author(
        "Mark Nottingham", "mnot@mnot.net",
        document="draft-ietf-bar", organization="Independent",
    )
    person = r.persons[0]
    assert person.affiliations == {
        "draft:draft-ietf-foo": "Cloudflare",
        "draft:draft-ietf-bar": "Independent",
    }
    assert r.affiliation_tag("Mark Nottingham") == "Cloudflare; Independent"


def test_affiliation_tag_none_when_no_authorship(isolated_home: Path) -> None:
    # Mailing-list-only participants have no draft-derived affiliation;
    # the tag must be None rather than guessed from email domain.
    r = Registry()
    r.add_email_message("Alice <alice@example.com>", None)
    assert r.affiliation_tag("Alice") is None


def test_people_digest_renders_affiliation_column(isolated_home: Path) -> None:
    r = Registry()
    r.add_document_author(
        "Paul Keller", "paul@openfuture.eu",
        document="draft-ietf-aipref-vocab", organization="Open Future",
    )
    path = write_people_digest(
        "wg", get_wg_file_cache_dir("wg"), r, verbose=Verbosity.QUIET,
    )
    assert path is not None
    text = Path(path).read_text()
    # Affiliation column header AND the rendered value both appear.
    assert "Affiliation" in text
    assert "Open Future" in text


def test_people_digest_explains_affiliation_caveats(isolated_home: Path) -> None:
    # The digest preamble should warn the reader off email-domain
    # inference — affiliation is from the draft author block, not
    # the From header.
    r = Registry()
    r.add_email_message("Alice <alice@example.com>", None)
    path = write_people_digest(
        "wg", get_wg_file_cache_dir("wg"), r, verbose=Verbosity.QUIET,
    )
    assert path is not None
    text = Path(path).read_text()
    assert "Authors' Addresses" in text
    assert "do not infer affiliation from email domain" in text.lower()


def test_email_domain_populated_from_message_ingestion(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_email_message("Alice <alice@example.com>", None)
    person = r.persons[0]
    assert "example.com" in person.email_domains


def test_email_domain_distinct_from_affiliation(isolated_home: Path) -> None:
    # Per the SKILL.md guidance: email domain is NOT affiliation.
    # A participant with `mnot.net` email and a Cloudflare draft
    # should have BOTH stored, in separate fields.
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_document_author(
        "Mark Nottingham", "mnot@mnot.net",
        document="draft-ietf-foo", organization="Cloudflare",
    )
    person = r.persons[0]
    assert person.email_domains == {"mnot.net"}
    assert person.affiliations == {"draft:draft-ietf-foo": "Cloudflare"}


def test_add_github_company_records_under_github_source(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_github_author("alice")
    r.add_github_company("alice", "Cloudflare")
    person = r.persons[0]
    assert person.affiliations == {"github": "Cloudflare"}


def test_add_github_company_strips_at_prefix(isolated_home: Path) -> None:
    # GitHub users often write `@cloudflare` in the company field.
    # Strip the leading @ so it matches the cleaner draft form.
    r = Registry()
    r.add_github_author("alice")
    r.add_github_company("alice", "@cloudflare")
    person = r.persons[0]
    assert person.affiliations == {"github": "cloudflare"}


def test_add_github_company_no_op_for_unknown_login(
    isolated_home: Path,
) -> None:
    # Calling with a login the registry doesn't know about is silently
    # ignored (don't blindly create a new Person from a company hint).
    r = Registry()
    r.add_github_company("nobody", "Cloudflare")
    assert r.persons == []


def test_format_affiliations_shows_source_provenance(
    isolated_home: Path,
) -> None:
    # The digest cell renders org with its sources so a consumer can
    # see whether 2 independent sources agree (strong signal) or only
    # 1 weak source claims it (caveat).
    r = Registry()
    # Order matters: email first establishes the Person, then the
    # github author add merges via the email-local-part heuristic.
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_github_author("mnot")
    r.add_github_company("mnot", "Cloudflare")
    r.add_document_author(
        "Mark Nottingham", "mnot@mnot.net",
        document="draft-foo", organization="Cloudflare",
    )
    person = r.person_for_name("Mark Nottingham")
    assert person is not None
    # The single Person carries both source-tagged affiliations.
    assert person.affiliations == {
        "github": "Cloudflare",
        "draft:draft-foo": "Cloudflare",
    }
    # _format_affiliations is the digest-rendering helper.
    from ietf_llm.people.digest import _format_affiliations
    rendered = _format_affiliations(person)
    # Both sources agreed → Cloudflare appears once with both source tags.
    assert "Cloudflare" in rendered
    assert "draft" in rendered
    assert "github" in rendered


def test_format_affiliations_shows_disagreement(isolated_home: Path) -> None:
    # When sources disagree (draft says one org, GitHub another), both
    # appear so the consumer can see the conflict rather than the
    # renderer picking one arbitrarily.
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_github_author("mnot")
    r.add_github_company("mnot", "Anthropic")
    r.add_document_author(
        "Mark Nottingham", "mnot@mnot.net",
        document="draft-foo", organization="Cloudflare",
    )
    person = r.person_for_name("Mark Nottingham")
    assert person is not None
    from ietf_llm.people.digest import _format_affiliations
    rendered = _format_affiliations(person)
    # Both orgs present, each with its own source tag.
    assert "Cloudflare (draft)" in rendered
    assert "Anthropic (github)" in rendered


def test_role_column_appears_in_activity_table(isolated_home: Path) -> None:
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_datatracker_role("Mark Nottingham", "mnot@mnot.net", "Chair")
    path = write_people_digest(
        "wg", get_wg_file_cache_dir("wg"), r, verbose=Verbosity.QUIET,
    )
    assert path is not None
    text = Path(path).read_text()
    # The mail-only table has a Roles column; Mark's row should show "Chair".
    assert "Roles" in text
    # Find Mark's row in the activity table (not the leadership table).
    activity_section = text.split("## Mailing list only", 1)[1]
    assert "Chair" in activity_section


# --- role_tag (single short tag for chunk titles) -------------------------


def test_role_tag_returns_none_for_unknown(isolated_home: Path) -> None:
    r = Registry()
    assert r.role_tag("Nobody") is None


def test_role_tag_returns_none_for_known_person_without_role(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_email_message("Alice Wonderland <alice@example.com>", None)
    assert r.role_tag("Alice Wonderland") is None


def test_role_tag_returns_chair(isolated_home: Path) -> None:
    r = Registry()
    r.add_email_message("Mark Nottingham <mnot@mnot.net>", None)
    r.add_datatracker_role("Mark Nottingham", "mnot@mnot.net", "Chair")
    assert r.role_tag("Mark Nottingham") == "Chair"


def test_role_tag_shortens_area_director_to_ad(isolated_home: Path) -> None:
    r = Registry()
    r.add_email_message("Mike Bishop <mb@example.com>", None)
    r.add_datatracker_role("Mike Bishop", "mb@example.com", "Area Director")
    assert r.role_tag("Mike Bishop") == "AD"


def test_role_tag_returns_all_hats(isolated_home: Path) -> None:
    # Multi-hat status is load-bearing: a Chair who is ALSO an Editor
    # of the draft being discussed has a procedural conflict worth
    # surfacing inline. role_tag returns all roles joined, leadership
    # first, then editor/author.
    r = Registry()
    r.add_email_message("Multi Role <multi@example.com>", None)
    r.add_datatracker_role("Multi Role", "multi@example.com", "Chair")
    r.add_document_author(
        "Multi Role", "multi@example.com",
        document="draft-foo", is_editor=True,
    )
    assert r.role_tag("Multi Role") == "Chair/Editor of draft-foo"


def test_role_tag_orders_leadership_first(isolated_home: Path) -> None:
    # Within multi-leadership cases, Chair beats AD beats Tech Advisor.
    r = Registry()
    r.add_datatracker_role("Person", "p@ex", "Area Director")
    r.add_datatracker_role("Person", "p@ex", "Chair")
    assert r.role_tag("Person") == "Chair/AD"


def test_role_tag_returns_editor_when_no_formal_role(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_email_message("Martin Thomson <mt@example.com>", None)
    r.add_document_author(
        "Martin Thomson", "mt@example.com",
        document="draft-foo", is_editor=True,
    )
    assert r.role_tag("Martin Thomson") == "Editor of draft-foo"


def test_role_tag_returns_author_when_only_authorship(
    isolated_home: Path,
) -> None:
    r = Registry()
    r.add_email_message("Paul Keller <paul@example.com>", None)
    r.add_document_author(
        "Paul Keller", "paul@example.com",
        document="draft-foo", is_editor=False,
    )
    assert r.role_tag("Paul Keller") == "Author of draft-foo"


def test_role_tag_lists_multiple_documents(isolated_home: Path) -> None:
    # In a multi-draft group the bare "Author" is misleading; the tag names
    # the documents so it's clear which one the person is on. Names sorted.
    r = Registry()
    r.add_email_message("Prolific Person <pp@example.com>", None)
    r.add_document_author("Prolific Person", "pp@example.com", document="draft-b")
    r.add_document_author("Prolific Person", "pp@example.com", document="draft-a")
    assert r.role_tag("Prolific Person") == "Author of draft-a, draft-b"


def test_role_tag_collapses_many_documents_to_count(isolated_home: Path) -> None:
    # Beyond the cap, listing every draft is noise (and repeats per message),
    # so the tag shows a count instead.
    r = Registry()
    r.add_email_message("Very Prolific <vp@example.com>", None)
    for i in range(5):
        r.add_document_author(
            "Very Prolific", "vp@example.com", document=f"draft-{i}"
        )
    assert r.role_tag("Very Prolific") == "Author of 5 drafts"


def test_role_tag_qualifies_editor_and_author_separately(
    isolated_home: Path,
) -> None:
    # A person editing one draft and authoring another: each role names its
    # own document(s).
    r = Registry()
    r.add_email_message("Dual Hat <dh@example.com>", None)
    r.add_document_author(
        "Dual Hat", "dh@example.com", document="draft-edited", is_editor=True
    )
    r.add_document_author(
        "Dual Hat", "dh@example.com", document="draft-authored", is_editor=False
    )
    assert r.role_tag("Dual Hat") == "Editor of draft-edited/Author of draft-authored"


# --- Mail order ------------------------------------------------------------

_HALPERN = (
    '"jmh.direct" <jmh.direct@joelhalpern.com>',
    "Joel Halpern <jmh@joelhalpern.com>",
    "Joel Halpern <jmh.direct@joelhalpern.com>",
)


@pytest.mark.parametrize("order", list(itertools.permutations(_HALPERN)))
def test_mail_order_does_not_split_a_person(order: "tuple[str, ...]") -> None:
    # Seen in the real tls cache: in some orders the third message used to
    # find the first Person by address and leave the second one apart.
    r = Registry()
    for raw_from in order:
        r.add_email_message(raw_from, None)
    assert len(r.persons) == 1
    person = r.persons[0]
    assert person.emails == {"jmh@joelhalpern.com", "jmh.direct@joelhalpern.com"}
    assert person.message_count == 3


def test_bridging_message_keeps_the_older_person() -> None:
    r = Registry()
    r.add_email_message("Joel Halpern <jmh@joelhalpern.com>", None)
    r.add_email_message('"jmh.direct" <jmh.direct@joelhalpern.com>', None)
    r.add_email_message("Joel Halpern <jmh.direct@joelhalpern.com>", None)
    assert [p.canonical_name for p in r.persons] == ["Joel Halpern"]


@pytest.mark.parametrize("newer_uid", [1, 2])
def test_registry_names_people_by_their_latest_name(
    isolated_home: Path, newer_uid: int
) -> None:
    # Directory order must not decide the name: the newer message wins
    # whichever UID it was cached under.
    dates = {newer_uid: "Tue, 02 Jan 2025 10:00:00 +0000",
             3 - newer_uid: "Mon, 01 Jan 2024 10:00:00 +0000"}
    names = {newer_uid: "Barry Pollard", 3 - newer_uid: "Barry Tunetheweb"}
    for uid in (1, 2):
        write_eml(
            isolated_home, "wg", "list", uid,
            "Topic", f"{names[uid]} <barry@example.com>", dates[uid],
        )
    registry = build_registry("wg", verbose=Verbosity.QUIET,
                              with_datatracker_roles=False)
    assert [p.canonical_name for p in registry.persons] == ["Barry Pollard"]


def test_bridging_message_keeps_the_older_person_found_by_address() -> None:
    # The mirror of the test above: here the Person found by address is the
    # older one, so it survives and keeps its name.
    r = Registry()
    r.add_email_message('"jmh.direct" <jmh.direct@joelhalpern.com>', None)
    r.add_email_message("Joel Halpern <jmh@joelhalpern.com>", None)
    r.add_email_message("Joel Halpern <jmh.direct@joelhalpern.com>", None)
    assert [p.canonical_name for p in r.persons] == ["jmh.direct"]


def test_github_relay_address_does_not_merge_its_senders() -> None:
    # GitHub sends everyone's notification mail from one address, under each
    # sender's own name; it must not tie those senders together.
    r = Registry()
    for raw_from in (
        "Alice Smith <alice@a.org>",
        "Bob Jones <bob@b.org>",
        "Alice Smith <notifications@github.com>",
        "Bob Jones <noreply@github.com>",
    ):
        r.add_email_message(raw_from, None)
    assert sorted((p.canonical_name, sorted(p.emails)) for p in r.persons) == [
        ("Alice Smith", ["alice@a.org"]),
        ("Bob Jones", ["bob@b.org"]),
    ]


_ADDRESS_AS_NAME = (
    '"bob@x.com" <noreply@ietf.org>',
    '"Alice Smith" <c@z.com>',
    "<bob@x.com>",
    '"Alice Smith" <bob@x.com>',
    '"bob@x.com" <a@x.com>',
)


def test_address_shaped_name_does_not_make_grouping_order_dependent() -> None:
    groupings = set()
    for order in itertools.permutations(_ADDRESS_AS_NAME):
        r = Registry()
        for raw_from in order:
            r.add_email_message(raw_from, None)
        groupings.add(frozenset(frozenset(p.emails) for p in r.persons))
    assert groupings == {
        frozenset({frozenset({"bob@x.com", "c@z.com"}), frozenset({"a@x.com"})})
    }


def test_mail_order_is_newest_first_with_undated_last() -> None:
    from ietf_llm.gather.sources.mail_threads import ParsedMail
    from ietf_llm.people.build import _mail_order

    def mail(path: str, date: Optional[datetime]) -> ParsedMail:
        return ParsedMail(path=path, from_header="", message_id=path,
                          subject="", date=date, body="", in_reply_to=None,
                          references=(), archived_at=None)

    mails = [
        mail("l/1.eml", None),
        mail("l/2.eml", datetime(2025, 1, 1, 10, tzinfo=timezone.utc)),
        mail("l/3.eml", datetime(2025, 1, 1, 11)),  # naive: taken as UTC
        mail("l/4.eml", datetime(2025, 1, 1, 10, tzinfo=timezone.utc)),
    ]
    assert [m.path for m in sorted(mails, key=_mail_order)] == [
        "l/3.eml", "l/2.eml", "l/4.eml", "l/1.eml",
    ]
