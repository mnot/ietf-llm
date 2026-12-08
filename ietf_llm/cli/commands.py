"""Parse an `ietf-llm` command line into the `Command` it asks for.

Two forms reach the same commands. The subcommands (`ietf-llm gather NAME`,
`ietf-llm refresh`, ...) and the flag form they replaced (`ietf-llm NAME`,
`--all`, `--list`, ...), which stays as an alias. The first positional
argument picks between them: a subcommand if it names one, otherwise a corpus.
"""

from __future__ import annotations

import argparse
import os
import shlex
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, cast

from .. import __version__
from ..config.registry import global_keys
from ..gather.cli import (
    add_embed_arguments,
    add_gather_arguments,
    add_seed_arguments,
    add_used_within,
    add_verbosity_arguments,
    build_parser,
    gather_options,
)
from ..gather.options import GatherOptions
from ..log import Verbosity
from ..months import months_request_error
from .completion import set_wg_completer, wg_completer
from .search import add_search_arguments

#: Each name here hides the corpus of the same name from `ietf-llm NAME`;
#: `ietf-llm gather NAME` still reaches it.
SUBCOMMANDS = (
    "gather",
    "refresh",
    "list",
    "init",
    "search",
    "skills",
    "completion",
    "doctor",
    "status",
    "versions",
    "rollback",
    "unlock",
    "rm",
    "config",
)

#: The operator subcommands whose parsed arguments travel as `Command.admin`.
ADMIN_COMMANDS = ("doctor", "status", "versions", "rollback", "unlock", "rm", "config")

SHELLS = ("bash", "zsh", "fish")


@dataclass(frozen=True)
class Command:
    """What one `ietf-llm` invocation asks for. `action` is a subcommand name,
    `install-skills`, or `discover-github` (which has only a flag form)."""

    action: str
    #: The parser that read the command line, for reporting a usage error.
    parser: argparse.ArgumentParser = field(compare=False, repr=False)
    #: Settings shared by every corpus gathered; `wg` is empty.
    options: GatherOptions = field(default_factory=lambda: GatherOptions(wg=""))
    corpora: Tuple[str, ...] = ()
    used_within: Optional[int] = None
    shell: Optional[str] = None
    search: Optional[argparse.Namespace] = None
    admin: Optional[argparse.Namespace] = None
    verbosity: Verbosity = Verbosity.STATUS

    def gathers(self) -> List[GatherOptions]:
        """The options for each corpus named."""
        return [replace(self.options, wg=name) for name in self.corpora]


def parse_command(argv: Sequence[str]) -> Command:
    """The `Command` that `ietf-llm` with arguments `argv` runs. Exits through
    `argparse` on a usage error, `--help` or `--version`."""
    flags = build_parser()
    parser = build_command_parser()
    subcommands = _subcommands(parser)
    at = _first_positional(argv, flags, subcommands.values())
    if at is not None and argv[at] in SUBCOMMANDS:
        sub = subcommands[argv[at]]
        # Options may come before the name, as with a corpus; they are the
        # subcommand's own.
        rest = [*argv[:at], *argv[at + 1 :]]
        if argv[at] == "gather":
            # `nargs="+"` alone refuses a name after an option.
            return _from_subcommand(sub.parse_intermixed_args(rest))
        return _from_subcommand(sub.parse_args(rest))
    if at is None and any(arg in ("-h", "--help") for arg in argv):
        parser.parse_args(["--help"])
    return _from_flags(flags, flags.parse_args(argv))


def _subcommands(
    parser: argparse.ArgumentParser,
) -> Dict[str, argparse.ArgumentParser]:
    """`parser`'s subcommand parsers, by name."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return dict(cast(Dict[str, argparse.ArgumentParser], action.choices))
    return {}


def build_command_parser() -> argparse.ArgumentParser:
    """The parser for the subcommand form."""
    parser = argparse.ArgumentParser(
        prog="ietf-llm",
        description="Gather, refresh and search the public record of IETF efforts.",
        epilog="`ietf-llm NAME [OPTIONS]` still gathers NAME, and the flags "
        "--all, --list, --init, --install-skills, --completion SHELL and "
        "--discover-github NAME still work. A corpus named like a command is "
        "gathered with `ietf-llm gather NAME`, and given to --discover-github "
        "after `--`.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    gather = _add(
        commands,
        "gather",
        "Gather one or more corpora into the local cache.",
        "Gather each NAME in turn with the same options. A failure in one "
        "does not stop the rest; the exit status is non-zero if any failed.",
    )
    names = gather.add_argument(
        "corpora",
        nargs="+",
        metavar="NAME",
        help="Corpus to gather: a Working Group / Research Group / editorial "
        "WG / BoF shortname (e.g. 'httpbis'), a mailing list (e.g. "
        "'last-call'), or a custom label given explicit sources.",
    )
    set_wg_completer(names)
    add_gather_arguments(gather)

    refresh = _add(
        commands,
        "refresh",
        "Refresh every gathered corpus with its saved options.",
        "Refresh every gathered corpus the configured store knows about, "
        "using each one's persisted gather config. Exits non-zero if any "
        "corpus failed to gather.",
    )
    add_used_within(refresh)
    add_gather_arguments(refresh, per_corpus=False)
    # Accepted only to explain the refusal.
    for flag in ("--clear-cache", "--clear-config"):
        refresh.add_argument(flag, action="store_true", help=argparse.SUPPRESS)

    _add(
        commands,
        "list",
        "List the cached corpora.",
        "List the corpora already cached, with kind, status, last-gathered "
        "date and subject.",
    )

    init = _add(
        commands,
        "init",
        "Set this machine up without gathering.",
        "Refresh the RFC-series metadata mirror and the effort catalog, "
        "install the full text of the RFC series from the seed store (about "
        "285 MB), and sync the bundled skills. Every gather does this as "
        "housekeeping; this is for a machine that never gathers.",
    )
    add_seed_arguments(init, save=True)
    add_embed_arguments(init, save=True)
    add_verbosity_arguments(init)

    search = _add(
        commands,
        "search",
        "Semantic search over a gathered corpus.",
        "Semantic search over a gathered corpus, on stdout.",
    )
    add_search_arguments(search)

    skills = _add(commands, "skills", "Manage the bundled IETF skills.")
    skill_commands = skills.add_subparsers(
        dest="skills_command", required=True, metavar="COMMAND"
    )
    _add(
        skill_commands,
        "install",
        "Install the bundled skills into each agent tool found.",
        "Install the bundled IETF skills into every supported agent harness "
        "found on this machine (Claude Code, Codex, Gemini CLI, opencode), "
        "overwriting any existing copy.",
        command="install-skills",
    )

    completion = _add(
        commands,
        "completion",
        "Print a shell tab-completion script.",
        'Print a shell tab-completion script; enable it with e.g. `eval "$('
        'ietf-llm completion zsh)"` in your shell rc.',
    )
    completion.add_argument("shell", choices=SHELLS, metavar="SHELL")

    doctor = _add(
        commands,
        "doctor",
        "Check this deployment's configuration and bucket.",
        "Check the configuration, the bucket's credentials, conditional writes "
        "and delete permissions, the scratch dir and the embedding model, "
        "reporting each as pass, fail (with the fix) or skip. Exits non-zero "
        "if any check fails. The bucket checks write and delete a few objects "
        "under doctor/ in the bucket.",
    )
    doctor.add_argument(
        "--embed",
        action="store_true",
        help="Also embed one string with the configured model: a request to "
        "a remote endpoint, or loading an on-device one.",
    )
    _add_json(doctor)

    status = _add(
        commands,
        "status",
        "Show what the store holds for each corpus, and the fleet state.",
        "One line per corpus: its current version and when it was gathered, "
        "the gather lease, the last gather's state and the last read. Then the "
        "fleet's gather slots, the last `refresh` sweep and when each shared "
        "mirror was last confirmed current. Reads only.",
    )
    _add_json(status)

    versions = _add(
        commands,
        "versions",
        "List the stored versions of one corpus.",
        "List the versions stored for NAME, oldest first: which is current, "
        "which are complete (have a manifest), and when each was gathered. "
        "Reads only.",
    )
    set_wg_completer(versions.add_argument("corpus", metavar="NAME"))
    _add_json(versions)

    rollback = _add(
        commands,
        "rollback",
        "Point a corpus back at an earlier stored version.",
        "Make the newest complete version older than the current one (or "
        "--to VERSION) current again. Refused while a gather holds the "
        "corpus's lease, since its publish would replace the rollback.",
    )
    set_wg_completer(rollback.add_argument("corpus", metavar="NAME"))
    rollback.add_argument(
        "--to", metavar="VERSION", help="The version to make current."
    )
    rollback.add_argument(
        "--force",
        action="store_true",
        help="Roll back even while a gather holds the lease.",
    )

    unlock = _add(
        commands,
        "unlock",
        "Release a gather lease whose holder died.",
        "Show who holds NAME's gather lease and until when, then release it "
        "and the holder's fleet gather slot. Use it only once you're sure "
        "nothing is gathering NAME.",
    )
    set_wg_completer(unlock.add_argument("corpus", metavar="NAME"))
    _add_yes(unlock)

    rm = _add(
        commands,
        "rm",
        "Delete everything the store holds for a corpus.",
        "Delete NAME's pointer, versions, status, access stamp, saved config "
        "and stored gather caches. Stored mailing-list mail older than the "
        "--months window can't be fetched again. Refused while a gather "
        "holds the corpus's lease.",
    )
    set_wg_completer(rm.add_argument("corpus", metavar="NAME"))
    _add_yes(rm)

    settings = _add(
        commands,
        "config",
        "Show or change the global settings.",
        "`show` lists every IETF_LLM_* setting with the value in force and where "
        "it comes from: the environment, the global config file or the default. "
        "Secrets are hidden. `set` and `unset` change the global config file, "
        "which applies to every corpus; the environment still wins over it.",
    )
    setting_commands = settings.add_subparsers(
        dest="config_command", required=True, metavar="COMMAND"
    )
    show = _add(
        setting_commands, "show", "Show every setting and its source.", command="config"
    )
    _add_json(show)
    keys = sorted(global_keys())
    set_key = _add(setting_commands, "set", "Save a global setting.", command="config")
    set_key.add_argument("key", choices=keys, metavar="KEY")
    set_key.add_argument("value", metavar="VALUE")
    unset_key = _add(
        setting_commands,
        "unset",
        "Remove a global setting, so the default applies.",
        command="config",
    )
    unset_key.add_argument("key", choices=keys, metavar="KEY")
    return parser


def _add_yes(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Don't ask for confirmation; required when not run interactively.",
    )


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="Print JSON.")


def _add(
    commands: Any,
    name: str,
    summary: str,
    description: Optional[str] = None,
    command: Optional[str] = None,
) -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = commands.add_parser(
        name, help=summary, description=description or summary
    )
    parser.add_argument(
        "--version", action="version", version=f"ietf-llm {__version__}"
    )
    parser.set_defaults(action=command or name, parser=parser)
    return parser


def _verbosity(args: argparse.Namespace) -> Verbosity:
    if getattr(args, "quiet", False):
        return Verbosity.QUIET
    if getattr(args, "verbose", False):
        return Verbosity.VERBOSE
    return Verbosity.STATUS


def _from_subcommand(args: argparse.Namespace) -> Command:
    parser: argparse.ArgumentParser = args.parser
    action: str = args.action
    if action == "refresh":
        _refuse_clearing(parser, args, "refresh")
    if action in ("gather", "refresh"):
        error = months_request_error(args.months, args.force, args.new_drafts)
        if error:
            parser.error(error)
    used_within: Optional[int] = getattr(args, "used_within", None)
    if used_within is not None and used_within < 1:
        parser.error("--used-within DAYS must be a positive integer")
    return Command(
        action,
        parser,
        options=gather_options(args),
        corpora=tuple(getattr(args, "corpora", ())),
        used_within=used_within,
        shell=getattr(args, "shell", None),
        search=args if action == "search" else None,
        admin=args if action in ADMIN_COMMANDS else None,
        verbosity=_verbosity(args),
    )


def _from_flags(  # noqa: PLR0911
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> Command:
    """The flag form. Its combination checks are the ones the subcommands
    make impossible to write."""
    if args.completion:
        return Command("completion", parser, shell=args.completion)
    if args.install_skills:
        return Command("install-skills", parser)
    if args.list_wgs:
        return Command("list", parser)
    if args.discover_github:
        if not args.wg:
            parser.error("--discover-github needs a Working Group name")
        return Command("discover-github", parser, corpora=(args.wg,))

    if args.all and args.wg:
        parser.error("--all is mutually exclusive with a positional NAME argument")
    if args.all:
        _refuse_clearing(parser, args, "--all")
    if not args.all and not args.wg and not args.init_machine:
        parser.error(
            "a corpus name is required (unless using --init, --install-skills "
            "or --all)"
        )
    months_error = months_request_error(args.months, args.force, args.new_drafts)
    if months_error:
        parser.error(months_error)

    options = replace(gather_options(args), wg="")
    verbosity = _verbosity(args)
    if args.init_machine:
        return Command("init", parser, options=options, verbosity=verbosity)
    if args.used_within is not None:
        if not args.all:
            parser.error("--used-within is only valid with --all")
        if args.used_within < 1:
            parser.error("--used-within DAYS must be a positive integer")
    if args.all:
        return Command(
            "refresh",
            parser,
            options=options,
            used_within=args.used_within,
            verbosity=verbosity,
        )
    return Command(
        "gather", parser, options=options, corpora=(args.wg,), verbosity=verbosity
    )


def _refuse_clearing(
    parser: argparse.ArgumentParser, args: argparse.Namespace, mode: str
) -> None:
    """Refuse a refresh of every corpus that would clear each one."""
    if args.clear_config:
        parser.error(
            f"--clear-config is refused with {mode} (too easy to nuke "
            "every corpus's config by accident); clear one corpus at a time"
        )
    if args.clear_cache:
        parser.error(
            f"--clear-cache is refused with {mode} (it would discard every "
            "corpus's cached mail, which cannot be downloaded again once it "
            "is older than --months); clear one corpus at a time"
        )


def _takes_value(
    parsers: Iterable[argparse.ArgumentParser],
) -> Dict[str, bool]:
    """Whether each option of `parsers` takes a value, nested subcommands'
    included."""
    out: Dict[str, bool] = {}
    for parser in parsers:
        for action in parser._actions:
            out.update({option: action.nargs != 0 for option in action.option_strings})
        out.update(_takes_value(_subcommands(parser).values()))
    return out


def _first_positional(
    argv: Sequence[str],
    flags: argparse.ArgumentParser,
    subcommands: Iterable[argparse.ArgumentParser] = (),
) -> Optional[int]:
    """The index in `argv` of the first positional argument, skipping option
    values; None if there is none before a `--`. An option is measured by the
    flag form's parser, or failing that by a subcommand's, since it may come
    before that subcommand's name."""
    own = _takes_value([flags])
    takes_value = {**_takes_value(subcommands), **own}
    skip = False
    for i, arg in enumerate(argv):
        if skip:
            skip = False
        elif arg == "--":
            return None
        elif arg.startswith("-") and arg != "-":
            if "=" not in arg:
                # argparse accepts a unique prefix of a long option.
                matches = [o for o in own if o.startswith(arg)]
                exact = arg if arg in takes_value else None
                option = exact or (matches[0] if len(matches) == 1 else None)
                skip = bool(option and takes_value[option])
        else:
            return i
    return None


def _command_or_corpus(prefix: str, **_kwargs: Any) -> List[str]:
    """Completes the flag form's NAME, where a subcommand can go too."""
    return [c for c in SUBCOMMANDS if c.startswith(prefix)] + wg_completer(prefix)


def completion_parser() -> argparse.ArgumentParser:
    """The parser argcomplete should complete the line being typed against:
    the subcommand parser once the line names a subcommand, otherwise the flag
    form, whose NAME completes to subcommands as well as corpora."""
    line = os.environ.get("COMP_LINE", "")
    point = int(os.environ.get("COMP_POINT", len(line)))
    typed = line[:point]
    try:
        words = shlex.split(typed)
    except ValueError:
        words = typed.split()
    if words and not typed[-1:].isspace():
        words = words[:-1]  # the word being completed
    flags = build_parser()
    parser = build_command_parser()
    at = _first_positional(words[1:], flags, _subcommands(parser).values())
    if at is not None and words[1:][at] in SUBCOMMANDS:
        return parser
    for action in flags._actions:
        if action.dest == "wg":
            set_wg_completer(action, _command_or_corpus)
    return flags
