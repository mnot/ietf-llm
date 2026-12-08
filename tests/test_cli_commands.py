"""Tests for `ietf-llm`'s command-line parsing (`ietf_llm.cli.commands`): the
subcommands, the flag form they replaced, and the rule that picks between them.
Parse level only: nothing here gathers or touches the network."""

from __future__ import annotations

import argparse
import re
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any, List, Set

import pytest

from ietf_llm import __version__
from ietf_llm.cli import commands
from ietf_llm.cli.commands import SUBCOMMANDS, Command, parse_command
from ietf_llm.cli.completion import wg_completer
from ietf_llm.gather.cli import build_parser, gather_options
from ietf_llm.log import Verbosity

from conftest import write_cache_file

_REPO = Path(__file__).resolve().parent.parent


def _doc_invocations() -> List[List[str]]:
    """Every `ietf-llm ...` command line in the code of README.md and docs/,
    as an argv, with placeholders filled in."""
    found: List[List[str]] = []
    for path in [_REPO / "README.md", *sorted((_REPO / "docs").glob("*.md"))]:
        text = path.read_text(encoding="utf-8")
        fence = r"^[ \t]*```[^\n]*\n(.*?)^[ \t]*```"
        fenced = re.findall(fence, text, re.M | re.S)
        prose = re.sub(fence, "", text, flags=re.M | re.S)
        spans = re.findall(r"`([^`]+)`", prose)
        for block in fenced:
            for line in block.splitlines():
                found.extend(_invocations_in(line))
        for span in spans:
            found.extend(_invocations_in(" ".join(span.split()), prose=True))
    return found


def _invocations_in(line: str, prose: bool = False) -> List[List[str]]:
    # Where the `ietf-llm` command itself starts, not a path or a user name;
    # in a `docker run`, its arguments follow the image.
    args = re.findall(r"(?:^\s*|\$\(|/bin/)ietf-llm(?=\s|$)([^`'|)\n]*)", line)
    args += re.findall(r"--entrypoint ietf-llm .*?ghcr\.io/\S+([^`'|)\n]*)", line)
    out: List[List[str]] = []
    for text in args:
        text = re.sub(r"<[a-z]+>|\bNAME\b", "httpbis", text)
        if not text.strip() or re.search(r"[\[$]|\b[A-Z]{3,}\b", text):
            continue  # the bare name, a synopsis, or a shell expansion
        argv = shlex.split(text)
        if prose and len(argv) == 1 and argv[0] in _NEEDS_ARGUMENTS:
            continue  # a command named in prose, as `ietf-llm search`
        out.append(argv)
    return out


def _needs_arguments() -> Set[str]:
    out: Set[str] = set()
    for name, parser in commands._subcommands(commands.build_command_parser()).items():
        if any(a.required and not a.option_strings for a in parser._actions):
            out.add(name)
    return out


_NEEDS_ARGUMENTS = _needs_arguments()


_DOCS = _doc_invocations()


def test_the_docs_show_enough_invocations_to_test() -> None:
    # Guards the collector: a regex that stops matching would pass vacuously.
    assert len(_DOCS) >= 25
    assert ["refresh", "--used-within", "30"] in _DOCS
    assert ["gather", "httpbis", "tls", "--force"] in _DOCS
    assert ["--all"] in _DOCS  # the flag form's table, so the alias stays tested


def _action_on_main(args: argparse.Namespace) -> str:
    """The branch `main()` took for a flag-form namespace before subcommands."""
    if args.completion:
        return "completion"
    if args.install_skills:
        return "install-skills"
    if args.list_wgs:
        return "list"
    if args.discover_github:
        return "discover-github"
    if args.init_machine:
        return "init"
    return "refresh" if args.all else "gather"


def _flag_form(argv: List[str]) -> bool:
    at = commands._first_positional(argv, build_parser())
    return at is None or argv[at] not in SUBCOMMANDS


@pytest.mark.parametrize("argv", _DOCS, ids=" ".join)
def test_every_documented_invocation_parses(argv: List[str]) -> None:
    cmd = parse_command(argv)
    if not _flag_form(argv):
        return  # a new form; its equivalence to the alias is tested below
    old = build_parser().parse_args(argv)
    assert cmd.action == _action_on_main(old)
    if cmd.action in ("gather", "refresh", "init"):
        assert cmd.options == replace(gather_options(old), wg="")
    if cmd.action == "gather":
        assert cmd.gathers() == [gather_options(old)]
    if cmd.action == "refresh":
        assert cmd.used_within == old.used_within


#: Flag sets a gather accepts, to compare the two forms over.
_GATHER_FLAGS = [
    [],
    ["--force"],
    ["--github", "a/b", "--github", "c/d"],
    ["--draft", "draft-foo-bar-07", "--mailing-list", "rswg"],
    ["--new-drafts", "--months", "1"],
    ["--author", "mnot@mnot.net", "--add-mentioned-drafts"],
    ["--include-related-drafts", "--rfcs"],
    ["--months", "0", "--force"],
    ["--summarize", "--summarize-model", "m"],
    ["--no-embed"],
    ["--embed", "--embed-model", "openai-embed/x", "--rebuild-embeddings"],
    ["--no-raw", "--no-pdf", "--github-label", "x"],
    ["--seed", "--refresh-base"],
    ["--no-seed"],
    ["-q"],
    ["-v"],
]

_PER_CORPUS_FLAGS = [["--clear-cache"], ["--clear-config"], ["--force", "--clear-cache"]]


@pytest.mark.parametrize("flags", _GATHER_FLAGS + _PER_CORPUS_FLAGS, ids=" ".join)
def test_gather_and_its_alias_give_identical_options(flags: List[str]) -> None:
    old = parse_command(["httpbis", *flags])
    new = parse_command(["gather", "httpbis", *flags])
    assert old.action == new.action == "gather"
    assert old.gathers() == new.gathers()
    assert len(new.gathers()) == 1 and new.gathers()[0].wg == "httpbis"
    assert old == new


@pytest.mark.parametrize("flags", _GATHER_FLAGS, ids=" ".join)
def test_gather_several_names_shares_the_flags(flags: List[str]) -> None:
    several = parse_command(["gather", "httpbis", "tls", *flags]).gathers()
    one_by_one = [parse_command([n, *flags]).gathers()[0] for n in ("httpbis", "tls")]
    assert several == one_by_one


@pytest.mark.parametrize("flags", _GATHER_FLAGS, ids=" ".join)
def test_refresh_and_all_give_identical_options(flags: List[str]) -> None:
    for days in ([], ["--used-within", "30"]):
        old = parse_command(["--all", *days, *flags])
        new = parse_command(["refresh", *days, *flags])
        assert old.action == new.action == "refresh"
        assert old == new


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (["--list"], ["list"]),
        (["--init"], ["init"]),
        (["--init", "--no-seed", "--no-embed", "-q"], ["init", "--no-seed", "--no-embed", "-q"]),
        (["--init", "--seed", "--embed-model", "m"], ["init", "--seed", "--embed-model", "m"]),
        (["--install-skills"], ["skills", "install"]),
        (["--completion", "fish"], ["completion", "fish"]),
    ],
)
def test_other_actions_and_their_aliases_agree(old: List[str], new: List[str]) -> None:
    assert parse_command(old) == parse_command(new)


def test_options_may_come_before_the_subcommand() -> None:
    assert parse_command(["--force", "gather", "tls"]) == parse_command(["gather", "tls", "--force"])
    assert parse_command(["--months", "3", "gather", "tls"]).options.months == 3
    assert parse_command(["-q", "refresh"]).verbosity is Verbosity.QUIET
    # An option only the subcommand takes is still measured for its value.
    cmd = parse_command(["-k", "5", "search", "httpbis", "caching"])
    assert cmd.search is not None and (cmd.search.top, cmd.search.query) == (5, "caching")


def test_options_before_a_subcommand_are_its_own(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_command(["-v", "list"])
    assert exc.value.code == 2
    assert "unrecognized arguments: -v" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--version", "gather", "x"], ["list", "--version"], ["--version"]])
def test_version_works_with_every_form(argv: List[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_command(argv)
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip().endswith(__version__)


def test_gather_takes_options_between_names() -> None:
    mixed = parse_command(["gather", "httpbis", "--force", "tls", "--months", "3", "quic"])
    assert mixed == parse_command(["gather", "httpbis", "tls", "quic", "--force", "--months", "3"])
    assert mixed.corpora == ("httpbis", "tls", "quic")


def test_a_corpus_named_like_a_subcommand_is_gathered_through_gather() -> None:
    # `list` and `status` are concluded groups; `ietf-llm list` lists.
    assert parse_command(["list"]).action == "list"
    cmd = parse_command(["gather", "list"])
    assert cmd.action == "gather" and cmd.corpora == ("list",)
    assert parse_command(["status"]).action == "status"
    assert parse_command(["gather", "status"]).corpora == ("status",)


def test_admin_commands_carry_their_arguments() -> None:
    status = parse_command(["status", "--json"])
    assert status.admin is not None and status.admin.json
    before = parse_command(["--json", "status"])
    assert before.action == "status" and before.admin is not None and before.admin.json
    versions = parse_command(["versions", "tls"])
    assert versions.action == "versions" and versions.admin is not None
    assert (versions.admin.corpus, versions.admin.json) == ("tls", False)
    assert parse_command(["gather", "tls"]).admin is None


def test_an_option_value_is_not_taken_for_a_subcommand() -> None:
    cmd = parse_command(["--author", "list", "mnot"])
    assert cmd.action == "gather" and cmd.corpora == ("mnot",)
    assert cmd.options.author == "list"
    assert parse_command(["--summarize-model=init", "tls"]).corpora == ("tls",)


def test_search_takes_the_search_cli_arguments() -> None:
    cmd = parse_command(["search", "httpbis", "cookie partitioning", "-k", "8", "--format", "tsv"])
    assert cmd.action == "search" and cmd.search is not None
    assert (cmd.search.wg, cmd.search.query, cmd.search.top) == ("httpbis", "cookie partitioning", 8)
    assert cmd.search.format == "tsv" and not cmd.search.quiet


def test_verbosity() -> None:
    assert parse_command(["gather", "tls", "-q"]).verbosity is Verbosity.QUIET
    assert parse_command(["refresh", "-v"]).verbosity is Verbosity.VERBOSE
    assert parse_command(["tls"]).verbosity is Verbosity.STATUS


@pytest.mark.parametrize(
    "argv",
    [
        ["refresh", "--clear-cache"],
        ["refresh", "--clear-config"],
        ["refresh", "tls"],
        ["refresh", "--used-within", "0"],
        ["gather"],
        ["gather", "tls", "--used-within", "3"],
        ["gather", "tls", "--months", "0"],
        ["list", "tls"],
        ["skills"],
        ["completion", "tcsh"],
        ["init", "--force"],
        ["status", "tls"],
        ["versions"],
        # The flag form still refuses what it always did.
        ["--all", "--clear-cache"],
        ["--all", "tls"],
        ["--used-within", "3", "tls"],
        [],
    ],
)
def test_refused(argv: List[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_command(argv)
    assert exc.value.code == 2


def test_top_level_help_lists_the_subcommands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_command(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert all(name in out for name in SUBCOMMANDS)
    assert "--discover-github" in out


@pytest.mark.parametrize("flag", ["--clear-cache", "--clear-config"])
def test_refresh_explains_why_it_refuses_clearing(
    flag: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_command(["refresh", flag])
    assert exc.value.code == 2
    assert f"{flag} is refused with refresh" in capsys.readouterr().err


def test_discover_github_reaches_a_corpus_named_like_a_subcommand() -> None:
    cmd = parse_command(["--discover-github", "--", "list"])
    assert cmd.action == "discover-github" and cmd.corpora == ("list",)


def test_a_corpus_help_is_still_the_flag_form(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        parse_command(["tls", "--help"])
    assert "--install-skills" in capsys.readouterr().out


def _completer_of(parser: argparse.ArgumentParser, dest: str) -> Any:
    (action,) = [a for a in parser._actions if a.dest == dest]
    return getattr(action, "completer", None)


def _subparser(name: str) -> argparse.ArgumentParser:
    parser = commands.build_command_parser()
    (subs,) = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    return subs.choices[name]


def test_subcommands_complete_corpus_names() -> None:
    assert _completer_of(_subparser("gather"), "corpora") is wg_completer
    assert _completer_of(_subparser("search"), "wg") is wg_completer


def _set_line(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    monkeypatch.setenv("COMP_LINE", line)
    monkeypatch.setenv("COMP_POINT", str(len(line)))


def _has_subcommands(parser: argparse.ArgumentParser) -> bool:
    return any(isinstance(a, argparse._SubParsersAction) for a in parser._actions)


def test_completion_follows_the_form_being_typed(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_cache_file(isolated_home, "httpbis", "digests/index.md", "# x\n")
    write_cache_file(isolated_home, "rswg", "digests/index.md", "# x\n")
    _set_line(monkeypatch, "ietf-llm gather ht")
    assert _has_subcommands(commands.completion_parser())
    _set_line(monkeypatch, "ietf-llm --force gather ")
    assert _has_subcommands(commands.completion_parser())
    # Still typing the first positional: it may be a subcommand or a corpus.
    _set_line(monkeypatch, "ietf-llm r")
    flags = commands.completion_parser()
    assert not _has_subcommands(flags)
    assert _completer_of(flags, "wg")("r") == ["refresh", "rollback", "rm", "rswg"]
    _set_line(monkeypatch, "ietf-llm httpbis --fo")
    assert not _has_subcommands(commands.completion_parser())


def test_command_equality_ignores_the_parser() -> None:
    a = Command("list", build_parser())
    assert a == Command("list", commands.build_command_parser())


def test_search_runs_through_ietf_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    from ietf_llm.cli import main as cli_main

    seen: List[argparse.Namespace] = []
    monkeypatch.setattr(cli_main.cli_search, "run", lambda args: seen.append(args) or 3)
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "search", "httpbis", "caching"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 3
    assert (seen[0].wg, seen[0].query) == ("httpbis", "caching")
