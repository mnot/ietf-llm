"""The orchestration that turns rfc.fyi's index and the RFC text mirror into the
`rfcs` corpus (#473).

The pieces each have their own tests; what is asserted here is the chain
between them -- when it skips, when it refuses, and what it leaves behind.
Release lookup, download and rsync are stubbed; the index, the mirror, the
reconciliation and the assembly all run for real.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ietf_llm.embeddings.storage import _db_path
from ietf_llm.mcp import rfc_text
from ietf_llm.rfcindex import build, publish
from ietf_llm.rfcindex.build import assembly_version
from ietf_llm.rfcindex.fetch import IndexRelease
from ietf_llm.rfcindex.format import RfcIndexError
from ietf_llm.seed.publish import (
    SOURCE_GATHER,
    SOURCE_RFC_INDEX,
    MemberSpec,
    PublishReport,
    _refresh_external,
)

from test_rfcindex_build import BODY, OVERLAPPING, _index, _rows

BUILD = "20260811T003915Z"
RELEASE = IndexRelease(
    tag=f"index-{BUILD}", build=BUILD, asset_url="https://example.invalid/x", asset_bytes=1
)
GOOD = {"9111": hashlib.sha256(BODY).hexdigest()}


class Upstream:
    """Stubs for the three network-facing steps, recording how often each ran."""

    def __init__(self, tmp_path: Path, digests: Dict[str, str]) -> None:
        self.index = _index(str(tmp_path / "upstream"), OVERLAPPING, digests)
        self.mirror = str(tmp_path / "mirror")
        self.release: Optional[IndexRelease] = RELEASE
        self.downloads = 0
        self.dests: List[str] = []
        self.syncs = 0
        self.mirror_body = BODY
        self.extra_files: Dict[str, bytes] = {}

    def download_index(self, release: IndexRelease, dest: str, verbosity: Any) -> str:
        self.downloads += 1
        self.dests.append(dest)
        return self.index

    def sync_mirror(self, mirror_dir: str, **_kw: Any) -> None:
        self.syncs += 1
        os.makedirs(mirror_dir, exist_ok=True)
        with open(os.path.join(mirror_dir, "rfc9111.txt"), "wb") as fh:
            fh.write(self.mirror_body)
        for name, body in self.extra_files.items():
            with open(os.path.join(mirror_dir, name), "wb") as fh:
                fh.write(body)


@pytest.fixture(name="upstream")
def _upstream(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Upstream:
    up = Upstream(tmp_path, GOOD)
    monkeypatch.setenv("IETF_LLM_RFC_MIRROR", up.mirror)
    monkeypatch.setattr(publish, "latest_release", lambda: up.release)
    monkeypatch.setattr(publish, "download_index", up.download_index)
    monkeypatch.setattr(publish, "sync_mirror", up.sync_mirror)
    return up


def _db(tmp_path: Path) -> str:
    """A not-yet-built `embeddings.db` path, in an existing directory."""
    path = tmp_path / "out"
    path.mkdir(exist_ok=True)
    return str(path / "embeddings.db")


def test_a_fresh_build_assembles_the_corpus(tmp_path: Path, upstream: Upstream) -> None:
    db = _db(tmp_path)
    result = publish.build_from_upstream(db)
    assert result is not None
    assert result.rebuilt
    assert result.release is RELEASE
    assert result.db_path == db
    assert result.stats.rfcs == 1
    assert result.reconciliation.matched == 1
    assert (upstream.downloads, upstream.syncs) == (1, 1)
    assert len(_rows(db)) == 2
    assert publish._existing_build(db) == assembly_version(BUILD)


def test_a_second_call_is_a_no_op(tmp_path: Path, upstream: Upstream) -> None:
    """Re-downloading ~130 MB to confirm what is already built is the cost this
    skip exists to avoid."""
    db = _db(tmp_path)
    publish.build_from_upstream(db)
    before = os.stat(db).st_mtime_ns

    again = publish.build_from_upstream(db)
    assert again is not None
    assert not again.rebuilt
    assert again.stats.chunks == 0
    assert (upstream.downloads, upstream.syncs) == (1, 1)
    assert os.stat(db).st_mtime_ns == before


def test_force_rebuilds_an_up_to_date_corpus(tmp_path: Path, upstream: Upstream) -> None:
    db = _db(tmp_path)
    publish.build_from_upstream(db)
    again = publish.build_from_upstream(db, force=True)
    assert again is not None
    assert again.rebuilt
    assert (upstream.downloads, upstream.syncs) == (2, 2)


def test_a_newer_release_rebuilds(tmp_path: Path, upstream: Upstream) -> None:
    db = _db(tmp_path)
    publish.build_from_upstream(db)
    upstream.release = IndexRelease(
        tag="index-20261101T000000Z",
        build="20261101T000000Z",
        asset_url="https://example.invalid/y",
        asset_bytes=1,
    )
    again = publish.build_from_upstream(db)
    assert again is not None
    assert again.rebuilt
    assert upstream.downloads == 2


def test_no_upstream_release_returns_none(tmp_path: Path, upstream: Upstream) -> None:
    upstream.release = None
    db = _db(tmp_path)
    assert publish.build_from_upstream(db) is None
    assert (upstream.downloads, upstream.syncs) == (0, 0)
    assert not os.path.exists(db)


def test_a_mirror_that_matches_nothing_is_refused(
    tmp_path: Path, upstream: Upstream
) -> None:
    """The guard against shipping an empty or mis-joined corpus to every replica:
    a mirror holding different bytes from the build's must fail the publish."""
    upstream.mirror_body = BODY + b"reissued\n"
    db = _db(tmp_path)
    with pytest.raises(RfcIndexError, match="no RFC in the mirror matches"):
        publish.build_from_upstream(db)
    assert not os.path.exists(db)


def test_a_refused_rebuild_leaves_the_existing_corpus_alone(
    tmp_path: Path, upstream: Upstream
) -> None:
    db = _db(tmp_path)
    publish.build_from_upstream(db)
    with open(db, "rb") as fh:
        good = fh.read()

    upstream.mirror_body = b"something else\n"
    with pytest.raises(RfcIndexError):
        publish.build_from_upstream(db, force=True)
    with open(db, "rb") as fh:
        assert fh.read() == good


def test_an_index_without_digests_is_built_unverified(
    tmp_path: Path, upstream: Upstream
) -> None:
    """An index predating sources.json cannot be checked, which is not the same
    as nothing matching, so the refusal must not fire."""
    upstream.index = _index(str(tmp_path / "nodigests"), OVERLAPPING, None)
    result = publish.build_from_upstream(_db(tmp_path))
    assert result is not None and result.rebuilt


def test_an_existing_db_with_no_build_stamp_is_rebuilt(
    tmp_path: Path, upstream: Upstream
) -> None:
    """A database that does not say which release it came from cannot be
    trusted to be current."""
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    assert publish._existing_build(db) is None
    result = publish.build_from_upstream(db)
    assert result is not None and result.rebuilt
    assert publish._existing_build(db) == assembly_version(BUILD)


def test_an_existing_build_reads_none_without_a_meta_table(tmp_path: Path) -> None:
    db = _db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE other(x)")
    conn.commit()
    conn.close()
    assert publish._existing_build(db) is None


def test_an_existing_build_reads_none_from_a_non_sqlite_file(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with open(db, "wb") as fh:
        fh.write(b"not a sqlite database" * 100)
    assert publish._existing_build(db) is None
    assert publish._existing_build(str(tmp_path / "absent.db")) is None


def _corrupt_with_header(db: str) -> None:
    """A database whose header still reads as SQLite but whose schema page is junk."""
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    with open(db, "r+b") as fh:
        fh.seek(100)
        fh.write(b"\xff" * 400)


@pytest.mark.parametrize("force", [False, True], ids=["plain", "force"])
@pytest.mark.parametrize(
    "corrupt",
    [
        lambda db: Path(db).write_bytes(b"not a sqlite database" * 100),
        _corrupt_with_header,
    ],
    ids=["non-sqlite", "bad-schema-page"],
)
def test_an_unreadable_db_is_replaced_by_the_rebuild(
    tmp_path: Path, upstream: Upstream, corrupt: Any, force: bool
) -> None:
    """Issue #513: the build opened the junk in place, so every refresh failed
    on it until someone deleted the file by hand."""
    db = _db(tmp_path)
    corrupt(db)
    assert publish._existing_build(db) is None
    result = publish.build_from_upstream(db, force=force)
    assert result is not None and result.rebuilt
    assert len(_rows(db)) == 2
    assert publish._existing_build(db) == assembly_version(BUILD)
    assert not os.path.exists(db + ".building")


def test_a_build_that_fails_partway_leaves_the_live_db_alone(
    tmp_path: Path, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The build writes beside the live file and swaps it in, so a failure
    leaves the old corpus byte for byte."""
    db = _db(tmp_path)
    publish.build_from_upstream(db)
    good = Path(db).read_bytes()

    def boom(_path: str) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(build, "_compact", boom)
    with pytest.raises(sqlite3.OperationalError):
        publish.build_from_upstream(db, force=True)
    assert Path(db).read_bytes() == good
    assert not os.path.exists(db + ".building")


def test_a_killed_builds_scratch_is_cleared_by_the_next(
    tmp_path: Path, upstream: Upstream
) -> None:
    db = _db(tmp_path)
    Path(db + ".building").write_bytes(b"half a database" * 100)
    result = publish.build_from_upstream(db)
    assert result is not None and result.rebuilt
    assert len(_rows(db)) == 2
    assert not os.path.exists(db + ".building")


@pytest.mark.parametrize("split", [False, True], ids=["one-dir", "split-index"])
def test_an_install_mid_build_keeps_the_installed_corpus(
    tmp_path: Path, upstream: Upstream, monkeypatch: pytest.MonkeyPatch, split: bool
) -> None:
    """A seed install swaps the index directory without the build lock. The
    build must then fail rather than swap its stray scratch over the install."""
    from ietf_llm.seed import fetch as seed_fetch

    if split:
        monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    good = _db(tmp_path)
    publish.build_from_upstream(good)
    installed = Path(good).read_bytes()

    db = _db_path("rfcs")
    real = build._flush
    swapped: List[bool] = []

    def racing(conn: sqlite3.Connection, batch: List[Any]) -> None:
        if not swapped:
            swapped.append(True)
            staging = tmp_path / "staging"
            staging.mkdir()
            (staging / "embeddings.db").write_bytes(installed)
            seed_fetch._install_tree("rfcs", str(staging))
        real(conn, batch)

    monkeypatch.setattr(build, "_flush", racing)
    with pytest.raises(RfcIndexError, match="replaced during the build"):
        publish.build_from_upstream(db, force=True)
    assert swapped
    assert Path(db).read_bytes() == installed
    assert not os.path.exists(db + ".building")


def test_a_bumped_assembly_forces_a_rebuild(
    tmp_path: Path, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The suffix exists so a fix to our own assembly reaches a store that
    already holds the same upstream build."""
    db = _db(tmp_path)
    publish.build_from_upstream(db)
    old = publish._existing_build(db)

    monkeypatch.setattr(build, "ASSEMBLY", "99")
    again = publish.build_from_upstream(db)
    assert again is not None and again.rebuilt
    assert upstream.downloads == 2
    assert publish._existing_build(db) == f"{BUILD}+99" != old


def test_staging_goes_to_the_stage_dir(tmp_path: Path, upstream: Upstream) -> None:
    publish.build_from_upstream(_db(tmp_path))
    assert upstream.dests == [publish.stage_dir()]


def test_one_absent_rfc_does_not_block_the_build(
    tmp_path: Path, upstream: Upstream
) -> None:
    """Only a mirror matching *nothing* is refused; a partial one still builds,
    with the unmatched RFCs dropped and reported."""
    upstream.index = _index(
        str(tmp_path / "partial"), OVERLAPPING, {**GOOD, "9999": "f" * 64}
    )
    result = publish.build_from_upstream(_db(tmp_path))
    assert result is not None and result.rebuilt
    assert result.reconciliation.matched == 1
    assert result.reconciliation.absent == ["9999"]
    assert len(_rows(_db(tmp_path))) == 2


def test_one_differing_rfc_does_not_block_the_build(
    tmp_path: Path, upstream: Upstream
) -> None:
    upstream.index = _index(
        str(tmp_path / "partial"), OVERLAPPING, {**GOOD, "9999": "f" * 64}
    )
    upstream.extra_files["rfc9999.txt"] = b"reissued\n"
    result = publish.build_from_upstream(_db(tmp_path))
    assert result is not None
    assert result.reconciliation.differing == ["9999"]


# --- the seed publisher's refresh ---------------------------------------------


def _spec(source: str = SOURCE_RFC_INDEX) -> MemberSpec:
    return MemberSpec(source=source)


def test_refresh_returns_the_assembly_version(
    tmp_path: Path, upstream: Upstream
) -> None:
    db = _db(tmp_path)
    report = PublishReport()
    version = _refresh_external("rfcs", _spec(), db, report, dry_run=False, force=False)
    assert version == assembly_version(BUILD)
    assert report.skipped == []
    assert len(_rows(db)) == 2


def test_refresh_of_an_unchanged_upstream_keeps_the_version(
    tmp_path: Path, upstream: Upstream
) -> None:
    """Same version means `_publish_one` skips the re-bundle."""
    db = _db(tmp_path)
    first = _refresh_external("rfcs", _spec(), db, PublishReport(), False, False)
    second = _refresh_external("rfcs", _spec(), db, PublishReport(), False, False)
    assert first == second == assembly_version(BUILD)
    assert upstream.downloads == 1


def test_refresh_passes_force_through(tmp_path: Path, upstream: Upstream) -> None:
    db = _db(tmp_path)
    _refresh_external("rfcs", _spec(), db, PublishReport(), False, False)
    _refresh_external("rfcs", _spec(), db, PublishReport(), False, True)
    assert upstream.downloads == 2


def test_refresh_dry_run_builds_nothing(tmp_path: Path, upstream: Upstream) -> None:
    db = _db(tmp_path)
    report = PublishReport()
    assert _refresh_external("rfcs", _spec(), db, report, True, False) == "dry-run"
    assert (upstream.downloads, upstream.syncs) == (0, 0)
    assert not os.path.exists(db)
    assert report.skipped == []


@pytest.mark.parametrize(
    "error",
    [
        RfcIndexError("rsync exited 23"),
        OSError("disk full"),
        sqlite3.DatabaseError("file is not a database"),
    ],
    ids=["RfcIndexError", "OSError", "DatabaseError"],
)
def test_refresh_reports_a_failed_build_as_skipped(
    tmp_path: Path,
    upstream: Upstream,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    """A broken upstream must cost this member, not abort the whole publish,
    whatever the failure."""

    def boom(_mirror_dir: str, **_kw: Any) -> None:
        raise error

    monkeypatch.setattr(publish, "sync_mirror", boom)
    report = PublishReport()
    assert _refresh_external("rfcs", _spec(), _db(tmp_path), report, False, False) is None
    assert len(report.skipped) == 1
    name, reason = report.skipped[0]
    assert name == "rfcs"
    assert reason == f"upstream build failed: {error}"
    assert report.published == []


def test_refresh_reports_a_diverged_mirror_as_skipped(
    tmp_path: Path, upstream: Upstream
) -> None:
    upstream.mirror_body = b"diverged\n"
    report = PublishReport()
    assert _refresh_external("rfcs", _spec(), _db(tmp_path), report, False, False) is None
    assert len(report.skipped) == 1
    assert "no RFC in the mirror matches" in report.skipped[0][1]
    assert report.published == []


def test_refresh_reports_no_release_as_skipped(
    tmp_path: Path, upstream: Upstream
) -> None:
    upstream.release = None
    report = PublishReport()
    assert _refresh_external("rfcs", _spec(), _db(tmp_path), report, False, False) is None
    assert report.skipped == [("rfcs", "no RFC index published upstream yet")]
    assert report.published == []


def test_refresh_skips_an_unknown_source(tmp_path: Path, upstream: Upstream) -> None:
    report = PublishReport()
    out = _refresh_external(
        "rfcs", _spec(SOURCE_GATHER), _db(tmp_path), report, False, False
    )
    assert out is None
    assert len(report.skipped) == 1
    assert "unknown member source" in report.skipped[0][1]
    assert report.published == []
    assert (upstream.downloads, upstream.syncs) == (0, 0)


def test_refresh_skips_an_unknown_source_even_in_a_dry_run(
    tmp_path: Path, upstream: Upstream
) -> None:
    report = PublishReport()
    out = _refresh_external(
        "rfcs", _spec(SOURCE_GATHER), _db(tmp_path), report, True, False
    )
    assert out is None
    assert len(report.skipped) == 1


# --- end to end ---------------------------------------------------------------


def test_the_built_corpus_reads_back_the_mirror_text(
    tmp_path: Path, upstream: Upstream
) -> None:
    """Build, install the DB as the `rfcs` corpus, and read a section through
    the tool a client uses. Every non-blank line it returns must come from the
    mirror's file for that RFC, and the section's prose must all be there."""
    built = _db(tmp_path)
    assert publish.build_from_upstream(built) is not None

    installed = _db_path(rfc_text.RFC_CORPUS)
    os.makedirs(os.path.dirname(installed), exist_ok=True)
    shutil.copyfile(built, installed)

    out = rfc_text.tool_get_rfc_section("9111", "3")
    assert "## 3. Storing Responses" in out

    with open(os.path.join(upstream.mirror, "rfc9111.txt"), encoding="utf-8") as fh:
        source_lines = {ln.strip() for ln in fh.read().splitlines() if ln.strip()}
    body = out.split("## 3. Storing Responses", 1)[1].split("\n_", 1)[0]
    returned = [ln.strip() for ln in body.splitlines() if ln.strip()]
    assert returned
    assert all(ln in source_lines for ln in returned)
    for needle in ("Alpha paragraph", "Beta paragraph", "Gamma paragraph"):
        assert needle in body
