#!/usr/bin/env python
# PYTHON_ARGCOMPLETE_OK
"""`ietf-llm` — gather and index the public record of an IETF effort.

Populates ~/.cache/ietf-llm/<wg>/ with the charter, drafts, meeting
materials, transcripts, mailing list, and GitHub issues for a Working
Group, then (optionally) builds an embedding index and LLM-summarised
digest files. The cache is the canonical source of truth — the MCP
server and `ietf-llm-search` both read from it.
"""

from __future__ import annotations

import argparse
import copy
import sys
import traceback
from typing import Any, Callable, Dict, Optional

from ..access_stamp import record_access_enabled
from ..config import service as service_config
from ..gather import lifecycle
from ..gather.cli import build_parser
from ..gather.lifecycle import GatherBusy, GatherOutcome
from ..gather.sequencer import (
    _gather_one,
    _persist_seed_toggle,
    embed_settings,
    preflight,
)
from ..gather.sources.catalog import ensure_catalog_index
from ..gather.sources.groups import ensure_groups_index
from ..gather.sources.repo_discovery import print_discovery
from ..gather.sources.rfc_corpus import ensure_rfc_corpus
from ..gather.sources.rfcs import ensure_rfc_index
from ..last_run import SweepTally
from ..log import LogLevel, Verbosity, graceful_termination, log
from ..months import months_request_error
from ..net import http_governor
from ..store.corpus import LeaseLost, get_corpus_store
from . import list as cli_list
from .completion import maybe_autocomplete, print_completion_snippet
from .skill_install import install_skills, sync_if_pristine


def _init_report(rfc_corpus_reason: Optional[str] = None) -> None:
    """Say what state `--init` left the machine in.

    The housekeeping steps log only when they *change* something, which is
    right after a gather — noise nobody asked for — and wrong for a command
    whose entire job is setting a machine up. A successful `--init` on an
    already-current machine otherwise prints nothing but unrelated skill
    warnings, and the user cannot tell it from a silent failure.

    `rfc_corpus_reason` is what `ensure_rfc_corpus` returned. A guessed hint
    here cannot do that job: seeding turned off, an empty seed URL, an
    unreachable store and a store missing the entry all end in the same
    "not installed", and only the step that declined knows which.
    """
    from ..gather.sources.rfc_corpus import installed_build  # noqa: PLC0415
    from ..singletons import catalog as catalog_reader  # noqa: PLC0415
    from ..singletons import groups as group_reader  # noqa: PLC0415
    from ..singletons.rfcs import _load as load_rfcs  # noqa: PLC0415

    rfcs = load_rfcs()
    print(
        f"RFC metadata:  {len(rfcs.all_rfcs):,} RFCs"
        if rfcs
        else "RFC metadata:  not available"
    )
    build = installed_build()
    if build:
        print(f"RFC full text: installed, build {build}")
    else:
        why = rfc_corpus_reason or "the cache may not be writable"
        print(
            "RFC full text: NOT installed — search_rfc_text and "
            "get_rfc_section will be unavailable.\n"
            f"               Because: {why}."
        )
    efforts = catalog_reader._load()
    print(
        f"Efforts:       {len(efforts):,} in the catalog"
        if efforts
        else "Efforts:       catalog not available"
    )
    chartered = group_reader.load_groups()
    if chartered:
        held = sum(1 for g in chartered if group_reader.charter_text(g["acronym"]))
        print(f"Groups:        {len(chartered):,} chartered, {held:,} charters held")
    else:
        print("Groups:        chartered-group mirror not available")


def _housekeeping(
    verbosity: Verbosity,
    forced: bool = False,
    embed_model: Optional[str] = None,
    embed: bool = True,
    guarded: bool = False,
) -> Optional[str]:
    """Refresh the mirrors and skills a gather keeps current.

    Best-effort, never blocks exit. Runs after every gather — and on its own
    for `--init`, because the automatic pull rides this path and a deployment
    that only ever reads never reaches it, leaving the RFC tools unavailable
    with nothing obvious to do about it. `forced` skips the RFC corpus's
    once-an-hour throttle, since asking explicitly is the point.

    `guarded` logs and swallows an exception from any one step so the later
    steps still run, for a caller that must not change its exit status.

    Returns why the RFC full-text corpus was not installed, if it was not, for
    `--init` to report.
    """

    def step(name: str, fn: Callable[[], Any]) -> Any:
        if not guarded:
            return fn()
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            log(
                f"housekeeping: {name} failed: {type(exc).__name__}: {exc}",
                verbosity,
                level=LogLevel.ERROR,
            )
            log(traceback.format_exc(), verbosity, level=LogLevel.PROGRESS)
            return None

    step("rfc index", lambda: ensure_rfc_index(verbosity))
    if forced:
        reason = step("rfc corpus", lambda: ensure_rfc_corpus(verbosity, interval=0.0))
    else:
        reason = step("rfc corpus", lambda: ensure_rfc_corpus(verbosity))
    step("catalog", lambda: ensure_catalog_index(verbosity))
    step(
        "groups",
        lambda: ensure_groups_index(
            verbosity, force=forced, embed_model=embed_model, embed=embed
        ),
    )
    step("skills", lambda: sync_if_pristine(verbosity))
    return reason


def _idle_housekeeping(args: argparse.Namespace, verbosity: Verbosity) -> None:
    """Housekeeping for an `--all` run that has nothing to gather.

    On the cloud backend the RFC, group and catalog data reach readers only
    when the CLI publishes them, so a scheduled `--all` that exits early (an
    empty store, or `--used-within` finding nothing) would leave a new
    deployment serving none of it. Skipped on the local backend: there the
    caller already knows no corpus exists or none is in use, and the RFC seed
    is a 285 MB download that `--init` or the first real gather brings.

    Never changes the exit status the caller is about to use: each step's
    failure is logged and swallowed.
    """
    try:
        if not get_corpus_store().holds_singletons():
            return
        # `preflight` does this for a gather; an idle run reaches no preflight.
        _persist_seed_toggle(args)
        model, embed = embed_settings(args)
    except Exception as exc:  # noqa: BLE001
        log(
            f"housekeeping skipped: {type(exc).__name__}: {exc}",
            verbosity,
            level=LogLevel.ERROR,
        )
        return
    _housekeeping(verbosity, embed_model=model, embed=embed, guarded=True)


#: The source flags a status record's `spec` carries, mirroring what
#: `GatherSpec.to_dict` records for an MCP gather (only those set).
_SPEC_FIELDS = (
    "mailing_list",
    "draft",
    "github",
    "github_label",
    "exclude_github_label",
    "author",
    "new_drafts",
    "months",
    "add_mentioned_drafts",
    "include_related_drafts",
)


def _status_spec(args: argparse.Namespace) -> Dict[str, Any]:
    spec: Dict[str, Any] = {"corpus": args.wg}
    for key in _SPEC_FIELDS:
        value = getattr(args, key, None)
        if value:
            spec[key] = list(value) if isinstance(value, list) else value
    return spec


#: Outcomes that make the process exit non-zero: a name that resolved to nothing,
#: and one Datatracker could not be asked about.
_FAILED_OUTCOMES = (GatherOutcome.UNUSABLE, GatherOutcome.UNAVAILABLE)


def _gather(args: argparse.Namespace, verbosity: Verbosity) -> Optional[GatherOutcome]:
    """Gather `args.wg` through the store lifecycle: lease and fleet slot,
    seed/hydrate, the stages, then publish — which on the cloud backend is what
    makes the result visible at all (issue #258), and on the local backend is
    a no-op. Returns the outcome, or None when another gatherer (an in-session
    MCP gather here, or another host) already holds the corpus.

    A mistyped name or a corpus that is not due is settled by `preflight`
    first, against the store's published gather time, so it takes no lease,
    slot or status record and downloads nothing."""
    store = get_corpus_store()
    pre = preflight(args, verbosity, gathered_at=store.gathered_at)
    if pre.outcome is not None:
        return pre.outcome
    try:
        return lifecycle.gather_and_publish(
            store,
            args.wg,
            lambda progress, note: _gather_one(
                args, verbosity, progress=progress, note_fn=note, pre=pre
            ),
            spec=_status_spec(args),
            verbosity=verbosity,
            fresh=args.clear_cache,
        )
    except GatherBusy as busy:
        log(
            f"{busy}; not gathering it here. Check `gather_status` or re-run "
            "once it finishes.",
            verbosity,
            level=LogLevel.STATUS,
        )
        return None
    except LeaseLost as lost:
        # Another gatherer took the corpus over mid-run (or moved the pointer),
        # so nothing was published. Like a busy corpus: not an outcome of this
        # run, and a sweep carries on to the next one.
        log(str(lost), verbosity, level=LogLevel.ERROR)
        return None


def _record_sweep(tally: SweepTally, verbosity: Verbosity, exit_status: int) -> None:
    """Log and store what an `--all` sweep did, for the dead-man's switch on
    the serve side. A store that refuses the write must not change the exit
    status the sweep has earned."""
    run = tally.finish(exit_status)
    busy = f" ({', '.join(tally.busy)})" if tally.busy else ""
    failed = f" ({', '.join(tally.failed)})" if tally.failed else ""
    log(
        f"Sweep finished: {run['gathered']} gathered, {run['fresh']} not due, "
        f"{run['busy']} busy{busy}, {run['retired']} retired, "
        f"{run['failed']} failed{failed}",
        verbosity,
        level=LogLevel.STATUS,
        fields={"event": "sweep_finished", **run},
    )
    try:
        why = get_corpus_store().record_last_run(run)
    except Exception as exc:  # noqa: BLE001
        log(
            f"could not record the sweep: {type(exc).__name__}: {exc}",
            verbosity,
            level=LogLevel.ERROR,
        )
        return
    if why is not None:
        log(f"sweep not recorded: {why}", verbosity, level=LogLevel.WARN)


def _check_store_config() -> None:
    """Report a misconfigured store as one line and exit 1, instead of a
    traceback from the first command that touches it. Exit 1 rather than 2 to
    stay clear of argparse's usage-error code."""
    ignored = service_config.store_url_ignored_warning()
    if ignored:
        log(ignored, level=LogLevel.WARN)
    try:
        get_corpus_store()
    except ValueError as err:
        log(f"Refusing to start: {err}", level=LogLevel.ERROR)
        sys.exit(1)
    if service_config.store_backend() == "cloud":
        problem = service_config.scratch_dir_problem()
        if problem:
            log(f"Refusing to start: {problem}", level=LogLevel.ERROR)
            sys.exit(1)


@graceful_termination
def main() -> None:  # noqa: PLR0912
    parser = build_parser()
    maybe_autocomplete(parser)
    args = parser.parse_args()

    if args.completion:
        sys.exit(print_completion_snippet(args.completion))

    if args.install_skills:
        sys.exit(install_skills())

    # `--list` reads only the local cache, so it runs ahead of the store check.
    if args.list_wgs:
        sys.exit(cli_list.print_cached_wgs())

    if args.discover_github:
        if not args.wg:
            parser.error("--discover-github needs a Working Group name")
        sys.exit(print_discovery(args.wg))

    _check_store_config()

    if args.all and args.wg:
        parser.error("--all is mutually exclusive with a positional NAME argument")
    if args.all and args.clear_config:
        parser.error(
            "--clear-config is refused with --all (too easy to nuke "
            "every corpus's config by accident); clear one corpus at a time"
        )
    if args.all and args.clear_cache:
        parser.error(
            "--clear-cache is refused with --all (it would discard every "
            "corpus's cached mail, which cannot be downloaded again once it "
            "is older than --months); clear one corpus at a time"
        )
    if not args.all and not args.wg and not args.init_machine:
        parser.error(
            "a corpus name is required (unless using --init, --install-skills "
            "or --all)"
        )

    verbosity = Verbosity.STATUS
    if args.quiet:
        verbosity = Verbosity.QUIET
    elif args.verbose:
        verbosity = Verbosity.VERBOSE

    months_error = months_request_error(args.months, args.force, args.new_drafts)
    if months_error:
        parser.error(months_error)

    if args.init_machine:
        # After verbosity is resolved, before the gather-argument validation
        # below: --init takes no corpus, so those checks do not apply to it.
        #
        # The toggle first, so `--init --seed` re-enables seeding and then acts
        # on it. Otherwise the one remedy for the state --init most often has
        # to report — seeding turned off — is a gather, which is exactly what
        # the user of this flag does not have a corpus for.
        _persist_seed_toggle(args)
        model, embed = embed_settings(args)
        reason = _housekeeping(verbosity, forced=True, embed_model=model, embed=embed)
        if verbosity is not Verbosity.QUIET:
            _init_report(reason)
        sys.exit(0)

    if args.used_within is not None:
        if not args.all:
            parser.error("--used-within is only valid with --all")
        if args.used_within < 1:
            parser.error("--used-within DAYS must be a positive integer")
        if not record_access_enabled():
            parser.error(
                "--used-within needs read access to be recorded, but "
                "IETF_LLM_RECORD_ACCESS=off; unset it here and on the serve side"
            )

    tally: Optional[SweepTally] = None
    if args.all:
        tally = SweepTally()
        targets = cli_list.all_corpora()
        if not targets:
            print(
                "No gathered corpora found. "
                "Run `ietf-llm <name>` once per corpus first.",
                file=sys.stderr,
            )
            _idle_housekeeping(args, verbosity)
            _record_sweep(tally, verbosity, 1)
            sys.exit(1)
        if args.used_within is not None:
            used = cli_list.filter_recently_used(targets, args.used_within)
            tally.retired = len(targets) - len(used)
            if verbosity != Verbosity.QUIET:
                note = cli_list.retired_note(targets, used, args.used_within)
                if note:
                    print(note, file=sys.stderr)
            targets = used
            if not targets:
                # A successful no-op for a cron: corpora exist, none were used
                # recently, so there is nothing to refresh. Distinct from the
                # empty-store error above.
                if verbosity != Verbosity.QUIET:
                    print(
                        f"No corpora read within the last {args.used_within} "
                        "days; nothing to refresh.",
                        file=sys.stderr,
                    )
                _idle_housekeeping(args, verbosity)
                _record_sweep(tally, verbosity, 0)
                sys.exit(0)
        if verbosity != Verbosity.QUIET:
            print(
                f"Refreshing {len(targets)} corpora: {', '.join(targets)}",
                file=sys.stderr,
            )
        # Each corpus needs its own args object: _gather_one -> config.merge
        # mutates args in place (folding the corpus's persisted sources back
        # onto it) and persists the result. A shared Namespace would carry
        # corpus A's github/draft/mailing-list sources and flags into corpus
        # B's merge — union'ing them into B's saved config and compounding on
        # each --all run — and would also suppress B's repo auto-discovery.
        base = vars(args)
        failed = False
        for wg in targets:
            one = argparse.Namespace(**copy.deepcopy(base))
            one.wg = wg
            # One corpus's host cool-down must not fail every corpus after it.
            http_governor.clear_cooldowns()
            # A sweep refreshes what needs refreshing: a corpus another gatherer
            # is already refreshing (None) needs nothing from this run.
            try:
                outcome = _gather(one, verbosity)
            except Exception as exc:  # noqa: BLE001
                # One corpus's publish or backend fault must not leave the rest
                # of an unattended sweep stale; the exit status still reports it.
                log(
                    f"{wg}: gather failed: {type(exc).__name__}: {exc}",
                    verbosity,
                    level=LogLevel.ERROR,
                )
                log(traceback.format_exc(), verbosity, level=LogLevel.PROGRESS)
                tally.failed.append(wg)
                failed = True
            else:
                tally.note(wg, None if outcome is None else outcome.value)
                failed = failed or outcome in _FAILED_OUTCOMES
    else:
        # A named gather is a request for *this* invocation to do the work, so
        # a corpus held elsewhere is a failure here, as is an unusable name.
        failed = _gather(args, verbosity) in (None, *_FAILED_OUTCOMES)

    model, embed = embed_settings(args)
    _housekeeping(verbosity, embed_model=model, embed=embed)
    if tally is not None:
        _record_sweep(tally, verbosity, 1 if failed else 0)
    if failed:
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
