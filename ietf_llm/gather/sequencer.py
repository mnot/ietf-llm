"""The gather sequencer: walk one corpus through the gather stages.

`_gather_one` classifies a corpus, merges its persisted config, and runs the
stages in order (charter → sources → digests → embed), populating
~/.cache/ietf-llm/<wg>/. `run_gather` is the programmatic entry (a CLI-style
`argv`), used by the MCP gather runner and the `gather.child` subprocess. The
`ietf-llm` CLI entry (`cli.main.main`) parses arguments and dispatches here.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional

from .. import config, paths
from ..atomicio import sweep_abandoned_dirs, sweep_stale_tmp
from ..config.registry import env_get
from ..net import http_metrics
from ..corpus import canonical
from ..config import service as service_config
from ..datatracker_api import lookup_group
from .digest import generate_digests
from .digest.timeline import write_timeline_digest
from ..embeddings import (
    DEFAULT_EMBED_MODEL,
    build_index,
    generate_topics,
    has_topics,
    index_reads_from_workspace,
    probe_index,
    topics_stale,
)
from ..freshness import (
    local_last_gathered,
    local_seed_source,
    parse_iso,
    record_created,
    record_gather,
)
from ..log import LogLevel, Verbosity, log
from ..months import DEFAULT_MONTHS, NEW_DRAFTS_UNBOUNDED, resolve_months
from ..paths import (
    DIR_RAW,
    INDEX_FILE_NAMES,
    get_cache_dir,
    get_index_dir,
    get_wg_file_cache_dir,
    is_synthetic_wg,
)
from ..people.build import build_registry
from ..people.digest import write_people_digest
from ..people.registry import Registry
from ..singletons.catalog import CATALOG_DIR
from ..singletons.groups import GROUPS_DIR
from ..singletons.rfcs import RFC_DIR
from ..store.corpus import store_capabilities
from .cli import parse_gather_argv
from .debounce import (
    GatheredAt,
    cli_debounce_skip,
    degraded_window_hours,
    gather_min_interval_hours,
    record_degraded,
)
from .lifecycle import GatherOutcome, clear_local_state
from .options import GatherOptions
from .plan import _gather_plan_summary
from .sources import datatracker
from .sources.author import fetch_author_draft_names, resolve_person
from .sources.charter import process_charter
from .sources.citations import (
    citation_counts,
    scan_citations,
    write_citations_digest,
)
from ..net.datatracker import DatatrackerUnavailable
from ..formats.drafts import normalize_draft_name
from .sources.drafts import (
    confirm_draft_names,
    fetch_current_revs,
    process_documents,
    process_extra_drafts,
    validate_draft_names,
)
from .sources.github import (
    download_github_archives,
    validate_github_repos,
)
from .sources.group_info import write_group_info
from .sources.issue_files import write_issue_files
from .sources.mail_threads import write_thread_files
from .sources.mbox import sync_mailing_list, validate_list_names
from .sources.meetings import process_attendance, process_meetings
from .sources.message_citations import build_message_citations
from .sources.pdf_extract import extract_all_pdfs
from .sources.pull_files import write_pull_files
from .sources.recent_drafts import fetch_new_draft_names, prune_drafts
from .sources.repo_discovery import autotrack_github
from .sources.transcript_context import enrich_transcripts
from .sources.transcripts import process_transcripts
from .stages import ProgressFn, StageTracker

SCOPE = "gather"

# Settings that are properties of the tool / deployment, not of a corpus:
# the embedding model, whether to embed, and the summariser. As of 0.8.0
# these are resolved GLOBALLY (env > CLI > global config > default) and are
# no longer persisted per-WG. (arg_name, env_var, default)
GLOBAL_SCALARS = (
    ("embed_model", "IETF_LLM_EMBED_MODEL", None),
    ("no_embed", "IETF_LLM_NO_EMBED", False),
    ("summarize", "IETF_LLM_SUMMARIZE", False),
    ("summarize_model", "IETF_LLM_SUMMARIZE_MODEL", None),
)
_GLOBAL_KEYS = tuple(name for name, _env, _default in GLOBAL_SCALARS)


def resolve_global_settings(
    args: GatherOptions, *, save: bool = False
) -> GatherOptions:
    """`args` with the global settings resolved (env > CLI > global config >
    default). A CLI value, `--seed` / `--no-seed` included, applies to this
    run only, unless `save` (`--init`) writes it to the global config. Options
    already resolved are returned as they are, so the CLI can resolve once and
    a gather won't repeat it."""
    if args.global_sources is not None:
        return args
    resolved, sources = config.merge_global(
        asdict(args), GLOBAL_SCALARS, save=save, quiet=args.quiet
    )
    _seed_toggle(args.seed, save, args.quiet)
    return replace(args, **resolved, global_sources=sources)


def _seed_toggle(seed: Optional[bool], save: bool, quiet: bool = False) -> None:
    """Save a `--seed` / `--no-seed` under `save`; otherwise say how it
    relates to the saved setting, since it applies to this run only. `quiet`
    (`-q`) hides that."""
    if seed is None:
        return
    if save:
        service_config.set_seeding_enabled(seed)
        return
    flag = config.flag_for("seed", seed)
    verbosity = Verbosity.QUIET if quiet else Verbosity.STATUS
    if service_config.seeding_enabled(seed) != seed:
        log(
            f"Ignoring {flag}; IETF_LLM_SEED_ENABLED is set in the environment "
            "and takes precedence.",
            verbosity,
            level=LogLevel.STATUS,
        )
    elif service_config.seeding_enabled() != seed:
        log(
            config.run_only_note(flag, service_config.SEED_ENABLED[1], seed),
            verbosity,
            level=LogLevel.STATUS,
        )


def embed_settings(
    args: Optional[GatherOptions] = None, *, save: bool = False
) -> "tuple[Optional[str], bool]":
    """`(embedding model, whether to embed)` resolved the way a gather does,
    for work that builds an index outside any one gather. `args` carries the
    CLI's values, if any; `save` as for `resolve_global_settings`."""
    if args is None:
        resolved, _sources = config.merge_global({}, GLOBAL_SCALARS)
        return resolved["embed_model"], not resolved["no_embed"]
    args = resolve_global_settings(args, save=save)
    return args.embed_model, not args.no_embed


def _default_llm_model(verbose: Verbosity) -> str:
    """Return the user's configured default `llm` model name, or a fallback."""
    try:
        import llm  # noqa: PLC0415

        return str(llm.get_default_model())
    except Exception as err:  # noqa: BLE001
        # llm.get_default_model() can fail many ways depending on what
        # plugins/config the user has; this is a fallback so we don't
        # narrow.
        log(
            f"Could not resolve default llm model "
            f"({type(err).__name__}: {err}); "
            "falling back to 'claude-haiku-4-5'.",
            verbose,
            level=LogLevel.PROGRESS,
        )
        return "claude-haiku-4-5"


class GroupLookupUnavailable(Exception):
    """Datatracker could not say whether the corpus name is a group."""


def _is_gathered_custom_corpus(wg: str, persisted: Dict[str, Any]) -> bool:
    """Whether a gathered corpus is known to be custom without asking Datatracker.

    gather.json cannot tell a custom corpus from a WG (both persist sources), but
    every group-backed gather writes `group.md`, so a corpus that has been gathered,
    has persisted sources and has no `group.md` was never a group. Reads the local
    workspace: on the cloud backend the CLI classifies before it hydrates one, so
    this is False there and an outage fails the gather.
    """
    if local_last_gathered(wg) is None:
        return False
    if os.path.exists(paths.group_path(os.path.join(get_cache_dir(), wg, "files"))):
        return False
    return bool(
        persisted.get("mailing_list")
        or persisted.get("draft")
        or persisted.get("github")
    )


def _resolve_corpus_shape(
    args: GatherOptions,
    persisted: Dict[str, Any],
    verbosity: Verbosity,
) -> "Optional[tuple[bool, bool, GatherOptions]]":
    """Classify the corpus and return `(synth, group_backed, args)`, or None
    if the name is unusable (logged). The returned `args` names the list for
    a bare list corpus.

    A name backed by a Datatracker group (WG / RG / edwg / BoF) is
    `group_backed` and gets the full auto-sourced pipeline. Synthetic
    `x-` corpora and any other name are "custom": content comes only
    from explicit --mailing-list / --draft / --github. As a
    convenience, a custom name with no sources is treated as a mailing
    list (so `ietf-llm last-call` Just Works); a name that is neither a
    group, a known list, nor configured with sources is almost
    certainly a typo'd WG name, so we reject it rather than silently
    produce an empty corpus.

    Raises `GroupLookupUnavailable` when the group lookup fails rather than
    answers: guessing "custom" would skip every group stage, persist the name
    as a mailing list, and stamp the corpus fresh.
    """
    if is_synthetic_wg(args.wg):
        return (True, False, args)

    # Generative-source flags (--new-drafts, --author) make this a
    # custom subscription corpus — the name is a label, no group lookup.
    if (
        args.new_drafts
        or persisted.get("new_drafts")
        or args.author
        or persisted.get("author")
    ):
        return (False, False, args)

    lookup = lookup_group(args.wg)
    if lookup.unavailable:
        if _is_gathered_custom_corpus(args.wg, persisted):
            return (False, False, args)
        raise GroupLookupUnavailable(args.wg)
    if lookup.group is not None:
        return (False, True, args)

    has_sources = bool(
        args.mailing_list
        or args.draft
        or args.github
        or persisted.get("mailing_list")
        or persisted.get("draft")
        or persisted.get("github")
    )
    if not has_sources:
        if validate_list_names([args.wg], verbosity):
            args = replace(args, mailing_list=[args.wg])
        else:
            log(
                f"'{args.wg}' is not a Working Group / Research Group, a "
                "known mailing list, or a synthetic (x-) corpus. Check the "
                "spelling, or add sources with --mailing-list / --draft / "
                "--github.",
                verbosity,
                level=LogLevel.ERROR,
            )
            return None
    return (False, False, args)  # custom / list corpus


def _present_draft_names(cache_dir: str) -> "set[str]":
    """Normalised names of drafts already in the cache's drafts/ dir."""
    directory = paths.drafts_dir(cache_dir)
    names: set[str] = set()
    if os.path.isdir(directory):
        for fname in os.listdir(directory):
            if fname.startswith("draft-") and fname.endswith(".txt"):
                names.add(normalize_draft_name(fname))
    return names


def _gather_dynamic_drafts(
    args: GatherOptions,
    cache_dir: str,
    persisted: Dict[str, Any],
    verbosity: Verbosity,
    note_fn: Optional[Callable[[str], None]] = None,
) -> None:
    """Materialise the generative draft sources (--author, --new-drafts).

    `--author` is additive; `--new-drafts` is a rolling window — drafts
    aging out are pruned, but everything else we intend to keep
    (explicit --draft, authored drafts, and previously-added mentioned
    drafts) is retained.

    A lookup that cannot be read in full leaves the corpus as it is: its
    result is unknown, not empty, so nothing is fetched from it and nothing
    is pruned on the strength of it.
    """
    author_names: List[str] = []
    author_unknown = False
    if args.author:
        resolved = resolve_person(args.author, verbose=verbosity)
        if resolved is None:
            # Not found and request failed look the same here, and either way
            # the author's drafts are unknown, so they must not be pruned.
            author_unknown = True
            _note_discovery_failure(args.wg, "author resolution", verbosity, note_fn)
        else:
            try:
                author_names = fetch_author_draft_names(resolved[0], verbose=verbosity)
            except DatatrackerUnavailable:
                author_unknown = True
                _note_discovery_failure(
                    args.wg, "author draft lookup", verbosity, note_fn
                )
            else:
                process_extra_drafts(author_names, cache_dir, verbose=verbosity)
            _persist_author_name(args.wg, resolved[1])

    if args.new_drafts and not args.months:
        # A stored --new-drafts meeting a forced `--months 0`, which the
        # request-time check cannot see. Leave the gathered drafts alone:
        # the empty window would otherwise prune them all.
        log(
            f"{args.wg}: {NEW_DRAFTS_UNBOUNDED} Skipping new-draft discovery.",
            verbosity,
            level=LogLevel.WARN,
        )
    elif args.new_drafts:
        try:
            new_names = fetch_new_draft_names(args.months, verbose=verbosity)
        except DatatrackerUnavailable:
            _note_discovery_failure(args.wg, "new-draft discovery", verbosity, note_fn)
        else:
            process_extra_drafts(new_names, cache_dir, verbose=verbosity)
            # With the author's drafts unknown, `keep` would lack them and the
            # prune would delete them.
            if not author_unknown:
                keep = (
                    new_names
                    + (args.draft or [])
                    + author_names
                    + list(persisted.get("mentioned_drafts") or [])
                )
                prune_drafts(cache_dir, keep, verbose=verbosity)


def _note_discovery_failure(
    wg: str,
    what: str,
    verbosity: Verbosity,
    note_fn: Optional[Callable[[str], None]],
) -> None:
    message = f"{what} failed; leaving the corpus's drafts as they are."
    log(f"{wg}: {message}", verbosity, level=LogLevel.WARN)
    if note_fn is not None:
        note_fn(message)


def _stamp_gathered(
    wg: str,
    verbosity: Verbosity,
    note_fn: Optional[Callable[[str], None]] = None,
) -> None:
    """Stamp a finished gather fresh (best-effort; never fatal). A gather that
    saw an upstream outage still publishes what it got, but is stamped with a
    shorter debounce window so what it missed is retried soon."""
    record_created(wg)  # before record_gather, which overwrites what it reads
    record_gather(wg)
    failed = http_metrics.current().corpus_outages()
    count = record_degraded(wg, failed > 0)
    if not failed:
        return
    normal = gather_min_interval_hours()
    hours = degraded_window_hours(count, normal)
    message = (
        f"{failed} request(s) to IETF hosts or GitHub failed "
        "(server error, rate limit, unreachable or cooling down), so this "
        "gather may be incomplete"
    )
    if hours < normal:
        message += f"; it can be re-gathered after {hours:g}h, not {normal:g}h"
    message += "."
    log(f"{wg}: {message}", verbosity, level=LogLevel.WARN)
    if note_fn is not None:
        note_fn(message)


def _persist_author_name(wg: str, name: str) -> None:
    """Record the resolved author's canonical name so the corpus listing
    can show *who* a follow-an-author corpus tracks, even when it was
    gathered by email or person id."""
    cfg = config.load(wg, SCOPE)
    if cfg.get("author_name") != name:
        cfg["author_name"] = name
        config.save(wg, SCOPE, cfg)


def _gather_mentioned_drafts(
    args: GatherOptions,
    cache_dir: str,
    mentioned: "Iterable[str]",
    persisted: Dict[str, Any],
    verbosity: Verbosity,
) -> None:
    """Add drafts mentioned in the corpus but not already present.

    `mentioned` is the set of draft names the citation scan found.
    Only newly-seen candidates are validated (to drop garbage tokens
    that would 404), then fetched. Sticky: the accumulated set is
    persisted so a draft stays once added and survives the new-drafts
    prune.
    """
    if not args.add_mentioned_drafts:
        return
    present = _present_draft_names(cache_dir)
    already = set(persisted.get("mentioned_drafts") or [])
    candidates = sorted(set(mentioned) - present - already)
    valid: "set[str]" = set()
    revs: Dict[str, Optional[int]] = {}
    if candidates:
        # One lookup serves both the check and the download.
        revs = fetch_current_revs([normalize_draft_name(c) for c in candidates])
        valid = set(confirm_draft_names(candidates, verbosity, revs=revs))
    if valid:
        process_extra_drafts(sorted(valid), cache_dir, verbose=verbosity, revs=revs)
        log(
            f"Mentioned drafts: added {len(valid)} of {len(candidates)} "
            "new candidate(s).",
            verbosity,
            level=LogLevel.STATUS,
        )
    updated = sorted(already | valid)
    if updated != sorted(already):
        cfg = config.load(args.wg, SCOPE)
        cfg["mentioned_drafts"] = updated
        config.save(args.wg, SCOPE, cfg)


def _migrate_global_keys(
    wg: str, persisted: Dict[str, Any], verbosity: Verbosity
) -> None:
    """One-time migration for the 0.8.0 global-settings move.

    The embed / summarise settings moved from per-WG gather.json to the
    global config. Warn about any legacy per-WG values and strip them, so
    the notice does not repeat and the stale values stop shadowing the
    global ones. We do NOT auto-migrate the value (different corpora may
    disagree); the user sets it once globally instead.
    """
    moved = sorted(k for k in _GLOBAL_KEYS if k in persisted)
    if not moved:
        return
    log(
        f"Note: {', '.join(moved)} are now global settings (0.8.0); the "
        f"per-corpus values in {wg}'s gather.json are ignored and being removed. "
        f"Set them once with `ietf-llm config set embed_model ...` etc. "
        f"or the matching IETF_LLM_* environment variables.",
        verbosity,
        level=LogLevel.STATUS,
    )
    for key in moved:
        persisted.pop(key, None)
    config.save(wg, SCOPE, persisted)


def _validate_new_sources(
    args: GatherOptions,
    persisted: Dict[str, Any],
    key: str,
    validator: "Callable[[List[str], Verbosity], List[str]]",
    verbosity: Verbosity,
) -> GatherOptions:
    """Drop CLI `--<key>` values that `validator` rejects, BEFORE
    `config.merge` persists them — so a typo'd name doesn't stick in
    gather.json and log the same skip line every subsequent run.

    Only *new* values are validated; ones already persisted are trusted
    (they passed once), so a transient Datatracker / mailarchive / GitHub
    outage can't trash working config.
    """
    current = getattr(args, key)
    if not current:
        return args
    known = set(persisted.get(key, []))
    new = [v for v in current if v not in known]
    if not new:
        return args
    ok = set(validator(new, verbosity))
    kept: Dict[str, Any] = {key: [v for v in current if v in known or v in ok] or None}
    return replace(args, **kept)


def _client_compat(args: GatherOptions) -> Any:
    """The vector-compatibility tuple this client would build, for the seed gate:
    the configured embedding model plus this build's schema/chunker versions.
    vector_dim is left unknown (not known until embedding; the gate treats unknown
    as compatible)."""
    from ..embeddings.chunking import CHUNKER_VERSION  # noqa: PLC0415
    from ..embeddings.storage import _SCHEMA_VERSION  # noqa: PLC0415
    from ..seed.format import CompatTuple  # noqa: PLC0415

    return CompatTuple(
        schema_version=_SCHEMA_VERSION,
        embedding_model=args.embed_model or DEFAULT_EMBED_MODEL,
        chunker_version=CHUNKER_VERSION,
        vector_dim=None,
    )


#: A stale local corpus is re-seeded (jumped forward to a fresher snapshot) only
#: when it is behind by MORE than this many days — a snapshot-period-ish margin, so
#: a client merely one period stale gathers incrementally instead of re-downloading
#: a whole bundle to save a delta it would embed for free (issue #187). Snapshots
#: refresh ~monthly, so ~60 days keeps a monthly gatherer on the incremental path.
#: Override via IETF_LLM_SEED_STALE_DAYS.
_SEED_STALE_JUMP_DAYS = 60.0


def _seed_stale_jump_margin() -> timedelta:
    """The minimum local-vs-snapshot age gap that justifies a re-seed. Reads
    IETF_LLM_SEED_STALE_DAYS (a non-negative number of days); falls back to the
    default on an unset or invalid value."""
    days = _SEED_STALE_JUMP_DAYS
    raw = env_get("IETF_LLM_SEED_STALE_DAYS")
    if raw:
        try:
            parsed = float(raw)
            if parsed >= 0:
                days = parsed
        except ValueError:
            pass
    return timedelta(days=days)


def _seed_covers_config(args: GatherOptions, entry: Any) -> bool:
    """True when the snapshot is a full stand-in for this corpus's config, so a
    stale-jump is cheaper than an incremental: the window must not narrow, and the
    corpus must not carry extra sources the group snapshot omits (generative
    drafts, extra --draft / --mailing-list). Auto-discovered group github is in
    the snapshot, so it does not disqualify."""
    if (
        not args.months
        or entry.window_months is None
        or entry.window_months < args.months
    ):
        return False
    if args.new_drafts or args.author or args.add_mentioned_drafts:
        return False
    return not (args.draft or args.mailing_list)


def _seed_decision(  # noqa: PLR0911
    args: GatherOptions,
    entry: Any,
    prior: Optional[Any],
    *,
    with_index: bool = True,
) -> Optional[str]:
    """Which base to use: 'cold' (no local copy), 'refresh' (--refresh-base),
    'stale' (local older than a compatible snapshot), or None (keep local and
    gather incrementally).

    Without the snapshot's index (`with_index` False) only 'cold' applies. A
    re-seed replaces the corpus tree wholesale, which would discard the index
    this host built, and the stale-jump's saving is re-embedding many periods
    at once (issue #187), which a snapshot with no usable index cannot give."""
    if prior is None:
        return "cold"
    if not with_index:
        return None
    if args.refresh_base:
        return "refresh"
    seed_time = parse_iso(entry.gathered)
    if seed_time is None or seed_time <= prior:
        return None  # local is at least as fresh as the snapshot
    if seed_time - prior <= _seed_stale_jump_margin():
        # Only a snapshot-period behind: gathering incrementally re-embeds the
        # same small delta a re-seed would freshen anyway, so re-downloading the
        # whole bundle would be pure waste. Only jump when *well* behind, where
        # the re-seed saves re-embedding many periods at once (issue #187).
        return None
    if not _seed_covers_config(args, entry):
        return None
    return "stale"


def _log_seeded(
    wg: str,
    url: str,
    entry: Any,
    prior: Optional[Any],
    reason: str,
    verbosity: Verbosity,
    files_only: str = "",
) -> None:
    if reason == "cold":
        msg = f"{wg}: seeding from {url} (snapshot {entry.gathered})"
    else:
        prev = prior.isoformat() if prior is not None else "unknown"
        msg = (
            f"{wg}: re-seeding from {url} (snapshot {entry.gathered}, "
            f"replacing base gathered {prev})"
        )
    if files_only:
        msg += f" without its index ({files_only}); the index is built here"
    log(msg, verbosity, level=LogLevel.STATUS)


def _has_published_version(wg: str) -> bool:
    """Whether the configured store already has a published version of `wg`.
    A store that can't answer counts as yes: the seed store is used only when
    we know there is nothing published to start from, so a transient error
    makes that gather run cold (and publish, after which the corpus never
    seeds). The lookup goes through the store's short resolve cache, so a
    version published in the last few seconds can be missed; the gather lease
    keeps that to one redundant seed."""
    from ..store.corpus import get_corpus_store  # noqa: PLC0415

    try:
        return get_corpus_store().resolve_current(wg) is not None
    except Exception:  # noqa: BLE001
        return True


def _local_index_present(wg: str) -> bool:
    """Whether this host already holds any index file for `wg`, in the corpus
    dir or the index dir. A first gather stopped by a rate limit leaves a
    partial index and no `last-gathered`, so "no local copy" has to look at the
    index itself."""
    dirs = {
        os.path.join(get_cache_dir(), wg),
        os.path.join(get_index_dir(), wg),
    }
    return any(
        os.path.exists(os.path.join(directory, name))
        for directory in dirs
        for name in INDEX_FILE_NAMES
    )


def _require_seeded_index(wg: str) -> None:
    """Fail the gather if a corpus seeded without its index has none after the
    embed stage. `build_index` returns quietly when the model can't be loaded
    (a remote endpoint with no `IETF_LLM_EMBED_BASE_URL`, say), and the gather
    would otherwise finish, and on the cloud backend publish, a version with
    text and no index."""
    src = local_seed_source(wg)
    if not src or src.get("index_seeded", True):
        return
    with index_reads_from_workspace():
        if probe_index(wg):
            return
    raise RuntimeError(
        f"{wg}: the corpus was seeded without its index and the embedding "
        "stage did not build one (see the embedding errors above); not "
        "finishing the gather without it. Check the embedding model "
        "configuration, or use --no-embed to skip the index."
    )


def _maybe_seed(  # noqa: PLR0911
    args: GatherOptions,
    on_cloud: bool,
    verbosity: Verbosity,
    note_fn: Optional[Callable[[str], None]] = None,
) -> None:
    """Seed `args.wg` from the public seed store before the gather stages run,
    when the store offers a fresher, compatible base than what is local
    (issue #182).

    A snapshot whose embedding model or chunker differs from this client's is
    still used for its text and incremental-gather manifests; only the index
    is left out and built here. Only the schema version rules a snapshot out.

    Opt-out and best-effort: a no-op unless a seed store is configured
    (IETF_LLM_SEED_URL) and enabled (`seeding_enabled` — this run's
    --no-seed/--seed, else the saved toggle; also off for --clear-cache). On the
    cloud backend it applies only to a corpus with no published version, which
    has nothing else to start from; a gather of a published one starts from that
    version (`lifecycle.prepare_workspace`). Any failure logs and falls through
    to a normal gather, so the seed store only ever accelerates."""
    if not service_config.seeding_enabled(args.seed) or args.clear_cache:
        return
    # Lazy for the same reason as the block below: the seed consumer is
    # gather-path only.
    from ..seed import generation as seed_generation  # noqa: PLC0415

    seed_url = seed_generation.store_url()
    if not seed_url:
        return
    if on_cloud and _has_published_version(args.wg):
        return
    # Lazy: the seed consumer is gather-path only.
    from ..seed import fetch as seed_fetch  # noqa: PLC0415
    from ..seed import format as seed_fmt  # noqa: PLC0415

    index = seed_fetch.load_index(seed_url)
    if index is None:
        return
    entry = index.entry(args.wg)
    if entry is None:
        return  # not covered — stay quiet and gather cold
    client_compat = _client_compat(args)
    if not index.compat.files_usable_by(client_compat):
        log(
            f"{args.wg}: seed store is a different embedding generation "
            f"({index.compat.describe_mismatch(client_compat)}); "
            "gathering without a seed.",
            verbosity,
            level=LogLevel.STATUS,
        )
        return
    with_index = index.compat.matches(client_compat)
    mismatch = "" if with_index else index.compat.describe_mismatch(client_compat)
    # local_last_gathered, not last_gathered: this decides whether to seed
    # the local gather workspace this run is about to write, so it must read
    # what's actually there regardless of the ambient IETF_LLM_STORE_BACKEND.
    prior = local_last_gathered(args.wg)
    reason = _seed_decision(args, entry, prior, with_index=with_index)
    held_index = not with_index and _local_index_present(args.wg)
    if reason is None or (on_cloud and reason != "cold") or held_index:
        if held_index and reason == "cold":
            log(
                f"{args.wg}: not seeding: this host already has index files for "
                "it, which a seed without its index would discard.",
                verbosity,
                level=LogLevel.STATUS,
            )
        if args.refresh_base and not with_index and prior is not None:
            log(
                f"{args.wg}: not re-seeding: the snapshot's index uses a "
                f"different embedding model ({mismatch}), and a re-seed would "
                "discard this host's index.",
                verbosity,
                level=LogLevel.STATUS,
            )
        return
    try:
        seed_fetch.install(seed_url, entry, with_index=with_index)
    except (seed_fetch.SeedFetchError, seed_fmt.SeedFormatError) as err:
        log(
            f"{args.wg}: seed failed ({err}); gathering without a seed.",
            verbosity,
            level=LogLevel.STATUS,
        )
        return
    _log_seeded(args.wg, seed_url, entry, prior, reason, verbosity, mismatch)
    if note_fn is not None:
        verb = "seeded" if reason == "cold" else "re-seeded"
        scope = "" if with_index else " without its index"
        tail = (
            "the stages below only freshen the delta"
            if with_index
            else "the stages below freshen the delta and build the index"
        )
        note_fn(
            f"{verb} from the seed store {seed_url} (snapshot "
            f"{entry.gathered}){scope}; {tail}"
        )


#: Per-corpus settings that no longer do anything. A saved value is dropped with
#: a warning rather than refused, so the corpus keeps gathering.
_RETIRED_SETTINGS = ("github_label", "exclude_github_label")


def _drop_retired_settings(args: GatherOptions, verbosity: Verbosity) -> None:
    stored = config.load(args.wg, SCOPE)
    saved = [key for key in _RETIRED_SETTINGS if key in stored]
    for key in saved:
        del stored[key]
    if saved:
        config.save(args.wg, SCOPE, stored)
    if saved or any(getattr(args, key, None) for key in _RETIRED_SETTINGS):
        log(
            f"{args.wg}: --github-label / --exclude-github-label no longer have "
            "any effect; ignoring them.",
            verbosity,
            level=LogLevel.WARN,
        )


def _remove_raw_dumps(cache_dir: str, verbosity: Verbosity) -> None:
    """Delete the `raw/` text dumps an older gather wrote. Nothing writes or
    refreshes them now, so left in place they go stale while `list_files` and
    `read_file_section` still serve them, and a first cloud publish would
    upload them. Best-effort."""
    raw = os.path.join(cache_dir, DIR_RAW)
    if not os.path.isdir(raw):
        return
    shutil.rmtree(raw, ignore_errors=True)
    if os.path.lexists(raw):
        log(
            f"Could not fully remove {raw}; gather no longer writes it, so it is "
            "safe to delete by hand.",
            verbosity,
            level=LogLevel.WARN,
        )
        return
    log(f"Removed {raw}: gather no longer writes it.", verbosity, level=LogLevel.STATUS)


def _sweep_leaked_temps(wg: str, verbosity: Verbosity) -> None:
    """Reap `atomic_open` temps that a killed writer left behind (see
    `atomicio.sweep_stale_tmp`): across this corpus and its IMAP `.eml` cache,
    and in the shared dirs a gather also writes through `atomic_open` (the
    cache root's identity caches, the `_rfc` / `_catalog` mirrors, the `_groups`
    singleton). Also the staging dirs a killed seed or install left beside the
    corpus dirs, in the cache root and the index dir (`atomicio.sweep_abandoned_dirs`,
    which leaves any that a live process holds). Gather path only, so a read
    tool never deletes anything; best-effort, never fatal."""
    root = get_cache_dir()
    targets = (
        (os.path.join(root, wg), True),
        (os.path.join(root, "imap-cache", wg), True),
        (root, False),
        (os.path.join(root, RFC_DIR), False),
        (os.path.join(root, CATALOG_DIR), False),
        (os.path.join(root, GROUPS_DIR), True),
    )
    try:
        for directory, recursive in targets:
            removed, errors = sweep_stale_tmp(directory, recursive=recursive)
            for path in removed:
                log(f"Removed leaked temp file {path}", verbosity, LogLevel.PROGRESS)
            for message in errors:
                log(f"Temp sweep: {message}", verbosity, LogLevel.PROGRESS)
        for directory in dict.fromkeys(
            os.path.realpath(d) for d in (root, get_index_dir())
        ):
            removed, errors = sweep_abandoned_dirs(directory)
            for path in removed:
                log(
                    f"Removed abandoned staging dir {path}",
                    verbosity,
                    LogLevel.PROGRESS,
                )
            for message in errors:
                log(f"Staging sweep: {message}", verbosity, LogLevel.PROGRESS)
    except Exception as err:  # noqa: BLE001
        log(f"Temp sweep failed: {err}", verbosity, LogLevel.PROGRESS)


def run_gather(
    argv: List[str],
    verbosity: Verbosity = Verbosity.STATUS,
    progress: Optional[ProgressFn] = None,
    note_fn: Optional[Callable[[str], None]] = None,
) -> GatherOutcome:
    """Programmatic gather entry point: gather one corpus from a CLI-style
    `argv` (`[corpus, "--mailing-list", "foo", ...]`).

    Parses through the CLI parser so defaults and validation match the
    CLI exactly, then runs the pipeline. Returns what it did: `GATHERED`,
    `SKIPPED` (fresh, or a reuse hint -- nothing worth publishing), or
    `UNUSABLE` (a typo'd WG that is neither a group, a known list, nor
    configured with sources), or `UNAVAILABLE` (Datatracker could not say
    whether the name is a group). Used by the MCP gather runner; not wired to
    any console script. `note_fn` forwards one-line outcome notes (e.g.
    auto-tracked GitHub repos) to the caller's status.
    """
    args = parse_gather_argv(argv)
    return _gather_one(args, verbosity, progress=progress, note_fn=note_fn)


@dataclass(frozen=True)
class Preflight:
    """What `preflight` decided about one corpus before any gather work.

    `outcome` is `UNUSABLE`, `UNAVAILABLE` or `SKIPPED` when the run should stop
    there, and None to proceed with the classification below and `args`."""

    outcome: Optional[GatherOutcome]
    persisted: Dict[str, Any]
    synth: bool
    group_backed: bool
    args: GatherOptions


def preflight(
    args: GatherOptions,
    verbosity: Verbosity,
    *,
    gathered_at: Optional[GatheredAt] = None,
) -> Preflight:
    """Decide whether `args.wg` is worth gathering at all: classify the name,
    then apply the reuse hint and the freshness debounce.

    Runs before a CLI gather takes its lease, fleet slot, status record or
    seeded workspace, so a mistyped name or a corpus that is not due costs none
    of them. `gathered_at` is where the debounce reads the last-gathered time
    (the store's, since nothing is seeded yet); the default is the local
    sentinel. Applies `--clear-config`; the returned `args` has a bare list
    name folded into `mailing_list`. `--force` bypasses the skips, not the
    classification.
    """
    http_metrics.reset()  # fresh per-corpus egress accounting; see `http_metrics`

    if args.clear_config:
        if config.clear(args.wg) and not args.quiet:
            print(f"Cleared configuration for {args.wg}.", file=sys.stderr)

    persisted = config.load(args.wg, SCOPE)
    _migrate_global_keys(args.wg, persisted, verbosity)

    try:
        shape = _resolve_corpus_shape(args, persisted, verbosity)
    except GroupLookupUnavailable:
        # Not knowing what the corpus is only matters if it is due: a fresh one
        # skips, as it would with Datatracker up.
        skip = cli_debounce_skip(args, gathered_at=gathered_at)
        if skip is not None:
            log(skip, verbosity, level=LogLevel.STATUS)
            return Preflight(GatherOutcome.SKIPPED, persisted, False, False, args)
        log(
            f"Datatracker could not be reached to look up '{args.wg}'; not "
            "gathering it, since it may be a Working Group. Try again later.",
            verbosity,
            level=LogLevel.ERROR,
        )
        return Preflight(GatherOutcome.UNAVAILABLE, persisted, False, False, args)
    if shape is None:
        # Unusable name (typo); _resolve_corpus_shape logged why.
        return Preflight(GatherOutcome.UNUSABLE, persisted, False, False, args)
    synth, group_backed, args = shape

    # Skip an unnecessary gather (checked on raw CLI args, before merge folds
    # in persisted sources): a reuse hint when a new custom/synthetic corpus
    # duplicates an existing one, or a freshness debounce when a cached corpus
    # is refreshed too soon. --force runs anyway; a skip here is success.
    skip = canonical.cli_gather_skip(
        args, synthetic=synth, group_backed=group_backed, gathered_at=gathered_at
    )
    if skip is not None:
        log(skip, verbosity, level=LogLevel.STATUS)
        return Preflight(GatherOutcome.SKIPPED, persisted, synth, group_backed, args)
    return Preflight(None, persisted, synth, group_backed, args)


def _gather_one(
    args: GatherOptions,
    verbosity: Verbosity,
    progress: Optional[ProgressFn] = None,
    note_fn: Optional[Callable[[str], None]] = None,
    pre: Optional[Preflight] = None,
) -> GatherOutcome:
    """Run the full gather pipeline for a single WG.

    Runs `preflight` first unless the caller already did (the CLI does, ahead
    of its lease), then merges the WG's persisted config (so per-WG --github
    lists etc. apply) and walks the gather stages in order. Leaves `args` as
    it was, so one value can seed every corpus of an --all sweep. Returns
    `GATHERED` when the stages ran, `SKIPPED`
    when the freshness debounce or a reuse hint left the cache as it was
    (success, but nothing new to publish), `UNUSABLE` if the corpus
    name resolved to nothing, or `UNAVAILABLE` if Datatracker could not say
    whether it is a group (both logged). `progress`, when given, is called
    as each stage begins (see `STAGES`).

    On the cloud backend the stages run against the corpus's own ETag file,
    flushed when they end: the sync that restores and uploads it runs in the
    process that drives the gather, which is not this one when the pipeline runs
    in the gather child.
    """
    if pre is None:
        pre = preflight(args, verbosity)
    if pre.outcome is not None:
        return pre.outcome
    synced = store_capabilities().syncs_gather_caches
    with datatracker.gather_http_cache(pre.args.wg if synced else None):
        return _gather_stages(pre.args, verbosity, progress, note_fn, pre)


def _resolve_options(
    args: GatherOptions,
    persisted: Dict[str, Any],
    group_backed: bool,
    verbosity: Verbosity,
    note_fn: Optional[Callable[[str], None]],
) -> GatherOptions:
    """`args` with the corpus's persisted config and the global settings
    folded in, persisting what this run's CLI values change. Returns a new
    value; `args` is left as it was."""
    # Validate the *new* CLI-provided --draft / --mailing-list / --github
    # values against their authoritative sources before config.merge
    # persists them (see _validate_new_sources for the rationale).
    args = _validate_new_sources(
        args, persisted, "draft", validate_draft_names, verbosity
    )
    args = _validate_new_sources(
        args, persisted, "mailing_list", validate_list_names, verbosity
    )
    args = _validate_new_sources(
        args, persisted, "github", validate_github_repos, verbosity
    )

    _drop_retired_settings(args, verbosity)

    # First gather, no --github: auto-track the group's discovered draft repos
    # (before config.merge folds args.github into the persisted set).
    args = autotrack_github(
        args, persisted, group_backed, SCOPE, verbosity, note_fn=note_fn
    )

    merged = config.merge(
        asdict(args),
        wg=args.wg,
        scope=SCOPE,
        scalars=(
            "months",
            "new_drafts",
            "author",
            "add_mentioned_drafts",
            "include_related_drafts",
        ),
        lists=(
            "github",
            "draft",
            "mailing_list",
        ),
        defaults={
            "months": DEFAULT_MONTHS,
            "new_drafts": False,
            "add_mentioned_drafts": False,
            "include_related_drafts": False,
        },
    )
    # Embed / summarise settings are resolved globally (env > CLI > global
    # config > default), not per-WG; the CLI resolves them before the gather.
    args = resolve_global_settings(args)

    # Degrade a stored months=0 (all history) to the default on an unforced run
    # so a past forced `--months 0` does not make every refresh unbounded.
    merged["months"], months_note = resolve_months(merged["months"], args.force)
    if months_note:
        log(f"{args.wg}: {months_note}.", verbosity, level=LogLevel.STATUS)
    return replace(args, **merged)


def _gather_stages(
    args: GatherOptions,
    verbosity: Verbosity,
    progress: Optional[ProgressFn],
    note_fn: Optional[Callable[[str], None]],
    pre: Preflight,
) -> GatherOutcome:
    """The stages of `_gather_one`, once `preflight` has said to proceed."""
    # Suppress regenerable / non-served bulk when the CLI flag (always set by
    # an MCP gather via to_argv) OR a cloud backend asks for it (a cloud-served
    # version is never grepped locally). Computed once, threaded as a boolean.
    on_cloud = store_capabilities().publishes_remotely
    suppress_pdf = bool(args.no_pdf) or on_cloud

    persisted, synth, group_backed = pre.persisted, pre.synth, pre.group_backed
    args = _resolve_options(args, persisted, group_backed, verbosity, note_fn)

    wg_cache_dir = os.path.join(get_cache_dir(), args.wg)
    cache_dir = get_wg_file_cache_dir(args.wg)
    if args.clear_cache:
        log(f"Clearing cache for {args.wg}...", verbosity, level=LogLevel.STATUS)
        clear_local_state(args.wg, wg_cache_dir)
        os.makedirs(cache_dir, exist_ok=True)

    # Seed from the public seed store before the stages run, if it offers a
    # fresher, compatible base than what is local (issue #182). Best-effort and
    # opt-out; a no-op unless IETF_LLM_SEED_URL is configured.
    _maybe_seed(args, on_cloud, verbosity, note_fn)
    _sweep_leaked_temps(args.wg, verbosity)
    _remove_raw_dumps(cache_dir, verbosity)

    # `synth` (x-) and `group_backed` were resolved above. A corpus
    # that's neither is "custom" (list/draft/github sources only).
    if synth and not (args.draft or args.mailing_list or args.github):
        log(
            f"{args.wg}: synthetic (`x-`) corpus with no --draft / "
            "--mailing-list / --github configured. Gather will produce "
            "no content. Add sources and re-run.",
            verbosity,
            level=LogLevel.STATUS,
        )

    if verbosity != Verbosity.QUIET:
        kind = (
            "WG" if group_backed else "synthetic corpus" if synth else "custom corpus"
        )
        print(f"Processing {kind}: {args.wg}", file=sys.stderr)
        print(f"Cache: {cache_dir}", file=sys.stderr)
        print(f"Config: {_gather_plan_summary(args)}", file=sys.stderr)
        if args.clear_cache:
            print("Clear cache: re-downloading all materials.", file=sys.stderr)
        print("-" * 40, file=sys.stderr)

    applicable = _applicable(args, group_backed)
    tracker = StageTracker(sum(ok for _, ok in applicable), progress)
    run = _Run(
        args,
        group_backed,
        persisted,
        cache_dir,
        verbosity,
        note_fn,
        suppress_pdf,
        tracker,
    )
    for stage, ok in applicable:
        if ok:
            tracker.begin(stage.name)
            stage.run(run)
        elif stage.prune_when_skipped is not None:
            stage.prune_when_skipped(run)
    tracker.finish_stage()  # a host that cooled down mid-stage fails the gather

    _stamp_gathered(args.wg, verbosity, note_fn)
    http_metrics.persist(wg_cache_dir)  # baseline for cross-run comparison

    if verbosity != Verbosity.QUIET:
        print("-" * 40, file=sys.stderr)
        print(http_metrics.current().summary_line(), file=sys.stderr)
        print(f"Cache populated at {cache_dir}.", file=sys.stderr)
    return GatherOutcome.GATHERED


# --- the stage table ------------------------------------------------------


@dataclass
class _Run:
    """What the stages of one gather share: their inputs, and what an earlier
    stage hands a later one (meeting clusters, the registry, whether the index
    changed)."""

    args: GatherOptions
    group_backed: bool
    persisted: Dict[str, Any]
    cache_dir: str
    verbosity: Verbosity
    note_fn: Optional[Callable[[str], None]]
    suppress_pdf: bool
    tracker: StageTracker
    meeting_clusters: List[Any] = field(default_factory=list)
    _registry: Optional[Registry] = None
    index_changed: bool = False

    @property
    def registry(self) -> Registry:
        if self._registry is None:
            raise RuntimeError("a stage read the registry before it was built")
        return self._registry

    @registry.setter
    def registry(self, registry: Registry) -> None:
        self._registry = registry


def _charter(run: _Run) -> None:
    charter_file = paths.charter_path(run.cache_dir)
    os.makedirs(os.path.dirname(charter_file) or run.cache_dir, exist_ok=True)
    process_charter(run.args.wg, charter_file, verbose=run.verbosity)
    # WG-level metadata (status / area / Additional Resources).
    write_group_info(run.args.wg, run.cache_dir, verbose=run.verbosity)


def _meetings(run: _Run) -> None:
    # The meeting clusters (date-spans → canonical codes) let transcripts match
    # interim transcripts to the right clustered meeting rather than orphaning
    # them.
    run.meeting_clusters = process_meetings(
        run.args.wg, run.cache_dir, verbose=run.verbosity, months=run.args.months
    )
    # Per-meeting attendance rosters (Datatracker `attended` API). Writes
    # attendance.md / attendance.json beside each meeting's minutes; the
    # registry reads the sidecars back to link attendees by person id.
    process_attendance(
        run.args.wg, run.cache_dir, run.meeting_clusters, verbose=run.verbosity
    )


def _mailing_list(run: _Run) -> None:
    # Auto-discovery (Datatracker → list name) only for a group; --mailing-list
    # extras work for every corpus.
    def _mail_progress(list_name: str, done: int, total: int) -> None:
        # Surface the IMAP download as mid-stage detail so a poller sees this
        # long stage moving (one stage covering tens of thousands of messages).
        run.tracker.detail(f"{list_name}: {done}/{total} messages downloaded")

    sync_mailing_list(
        run.args.wg,
        months=run.args.months,
        extra_lists=run.args.mailing_list,
        auto_discover=run.group_backed,
        verbose=run.verbosity,
        on_progress=_mail_progress,
        note_fn=run.note_fn,
    )


def _transcripts(run: _Run) -> None:
    # Download, then prepend a meeting-context header to each so chunks deep in
    # a 200KB transcript carry attribution. Interim transcripts (no meeting
    # number) are matched to a meeting cluster by date span; only truly
    # unmatched ones orphan.
    process_transcripts(
        run.args.wg,
        run.cache_dir,
        verbose=run.verbosity,
        months=run.args.months,
        meeting_clusters=run.meeting_clusters,
    )
    enrich_transcripts(run.cache_dir, verbose=run.verbosity, wg=run.args.wg)


def _documents(run: _Run) -> None:
    # Drafts and RFCs: only auto-discoverable for a group.
    process_documents(
        run.args.wg,
        run.cache_dir,
        verbose=run.verbosity,
        include_related=bool(run.args.include_related_drafts),
        include_rfc_bodies=bool(run.args.rfcs),
        note_fn=run.note_fn,
    )


def _drafts(run: _Run) -> None:
    # Extra drafts named with --draft aren't attributed to the WG in the
    # document API (often individual submissions the WG tracks but doesn't
    # own), and for a synthetic corpus they are the only draft source. The
    # generative sources (--author / --new-drafts) share the stage.
    if run.args.draft:
        process_extra_drafts(run.args.draft, run.cache_dir, verbose=run.verbosity)
    _gather_dynamic_drafts(
        run.args, run.cache_dir, run.persisted, run.verbosity, note_fn=run.note_fn
    )


def _pdf_text(run: _Run) -> None:
    # A sibling .pdf.txt for each PDF (slide decks, whiteboards), so the
    # chunker indexes slides rather than skipping binaries.
    extract_all_pdfs(
        run.cache_dir, verbose=run.verbosity, suppress_pdf=run.suppress_pdf
    )


def _github_archives(run: _Run) -> None:
    # The JSON archives; the per-issue and per-PR files are rendered from them
    # once the registry is built. Also prunes archives of repos no longer
    # tracked.
    download_github_archives(
        run.args.github, run.cache_dir, run.verbosity, note_fn=run.note_fn
    )


def _prune_untracked_repos(run: _Run) -> None:
    # A corpus with no repos still sheds the archives of any it used to track.
    download_github_archives([], run.cache_dir, run.verbosity, note_fn=run.note_fn)


def _identity_registry(run: _Run) -> None:
    # Consolidates mail / GitHub / Datatracker / draft surface forms into
    # canonical actors, before the files that name them are written.
    run.registry = build_registry(
        run.args.wg, verbose=run.verbosity, with_datatracker_roles=run.group_backed
    )


def _issue_and_pr_files(run: _Run) -> None:
    # A reading view of each GitHub issue and pull request with its comment
    # history under canonical names. Both read the same archives.
    write_issue_files(
        run.args.wg, run.cache_dir, registry=run.registry, verbose=run.verbosity
    )
    write_pull_files(run.cache_dir, registry=run.registry, verbose=run.verbosity)


def _thread_files(run: _Run) -> None:
    write_thread_files(
        run.args.wg, run.cache_dir, registry=run.registry, verbose=run.verbosity
    )


def _citations(run: _Run) -> None:
    # Cross-links drafts to the thread and issue files that cite them, so it
    # follows those stages; the digests read its counts, so it precedes them.
    citations_map = scan_citations(run.cache_dir, verbose=run.verbosity)
    write_citations_digest(run.cache_dir, citations_map, verbose=run.verbosity)
    # --add-mentioned-drafts reuses the scan to add drafts the corpus cites
    # but doesn't have.
    _gather_mentioned_drafts(
        run.args, run.cache_dir, citations_map.keys(), run.persisted, run.verbosity
    )
    # citation_counts() is used by overview at tool-call time; nothing
    # consumes the in-memory map further in the gather pipeline. Kept
    # imported so a future caller can compute it without re-scanning.
    _ = citation_counts


def _message_citations(run: _Run) -> None:
    # Archive-permalink URLs in message bodies resolved to the gathered
    # message → message_citations.md.
    build_message_citations(run.cache_dir, verbose=run.verbosity)


def _people(run: _Run) -> None:
    write_people_digest(run.args.wg, run.cache_dir, run.registry, verbose=run.verbosity)


def _timeline(run: _Run) -> None:
    write_timeline_digest(
        run.args.wg,
        run.cache_dir,
        run.registry,
        months=run.args.months,
        verbose=run.verbosity,
        group_backed=run.group_backed,
    )


def _digests(run: _Run) -> None:
    summarize_model: Any = None
    if run.args.summarize or run.args.summarize_model:
        summarize_model = run.args.summarize_model or _default_llm_model(run.verbosity)
    generate_digests(
        run.args.wg,
        run.cache_dir,
        summarize_model=summarize_model,
        verbose=run.verbosity,
        registry=run.registry,
    )


def _embedding_index(run: _Run) -> None:
    run.index_changed = build_index(
        run.args.wg,
        run.cache_dir,
        model_name=run.args.embed_model or DEFAULT_EMBED_MODEL,
        rebuild=run.args.rebuild_embeddings,
        verbose=run.verbosity,
        detail=run.tracker.detail,
    )
    _require_seeded_index(run.args.wg)


def _topic_map(run: _Run) -> None:
    # Clusters the index into themes for `overview` (and centroid routing): a
    # `topics.json` sidecar beside the index that rides publish. Best-effort,
    # so a failure here must not fail an otherwise good gather. Recomputing is
    # O(corpus) k-means, so skip it when the index didn't change and a sidecar
    # already exists (issue #190), unless the sidecar was derived from an
    # earlier build (a crash after the index was promoted but before the map
    # was written).
    try:
        # The skip decision and the clustering both read the index; they must
        # see the one just built, not the published version a cloud store
        # would otherwise stage for reads. Keep any index-reading check (e.g. a
        # staleness test) inside this block.
        with index_reads_from_workspace():
            if (
                run.index_changed
                or not has_topics(run.args.wg)
                or topics_stale(run.args.wg)
            ):
                generate_topics(run.args.wg, verbose=run.verbosity)
    except Exception as err:  # noqa: BLE001
        log(
            f"Topic map skipped ({type(err).__name__}: {err}).",
            run.verbosity,
            level=LogLevel.PROGRESS,
        )


def _always(_args: GatherOptions, _group_backed: bool) -> bool:
    return True


def _group(_args: GatherOptions, group_backed: bool) -> bool:
    # Charter, meetings, transcripts and the document list come from the
    # group's Datatracker record; a synthetic or custom corpus has none.
    return group_backed


def _has_drafts(args: GatherOptions, _group_backed: bool) -> bool:
    return bool(args.draft or args.author or args.new_drafts)


def _has_github(args: GatherOptions, _group_backed: bool) -> bool:
    return bool(args.github)


def _embeds(args: GatherOptions, _group_backed: bool) -> bool:
    # --no-embed defers the index (and so the topic map built from it).
    return not args.no_embed


@dataclass(frozen=True)
class Stage:
    """One gather stage: its name, whether it applies to a corpus (given its
    options and whether it is group-backed), and its work.
    `prune_when_skipped`, when set, runs in the stage's place when it doesn't
    apply, and reports no progress."""

    name: str
    applies: Callable[[GatherOptions, bool], bool]
    run: Callable[[_Run], None]
    prune_when_skipped: Optional[Callable[[_Run], None]] = None


#: The gather stages, in the order they run. `stage_plan` and `_gather_stages`
#: both read this, so the progress a client sees and the work done can't
#: disagree.
STAGES: List[Stage] = [
    Stage("charter", _group, _charter),
    Stage("meetings", _group, _meetings),
    Stage("mailing list", _always, _mailing_list),
    Stage("transcripts", _group, _transcripts),
    Stage("documents", _group, _documents),
    Stage("drafts", _has_drafts, _drafts),
    Stage("pdf text", _always, _pdf_text),
    Stage(
        "github archives",
        _has_github,
        _github_archives,
        prune_when_skipped=_prune_untracked_repos,
    ),
    Stage("identity registry", _always, _identity_registry),
    Stage("issue + PR files", _always, _issue_and_pr_files),
    Stage("thread files", _always, _thread_files),
    Stage("citations", _always, _citations),
    Stage("message citations", _always, _message_citations),
    Stage("people", _always, _people),
    Stage("timeline", _always, _timeline),
    Stage("digests", _always, _digests),
    Stage("embedding index", _embeds, _embedding_index),
    Stage("topic map", _embeds, _topic_map),
]


def _applicable(args: GatherOptions, group_backed: bool) -> List[tuple[Stage, bool]]:
    return [(stage, stage.applies(args, group_backed)) for stage in STAGES]


def stage_plan(args: GatherOptions, group_backed: bool) -> List[str]:
    """The names of the stages a gather of this corpus will run, in order."""
    return [stage.name for stage, ok in _applicable(args, group_backed) if ok]
