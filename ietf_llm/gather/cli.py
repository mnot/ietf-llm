"""Argument parsing for the `ietf-llm` gather CLI.

The flag surface lives in one focused module: `main()`, its subcommands and
the programmatic entry point (`run_gather`, used by the MCP gather runner) all
build the same fully-defaulted `GatherOptions` from it.
"""

from __future__ import annotations

import argparse
from dataclasses import fields
from typing import List

from .. import __version__
from ..cli.completion import set_wg_completer
from ..months import DEFAULT_MONTHS
from .options import GatherOptions


def gather_options(args: argparse.Namespace) -> GatherOptions:
    """The gather settings in parsed CLI `args`. The corpus name is empty
    when the CLI named none (`--all`, `--init`, the subcommands); the caller
    sets it per corpus."""
    names = {f.name for f in fields(GatherOptions)}
    values = {key: value for key, value in vars(args).items() if key in names}
    values["wg"] = getattr(args, "wg", None) or ""
    return GatherOptions(**values)


def parse_gather_argv(argv: List[str]) -> GatherOptions:
    """`GatherOptions` from a flag-form argv (`NAME [OPTIONS]`), parsed by
    `build_parser`. Unlike `ietf-llm`, it neither routes on subcommand names
    nor applies the CLI's checks on combinations of flags."""
    return gather_options(build_parser().parse_args(argv))


def build_parser() -> argparse.ArgumentParser:
    """Construct the parser for the flag form of `ietf-llm`: `ietf-llm NAME`,
    `--all`, `--list` and the other action flags. The subcommands
    (`cli.commands`) reuse its flag groups.

    The programmatic entry point (`run_gather`, used by the MCP gather runner)
    turns a CLI-style argv into options through it too, so there is one
    source of truth for the flag surface and its defaults.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Gather an IETF corpus — a Working Group / RG / editorial WG / "
            "BoF, a mailing list, or a custom set of drafts — into the "
            "local cache (~/.cache/ietf-llm/<name>/)."
        )
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    wg_arg = parser.add_argument(
        "wg",
        nargs="?",
        metavar="NAME",
        help="Corpus to gather: a Working Group / Research Group / "
        "editorial WG / BoF shortname (e.g. 'httpbis'), a mailing list "
        "(e.g. 'last-call'), or a custom label given explicit sources. "
        "Optional when using --install-skills or --all.",
    )
    # Tab-completes already-gathered WG shortnames from the cache.
    set_wg_completer(wg_arg)
    parser.add_argument(
        "--list",
        action="store_true",
        dest="list_wgs",
        help="List the corpora already cached under ~/.cache/ietf-llm/ "
        "(with kind, status, last-gathered date, and subject), then exit. "
        "Does not gather.",
    )
    parser.add_argument(
        "--discover-github",
        action="store_true",
        dest="discover_github",
        help="Discover and print the GitHub repos worth tracking for a Working "
        "Group (Datatracker-org repos with draft sources + an active issue "
        "tracker) and the matching `--github` flags, then exit. Writes nothing.",
    )
    parser.add_argument(
        "--completion",
        choices=("bash", "zsh", "fish"),
        metavar="SHELL",
        help="Print a shell tab-completion script for all ietf-llm "
        "commands (bash | zsh | fish), then exit. Enable with "
        'e.g. `eval "$(ietf-llm --completion zsh)"` in your shell rc. '
        "Completes cached corpus names for the `NAME` argument.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Refresh every gathered corpus the configured store knows about, "
        "using each one's persisted gather config. Mutually exclusive with a "
        "positional NAME argument; --clear-config and --clear-cache are refused in "
        "this mode. Exits non-zero if any corpus failed to gather.",
    )
    add_used_within(parser, legacy=True)
    parser.add_argument(
        "--init",
        action="store_true",
        dest="init_machine",
        help="Set this machine up without gathering anything: refresh the "
        "RFC-series metadata mirror and the effort catalog, install the full "
        "text of the RFC series from the seed store (about 285 MB, so "
        "`search_rfc_text` and `get_rfc_section` work), and sync the bundled "
        "skills. Every gather does all of this afterwards as housekeeping; "
        "this is for the machine that never gathers -- a read-only MCP "
        "deployment, or a first run before you have chosen a corpus. Then "
        "exits. Does not gather.",
    )
    parser.add_argument(
        "--install-skills",
        action="store_true",
        help="Install the bundled IETF skills into every supported agent "
        "harness detected on this machine (Claude Code, Codex, Gemini CLI, "
        "opencode) and exit. A convenience for the same skills you can install "
        "yourself from mnot/ietf-skill (their canonical home), whichever it "
        "publishes. Overwrites any existing copy. Does not gather.",
    )
    add_gather_arguments(parser)
    return parser


def add_used_within(parser: argparse.ArgumentParser, legacy: bool = False) -> None:
    """`--used-within`, for `refresh` and the `--all` it stands for."""
    lead = "With --all, refresh only" if legacy else "Refresh only"
    parser.add_argument(
        "--used-within",
        type=int,
        metavar="DAYS",
        dest="used_within",
        help=f"{lead} corpora read within the last DAYS days "
        "(by the MCP read tools). Corpora with no recorded access count from "
        "when they were first gathered, so a new corpus is not skipped. "
        "Lets a cron keep active corpora fresh without refreshing zombies.",
    )


def add_gather_arguments(
    parser: argparse.ArgumentParser, per_corpus: bool = True
) -> None:
    """The flags a gather takes, shared by `ietf-llm NAME`, `gather` and
    `refresh`. `per_corpus` adds `--clear-cache` and `--clear-config`, which
    a refresh of every corpus refuses."""
    parser.add_argument(
        "--github",
        action="append",
        metavar="OWNER/REPO",
        help="GitHub repo whose issues and pull requests should be gathered "
        "(repeat for multiple).",
    )
    parser.add_argument(
        "--draft",
        action="append",
        metavar="DRAFT-NAME",
        help="Internet-Draft to track in addition to the WG's auto-"
        "discovered documents (repeat for multiple). Version suffix "
        "is stripped — pass `draft-foo-bar` or `draft-foo-bar-07` and "
        "every revision (00..current) is gathered. Persisted; future "
        "runs without --draft pick up new revisions automatically.",
    )
    parser.add_argument(
        "--mailing-list",
        action="append",
        metavar="LIST",
        dest="mailing_list",
        help="Mailing list to sync, in addition to any the corpus "
        "auto-discovers (repeat for multiple). For a WG/RG you usually "
        "don't need this — its own list is discovered from Datatracker and "
        "synced automatically; use this only for *extra* lists the effort "
        "follows. Any list archived at mailarchive.ietf.org works — IETF, "
        "IRTF, or RFC-Editor — synced from the IETF IMAP mirror. A bare name "
        "or a full address; the domain is optional and ignored (`rswg`, "
        "`rswg@rfc-editor.org`). Persisted; future runs without "
        "--mailing-list still sync it.",
    )
    parser.add_argument(
        "--new-drafts",
        action="store_true",
        dest="new_drafts",
        help="Make this a 'new Internet-Drafts' subscription: gather every "
        "draft whose -00 was submitted within the --months window (the "
        "positional name is just a label). A rolling window — drafts that "
        "age out are pruned on re-gather. Persisted.",
    )
    parser.add_argument(
        "--author",
        metavar="PERSON",
        help="Make this a 'follow an author' corpus: gather every "
        "Internet-Draft authored by this person (the positional name is "
        "just a label). PERSON is an email (`mnot@mnot.net`, the "
        "unambiguous recommended form), a Datatracker person id, or an "
        'exact full name (`"Mark Nottingham"` — ambiguous names are '
        "listed). Drafts only — add --mailing-list to also follow "
        "specific lists. Persisted.",
    )
    parser.add_argument(
        "--add-mentioned-drafts",
        action="store_true",
        dest="add_mentioned_drafts",
        help="After gathering, scan the corpus's threads and issues for "
        "Internet-Drafts mentioned but not already present, and add them. "
        "Re-derived over the whole corpus each gather (backfills old "
        "mentions); sticky — once added, a draft stays. Persisted.",
    )
    parser.add_argument(
        "--include-related-drafts",
        action="store_true",
        dest="include_related_drafts",
        help="Also gather active `draft-<author>-<wg>-<topic>` drafts the "
        "WG follows but hasn't adopted (matches Datatracker's documents-"
        "page 'Related Internet-Drafts' section). Off by default — can "
        "be large for popular WGs. Persisted.",
    )
    # No effect: they only ever filtered the GitHub text dump, which gather no
    # longer writes. Accepted for one release so existing scripts don't break.
    for retired in ("--github-label", "--exclude-github-label"):
        parser.add_argument(retired, action="append", help=argparse.SUPPRESS)
    parser.add_argument(
        "--months",
        type=int,
        default=DEFAULT_MONTHS,
        help=f"Months of mailing list / meeting history to fetch "
        f"(default: {DEFAULT_MONTHS}). 0 means all history — an unbounded, slow "
        "gather, so it requires --force (and is refused with --new-drafts, "
        "which needs a bounded window).",
    )
    parser.add_argument(
        "--summarize",
        action="store_true",
        default=None,
        help="Add LLM-generated one-line summaries to digest files. "
        "Requires the `llm` package (https://llm.datasette.io/). This run "
        "only; `ietf-llm config set summarize true` saves it.",
    )
    parser.add_argument(
        "--summarize-model",
        metavar="MODEL",
        help="Model id for --summarize (defaults to `llm`'s configured "
        "default). This run only; `ietf-llm config set summarize_model MODEL` "
        "saves it.",
    )
    add_embed_arguments(parser)
    parser.add_argument(
        "--rebuild-embeddings",
        action="store_true",
        help="Drop and re-embed everything (instead of incrementally "
        "updating). Useful after a schema migration that adds a new "
        "per-chunk column.",
    )
    # No effect: gather no longer writes the raw/ dumps it suppressed. Accepted
    # for one release so existing scripts don't break.
    parser.add_argument("--no-raw", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--no-pdf",
        action="store_true",
        help="Don't keep slide-deck .pdf sources: still extract each "
        "deck's .pdf.txt (the served, indexed content), then drop the .pdf. "
        "Auto-enabled for MCP gathers and the cloud backend; local keeps them.",
    )
    add_seed_arguments(parser)
    parser.add_argument(
        "--refresh-base",
        action="store_true",
        help="Re-pull the seed base even when a local copy exists and is not "
        "stale, replacing it before freshening. Normally seeding only jumps a "
        "cold or stale-relative-to-the-snapshot corpus forward. This is an "
        "explicit override that pulls the snapshot as-is; if your window is "
        "wider or you carry extra sources, freshen re-fetches the difference.",
    )
    parser.add_argument(
        "--rfcs",
        action="store_true",
        help="Also download the WG's published RFC bodies into drafts/ and "
        "index them. Off by default: RFC metadata and full text are always "
        "available globally via search_rfc_index / get_rfc_info, so mirroring them into "
        "every corpus is wasted gather and embed time. The WG's RFC list "
        "still appears in the overview regardless.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-gather even if the corpus is within the freshness window "
        "(IETF_LLM_GATHER_MIN_INTERVAL, default 6h); overrides the debounce "
        "that otherwise skips a just-gathered corpus.",
    )
    if per_corpus:
        parser.add_argument(
            "--clear-cache",
            action="store_true",
            help="Wipe everything cached for this corpus -- its gathered files, its "
            "cached mailing-list mail, and (on the cloud backend) the copies held in "
            "the store -- and re-download. Mail older than --months can't be "
            "re-downloaded, so this discards it for good.",
        )
        parser.add_argument(
            "--clear-config",
            action="store_true",
            help="Clear the persisted configuration for this corpus.",
        )
    add_verbosity_arguments(parser)


def _persistence(save: bool, setting: str, flag: str) -> str:
    """How long a global flag's value lasts: `init` (`save`) keeps it, a
    gather uses it for that run and says how to keep it."""
    if save:
        return "Saved as the default for every corpus"
    return (
        f"This run only; `ietf-llm config set {setting}` "
        f"(or `ietf-llm init {flag}`) saves it"
    )


def add_embed_arguments(parser: argparse.ArgumentParser, save: bool = False) -> None:
    """`--no-embed`, `--embed` and `--embed-model`; `save` for `init`."""
    defer = (
        ""
        if save
        else "Use this to defer index work on the first gather, then re-run "
        "without the flag later. "
    )
    embed_group = parser.add_mutually_exclusive_group()
    embed_group.add_argument(
        "--no-embed",
        dest="no_embed",
        action="store_const",
        const=True,
        default=None,
        help="Skip building the semantic search index. By default the "
        "index is built on every gather (incremental — only new / changed "
        f"files are re-embedded). {defer}"
        f"{_persistence(save, 'no_embed true', '--no-embed')}.",
    )
    embed_group.add_argument(
        "--embed",
        dest="no_embed",
        action="store_const",
        const=False,
        help="Build the semantic search index, overriding a saved --no-embed "
        "(the default behaviour otherwise). "
        f"{_persistence(save, 'no_embed false', '--embed')}.",
    )
    parser.add_argument(
        "--embed-model",
        metavar="MODEL",
        help="Embedding model id. Defaults to a small local "
        "sentence-transformers model with no API key. "
        f"{_persistence(save, 'embed_model MODEL', '--embed-model MODEL')}.",
    )


def add_seed_arguments(parser: argparse.ArgumentParser, save: bool = False) -> None:
    """`--seed` and `--no-seed`; `save` for `init`."""
    parser.add_argument(
        "--seed",
        dest="seed",
        action="store_true",
        default=None,
        help="Seed from the public seed store, overriding a saved --no-seed. "
        f"{_persistence(save, 'seed_enabled true', '--seed')}. See --no-seed.",
    )
    parser.add_argument(
        "--no-seed",
        dest="seed",
        action="store_false",
        default=None,
        help="Don't seed from the public seed store, so the gather runs cold "
        "and offline. By default a gather of a covered corpus fetches a "
        "prebuilt snapshot over the network from the seed store "
        "(IETF_LLM_SEED_URL) and freshens it. "
        f"{_persistence(save, 'seed_enabled false', '--no-seed')}, which also "
        "stops `list_corpora` looking the catalog up there (issue #182).",
    )


def add_verbosity_arguments(parser: argparse.ArgumentParser) -> None:
    """`--quiet` and `--verbose`."""
    parser.add_argument(
        "--quiet", "-q", action="store_true", help="Only output errors."
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Detailed progress reporting."
    )
