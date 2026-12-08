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

import sys
import traceback
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional

from ..access_stamp import record_access_enabled
from ..config import check as config_check
from ..gather import lifecycle
from ..gather.lifecycle import GatherBusy, GatherOutcome
from ..gather.options import GatherOptions
from ..gather.sequencer import (
    _gather_one,
    embed_settings,
    preflight,
    resolve_global_settings,
)
from ..gather.sources.attendance import ensure_attendance_index
from ..gather.sources.catalog import ensure_catalog_index
from ..gather.sources.groups import ensure_groups_index
from ..gather.sources.repo_discovery import print_discovery
from ..gather.sources.rfc_corpus import ensure_rfc_corpus
from ..gather.sources.rfcs import ensure_rfc_index
from ..last_run import SweepTally
from ..log import LogLevel, Verbosity, graceful_termination, log
from ..net import http_governor
from ..store.corpus import LeaseLost, get_corpus_store
from . import admin as cli_admin
from . import doctor
from . import list as cli_list
from . import search as cli_search
from . import settings as cli_settings
from .admin import reap_pointerless
from .commands import completion_parser, parse_command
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
    from ..singletons import attendance as attendance_reader  # noqa: PLC0415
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
    plenary = attendance_reader.load_plenary()
    registration = attendance_reader.load_registration()
    if plenary and registration:
        print(
            f"Attendance:    {len(plenary.sessions):,} plenary sessions, "
            f"{len(registration.meetings):,} meetings' registration"
        )
    else:
        print("Attendance:    record not available")


def _housekeeping(
    verbosity: Verbosity,
    forced: bool = False,
    embed_model: Optional[str] = None,
    embed: bool = True,
    guarded: bool = False,
    seeding: Optional[bool] = None,
    reap: bool = False,
) -> Optional[str]:
    """Refresh the mirrors and skills a gather keeps current.

    Best-effort, never blocks exit. Runs after every gather — and on its own
    for `--init`, because the automatic pull rides this path and a deployment
    that only ever reads never reaches it, leaving the RFC tools unavailable
    with nothing obvious to do about it. `forced` skips the RFC corpus's
    once-an-hour throttle, since asking explicitly is the point.

    `guarded` logs and swallows an exception from any one step so the later
    steps still run, for a caller that must not change its exit status.
    `seeding` is this run's `--seed` / `--no-seed`, if given. `reap` (`--all`)
    also deletes failed first gathers from the store, always guarded.

    Returns why the RFC full-text corpus was not installed, if it was not, for
    `--init` to report.
    """

    def step(name: str, fn: Callable[[], Any], guard: bool = guarded) -> Any:
        if not guard:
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
        reason = step(
            "rfc corpus",
            lambda: ensure_rfc_corpus(verbosity, interval=0.0, seeding=seeding),
        )
    else:
        reason = step(
            "rfc corpus", lambda: ensure_rfc_corpus(verbosity, seeding=seeding)
        )
    step("catalog", lambda: ensure_catalog_index(verbosity))
    step(
        "groups",
        lambda: ensure_groups_index(
            verbosity,
            force=forced,
            embed_model=embed_model,
            embed=embed,
            seeding=seeding,
        ),
    )
    step(
        "attendance",
        lambda: ensure_attendance_index(verbosity, force=forced, seeding=seeding),
    )
    step("skills", lambda: sync_if_pristine(verbosity))
    if reap:
        step(
            "pointerless corpora",
            lambda: reap_pointerless(get_corpus_store(), verbosity),
            guard=True,
        )
    return reason


def _idle_housekeeping(args: GatherOptions, verbosity: Verbosity) -> None:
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
        model, embed = embed_settings(args)
    except Exception as exc:  # noqa: BLE001
        log(
            f"housekeeping skipped: {type(exc).__name__}: {exc}",
            verbosity,
            level=LogLevel.ERROR,
        )
        return
    _housekeeping(
        verbosity,
        embed_model=model,
        embed=embed,
        guarded=True,
        seeding=args.seed,
        reap=True,
    )


#: The source flags a status record's `spec` carries, mirroring what
#: `GatherSpec.to_dict` records for an MCP gather (only those set).
_SPEC_FIELDS = (
    "mailing_list",
    "draft",
    "github",
    "author",
    "new_drafts",
    "months",
    "add_mentioned_drafts",
    "include_related_drafts",
)


def _status_spec(args: GatherOptions) -> Dict[str, Any]:
    spec: Dict[str, Any] = {"corpus": args.wg}
    for key in _SPEC_FIELDS:
        value = getattr(args, key, None)
        if value:
            spec[key] = list(value) if isinstance(value, list) else value
    return spec


#: Outcomes that make the process exit non-zero: a name that resolved to nothing,
#: and one Datatracker could not be asked about.
_FAILED_OUTCOMES = (GatherOutcome.UNUSABLE, GatherOutcome.UNAVAILABLE)


def _gather(args: GatherOptions, verbosity: Verbosity) -> Optional[GatherOutcome]:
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
            spec=_status_spec(pre.args),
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


def _log_finished(
    what: str, tally: SweepTally, verbosity: Verbosity, exit_status: int
) -> Dict[str, Any]:
    """Log the closing line of a run over several corpora; returns its record."""
    run = tally.finish(exit_status)
    busy = f" ({', '.join(tally.busy)})" if tally.busy else ""
    failed = f" ({', '.join(tally.failed)})" if tally.failed else ""
    log(
        f"{what} finished: {run['gathered']} gathered, {run['fresh']} not due, "
        f"{run['busy']} busy{busy}, {run['retired']} retired, "
        f"{run['failed']} failed{failed}",
        verbosity,
        level=LogLevel.STATUS,
        fields={"event": f"{what.lower()}_finished", **run},
    )
    return run


def _record_sweep(tally: SweepTally, verbosity: Verbosity, exit_status: int) -> None:
    """Log and store what an `--all` sweep did, for the dead-man's switch on
    the serve side. A store that refuses the write must not change the exit
    status the sweep has earned."""
    run = _log_finished("Sweep", tally, verbosity, exit_status)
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


def _gather_named(gathers: List[GatherOptions], verbosity: Verbosity) -> bool:
    """Gather each corpus a command named; True if any failed. A named gather
    is a request for *this* invocation to do the work, so a corpus held
    elsewhere is a failure here, as is an unusable name. With several names,
    one corpus's fault is logged and the rest still run, as a shell loop
    would; a single name raises as it always has."""
    if len(gathers) == 1:
        return _gather(gathers[0], verbosity) in (None, *_FAILED_OUTCOMES)
    tally = SweepTally()
    for one in gathers:
        # One corpus's host cool-down must not fail every corpus after it.
        http_governor.clear_cooldowns()
        try:
            outcome = _gather(one, verbosity)
        except Exception as exc:  # noqa: BLE001
            log(
                f"{one.wg}: gather failed: {type(exc).__name__}: {exc}",
                verbosity,
                level=LogLevel.ERROR,
            )
            log(traceback.format_exc(), verbosity, level=LogLevel.PROGRESS)
            tally.failed.append(one.wg)
        else:
            tally.note(one.wg, None if outcome is None else outcome.value)
    failed = bool(tally.busy or tally.failed)
    _log_finished("Gather", tally, verbosity, 1 if failed else 0)
    return failed


@graceful_termination
def main() -> None:  # noqa: PLR0912
    maybe_autocomplete(completion_parser())
    cmd = parse_command(sys.argv[1:])

    if cmd.action == "completion":
        sys.exit(print_completion_snippet(cmd.shell or ""))

    if cmd.action == "install-skills":
        sys.exit(install_skills())

    # `list` reads only the local cache, so it runs ahead of the store check.
    if cmd.action == "list":
        sys.exit(cli_list.print_cached_wgs())

    if cmd.action == "discover-github":
        sys.exit(print_discovery(cmd.corpora[0]))

    if cmd.action == "search" and cmd.search is not None:
        sys.exit(cli_search.run(cmd.search))

    # Reports a bad config as one of its checks instead of refusing it.
    if cmd.action == "doctor" and cmd.admin is not None:
        sys.exit(doctor.run(cmd.admin))

    # Ahead of the check too: `config set` is how a bad setting gets fixed.
    if cmd.action == "config" and cmd.admin is not None:
        sys.exit(cli_settings.run(cmd.admin))

    config_check.enforce(config_check.check())

    if cmd.admin is not None:
        sys.exit(cli_admin.run(cmd.admin))

    verbosity = cmd.verbosity
    options = cmd.options

    if cmd.action == "init":
        # Saves the flags first, so `init --seed` re-enables seeding and then
        # acts on it. Otherwise the one remedy for the state `init` most often
        # has to report — seeding turned off — is a gather, which is exactly
        # what the user of this command does not have a corpus for.
        model, embed = embed_settings(options, save=True)
        reason = _housekeeping(verbosity, forced=True, embed_model=model, embed=embed)
        if verbosity is not Verbosity.QUIET:
            _init_report(reason)
        sys.exit(0)

    if cmd.used_within is not None and not record_access_enabled():
        cmd.parser.error(
            "--used-within needs read access to be recorded, but "
            "IETF_LLM_RECORD_ACCESS=off; unset it here and on the serve side"
        )

    tally: Optional[SweepTally] = None
    if cmd.action == "refresh":
        tally = SweepTally()
        targets = cli_list.all_corpora()
        if not targets:
            print(
                "No gathered corpora found. "
                "Run `ietf-llm gather <name>` once per corpus first.",
                file=sys.stderr,
            )
            _idle_housekeeping(options, verbosity)
            _record_sweep(tally, verbosity, 1)
            sys.exit(1)
        if cmd.used_within is not None:
            used = cli_list.filter_recently_used(targets, cmd.used_within)
            tally.retired = len(targets) - len(used)
            if verbosity != Verbosity.QUIET:
                note = cli_list.retired_note(targets, used, cmd.used_within)
                if note:
                    print(note, file=sys.stderr)
            targets = used
            if not targets:
                # A successful no-op for a cron: corpora exist, none were used
                # recently, so there is nothing to refresh. Distinct from the
                # empty-store error above.
                if verbosity != Verbosity.QUIET:
                    print(
                        f"No corpora read within the last {cmd.used_within} "
                        "days; nothing to refresh.",
                        file=sys.stderr,
                    )
                _idle_housekeeping(options, verbosity)
                _record_sweep(tally, verbosity, 0)
                sys.exit(0)
        if verbosity != Verbosity.QUIET:
            print(
                f"Refreshing {len(targets)} corpora: {', '.join(targets)}",
                file=sys.stderr,
            )
        # Once for the sweep, not per corpus: the settings are global.
        options = resolve_global_settings(options)
        failed = False
        for wg in targets:
            one = replace(options, wg=wg)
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
        options = resolve_global_settings(options)
        failed = _gather_named(replace(cmd, options=options).gathers(), verbosity)

    model, embed = embed_settings(options)
    _housekeeping(
        verbosity,
        embed_model=model,
        embed=embed,
        seeding=options.seed,
        reap=tally is not None,
    )
    if tally is not None:
        _record_sweep(tally, verbosity, 1 if failed else 0)
    if failed:
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
