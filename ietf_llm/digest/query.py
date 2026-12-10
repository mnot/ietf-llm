"""Filtered + paginated reads over the existing markdown digests.

The digest files (`<wg>-_issues.md`, `<wg>-_threads.md`, etc.) are
already written as markdown tables. Rather than maintain a second
serialisation, we parse the tables back into rows on demand and
apply the filters / limits the agent asked for.

That keeps the contract clean — an agent calling `read_digest(wg, kind)`
with no filters gets the same bytes as before. With filters, it gets a re-rendered
markdown subset.

Per-kind filter semantics:

  issues   state="open"|"closed"   limit=N   label="<substr>"
                                  author="<substr>"
  pulls    state="open"|"closed"   limit=N   label="<substr>"
           |"merged"                        author="<substr>"
  threads  since="YYYY-MM-DD"      limit=N   min_messages=N
           until="YYYY-MM-DD"
  people   role="<substr>"         limit=N   min_messages=N
           org="<substr>"          email_domain="<domain>"
  timeline since/until=...         limit=N   event_kind="<event-kind>"
                                  exclude_mechanical=True

`query_digest` itself tolerates filters a kind does not use (internal
callers share one call shape). The MCP tool does not: it checks
`unsupported_filter_message` first, so a caller who asks for something a
kind cannot do is told, rather than handed an unfiltered table that looks
like an answer.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, Union

from ..paths import digest_fingerprint, digest_kinds_path


@dataclass
class Section:
    """One markdown table from a digest, with its preceding heading."""

    heading: str  # e.g. "## fooorg/bar"
    columns: List[str]
    rows: List[List[str]]


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")

_BODY_KINDS = frozenset({"issues", "pulls"})

#: What each digest kind can filter on. `limit` and `sort` apply wherever the
#: kind is a table of rows with a recency order; `index` is not filterable.
SUPPORTED_FILTERS: Dict[str, "frozenset[str]"] = {
    "index": frozenset(),
    "labels": frozenset(),
    "issues": frozenset({"state", "label", "author", "limit", "sort"}),
    "pulls": frozenset({"state", "label", "author", "limit", "sort"}),
    "threads": frozenset(
        {"since", "until", "min_messages", "limit", "subject", "sort"}
    ),
    "people": frozenset({"role", "min_messages", "limit", "org", "email_domain"}),
    "timeline": frozenset(
        {"since", "until", "event_kind", "exclude_mechanical", "limit"}
    ),
}


def _is_set(value: Any) -> bool:
    """A filter value that was really given. `0` is a value (`limit=0`);
    `False`, `None`, "" and the -1 sentinel are not."""
    return value is not None and value is not False and value not in ("", -1)


def unsupported_filter_message(
    kind: str, filters: Dict[str, Any], include_bodies: bool = False
) -> Optional[str]:
    """Error text if any filter that was actually set is not one `kind`
    supports, else None. Unset means None, "", -1 or False, as in
    `query_digest`. Names the kinds that do support the filter."""
    supported = SUPPORTED_FILTERS.get(kind)
    if supported is None:
        return None
    asked = {k: v for k, v in filters.items() if _is_set(v)}
    if include_bodies:
        asked["include_bodies"] = True
    for name in sorted(asked):
        if name in supported or (name == "include_bodies" and kind in _BODY_KINDS):
            continue
        homes = sorted(
            k
            for k, names in SUPPORTED_FILTERS.items()
            if name in names or (name == "include_bodies" and k in _BODY_KINDS)
        )
        have = ", ".join(sorted(supported)) or "none"
        return (
            f"`{name}` is not a filter for kind={kind!r} (it applies to: "
            f"{', '.join(homes)}). Filters for {kind!r}: {have}."
        )
    return None


def _split_row(line: str) -> List[str]:
    """Split a markdown table row into trimmed cell values."""
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    # An escaped pipe (`\\|`, as the writers emit inside a cell) is not a
    # separator; the cell keeps its backslash so a re-render is unchanged.
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line)]


def _is_separator(cells: List[str]) -> bool:
    return all(set(cell) <= set("-: ") and cell for cell in cells)


def parse_md_tables(text: str) -> List[Section]:
    """Pull (heading, columns, rows) for every markdown table in `text`.

    Robust to interleaved prose, multiple tables under one heading,
    and tables without an explicit heading (those get heading="").
    """
    sections: List[Section] = []
    current_heading = ""
    columns: Optional[List[str]] = None
    rows: List[List[str]] = []
    pending_header_row: Optional[List[str]] = None

    def _flush() -> None:
        nonlocal columns, rows, pending_header_row
        if columns and rows:
            sections.append(Section(current_heading, columns, rows))
        columns = None
        rows = []
        pending_header_row = None

    for line in text.splitlines():
        head_match = _HEADING_RE.match(line)
        if head_match:
            _flush()
            current_heading = line.strip()
            continue
        if not line.strip():
            _flush()
            continue
        if line.lstrip().startswith("|"):
            cells = _split_row(line)
            if pending_header_row is None and columns is None:
                # First row of a table candidate; need to see the
                # separator on the next non-empty line to confirm.
                pending_header_row = cells
                continue
            if pending_header_row is not None and columns is None:
                if _is_separator(cells):
                    columns = pending_header_row
                    pending_header_row = None
                else:
                    # Not actually a table — treat both rows as prose
                    # and reset.
                    pending_header_row = None
                continue
            if columns is not None:
                if _is_separator(cells):
                    continue  # tolerate stray separators
                rows.append(cells)
        else:
            # Non-table, non-heading line; if we were mid-table, flush.
            _flush()

    _flush()
    return sections


# --- Filter predicates per kind --------------------------------------------


def _idx(columns: List[str], name: str) -> Optional[int]:
    """Case-insensitive lookup of a column index by name."""
    lower = [c.lower() for c in columns]
    try:
        return lower.index(name.lower())
    except ValueError:
        return None


def _row_field(row: List[str], columns: List[str], name: str) -> str:
    pos = _idx(columns, name)
    if pos is None or pos >= len(row):
        return ""
    return row[pos]


def _parse_date_cell(value: str) -> str:
    """Extract a YYYY-MM-DD prefix from a cell that might have extra text."""
    match = re.search(r"\d{4}-\d{2}-\d{2}", value)
    return match.group(0) if match else ""


def is_idaction_publication(rest: str) -> bool:
    """An automated I-D Action draft-publication timeline event
    (`… published · threads/…`)."""
    return " published · " in rest


def is_ballot_position(rest: str) -> bool:
    """An individual IESG ballot-position timeline event (`… → …`)."""
    return " → " in rest


def is_mechanical_timeline_event(rest: str) -> bool:
    """True for a routine, machine-shaped timeline event — an I-D Action
    publication or a single IESG ballot position. Lets callers fold or
    exclude them so human discussion / decision events stand out. This is
    the text-only definition, used when a digest has no kinds sidecar; with
    one, `_MECHANICAL_KINDS` decides."""
    return is_idaction_publication(rest) or is_ballot_position(rest)


#: Which column carries the per-row "activity" count, by digest kind.
_ACTIVITY_COLUMN = {"threads": "msgs", "issues": "comments", "pulls": "comments"}


def _activity_count(row: List[str], columns: List[str], kind: str) -> int:
    """The activity count for `sort="activity"` (thread messages / issue
    comments), or -1 when absent so it sorts last."""
    col = _ACTIVITY_COLUMN.get(kind)
    if col is None:
        return -1
    match = re.search(r"\d+", _row_field(row, columns, col))
    return int(match.group(0)) if match else -1


def _leading_org(row: List[str], columns: List[str]) -> str:
    """The first organisation in a row's Affiliation cell, provenance marks
    removed. The cell runs most recent first, so this is the best current
    guess; `org=` looks at nothing else, so it finds who is at an
    organisation, not everyone who once was."""
    cell = _SOURCE_MARK_RE.sub("", _row_field(row, columns, "affiliation"))
    return cell.split(";")[0].strip()


#: The provenance marks `_format_affiliations` appends to each organisation
#: (`Cloudflare (draft, github)`, `(+3 earlier)`); `org=` matches the
#: organisation names, not the words `draft` or `github`.
_SOURCE_MARK_RE = re.compile(
    r"\s*\((?:(?:draft|datatracker|github|signature)(?:, )?)+\)|\s*\(\+\d+ earlier\)"
)


def _row_domains(row: List[str], columns: List[str]) -> List[str]:
    """The email domains a people row carries: its `Email domain` column
    where the digest has one, else derived from its address column(s), so
    the filter also works on a digest gathered before that column existed."""
    cell = _row_field(row, columns, "email domain")
    if cell:
        return [d.strip().lower() for d in cell.split(",") if d.strip()]
    addresses = _row_field(row, columns, "emails") or _row_field(row, columns, "email")
    return [
        a.rsplit("@", 1)[1].strip().lower() for a in addresses.split(",") if "@" in a
    ]


def _domain_matches(domains: List[str], wanted: str) -> bool:
    """True if any domain is `wanted` or a subdomain of it
    (`ietf.org` matches `mail.ietf.org`, not `notietf.org`)."""
    wanted = normalise_domain(wanted)
    return bool(wanted) and any(
        d == wanted or d.endswith("." + wanted) for d in domains
    )


def normalise_domain(value: str) -> str:
    """The bare domain in what a caller typed: `@ietf.org`, `*.ietf.org`,
    `https://www.ietf.org/x`, `chair@ietf.org` and `ietf.org.` all reduce to a
    domain."""
    domain = value.strip().lower().split("://", 1)[-1].split("/", 1)[0]
    return domain.rsplit("@", 1)[-1].lstrip("*.").strip(".")


#: Headings of the people digest tables that list each actor once. Leadership
#: and author tables repeat people from these, and role accounts are not
#: participants, so neither is counted.
_ACTOR_HEADINGS = ("## Active on both", "## Mailing list only", "## GitHub only")


def _people_filter_note(
    pairs: "List[tuple[Section, Section]]", filters: Dict[str, Any]
) -> str:
    """One line saying how much of the people digest the `org=` /
    `email_domain=` filter could not see, so a short result is not read as
    "nobody else works there". `matched` counts every row the filters
    accept; `shown` is what `limit` left of them."""
    total = matched = shown = no_org = no_domain = 0
    for before, after in pairs:
        if not before.heading.startswith(_ACTOR_HEADINGS):
            continue
        total += len(before.rows)
        shown += len(after.rows)
        for row in before.rows:
            matched += _row_matches(row, before.columns, "people", filters)
            affiliation = _row_field(row, before.columns, "affiliation")
            no_org += not _SOURCE_MARK_RE.sub("", affiliation).strip()
            no_domain += not _row_domains(row, before.columns)
    if not total:
        return "_This digest has no participant tables to filter._\n"
    parts = []
    if filters.get("org"):
        parts.append(
            f"{no_org} of {total} carry no affiliation signal (blank, or no "
            "draft / GitHub source) and cannot match `org=`, which looks "
            "at the leading (most recent) affiliation only"
        )
    if filters.get("email_domain"):
        parts.append(
            f"{no_domain} of {total} have no email address recorded and "
            "cannot match `email_domain=`"
        )
    trimmed = f" ({shown} shown, cut by `limit`)" if shown < matched else ""
    return (
        f"_{matched} of {total} participant rows match the filters{trimmed}; "
        "leadership, author and role-account rows are not counted. "
        + "; ".join(parts)
        + ". A short result reflects what is recorded, not who else is there._\n"
    )


def filter_rows(section: Section, kind: str, filters: Dict[str, Any]) -> Section:
    """Return a new Section with rows filtered per kind-specific rules."""
    keep: List[List[str]] = []
    for row in section.rows:
        if not _row_matches(row, section.columns, kind, filters):
            continue
        keep.append(row)
    # `sort="activity"` ranks by message / comment count (heat) instead of
    # the digest's default recency order — applied before the limit so the
    # top-N are the busiest, not the newest. Stable, so ties keep recency.
    if filters.get("sort") == "activity":
        keep = sorted(
            keep,
            key=lambda r: _activity_count(r, section.columns, kind),
            reverse=True,
        )
    limit = filters.get("limit")
    if isinstance(limit, int) and limit >= 0:
        keep = keep[:limit]
    return Section(section.heading, section.columns, keep)


def _row_matches(  # noqa: PLR0911
    row: List[str], columns: List[str], kind: str, filters: Dict[str, Any]
) -> bool:
    if kind in ("issues", "pulls"):
        state = filters.get("state")
        if state:
            cell = _row_field(row, columns, "state").lower()
            # The pulls digest records the verbatim GitHub state, which
            # for a PR is OPEN / CLOSED / MERGED. `state="closed"` has to
            # mean "resolved" there — otherwise the overwhelmingly common
            # outcome (merged) is invisible to the obvious filter. Ask for
            # `state="merged"` to separate the two.
            wanted = state.lower()
            if kind == "pulls" and wanted == "closed":
                if cell not in ("closed", "merged"):
                    return False
            elif cell != wanted:
                return False
        label = filters.get("label")
        if label and label.lower() not in _row_field(row, columns, "labels").lower():
            return False
        author = filters.get("author")
        if author and author.lower() not in _row_field(row, columns, "author").lower():
            return False
    elif kind == "threads":
        since = filters.get("since")
        until = filters.get("until")
        last = _parse_date_cell(_row_field(row, columns, "last"))
        if since and (not last or last < since):
            return False
        if until and (not last or last > until):
            return False
        min_msgs = filters.get("min_messages")
        if isinstance(min_msgs, int):
            count_cell = _row_field(row, columns, "msgs") or _row_field(
                row, columns, "messages"
            )
            try:
                if int(count_cell) < min_msgs:
                    return False
            except ValueError:
                return False
        # Subject substring filter — case-insensitive. The headline use
        # case is WGs that don't tag GitHub issues but cluster topics
        # via mailing-list subject lines (TLS does this with `[mlkem]`,
        # `[ech]`, etc.). `read_digest("threads", subject="mlkem")`
        # then surfaces every thread whose subject contains that token.
        subject_filter = filters.get("subject")
        if subject_filter:
            if (
                subject_filter.lower()
                not in _row_field(row, columns, "subject").lower()
            ):
                return False
    elif kind == "people":
        role = filters.get("role")
        if role and role.lower() not in _row_field(row, columns, "roles").lower():
            return False
        org = filters.get("org")
        if org:
            if org.lower() not in _leading_org(row, columns).lower():
                return False
        domain = filters.get("email_domain")
        if domain and not _domain_matches(_row_domains(row, columns), domain):
            return False
        min_msgs = filters.get("min_messages")
        if isinstance(min_msgs, int):
            count_cell = _row_field(row, columns, "msgs") or _row_field(
                row, columns, "messages"
            )
            try:
                if int(count_cell) < min_msgs:
                    return False
            except ValueError:
                # No msgs column on this table (e.g. leadership) → exclude
                return False
    elif kind == "timeline":
        # Timeline rows aren't tables — they're bullet lines. Filtering
        # is handled in query_digest below.
        return True
    return True


def render_section(section: Section) -> str:
    """Render a Section back to markdown."""
    out: List[str] = []
    if section.heading:
        out.append(section.heading)
        out.append("")
    if not section.columns or not section.rows:
        return "\n".join(out) + "\n"
    out.append("| " + " | ".join(section.columns) + " |")
    out.append("|" + "|".join("---" for _ in section.columns) + "|")
    for row in section.rows:
        # Pad or trim to match column count, defensively.
        padded = (row + [""] * len(section.columns))[: len(section.columns)]
        out.append("| " + " | ".join(padded) + " |")
    out.append("")
    return "\n".join(out) + "\n"


# --- Timeline (bullet-list, not table) -------------------------------------


_TIMELINE_BULLET_RE = re.compile(
    r"^- \*\*(?P<date>\d{4}-\d{2}-\d{2})\*\* — (?P<rest>.+)$"
)


#: Kinds the digest writer gives to routine machine-generated rows.
_MECHANICAL_KINDS = frozenset({"draft-published", "ballot"})


def _load_kinds(path: str, text: str) -> Optional[List[str]]:
    """The per-row kinds beside a timeline digest, if they describe this text.

    The sidecar is replaced after the digest, so a crash or a read in between
    can pair a new digest with an old sidecar; the hash catches that even when
    the row counts agree. Caches written before the sidecar existed, and any
    mismatch, return None and fall back to matching row text.
    """
    try:
        with open(digest_kinds_path(path), "r", encoding="utf-8") as fh:
            sidecar = json.load(fh)
        kinds = sidecar.get("kinds")
        fingerprint = sidecar.get("sha256")
    except (OSError, ValueError, AttributeError):
        return None
    rows = sum(1 for line in text.splitlines() if _TIMELINE_BULLET_RE.match(line))
    if (
        isinstance(kinds, list)
        and len(kinds) == rows
        and fingerprint == digest_fingerprint(text)
    ):
        return [str(k) for k in kinds]
    return None


def _filter_timeline(
    text: str, filters: Dict[str, Any], kinds: Optional[List[str]] = None
) -> str:
    """Apply since / until / kind / limit to a timeline digest body.

    `kinds` is the writer's kind for each row, in order; without it the
    kind and mechanical filters fall back to matching substrings of the row.

    Timeline rows are bullets like
        - **2026-04-19** — Issue #160 closed: "…"
    grouped under `## YYYY` headings. We keep matching bullets and
    drop headings that end up empty.
    """
    since = filters.get("since")
    until = filters.get("until")
    event_kind = str(filters.get("event_kind") or "").lower()
    exclude_mechanical = filters.get("exclude_mechanical")
    limit = filters.get("limit")

    lines: List[str] = []
    kept_per_year: Dict[str, List[str]] = {}
    current_year: Optional[str] = None
    preamble_done = False
    preamble: List[str] = []
    row_index = -1

    for line in text.splitlines():
        match = re.match(r"^## (\d{4})\s*$", line)
        if match:
            current_year = match.group(1)
            kept_per_year.setdefault(current_year, [])
            preamble_done = True
            continue
        if not preamble_done:
            preamble.append(line)
            continue
        if current_year is None:
            continue
        bullet = _TIMELINE_BULLET_RE.match(line)
        if not bullet:
            continue
        row_index += 1
        row_kind = kinds[row_index] if kinds else None
        date = bullet.group("date")
        rest = bullet.group("rest")
        if since and date < since:
            continue
        if until and date > until:
            continue
        if exclude_mechanical and (
            row_kind in _MECHANICAL_KINDS
            if row_kind
            else is_mechanical_timeline_event(rest)
        ):
            continue
        if event_kind and row_kind:
            if row_kind != event_kind:
                continue
        elif event_kind:
            # Map our event kinds to substrings that distinguish them.
            kind_markers: Dict[str, Union[str, Tuple[str, ...]]] = {
                # The I-D Action row ends "published · <thread link>"; RFC
                # publication rows ("published as RFC") have no link.
                "draft-published": " published · ",
                "issue-opened": "opened",
                "issue-closed": "closed",
                # The timeline writer renders a session as its label
                # ("IETF 125 meeting"), not "meeting held" — the old marker
                # matched nothing. "meeting" catches IETF sessions; interim
                # labels ("Interim 2026 #01") carry no common token, so those
                # are not reliably matchable via substring.
                "meeting": "meeting",
                "wglc": "Last Call",
                # Datatracker governance titles; the group-event and
                # document-event ones are fixed phrases in
                # `datatracker_history`, ballots render "doc: AD → position".
                "chair-appointed": "Chair appointed",
                "chair-departed": "Chair stepped down",
                "charter-approved": ("charter approved", "charter changed"),
                "group-state": "Group state",
                "doc-adopted": "adopted by WG",
                "doc-iesg": ("submitted to IESG", "approved by IESG"),
                "doc-rfc": "published as RFC",
                "doc-lc": "IETF Last Call announced",
                "doc-wglc": ("entered WG Last Call", "entered RG Last Call"),
                "ballot": "→",
                "adoption-call": "adoption",
            }
            marker = kind_markers.get(event_kind, event_kind)
            markers = (marker,) if isinstance(marker, str) else marker
            if not any(m.lower() in rest.lower() for m in markers):
                continue
        kept_per_year[current_year].append(line)

    # Apply limit globally (newest first across all years).
    if isinstance(limit, int) and limit >= 0:
        total = 0
        for year in sorted(kept_per_year, reverse=True):
            bullets = kept_per_year[year]
            allowed = max(0, limit - total)
            kept_per_year[year] = bullets[:allowed]
            total += len(kept_per_year[year])

    lines.extend(preamble)
    for year in sorted(kept_per_year, reverse=True):
        bullets = kept_per_year[year]
        if not bullets:
            continue
        lines.append(f"## {year}")
        lines.append("")
        lines.extend(bullets)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def timeline_rows(path: str, limit: int) -> List[Tuple[str, Optional[str]]]:
    """The first `limit` rows of a timeline digest, newest first, as
    `(row text, kind)`; the kind is None when the digest has no usable sidecar."""
    if not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    kinds = _load_kinds(path, text)
    out: List[Tuple[str, Optional[str]]] = []
    for line in text.splitlines():
        if not _TIMELINE_BULLET_RE.match(line):
            continue
        if len(out) >= limit:
            break
        out.append((line[2:].strip(), kinds[len(out)] if kinds else None))
    return out


# --- Public entry point ----------------------------------------------------


def query_digest(path: str, kind: str, **filters: Any) -> str:
    """Read a digest file from `path` and return a filtered markdown view.

    If no filters are supplied the file is returned verbatim — same
    behaviour as the previous read_digest implementation.
    """
    if not os.path.isfile(path):
        return ""
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()

    # Strip filter args that weren't actually specified.
    active = {k: v for k, v in filters.items() if v not in (None, "", -1)}
    if not active:
        return text

    if kind == "timeline":
        wants_kinds = "event_kind" in active or "exclude_mechanical" in active
        return _filter_timeline(
            text, active, _load_kinds(path, text) if wants_kinds else None
        )
    if kind == "index":
        # Index has no per-row filters; just return as-is.
        return text

    # Table-based digests: parse, filter, re-render. Preserve any
    # non-table prose (e.g. the title / preamble paragraph at the top
    # of the digest) by emitting it ahead of the filtered tables.
    sections = parse_md_tables(text)
    out_parts: List[str] = []
    preamble = _extract_preamble(text)
    if preamble:
        out_parts.append(preamble.rstrip() + "\n")
    pairs: "List[tuple[Section, Section]]" = []
    for section in sections:
        filtered = filter_rows(section, kind, active)
        pairs.append((section, filtered))
        if not filtered.rows and section.rows:
            # Filter eliminated the table entirely; drop the heading
            # so the agent isn't looking at empty headers.
            continue
        out_parts.append(render_section(filtered))
    # Filters were active (the no-filter case returned `text` above), so a
    # falsy `out_parts` means the filter legitimately matched nothing — return
    # the empty result, never the full unfiltered digest.
    if kind == "people" and (active.get("org") or active.get("email_domain")):
        out_parts.append(_people_filter_note(pairs, active))
    return "\n".join(out_parts)


def _extract_preamble(text: str) -> str:
    """Return the leading prose (title + description) before the first
    table or sub-heading.

    Stops at whichever comes first: a level-2+ heading (`## …`) or a
    table row (`| … |`). The table boundary matters for digests whose
    single table sits directly under the `# ` title with no intervening
    `## ` heading (threads, people): without it the whole *unfiltered*
    table is swallowed into the preamble and then re-emitted alongside
    the filtered copy — duplicating the output and burying the `limit` /
    `since` filtering that was applied only to the second copy.
    """
    out: List[str] = []
    for line in text.splitlines():
        head = _HEADING_RE.match(line)
        if (head and len(head.group(1)) >= 2) or line.lstrip().startswith("|"):
            break
        out.append(line)
    return "\n".join(out)
