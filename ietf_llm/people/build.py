"""Build a `Registry` for a corpus from its gathered cache.

Gather-side: reads the mail and GitHub caches and the draft text, and calls
Datatracker and the GitHub users API to link identities and add roles and
authorship. The model itself is in `registry`.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set

from ..atomicio import write_if_changed
from ..gather.sources.datatracker import Role, fetch_wg_roles
from ..gather.sources.document_authors import fetch_document_authors
from ..gather.sources.mail_threads import ParsedMail, load_mailbox
from ..formats.draft_authors import latest_draft_paths, parse_authors
from ..formats.github import iter_issue_archives
from ..formats.postal import parse_document_year
from ..log import LogLevel, Verbosity, log
from ..paths import get_cache_dir, get_wg_file_cache_dir, roles_data_path
from .linking import (
    link_github_logins_by_name,
    reconcile_mail_via_datatracker,
    resolve_github_user_names,
    resolve_github_via_datatracker,
)
from .meetings import ingest_meeting_participation
from .registry import Registry

# --- Builders --------------------------------------------------------------


def build_registry(
    wg: str,
    verbose: Verbosity = Verbosity.STATUS,
    with_datatracker_roles: bool = True,
) -> Registry:
    """Build a Registry by scanning IMAP, GitHub, Datatracker, and drafts.

    The Datatracker step is best-effort: if the network call fails, the
    roles saved by the last good fetch are used (none if there are none),
    and the rest of the registry stands. Pass `with_datatracker_roles=False` to
    skip it entirely (used for synthetic / `x-` corpora that have no
    WG record at Datatracker).
    """
    registry = Registry()
    _ingest_mail(wg, registry, verbose)
    # Consolidate mailing-list identities that Datatracker maps to one person
    # id (the same human under unrelated addresses / name spellings). Runs
    # before the GitHub ingest/passes so they inherit the merged identities.
    reconcile_mail_via_datatracker(registry, verbose)
    _ingest_github(wg, registry, verbose)
    # Link still-unlinked GitHub authors to mailing-list identities, in
    # order of precision. Both run before roles/drafts so name/email
    # matches only ever land on a mailing-list Person.
    #
    # 1. Datatracker `github_username` profile resources — authoritative
    #    (the person claimed the login themselves) and matched by verified
    #    email, so collision-free. Partial coverage.
    resolve_github_via_datatracker(registry, verbose)
    # 2. GitHub users API real name — wider reach, matched by display name
    #    only, so a last resort. Also upgrades a bare login to a real name
    #    and records the self-reported `company` affiliation.
    resolve_github_user_names(registry, verbose)
    # 3. A login that reads as a name (`Jo-Levy`) and the API gave none for.
    link_github_logins_by_name(registry, verbose)
    if with_datatracker_roles:
        _ingest_datatracker_roles(wg, registry, verbose)
    _ingest_draft_authors(wg, registry, verbose)
    # Meeting participation — attendance (id-linked) and transcript speaking
    # (name-linked). Runs LAST so it matches against the fully-assembled
    # registry, and link-only so it never adds a meeting-only actor.
    ingest_meeting_participation(registry, wg, verbose)
    log(
        f"Identity registry: {len(registry.persons)} distinct actors "
        f"({sum(1 for p in registry.persons if p.roles)} with formal roles, "
        f"{sum(1 for p in registry.persons if p.authored_documents or p.edited_documents)} "
        "document authors)",
        verbose,
        level=LogLevel.STATUS,
    )
    return registry


def _ingest_mail(wg: str, registry: Registry, verbose: Verbosity) -> None:
    """Feed every cached message's From header through the registry.

    Reads the same parse the thread stages later reuse (`load_mailbox`), so a
    gather parses the mailbox once. Every copy of a cross-posted message
    counts, as each is a message the list carried.

    Messages go in newest first, so people are known by the name they write
    under now (after a name change, or a bot's rename), and the result is the
    same on every host rather than following the filesystem's directory
    order."""
    mails = sorted(load_mailbox(wg, verbose), key=_mail_order)
    for mail in mails:
        registry.add_email_message(mail.from_header, mail.date)
    log(f"  ingested {len(mails)} mail messages", verbose, level=LogLevel.PROGRESS)


def _mail_order(mail: ParsedMail) -> "tuple[bool, float, str]":
    """Newest first, undated last; a naive date is taken as UTC. The path
    breaks ties: it is the list and the server's UID, the same on any host."""
    date = mail.date
    if date is None:
        return (True, 0.0, mail.path)
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return (False, -date.timestamp(), mail.path)


def _ingest_github(wg: str, registry: Registry, verbose: Verbosity) -> None:
    """Read each `github/<repo-slug>.json` archive and feed issue and pull
    request authors.

    PRs matter here beyond symmetry: reviewing is a distinct mode of
    participation, and someone who reviews steadily without ever filing an
    issue was invisible to the registry while this walked `issues` alone.
    Reviewers and whoever merged a PR both count as participants.
    """
    cache_dir = os.path.join(get_cache_dir(), wg, "files")
    archives_dir = os.path.join(cache_dir, "github")
    issue_count = 0
    pull_count = 0
    for data in iter_issue_archives(archives_dir):
        for issue in data.get("issues") or []:
            registry.add_github_author(
                issue.get("author") or "",
                _maybe_iso(issue.get("createdAt") or issue.get("updatedAt")),
            )
            for comment in issue.get("comments") or []:
                registry.add_github_author(
                    comment.get("author") or "",
                    _maybe_iso(comment.get("createdAt")),
                )
            issue_count += 1
        for pull in data.get("pulls") or []:
            if not isinstance(pull, dict):
                continue
            registry.add_github_author(
                pull.get("author") or "",
                _maybe_iso(pull.get("createdAt") or pull.get("updatedAt")),
            )
            for comment in pull.get("comments") or []:
                registry.add_github_author(
                    comment.get("author") or "",
                    _maybe_iso(comment.get("createdAt")),
                )
            for review in pull.get("reviews") or []:
                if not isinstance(review, dict):
                    continue
                registry.add_github_author(
                    review.get("author") or "",
                    _maybe_iso(review.get("createdAt")),
                )
            registry.add_github_author(
                pull.get("mergedBy") or "",
                _maybe_iso(pull.get("mergedAt")),
            )
            pull_count += 1
    log(
        f"  ingested authors from {issue_count} issues, {pull_count} PRs",
        verbose,
        level=LogLevel.PROGRESS,
    )


def _ingest_datatracker_roles(wg: str, registry: Registry, verbose: Verbosity) -> None:
    """Fetch chairs/ADs/advisors from Datatracker and add to the registry.

    A good fetch is saved; a failed one reuses the saved roles, so an outage
    doesn't drop the leadership from `people.md` and the overview."""
    path = roles_data_path(wg)
    roles = fetch_wg_roles(wg, verbose=verbose)
    if roles is None:
        roles = _saved_roles(path)
    else:
        payload = [dataclasses.asdict(role) for role in roles]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_if_changed(path, json.dumps(payload, indent=1, sort_keys=True) + "\n")
    for role in roles:
        registry.add_datatracker_role(role.name, role.email, role.label)


def _saved_roles(path: str) -> List[Role]:
    """The roles a previous good fetch saved at `path`, or [] if there are
    none or the file can't be read (the registry then has no roles, as
    before any good fetch)."""
    try:
        with open(path, encoding="utf-8") as fh:
            rows = json.load(fh)
        return [Role(**row) for row in rows]
    except (OSError, ValueError, TypeError):
        return []


def _ingest_draft_authors(wg: str, registry: Registry, verbose: Verbosity) -> None:
    """Record authorship and affiliation for each draft / RFC in the cache.

    Datatracker's `documentauthor` table is the authority on *affiliation*:
    it holds the `<organization>` the author actually submitted, so a blank
    there means "stated none" — the one thing the Authors' Addresses text
    cannot express, since a block with no organisation is identical in
    shape to one where the city sits in the organisation's place.

    The draft text remains the authority on **editor status**, which
    Datatracker does not record, and is the whole fallback whenever
    Datatracker has nothing for a document or cannot be reached — an
    offline gather takes this path for everything, so the text parser and
    its locality corroboration still earn their keep.
    """
    parsed: Dict[str, "tuple[Optional[int], List[Any]]"] = {}
    for path in latest_draft_paths(get_wg_file_cache_dir(wg)):
        # Strip the version suffix so "draft-…-06.txt" and "…-05.txt"
        # collapse to the same logical document.
        doc_id = re.sub(r"-\d+\.txt$|\.txt$", "", os.path.basename(path))
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        parsed[doc_id] = (parse_document_year(text), parse_authors(text))

    authoritative = fetch_document_authors(sorted(parsed), verbose=verbose)
    count = from_datatracker = 0
    for doc_id, (year, authors) in parsed.items():
        rows = authoritative.get(doc_id)
        if rows:
            count += _ingest_authoritative(registry, doc_id, year, rows, authors)
            from_datatracker += 1
        else:
            count += _ingest_from_text(registry, doc_id, year, authors)
    log(
        f"  ingested {count} author records from {len(parsed)} drafts/RFCs "
        f"({from_datatracker} with Datatracker affiliations)",
        verbose,
        level=LogLevel.PROGRESS,
    )


def _editor_keys(authors: Iterable[Any]) -> Set[str]:
    """Identify the editors in a parsed block list, by email and by name.

    Datatracker records who authored a document but not who *edited* it,
    and the `(ed.)` marker only exists in the text. Both keys are kept
    because the two sources spell names differently often enough
    ("Brian E. Carpenter" / "Brian Carpenter") that a name-only match
    would silently demote editors to authors.
    """
    keys: Set[str] = set()
    for author in authors:
        if not author.is_editor:
            continue
        if author.email:
            keys.add(author.email.strip().lower())
        if author.name:
            keys.add(author.name.strip().lower())
    return keys


def _ingest_authoritative(
    registry: Registry,
    doc_id: str,
    year: Optional[int],
    rows: List[Any],
    parsed_authors: List[Any],
) -> int:
    """Feed one document's Datatracker authorship into the registry."""
    editors = _editor_keys(parsed_authors)
    for row in rows:
        is_editor = bool(
            (row.email and row.email.lower() in editors)
            or (row.name and row.name.lower() in editors)
        )
        registry.add_document_author(
            row.name,
            row.email,
            document=doc_id,
            is_editor=is_editor,
            # "" is Datatracker recording that the author stated no
            # organisation. Passing None stores no affiliation, which is
            # the correct rendering of that — and, critically, means the
            # text parser's guess never gets a look in.
            organization=row.affiliation or None,
            year=year,
        )
    return len(rows)


def _ingest_from_text(
    registry: Registry,
    doc_id: str,
    year: Optional[int],
    authors: List[Any],
) -> int:
    """Fallback: take authorship and affiliation from the draft text."""
    for author in authors:
        registry.add_document_author(
            author.name,
            author.email,
            document=doc_id,
            is_editor=author.is_editor,
            organization=author.organization,
            year=year,
            address_lines=author.address_lines,
        )
    return len(authors)


def _maybe_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # A zone-less timestamp parses tz-naive; force UTC so a later comparison
    # against the tz-aware mail-derived dates can't raise TypeError and abort
    # the GitHub ingest pass.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed
