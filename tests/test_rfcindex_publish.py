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
from typing import Any, Dict, Optional

import pytest

from ietf_llm.embeddings.storage import _db_path
from ietf_llm.mcp import rfc_text
from ietf_llm.rfcindex import publish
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
        self.syncs = 0
        self.mirror_body = BODY

    def download_index(self, release: IndexRelease, dest: str, verbosity: Any) -> str:
        self.downloads += 1
        return self.index

    def sync_mirror(self, mirror_dir: str, **_kw: Any) -> None:
        self.syncs += 1
        os.makedirs(mirror_dir, exist_ok=True)
        with open(os.path.join(mirror_dir, "rfc9111.txt"), "wb") as fh:
            fh.write(self.mirror_body)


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


def test_refresh_reports_a_failed_build_as_skipped(
    tmp_path: Path, upstream: Upstream
) -> None:
    """A broken upstream must cost this member, not abort the whole publish."""
    upstream.mirror_body = b"diverged\n"
    report = PublishReport()
    assert _refresh_external("rfcs", _spec(), _db(tmp_path), report, False, False) is None
    assert len(report.skipped) == 1
    name, reason = report.skipped[0]
    assert name == "rfcs"
    assert reason.startswith("upstream build failed:")
    assert "no RFC in the mirror matches" in reason


def test_refresh_reports_no_release_as_skipped(
    tmp_path: Path, upstream: Upstream
) -> None:
    upstream.release = None
    report = PublishReport()
    assert _refresh_external("rfcs", _spec(), _db(tmp_path), report, False, False) is None
    assert report.skipped == [("rfcs", "no RFC index published upstream yet")]


def test_refresh_skips_an_unknown_source(tmp_path: Path, upstream: Upstream) -> None:
    report = PublishReport()
    out = _refresh_external(
        "rfcs", _spec(SOURCE_GATHER), _db(tmp_path), report, False, False
    )
    assert out is None
    assert len(report.skipped) == 1
    assert "unknown member source" in report.skipped[0][1]
    assert (upstream.downloads, upstream.syncs) == (0, 0)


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
