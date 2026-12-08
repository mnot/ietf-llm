"""GitHub issue / pull request references: the `owner/repo#N` key of the
item-citations digest (`gather.sources.item_citations`), the per-item file
header it is read from, and the digest's section format, shared by the
writer and its readers (`find_citations`, `get_issue`)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Iterable, List, Optional, Tuple

#: Digest kind: `digests/item_citations.md`.
ITEM_CITATIONS_DIGEST = "item_citations"

_NAME = r"[A-Za-z0-9_.-]+"

#: An issue or PR URL. GitHub redirects `/issues/N` to `/pull/N` and back,
#: so the path segment doesn't say which it is; trailing `/files`,
#: `#issuecomment-…` and the like are left unmatched.
GITHUB_ITEM_URL_RE = re.compile(
    rf"https?://(?:www\.)?github\.com/(?P<owner>{_NAME})/(?P<repo>{_NAME})"
    r"/(?:issues|pulls?)/(?P<num>\d+)",
    re.IGNORECASE,
)

_REF_RE = re.compile(rf"^(?P<owner>{_NAME})/(?P<repo>{_NAME})#(?P<num>\d+)$")

_TITLE_RE = re.compile(r"^# (?:Issue|Pull request) #\d+: (?P<title>.*)$")
_REPO_RE = re.compile(r"^\*\*Repository:\*\* (?P<repo>\S+)")
_OPENED_RE = re.compile(r"^\*\*Opened by:\*\* .* on (?P<d>\d{4}-\d{2}-\d{2})")
_UPDATED_RE = re.compile(r"^\*\*Last updated:\*\* (?P<d>\d{4}-\d{2}-\d{2})")

#: Header lines an item file's metadata fits within.
HEADER_LINES = 16


def item_ref(repo: str, number: int) -> str:
    return f"{repo}#{number}"


def parse_item_ref(text: str) -> Optional[Tuple[str, int]]:
    """`owner/repo#N`, or a GitHub issue / PR URL (scheme optional), as
    `(owner/repo, N)`."""
    text = text.strip().strip("`<>")
    if text.lower().startswith(("github.com/", "www.github.com/")):
        text = f"https://{text}"
    match = _REF_RE.match(text) or GITHUB_ITEM_URL_RE.match(text)
    if match is None:
        return None
    return f"{match.group('owner')}/{match.group('repo')}", int(match.group("num"))


def parse_date(text: str) -> Optional[date]:
    """The `YYYY-MM-DD` a timestamp starts with."""
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class ItemHeader:
    """What a gathered issue / PR file's header says about the item."""

    repo: str  # owner/repo, as gathered
    title: str
    opened: Optional[date]
    updated: Optional[date]  # the opening date when never updated


def parse_item_header(lines: Iterable[str]) -> Optional[ItemHeader]:
    """The header of an `issues/` or `pulls/` file, or None when it names
    no repository."""
    repo = title = ""
    opened = updated = None
    for line in lines:
        line = line.rstrip()
        if match := _TITLE_RE.match(line):
            title = match.group("title").strip()
        elif match := _REPO_RE.match(line):
            repo = match.group("repo")
        elif match := _OPENED_RE.match(line):
            opened = parse_date(match.group("d"))
        elif match := _UPDATED_RE.match(line):
            updated = parse_date(match.group("d"))
    if not repo:
        return None
    return ItemHeader(repo, title, opened, updated or opened)


# digests/item_citations.md, one section per cited item:
#
#   ## `owner/repo#N` (3 citations)
#
#   `pulls/owner-repo/N.md` — Title          (or `_Not gathered here._`)
#
#   - `threads/<file>.md` [chunk M] — _context_
#   - `threads/<file>.md` [subject] — _Re: Title (#N)_
SUBJECT_MARK = "[subject]"
NOT_GATHERED = "_Not gathered in this corpus._"


@dataclass
class ItemSection:
    """One item's section of the digest."""

    ref: str  # as the digest spells it
    target: str  # the `file` — title line, or NOT_GATHERED
    bullets: List[str]


def read_item_section(text: str, repo: str, number: int) -> Optional[ItemSection]:
    """The digest section for `repo#number` (repo matched case-blind, as
    GitHub does), or None when the item isn't cited."""
    header = re.compile(
        rf"^## `(?P<ref>{re.escape(item_ref(repo, number))})` \([^)]*\)$",
        re.MULTILINE | re.IGNORECASE,
    )
    match = header.search(text)
    if match is None:
        return None
    end = text.find("\n## ", match.end())
    body = text[match.end() : end if end >= 0 else len(text)].splitlines()
    bullets = [line for line in body if line.startswith("- ")]
    target = next((line for line in body if line and not line.startswith("- ")), "")
    return ItemSection(match.group("ref"), target, bullets)
