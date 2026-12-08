"""Draft revisions posted in a date range, across every group.

Backs the `recent_drafts` read tool: "what was published last week" is a
question about the whole IETF, before anyone has chosen a corpus to gather, so
no gather cache can answer it. Reads Datatracker's submission records
(`submit/submission/?state=posted`), one per posted revision, individual
drafts included.

The group on a submission is a URI. The acronyms come from one batched
`group/group/?id__in=` request (`reviews._fetch_map`), not a fetch per group:
a busy week touches about a hundred groups.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import List, Optional, Tuple
from urllib.parse import quote

from ..net.datatracker import API_BASE, SITE
from .cache import LiveUnavailable, listing
from .reviews import _fetch_map, _slug

#: The widest range one call may ask for. A week before a meeting's draft
#: deadline posts ~700 revisions (two upstream pages); a cap keeps one call
#: from walking a month of them.
MAX_SPAN_DAYS = 7

#: Rows per upstream page. Each row carries its abstract, so a full page is
#: about 1 MB.
_PAGE_SIZE = 500

#: Stops a runaway walk. A week has never come close to this many rows.
_MAX_PAGES = 10

#: Datatracker's placeholder group for individual submissions.
_NO_GROUP = "none"


@dataclass
class Submission:
    """One posted revision of an Internet-Draft."""

    name: str
    rev: str
    date: str  # YYYY-MM-DD, as Datatracker records it
    title: str
    abstract: str
    group: Optional[str]  # acronym; None when individual or unresolved
    individual: bool
    url: str


@dataclass
class RecentDrafts:
    """The revisions posted in `[since, until)`, newest first."""

    since: datetime.date
    until: datetime.date
    rows: List[Submission]
    truncated: bool  # the page cap stopped the walk


def _listing_url(
    since: datetime.date, until: datetime.date, group: Optional[str]
) -> str:
    url = (
        f"{API_BASE}/submit/submission/?state=posted"
        f"&submission_date__gte={since.isoformat()}"
        f"&submission_date__lt={until.isoformat()}"
        # Without an explicit order, offset paging can repeat or skip rows.
        f"&order_by=id&limit={_PAGE_SIZE}&format=json"
    )
    if group:
        url += f"&group__acronym={quote(group, safe='')}"
    return url


def fetch_recent_drafts(
    since: datetime.date, until: datetime.date, group: Optional[str] = None
) -> Tuple[RecentDrafts, datetime.datetime]:
    """Every revision posted from `since` up to but not including `until`,
    optionally only those submitted to `group`.

    The caller bounds the range (`MAX_SPAN_DAYS`). Raises `LiveUnavailable`
    when any page could not be fetched: a partial week would read as a quiet
    one. Group acronyms are cosmetic, so a failed lookup leaves them out
    rather than failing the call.
    """
    objects, fetched, answered = listing(
        _listing_url(since, until, group), max_pages=_MAX_PAGES
    )
    if not answered:
        raise LiveUnavailable(fetched)
    groups = _fetch_map("group/group", "id", (_slug(o.get("group")) for o in objects))

    rows: List[Submission] = []
    for obj in objects:
        name = str(obj.get("name") or "")
        rev = str(obj.get("rev") or "")
        if not name or not rev:
            continue
        group_id = _slug(obj.get("group"))
        acronym = (groups.get(group_id or "") or {}).get("acronym")
        if not isinstance(acronym, str) or not acronym:
            acronym = None
        rows.append(
            Submission(
                name=name,
                rev=rev,
                date=str(obj.get("submission_date") or "")[:10],
                title=" ".join(str(obj.get("title") or "").split()),
                abstract=" ".join(str(obj.get("abstract") or "").split()),
                group=None if acronym == _NO_GROUP else acronym,
                individual=group_id is None or acronym == _NO_GROUP,
                url=f"{SITE}/doc/{name}/{rev}/",
            )
        )
    rows.sort(key=lambda row: (row.date, row.name, row.rev), reverse=True)
    return (
        RecentDrafts(
            since=since,
            until=until,
            rows=rows,
            truncated=len(objects) >= _PAGE_SIZE * _MAX_PAGES,
        ),
        fetched,
    )
