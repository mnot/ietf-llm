"""Cross-reference GitHub issues and pull requests cited in messages.

Mail cites issues and PRs constantly, often without a URL ("PR #3401",
"#2841"), and the corpus usually has both sides gathered, but nothing
joined them. This scans the per-thread, per-issue and per-PR files for
references, resolves each to the gathered `issues/` or `pulls/` file, and
renders `digests/item_citations.md`, read by `find_citations` (given
`owner/repo#N`) and by `get_issue` ("Cited in").

Detection rules:

- A GitHub issue / PR URL names its repo outright. One for a repo or item
  not gathered here is still listed, as not gathered. So does the
  `owner/repo#N` shorthand, but only for a gathered repo: elsewhere it is
  as likely to be a path fragment.
- A bare `#N` (also `PR #N`, `issue #N`) counts only in a thread file — in
  an issue or PR its repo is known, which is a separate problem — and only
  when exactly one gathered item N was opened on or before the message and
  last updated no more than `WINDOW_DAYS` before it (`LONG_WINDOW_DAYS`
  for N from `LONG_WINDOW_FROM` up). Without that window, numbers collide
  with repos that aren't gathered, and with counters ("#4 of 5"). A `#N`
  after a label word ("section #5", "Comment #4", "slide #8") isn't one.
  A bare `#N` also yields to the message's URLs: when the message links
  an issue or PR numbered N in another repo, the `#N` is that link's text
  (digest mail wraps the URL onto the next line). `issue N` / `PR N`
  without a `#` are mostly noise ("Digest, Vol 29, Issue 50") and are not
  matched at all.
- Subjects repeat on every reply, so they aren't scanned as body text.
  Instead the thread's first message's `_Subject:_` gives one edge,
  marked `[subject]`: what the thread is about, usually GitHub
  notification mail mirrored to the list (`Re: Title (#3410)`). That mail
  tags the subject `[owner/repo]` and ends it `(#N)`, `(Issue #N)` or
  `(PR #N)`; with a tag, only that last item is what the thread is about.
  A tag is a gathered repo, or one whose name has a letter, so `[HTTP/2]`
  and `[HTTP/1.1]` are not tags.
- Only message sections are scanned (not a file's title, header or
  outline), and not quoted (`> `) lines.
- Messages from bots are skipped. The weekly repository activity digest
  lists every active item, which says no more than the item's own file
  does, and was three quarters of all citations before it was left out.
- Dedupe per (file, chunk_idx, item); an item never cites itself. The
  first message's body citing what its subject names is the same
  citation, so only the `[subject]` edge is kept.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, Iterator, List, Optional, Set, Tuple

from ...atomicio import atomic_open
from ...formats.item_refs import (
    GITHUB_ITEM_URL_RE,
    HEADER_LINES,
    ITEM_CITATIONS_DIGEST,
    NOT_GATHERED,
    SUBJECT_MARK,
    item_ref,
    parse_date,
    parse_item_header,
)
from ...formats.mail_threads import THREAD_MSG_HEADER_RE
from ...log import LogLevel, Verbosity, log
from ...people.names import is_bot_name
from ...paths import (
    digest_path,
    issues_dir,
    iter_thread_issue_md_files,
    pulls_dir,
    remove_stale_digest,
)

#: How long after an item's last update a bare `#N` may still cite it.
WINDOW_DAYS = 60
#: The longer window for `#N` from `LONG_WINDOW_FROM` up. Small numbers
#: are also list labels ("#2 seems odd", "Issue #1:"), and these still
#: match the item that shares the number long after it went quiet.
LONG_WINDOW_DAYS = 120
LONG_WINDOW_FROM = 20


def window_days(number: int) -> int:
    """How long after its item's last update a bare `#number` may cite it."""
    return LONG_WINDOW_DAYS if number >= LONG_WINDOW_FROM else WINDOW_DAYS


#: Issue / PR number → the repos (lowercased) a message links it in.
Linked = Dict[int, Set[str]]

_SECTION_RE = re.compile(r"^### \[(?P<idx>\d+)\] (?P<date>\S+)?")
_SUBJECT_RE = re.compile(r"^_Subject:_\s*(?P<subject>.*?)\s*$")
_ANY_URL_RE = re.compile(r"https?://\S+")
# `#N` not inside a word, an entity (`&#38;`) or a path, but `PR#N` too.
_BARE_RE = re.compile(
    r"(?:(?<=\bPR)|(?<=\bissue)|(?<![\w#&/]))#(?P<num>\d{1,6})\b(?!\s+of\s+\d)",
    re.IGNORECASE,
)
# Words that make `#N` a label, not an item: "section #5", "Comment #4:",
# "slide #8", "table #24" (hackathon tables), "PKCS #11".
_LABEL_WORD_RE = re.compile(
    r"\b(?:section|sec\.?|comments?|points?|concerns?|objections?|options?"
    r"|slides?|tables?|pkcs)\s*$",
    re.IGNORECASE,
)
_SUBJECT_REPO_RE = re.compile(r"\[(?P<repo>[A-Za-z0-9-]+/(?P<name>[A-Za-z0-9_.-]+))\]")
_NOTIFY_SUFFIX_RE = re.compile(
    r"\((?:(?:Issue|PR)\s+)?#(?P<num>\d{1,6})\)\s*$", re.IGNORECASE
)
# `owner/repo#N`: GitHub owners are letters, digits and hyphens.
_SHORTHAND_RE = re.compile(
    r"(?<![\w./-])(?P<owner>[A-Za-z0-9-]+)/(?P<repo>[A-Za-z0-9_.-]+)#(?P<num>\d{1,6})\b"
)


@dataclass(frozen=True)
class GithubItem:
    """A gathered issue or PR — the resolution target of a reference."""

    repo: str  # owner/repo, as gathered
    number: int
    file: str  # path relative to the corpus root
    title: str
    opened: Optional[date]
    updated: Optional[date]


@dataclass
class ItemCitation:
    """One reference to an issue or PR from a message."""

    src_file: str
    src_chunk_idx: int
    subject: bool  # from the thread's first subject: what it is about
    ref: str  # `owner/repo#N`; the gathered repo's spelling when resolved
    context: str  # ~120-char excerpt, single line
    target: Optional[GithubItem]  # None → not gathered here


class ItemIndex:
    """The gathered issues and PRs, by repo and by number."""

    def __init__(self) -> None:
        self.items: Dict[Tuple[str, int], GithubItem] = {}
        self.by_number: Dict[int, List[GithubItem]] = {}
        self.repos: Dict[str, str] = {}  # lowercased → as gathered

    def add(self, item: GithubItem) -> None:
        self.items[(item.repo.lower(), item.number)] = item
        self.by_number.setdefault(item.number, []).append(item)
        self.repos.setdefault(item.repo.lower(), item.repo)

    def explicit(self, repo: str, number: int) -> Tuple[str, Optional[GithubItem]]:
        """`(ref, target)` for an item named with its repo."""
        target = self.items.get((repo.lower(), number))
        if target is not None:
            return item_ref(target.repo, number), target
        return item_ref(self.repos.get(repo.lower(), repo.lower()), number), None

    def bare(self, number: int, when: Optional[date]) -> Optional[GithubItem]:
        """The one gathered item a bare `#number` sent on `when` can mean:
        the only item N whose window holds `when`."""
        if when is None:
            return None
        candidates = [
            item
            for item in self.by_number.get(number, [])
            if item.opened is not None
            and item.updated is not None
            and item.opened
            <= when
            <= item.updated + timedelta(days=window_days(number))
        ]
        return candidates[0] if len(candidates) == 1 else None


def _read(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def build_index(cache_dir: str) -> ItemIndex:
    """Index every gathered issue and PR file by its header."""
    index = ItemIndex()
    for root in (issues_dir(cache_dir), pulls_dir(cache_dir)):
        if not os.path.isdir(root):
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in sorted(filenames):
                stem, ext = os.path.splitext(name)
                if ext != ".md" or not stem.isdigit():
                    continue
                path = os.path.join(dirpath, name)
                header = parse_item_header(_read(path).splitlines()[:HEADER_LINES])
                if header is None:
                    continue
                index.add(
                    GithubItem(
                        repo=header.repo,
                        number=int(stem),
                        file=os.path.relpath(path, cache_dir),
                        title=header.title,
                        opened=header.opened,
                        updated=header.updated,
                    )
                )
    return index


def _excerpt(line: str, start: int, end: int) -> str:
    return " ".join(line[max(0, start - 40) : min(len(line), end + 80)].split())


def _blank_urls(line: str) -> str:
    return _ANY_URL_RE.sub(lambda m: " " * len(m.group(0)), line)


def _explicit_refs(line: str, index: ItemIndex) -> Iterator[Tuple[str, int, int, int]]:
    """`(owner/repo, N, start, end)` for each URL on the line, and each
    `owner/repo#N` shorthand naming a gathered repo."""
    for match in GITHUB_ITEM_URL_RE.finditer(line):
        repo = f"{match.group('owner')}/{match.group('repo')}"
        yield repo, int(match.group("num")), match.start(), match.end()
    for match in _SHORTHAND_RE.finditer(_blank_urls(line)):
        repo = f"{match.group('owner')}/{match.group('repo')}"
        if repo.lower() in index.repos:
            yield repo, int(match.group("num")), match.start(), match.end()


def _line_refs(
    line: str,
    index: ItemIndex,
    bare_when: Optional[date],
    bare: bool,
    linked: Linked,
) -> Iterator[Tuple[str, Optional[GithubItem], str]]:
    """`(ref, target, context)` for each reference on one body line. A
    bare `#N` is dropped when the message links N in another repo."""
    for repo, number, start, end in _explicit_refs(line, index):
        ref, target = index.explicit(repo, number)
        yield ref, target, _excerpt(line, start, end)
    if not bare:
        return
    blanked = _blank_urls(line)
    for match in _BARE_RE.finditer(blanked):
        number = int(match.group("num"))
        if _LABEL_WORD_RE.search(blanked[: match.start()]):
            continue
        target = index.bare(number, bare_when)
        if target is not None and linked.get(number, {target.repo.lower()}) == {
            target.repo.lower()
        }:
            yield (
                item_ref(target.repo, number),
                target,
                _excerpt(line, match.start(), match.end()),
            )


def _subject_refs(
    subject: str, index: ItemIndex, when: Optional[date], linked: Linked
) -> Iterator[Tuple[str, Optional[GithubItem]]]:
    """References in a thread's first subject. With a `[owner/repo]` tag
    (GitHub notification mail) the trailing `(#N)` names the item and no
    other bare `#N` counts."""
    tag = _repo_tag(subject, index)
    for ref, target, _context in _line_refs(
        subject, index, when, bare=tag is None, linked=linked
    ):
        yield ref, target
    suffix = _NOTIFY_SUFFIX_RE.search(subject)
    if tag is not None and suffix is not None:
        yield index.explicit(tag, int(suffix.group("num")))


def _repo_tag(subject: str, index: ItemIndex) -> Optional[str]:
    """The first `[owner/repo]` tag that is a gathered repo or has a
    letter in its name (`[HTTP/2]` is not a repo)."""
    for match in _SUBJECT_REPO_RE.finditer(subject):
        repo = match.group("repo")
        if repo.lower() in index.repos or re.search(r"[A-Za-z]", match.group("name")):
            return repo
    return None


def _linked_numbers(lines: List[str], index: ItemIndex) -> Dict[int, Linked]:
    """chunk_idx → {number: repos} for the explicit issue / PR references
    its message has, on the lines `_scan_file` reads. Repos are lowercased."""
    out: Dict[int, Linked] = {}
    chunk = 0
    for line in lines:
        section = _SECTION_RE.match(line)
        if section:
            chunk = int(section.group("idx"))
        elif chunk and not line.lstrip().startswith(">"):
            for repo, number, _start, _end in _explicit_refs(line, index):
                linked = out.setdefault(chunk, {})
                linked.setdefault(number, set()).add(repo.lower())
    return out


def _scan_file(text: str, relpath: str, index: ItemIndex) -> List[ItemCitation]:
    """Scan one thread / issue / PR file, deduped per (chunk, item)."""
    is_thread = relpath.startswith("threads/")
    seen: Set[Tuple[int, bool, str]] = set()
    out: List[ItemCitation] = []

    def add(
        chunk: int, subject: bool, ref: str, target: Optional[GithubItem], ctx: str
    ) -> None:
        key = (chunk, subject, ref.lower())
        if key in seen or (target is not None and target.file == relpath):
            return
        seen.add(key)
        out.append(ItemCitation(relpath, chunk, subject, ref, ctx, target))

    lines = text.splitlines()
    linked_by_chunk = _linked_numbers(lines, index)
    chunk = 0
    when: Optional[date] = None
    linked: Linked = {}
    from_bot = False
    for line in lines:
        section = _SECTION_RE.match(line)
        if section:
            chunk = int(section.group("idx"))
            when = parse_date(section.group("date") or "")
            linked = linked_by_chunk.get(chunk, {})
            header = THREAD_MSG_HEADER_RE.match(line)
            from_bot = header is not None and is_bot_name(header.group("sender"))
            continue
        if chunk == 0 or from_bot or line.lstrip().startswith(">"):
            continue
        subject = _SUBJECT_RE.match(line)
        if subject:
            if is_thread and chunk == 1:
                text_ = subject.group("subject")
                for ref, target in _subject_refs(text_, index, when, linked):
                    add(chunk, True, ref, target, " ".join(text_.split())[:120])
            continue
        for ref, target, ctx in _line_refs(line, index, when, is_thread, linked):
            add(chunk, False, ref, target, ctx)
    about = {c.ref.lower() for c in out if c.subject}
    return [
        c
        for c in out
        if c.subject or c.src_chunk_idx != 1 or c.ref.lower() not in about
    ]


def scan_item_citations(
    cache_dir: str,
    verbose: Verbosity = Verbosity.STATUS,
) -> List[ItemCitation]:
    """Walk threads/, issues/ and pulls/, resolving every issue / PR
    reference against the gathered items. Stable order (source, chunk)."""
    index = build_index(cache_dir)
    out: List[ItemCitation] = []
    n_files = 0
    for path, relpath in iter_thread_issue_md_files(cache_dir):
        n_files += 1
        out.extend(_scan_file(_read(path), relpath, index))
    out.sort(key=lambda c: (c.src_file, c.src_chunk_idx, c.subject, c.ref))
    n_resolved = sum(1 for c in out if c.target)
    log(
        f"Scanned {n_files} thread / issue file(s); found {len(out)} "
        f"issue / PR citation(s) ({n_resolved} resolved, "
        f"{len(out) - n_resolved} not gathered)",
        verbose,
        level=LogLevel.STATUS,
    )
    return out


def _ref_sort_key(ref: str) -> Tuple[str, int]:
    repo, _, number = ref.rpartition("#")
    return repo.lower(), int(number)


def write_item_citations_digest(
    cache_dir: str,
    citations: List[ItemCitation],
    verbose: Verbosity = Verbosity.STATUS,
) -> Optional[str]:
    """Render `digests/item_citations.md`, one section per cited item,
    gathered ones first. Returns the path, or None (dropping any stale
    digest) when there were no citations."""
    if not citations:
        remove_stale_digest(cache_dir, ITEM_CITATIONS_DIGEST)
        return None
    by_ref: Dict[str, List[ItemCitation]] = {}
    targets: Dict[str, Optional[GithubItem]] = {}
    for cit in citations:
        by_ref.setdefault(cit.ref, []).append(cit)
        targets[cit.ref] = cit.target
    resolved = sorted((r for r in by_ref if targets[r]), key=_ref_sort_key)
    external = sorted((r for r in by_ref if not targets[r]), key=_ref_sort_key)

    out_path = digest_path(cache_dir, ITEM_CITATIONS_DIGEST)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with atomic_open(out_path) as fh:
        fh.write("# GitHub issue and pull request citations\n\n")
        fh.write(
            f"_{len(resolved)} gathered issue(s) / PR(s) cited from this "
            f"corpus's threads, issues and PRs, and {len(external)} cited that "
            "aren't gathered here. A GitHub URL, `owner/repo#N` naming a "
            "gathered repo, or a `[owner/repo]` tag in a subject names the "
            "repo. A bare `#N` counts only in a thread, only when exactly one "
            "gathered item N was opened before the message and last updated "
            f"no more than {WINDOW_DAYS} days before it ({LONG_WINDOW_DAYS} "
            f"for N of {LONG_WINDOW_FROM} or more), and only when the "
            "message doesn't link an item N in another repo; otherwise it is "
            "left out, as are quoted lines and messages from bots (the weekly "
            f"activity digest). `{SUBJECT_MARK}` marks a thread whose "
            "first message's subject names the item: what it is about, "
            "counted once rather than on every reply._\n\n"
        )
        for ref in resolved + external:
            entries = by_ref[ref]
            target = targets[ref]
            noun = "citation" if len(entries) == 1 else "citations"
            status = "" if target else "not gathered, "
            fh.write(f"## `{ref}` ({status}{len(entries)} {noun})\n\n")
            if target is not None:
                title = f" — {target.title}" if target.title else ""
                fh.write(f"`{target.file}`{title}\n\n")
            else:
                fh.write(f"{NOT_GATHERED}\n\n")
            for cit in sorted(
                entries, key=lambda c: (c.src_file, c.src_chunk_idx, c.subject)
            ):
                where = SUBJECT_MARK if cit.subject else f"[chunk {cit.src_chunk_idx}]"
                fh.write(f"- `{cit.src_file}` {where} — _{cit.context}_\n")
            fh.write("\n")
    log(
        f"Wrote item-citations digest: {len(resolved)} gathered item(s), "
        f"{len(external)} not gathered",
        verbose,
        level=LogLevel.STATUS,
    )
    return out_path


def build_item_citations(
    cache_dir: str,
    verbose: Verbosity = Verbosity.STATUS,
) -> Optional[str]:
    """Scan the corpus and render `digests/item_citations.md` (the gather
    entry point). Returns the digest path, or None when nothing is cited."""
    return write_item_citations_digest(
        cache_dir, scan_item_citations(cache_dir, verbose=verbose), verbose=verbose
    )
