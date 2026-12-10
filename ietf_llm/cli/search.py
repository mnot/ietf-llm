#!/usr/bin/env python
# PYTHON_ARGCOMPLETE_OK
"""`ietf-llm search <name> <query>` — query the embedding index.

Also installed as `ietf-llm-search`, the command's original name."""

from __future__ import annotations

import argparse
import sys

from .. import __version__
from .completion import maybe_autocomplete, set_wg_completer
from ..config import check as config_check
from ..embeddings import embed_query, index_model, search, stale_files
from ..log import Verbosity, graceful_keyboard_interrupt
from ..pathglob import like_refusal
from ..store.corpus import get_corpus_store


@graceful_keyboard_interrupt
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Semantic search over a gathered corpus."
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    add_search_arguments(parser)
    maybe_autocomplete(parser)
    sys.exit(run(parser.parse_args()))


def add_search_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of `ietf-llm-search` and `ietf-llm search`."""
    wg_arg = parser.add_argument(
        "wg", metavar="NAME", help="Corpus name (e.g. 'httpbis')"
    )
    set_wg_completer(wg_arg)
    parser.add_argument("query", help="Search query (natural language)")
    parser.add_argument(
        "-k", "--top", type=int, default=10, help="Number of hits (default: 10)"
    )
    parser.add_argument(
        "--format",
        choices=("text", "tsv"),
        default="text",
        help="Output format (default: text)",
    )
    parser.add_argument(
        "--file",
        metavar="GLOB",
        help="Only consider chunks whose file path matches this glob "
        "(e.g. 'threads/*' or 'issues/*').",
    )
    parser.add_argument(
        "--since",
        metavar="ISO_DATE",
        help="Only consider chunks dated on or after this date "
        "(e.g. 2026-01-01). Applies to mailing-list and GitHub chunks; "
        "windowed draft chunks have no date and are excluded.",
    )
    parser.add_argument(
        "--until",
        metavar="ISO_DATE",
        help="Only consider chunks dated on or before this date.",
    )
    parser.add_argument("--quiet", "-q", action="store_true")


def run(args: argparse.Namespace) -> int:
    """Run a search from parsed `args`; returns the exit status."""
    config_check.enforce(config_check.check())
    refusal = like_refusal(args.file, "--file")
    if refusal:
        print(refusal.replace("**", ""), file=sys.stderr)
        return 2

    verbosity = Verbosity.QUIET if args.quiet else Verbosity.STATUS
    model = index_model(args.wg)
    q_vec = embed_query(model, args.query, verbosity, corpus=args.wg) if model else None
    if model is not None and q_vec is None:
        print(f"(the query could not be embedded with `{model}`)", file=sys.stderr)
        return 1
    hits = search(
        args.wg,
        args.query,
        k=args.top,
        file_pattern=args.file,
        since=args.since,
        until=args.until,
        verbose=verbosity,
        q_vec=q_vec,
        q_model=model,
    )

    if not hits:
        print("(no results)", file=sys.stderr)
        return 1
    # A file rewritten since it was indexed has a stored range that points at
    # other text, so it is not printed.
    cache = get_corpus_store().materialised_cache_dir(args.wg)
    stale = (
        stale_files(args.wg, cache, [h.file for h in hits if h.start_line is not None])
        if cache
        else set()
    )

    if args.format == "tsv":
        for hit in hits:
            lines = (
                f"L{hit.start_line}-{hit.end_line}"
                if hit.start_line is not None and hit.file not in stale
                else "L?"
            )
            print(
                f"{hit.score:.3f}\t{hit.file}\t{hit.chunk_idx}\t"
                f"{lines}\t{hit.title}\t{hit.snippet}"
            )
        return 0

    for i, hit in enumerate(hits, 1):
        if hit.file in stale:
            lines = "lines omitted: file changed since indexing"
        elif hit.start_line is not None:
            lines = f"L{hit.start_line}-{hit.end_line}"
        else:
            lines = "lines unknown (legacy index; run --embed --rebuild-embeddings)"
        print(
            f"[{i}] score={hit.score:.3f}  {hit.file}  (chunk {hit.chunk_idx}, {lines})"
        )
        print(f"    {hit.title}")
        print(f"    {hit.snippet}")
        print()
    return 0
