"""Tests for `ietf-llm --list` (cached-WG listing)."""

from __future__ import annotations

from pathlib import Path

import pytest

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
            return None  # never read

        def gathered_at(self, name: str):
            # Gathered today -> within window despite no access record.
            return now if name == "newish" else now - datetime.timedelta(days=99)

    monkeypatch.setattr(cli_list, "get_corpus_store", lambda: _Store())
    assert cli_list.filter_recently_used(["newish", "ancient"], 30) == ["newish"]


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
    `last-accessed` sentinels, and `created` in the gather config."""
    from ietf_llm import config

    write_cache_file(home, name, "digests/index.md", "# x\n")
    wg_dir = home / ".cache" / "ietf-llm" / name
    (wg_dir / "last-gathered").write_text(_ago(gathered))
    if accessed is not None:
        (wg_dir / "last-accessed").write_text(_ago(accessed))
    if created is not None:
        config.save(name, "gather", {"created": _ago(created)})


def test_never_read_corpus_retires_however_often_it_is_gathered(
    isolated_home: Path,
) -> None:
    from ietf_llm.cli import list as cli_list

    # Gathered by yesterday's cron, but created 90 days ago and never read.
    _local_corpus(isolated_home, "zombie", created=90, gathered=1)
    assert cli_list.filter_recently_used(["zombie"], 30) == []


def test_never_read_corpus_is_kept_inside_the_window_from_creation(
    isolated_home: Path,
) -> None:
    from ietf_llm.cli import list as cli_list

    _local_corpus(isolated_home, "new", created=5, gathered=1)
    assert cli_list.filter_recently_used(["new"], 30) == ["new"]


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
    _local_corpus(isolated_home, "legacy", created=None, gathered=1)
    _local_corpus(isolated_home, "legacy-old", created=None, gathered=90)
    assert cli_list.filter_recently_used(["legacy", "legacy-old"], 30) == ["legacy"]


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

    gather()
    regathers = 0
    for day in range(1, 121):
        Clock.sim = real_now + datetime.timedelta(days=day)
        if cli_list.filter_recently_used(["zombie"], 30):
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
    assert "zombie (not read since " in note
    assert "busy" not in note
    assert cli_list.retired_note(["busy"], ["busy"], 30) is None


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
