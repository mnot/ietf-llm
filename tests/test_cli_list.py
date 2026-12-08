"""Tests for `ietf-llm --list` (cached-WG listing)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ietf_llm.config import fs as config_fs

from ietf_llm.cli.list import discover_gathered_wgs, print_cached_wgs

from conftest import write_cache_file


def test_discover_gathered_wgs_finds_cached(isolated_home: Path) -> None:
    write_cache_file(isolated_home, "httpbis", "digests/index.md", "# x\n")
    write_cache_file(isolated_home, "x-foo", "digests/index.md", "# x\n")
    assert discover_gathered_wgs() == ["httpbis", "x-foo"]


def test_discover_skips_dotted_and_underscore_dirs(isolated_home: Path) -> None:
    # `_github-users.json` and similar machinery live at the cache root;
    # only dirs with a files/ subdir count.
    write_cache_file(isolated_home, "tls", "digests/index.md", "# x\n")
    write_cache_file(isolated_home, "_scratch", "digests/index.md", "# x\n")
    assert discover_gathered_wgs() == ["tls"]


def test_print_cached_wgs_lists_with_kind(
    isolated_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    # A group corpus (charter.txt present) vs a synthetic one.
    write_cache_file(isolated_home, "httpbis", "digests/index.md", "# x\n")
    write_cache_file(isolated_home, "httpbis", "charter.txt", "charter\n")
    write_cache_file(isolated_home, "x-foo", "digests/index.md", "# x\n")
    rc = print_cached_wgs()
    assert rc == 0
    out = capsys.readouterr().out
    synthetic_line = next(ln for ln in out.splitlines() if ln.startswith("x-foo"))
    httpbis_line = next(ln for ln in out.splitlines() if ln.startswith("httpbis"))
    # The kind column distinguishes them.
    assert "synthetic" in synthetic_line
    assert "group" in httpbis_line
    assert "synthetic" not in httpbis_line
    # The status column disclaims a chartered effort rather than showing a
    # bare "—" that could read as an active group.
    assert "not an IETF effort" in synthetic_line
    assert "—" not in synthetic_line


def test_print_cached_wgs_shows_last_gathered(
    isolated_home: Path, capsys: pytest.CaptureFixture[str], monkeypatch: object,
) -> None:
    import datetime
    from ietf_llm.cli import list as cli_list
    write_cache_file(isolated_home, "httpbis", "digests/index.md", "# x\n")
    fake = datetime.datetime(2026, 5, 27, tzinfo=datetime.timezone.utc)
    # `cli_list` binds `local_last_gathered` at import time (from .freshness
    # import local_last_gathered), so patch the name where it's looked up.
    monkeypatch.setattr(  # type: ignore[attr-defined]
        cli_list, "local_last_gathered", lambda _wg: fake,
    )
    print_cached_wgs()
    out = capsys.readouterr().out
    assert "2026-05-27" in out


def test_print_cached_wgs_empty(
    isolated_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    rc = print_cached_wgs()
    assert rc == 1
    err = capsys.readouterr().err
    assert "No corpora cached" in err


# --- all_corpora + --used-within recency filter ---------------------------


def test_all_corpora_uses_the_store(isolated_home: Path) -> None:
    from ietf_llm.cli.list import all_corpora

    write_cache_file(isolated_home, "tls", "digests/index.md", "# x\n")
    write_cache_file(isolated_home, "httpbis", "digests/index.md", "# x\n")
    assert all_corpora() == ["httpbis", "tls"]


def test_filter_recently_used_by_access_time(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime

    from ietf_llm.cli import list as cli_list

    now = datetime.datetime.now(datetime.timezone.utc)
    accessed = {
        "fresh": now - datetime.timedelta(days=2),
        "stale": now - datetime.timedelta(days=40),
    }

    class _Store:
        def last_accessed(self, name: str):
            return accessed.get(name)

        def gathered_at(self, name: str):
            return None

    monkeypatch.setattr(cli_list, "get_corpus_store", lambda: _Store())
    assert cli_list.filter_recently_used(["fresh", "stale"], 30) == ["fresh"]


def test_filter_falls_back_to_gather_time_when_never_accessed(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime

    from ietf_llm.cli import list as cli_list

    now = datetime.datetime.now(datetime.timezone.utc)

    class _Store:
        def last_accessed(self, name: str):
            return now if name == "reader" else None  # the rest never read

        def gathered_at(self, name: str):
            # Gathered today -> within window despite no access record.
            return now if name == "newish" else now - datetime.timedelta(days=99)

    monkeypatch.setattr(cli_list, "get_corpus_store", lambda: _Store())
    assert cli_list.filter_recently_used(["reader", "newish", "ancient"], 30) == [
        "reader",
        "newish",
    ]


def test_filter_keeps_corpus_with_no_timestamps(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.cli import list as cli_list

    class _Store:
        def last_accessed(self, name: str):
            return None

        def gathered_at(self, name: str):
            return None

    monkeypatch.setattr(cli_list, "get_corpus_store", lambda: _Store())
    # Absence of information is not evidence of disuse -> keep it.
    assert cli_list.filter_recently_used(["mystery"], 30) == ["mystery"]


# --- --used-within vs a corpus nobody reads (issue #414) -------------------


def _ago(days: float) -> str:
    import datetime

    when = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_corpus(
    home: Path,
    name: str,
    *,
    created: float | None,
    gathered: float,
    accessed: float | None = None,
) -> None:
    """A local-backend corpus as the writers leave it: `last-gathered` and
    `last-gathered` sentinel, the access stamp and `created` in config."""
    from ietf_llm import config

    write_cache_file(home, name, "digests/index.md", "# x\n")
    wg_dir = home / ".cache" / "ietf-llm" / name
    (wg_dir / "last-gathered").write_text(_ago(gathered))
    if accessed is not None:
        access = config_fs.config_path(name, "access")
        os.makedirs(os.path.dirname(access), exist_ok=True)
        Path(access).write_text(json.dumps({"at": _ago(accessed)}))
    if created is not None:
        config.save(name, "gather", {"created": _ago(created)})


def _reader(home: Path) -> None:
    """A corpus that was read yesterday: proof that access recording works."""
    _local_corpus(home, "reader", created=90, gathered=1, accessed=1)


def test_never_read_corpus_retires_however_often_it_is_gathered(
    isolated_home: Path,
) -> None:
    from ietf_llm.cli import list as cli_list

    # Gathered by yesterday's cron, but created 90 days ago and never read.
    _reader(isolated_home)
    _local_corpus(isolated_home, "zombie", created=90, gathered=1)
    assert cli_list.filter_recently_used(["reader", "zombie"], 30) == ["reader"]


def test_never_read_corpus_is_kept_inside_the_window_from_creation(
    isolated_home: Path,
) -> None:
    from ietf_llm.cli import list as cli_list

    _reader(isolated_home)
    _local_corpus(isolated_home, "new", created=5, gathered=1)
    assert cli_list.filter_recently_used(["reader", "new"], 30) == ["reader", "new"]


def test_recent_read_keeps_an_old_corpus(isolated_home: Path) -> None:
    from ietf_llm.cli import list as cli_list

    _local_corpus(isolated_home, "busy", created=90, gathered=1, accessed=2)
    assert cli_list.filter_recently_used(["busy"], 30) == ["busy"]


def test_old_read_does_not_outlive_the_window(isolated_home: Path) -> None:
    from ietf_llm.cli import list as cli_list

    _local_corpus(isolated_home, "lapsed", created=90, gathered=1, accessed=45)
    assert cli_list.filter_recently_used(["lapsed"], 30) == []


def test_missing_created_falls_back_to_gather_time(isolated_home: Path) -> None:
    from ietf_llm.cli import list as cli_list

    # Gathered before `created` was recorded: the old rule still applies until
    # the next gather writes it.
    _reader(isolated_home)
    _local_corpus(isolated_home, "legacy", created=None, gathered=1)
    _local_corpus(isolated_home, "legacy-old", created=None, gathered=90)
    assert cli_list.filter_recently_used(["reader", "legacy", "legacy-old"], 30) == [
        "reader",
        "legacy",
    ]


def test_record_created_stamps_once(isolated_home: Path) -> None:
    from ietf_llm import config, freshness

    write_cache_file(isolated_home, "tls", "digests/index.md", "# x\n")
    assert freshness.corpus_created("tls") is None
    freshness.record_created("tls")
    assert freshness.corpus_created("tls") is not None
    # A later gather leaves both the stamp and the rest of the config alone.
    config.save("tls", "gather", {"created": _ago(40), "months": 3})
    freshness.record_created("tls")
    assert config.load("tls", "gather") == {"created": _ago(40), "months": 3}


def test_simulated_daily_cron_retires_a_never_read_corpus(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """120 daily `--all --used-within 30` runs, each re-gathering whatever the
    filter keeps, against a corpus nobody reads."""
    import datetime

    from ietf_llm import freshness
    from ietf_llm.cli import list as cli_list

    real_now = datetime.datetime.now(datetime.timezone.utc)

    class Clock(datetime.datetime):
        sim = real_now

        @classmethod
        def now(cls, tz: object = None) -> "Clock":  # type: ignore[override]
            return cls.sim  # type: ignore[return-value]

    for mod in (cli_list, freshness):
        monkeypatch.setattr(mod, "datetime", Clock)

    def gather() -> None:
        write_cache_file(isolated_home, "zombie", "digests/index.md", "# x\n")
        freshness.record_gather("zombie")
        freshness.record_created("zombie")

    _reader(isolated_home)
    gather()
    regathers = 0
    for day in range(1, 121):
        Clock.sim = real_now + datetime.timedelta(days=day)
        if "zombie" in cli_list.filter_recently_used(["reader", "zombie"], 30):
            regathers += 1
            gather()
    assert regathers == 29


def test_retired_corpora_are_listed_with_when_they_were_last_used(
    isolated_home: Path,
) -> None:
    from ietf_llm.cli import list as cli_list

    _local_corpus(isolated_home, "zombie", created=90, gathered=1)
    _local_corpus(isolated_home, "busy", created=90, gathered=1, accessed=2)
    note = cli_list.retired_note(["busy", "zombie"], ["busy"], 30)
    assert note is not None
    assert "zombie (no read recorded since " in note
    assert "busy" not in note
    assert cli_list.retired_note(["busy"], ["busy"], 30) is None
    _local_corpus(isolated_home, "lapsed", created=90, gathered=1, accessed=45)
    lapsed = cli_list.retired_note(["lapsed"], [], 30)
    assert lapsed is not None
    assert "lapsed (last read " in lapsed


def test_read_stamp_survives_clear_cache_and_reinstall(isolated_home: Path) -> None:
    from ietf_llm import freshness
    from ietf_llm.cli import list as cli_list
    from ietf_llm.gather.lifecycle import clear_local_state

    _reader(isolated_home)
    _local_corpus(isolated_home, "busy", created=90, gathered=1)
    freshness.record_access("busy")  # read just now, as the serve path does
    assert cli_list.filter_recently_used(["reader", "busy"], 30) == ["reader", "busy"]

    # `--clear-cache` removes the workspace; a seed install swaps in a new tree.
    workspace = isolated_home / ".cache" / "ietf-llm" / "busy"
    clear_local_state("busy", str(workspace))
    assert not workspace.exists()
    write_cache_file(isolated_home, "busy", "digests/index.md", "# x\n")
    assert cli_list.filter_recently_used(["reader", "busy"], 30) == ["reader", "busy"]
    assert cli_list.retired_note(["reader", "busy"], ["reader", "busy"], 30) is None


def test_no_recorded_reads_anywhere_retires_nothing(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ietf_llm.cli import list as cli_list

    # Access recording is off or failing: every corpus looks unread.
    _local_corpus(isolated_home, "aa", created=90, gathered=1)
    _local_corpus(isolated_home, "bb", created=90, gathered=1)
    assert cli_list.filter_recently_used(["aa", "bb"], 30) == ["aa", "bb"]
    assert "No read of any corpus is recorded" in capsys.readouterr().err


def test_used_within_is_refused_when_access_recording_is_off(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ietf_llm.cli import main as cli_main

    monkeypatch.setenv("IETF_LLM_RECORD_ACCESS", "off")
    monkeypatch.setattr(cli_main.sys, "argv", ["ietf-llm", "--all", "--used-within", "30"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 2
    assert "IETF_LLM_RECORD_ACCESS=off" in capsys.readouterr().err


def test_record_created_for_a_legacy_corpus_uses_the_earliest_known_time(
    isolated_home: Path,
) -> None:
    from ietf_llm import freshness

    def created(name: str) -> str:
        return str(freshness.corpus_created(name))[:10]

    def day(days: float) -> str:
        return _ago(days)[:10]

    # Gathered 50 days ago, never read: created is that gather.
    _local_corpus(isolated_home, "gathered", created=None, gathered=50)
    freshness.record_created("gathered")
    assert created("gathered") == day(50)

    # Read before it was last gathered: the earlier read wins.
    _local_corpus(isolated_home, "read", created=None, gathered=50, accessed=70)
    freshness.record_created("read")
    assert created("read") == day(70)

    # Seeded: the snapshot's gather time predates this host having it, so the
    # seed's fetch time stands in for it.
    _local_corpus(isolated_home, "seeded", created=None, gathered=50)
    seed = isolated_home / ".cache" / "ietf-llm" / "seeded" / "seed-source"
    seed.write_text(json.dumps({"fetched": _ago(2)}))
    freshness.record_created("seeded")
    assert created("seeded") == day(2)

    # Brand new: now.
    write_cache_file(isolated_home, "fresh", "digests/index.md", "# x\n")
    freshness.record_created("fresh")
    assert created("fresh") == day(0)


# --- the same, on the cloud backend ----------------------------------------


def test_never_read_corpus_retires_on_the_cloud_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm import config
    from ietf_llm.cli import list as cli_list
    from ietf_llm.config.store import CloudConfigStore
    from ietf_llm.store.blobs import FileBlobStore
    from ietf_llm.store.cloud import CloudCorpusStore
    from ietf_llm.store.control import KvControlPlane
    from ietf_llm.store.kv import InMemoryKvStore

    control = KvControlPlane(InMemoryKvStore())
    store = CloudCorpusStore(
        control, FileBlobStore(str(tmp_path / "bucket")), str(tmp_path / "scratch")
    )
    cfg = CloudConfigStore(control)
    monkeypatch.setattr(cli_list, "get_corpus_store", lambda: store)
    monkeypatch.setattr(config, "get_config_store", lambda: cfg)

    for name in ("zombie", "busy", "new"):
        ws = tmp_path / name
        (ws / "files").mkdir(parents=True)
        (ws / "files" / "x.md").write_text("x")
        store.publish(name, str(ws))  # published now: gathered_at is today
    cfg.save("zombie", "gather", {"created": _ago(90)})
    cfg.save("busy", "gather", {"created": _ago(90)})
    cfg.save("new", "gather", {"created": _ago(5)})
    store.record_access("busy")

    assert cli_list.filter_recently_used(["zombie", "busy", "new"], 30) == [
        "busy",
        "new",
    ]
