"""Tests for per-WG cache freshness tracking.

Three responsibilities, exercised here:
- record_gather writes the sentinel atomically with a UTC timestamp
- last_gathered round-trips that timestamp
- staleness_warning fires only past the threshold, and is silent
  when the sentinel is missing (legacy caches)
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import pytest

from ietf_llm import freshness
from ietf_llm.mcp import banners
from ietf_llm.gather import debounce
from ietf_llm.freshness import _sentinel_path, last_gathered, record_gather
from ietf_llm.gather.debounce import debounce_reason, gather_min_interval_hours
from ietf_llm.mcp.banners import freshness_line, staleness_warning


def _backdate(wg: str, days: int) -> None:
    """Rewrite the sentinel to look `days` old."""
    when = datetime.now(timezone.utc) - timedelta(days=days)
    Path(_sentinel_path(wg)).write_text(
        when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        encoding="utf-8",
    )


def _backdate_hours(wg: str, hours: float) -> None:
    """Rewrite the sentinel to look `hours` old."""
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    Path(_sentinel_path(wg)).write_text(
        when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        encoding="utf-8",
    )


# --- record_gather / last_gathered round-trip -----------------------------


def test_record_gather_round_trips(isolated_home: Path) -> None:
    record_gather("wg")
    when = last_gathered("wg")
    assert when is not None
    # Within a few seconds of "now" — tolerate slow test machines.
    delta = abs((datetime.now(timezone.utc) - when).total_seconds())
    assert delta < 60
    # Sentinel landed where we said it would, with the expected name.
    sentinel = Path(_sentinel_path("wg"))
    assert sentinel.is_file()
    assert sentinel.read_text().endswith("Z")


def test_record_gather_creates_missing_wg_dir(isolated_home: Path) -> None:
    # No prior cache for this WG — record_gather must mkdir.
    assert not Path(_sentinel_path("brand-new")).parent.exists()
    record_gather("brand-new")
    assert Path(_sentinel_path("brand-new")).is_file()


def test_last_gathered_returns_none_when_missing(isolated_home: Path) -> None:
    assert last_gathered("never-gathered") is None


def test_last_gathered_returns_none_for_malformed(isolated_home: Path) -> None:
    path = Path(_sentinel_path("wg"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not a date")
    assert last_gathered("wg") is None


def test_last_gathered_assumes_utc_for_naive_timestamps(
    isolated_home: Path,
) -> None:
    # Older sentinels might lack the Z suffix; treat as UTC rather
    # than refusing them outright.
    path = Path(_sentinel_path("wg"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("2026-01-01T10:00:00")
    when = last_gathered("wg")
    assert when is not None
    assert when.tzinfo is not None


# --- staleness_warning policy ---------------------------------------------


def test_no_warning_when_sentinel_missing(isolated_home: Path) -> None:
    # The deliberate choice: don't nag about caches predating this
    # feature. One gather and we're tracking from then on.
    assert staleness_warning("legacy-wg") is None


def test_no_warning_when_fresh(isolated_home: Path) -> None:
    record_gather("wg")
    assert staleness_warning("wg") is None


def test_no_warning_just_under_threshold(isolated_home: Path) -> None:
    record_gather("wg")
    _backdate("wg", days=banners.STALE_AFTER_DAYS - 1)
    assert staleness_warning("wg") is None


def test_warning_fires_at_or_past_threshold(isolated_home: Path) -> None:
    record_gather("wg")
    _backdate("wg", days=banners.STALE_AFTER_DAYS + 1)
    warning = staleness_warning("wg")
    assert warning is not None
    # The warning names the WG, the age in days, and how to refresh.
    assert "wg" in warning
    assert "days ago" in warning
    assert "ietf-llm gather wg" in warning


def test_custom_threshold_overrides_default(isolated_home: Path) -> None:
    record_gather("wg")
    _backdate("wg", days=2)
    # Tighter threshold: 2-day cache is now stale.
    assert staleness_warning("wg", threshold_days=1) is not None
    # Default threshold: still fresh.
    assert staleness_warning("wg") is None


# --- freshness_line: always reports, escalates when stale ------------------


def test_freshness_line_silent_when_sentinel_missing(isolated_home: Path) -> None:
    assert freshness_line("legacy-wg") is None


def test_freshness_line_reports_date_when_fresh(isolated_home: Path) -> None:
    record_gather("wg")
    line = freshness_line("wg")
    assert line is not None
    # Neutral, informational — the stamp with no refresh nag.
    assert re.search(r"gathered \d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z, just now", line)
    assert "⚠" not in line
    assert "refresh" not in line


def test_freshness_line_humanizes_age(isolated_home: Path) -> None:
    record_gather("wg")
    _backdate("wg", days=3)
    line = freshness_line("wg")
    assert line is not None
    assert "3 days ago" in line
    assert "⚠" not in line


def test_freshness_line_does_not_call_a_previous_day_gather_today(
    isolated_home: Path,
) -> None:
    # Under a day old is not "today" (issue #670): 23 h ago is usually the
    # previous calendar day, and a whole-days label hid that.
    record_gather("wg")
    _backdate_hours("wg", 23)
    line = freshness_line("wg")
    assert line is not None
    assert "23 h ago" in line
    assert "today" not in line


@pytest.mark.parametrize(
    "delta, age",
    [
        (timedelta(days=-1), "in the future"),
        (timedelta(seconds=-30), "just now"),
        (timedelta(seconds=59), "just now"),
        (timedelta(minutes=5), "5 min ago"),
        (timedelta(hours=11, minutes=59), "11 h ago"),
        (timedelta(hours=47), "47 h ago"),
        (timedelta(days=2), "2 days ago"),
    ],
)
def test_stamp_with_age(delta: timedelta, age: str) -> None:
    now = datetime(2026, 12, 9, 2, 58, 11, tzinfo=timezone.utc)
    when = now - delta
    assert freshness.stamp_with_age(when, now) == (
        f"{when.astimezone(timezone.utc):%Y-%m-%dT%H:%MZ}, {age}"
    )


def test_format_stamp_is_utc_to_the_minute() -> None:
    when = datetime(2026, 12, 9, 7, 14, 59, tzinfo=timezone(timedelta(hours=10)))
    assert freshness.format_stamp(when) == "2026-12-08T21:14Z"
    assert freshness.format_stamp(datetime(2026, 12, 8, 21, 14)) == "2026-12-08T21:14Z"


@pytest.mark.parametrize(
    "seconds, phrase",
    [
        (-61, "in the future"),
        (-60, "just now"),
        (59, "just now"),
        (60, "1 min ago"),
        (3599, "59 min ago"),
        (3600, "1 h ago"),
        (48 * 3600 - 1, "47 h ago"),
        (48 * 3600, "2 days ago"),
    ],
)
def test_age_phrase_boundaries(seconds: int, phrase: str) -> None:
    assert freshness.age_phrase(seconds) == phrase


def test_stamp_with_age_reads_naive_as_utc() -> None:
    now = datetime(2026, 12, 9, 8, 14, tzinfo=timezone.utc)
    when = datetime(2026, 12, 8, 21, 14)
    assert freshness.stamp_with_age(when, now) == "2026-12-08T21:14Z, 11 h ago"


def test_stamp_with_age_renders_in_utc() -> None:
    offset = timezone(timedelta(hours=10))
    when = datetime(2026, 12, 9, 7, 14, tzinfo=offset)
    now = datetime(2026, 12, 9, 8, 14, tzinfo=timezone.utc)
    assert freshness.stamp_with_age(when, now) == "2026-12-08T21:14Z, 11 h ago"


def test_freshness_line_escalates_to_warning_when_stale(isolated_home: Path) -> None:
    record_gather("wg")
    _backdate("wg", days=banners.STALE_AFTER_DAYS + 1)
    line = freshness_line("wg")
    assert line is not None
    # Same escalated text as staleness_warning.
    assert line == staleness_warning("wg")
    assert "⚠" in line
    assert "ietf-llm gather wg" in line


# --- gather_min_interval_hours: env resolution ----------------------------


def test_min_interval_default_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(debounce._MIN_INTERVAL_ENV, raising=False)
    assert gather_min_interval_hours() == debounce.GATHER_MIN_INTERVAL_DEFAULT_HOURS


def test_min_interval_reads_float_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(debounce._MIN_INTERVAL_ENV, "0.5")
    assert gather_min_interval_hours() == 0.5


def test_min_interval_zero_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(debounce._MIN_INTERVAL_ENV, "0")
    assert gather_min_interval_hours() == 0.0


@pytest.mark.parametrize("value", ["nonsense", "-3", "  "])
def test_min_interval_falls_back_to_default_on_bad_value(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # Malformed or negative -> default, never an exception that aborts a gather.
    monkeypatch.setenv(debounce._MIN_INTERVAL_ENV, value)
    assert gather_min_interval_hours() == debounce.GATHER_MIN_INTERVAL_DEFAULT_HOURS


# --- debounce_reason: the gather-entry freshness gate ----------------------


def test_debounce_none_when_never_gathered(isolated_home: Path) -> None:
    # No sentinel: a first gather is never debounced.
    assert debounce_reason("never") is None


def test_debounce_fires_within_window(isolated_home: Path) -> None:
    record_gather("wg")  # just now, default 6h window
    reason = debounce_reason("wg")
    assert reason is not None
    # Names the corpus, the age, the window, and that it was skipped.
    assert "wg" in reason
    assert "skipped" in reason
    assert "freshness window" in reason
    assert re.search(r"\(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z\)", reason)


def test_debounce_none_once_past_window(isolated_home: Path) -> None:
    record_gather("wg")
    _backdate_hours("wg", hours=debounce.GATHER_MIN_INTERVAL_DEFAULT_HOURS + 1)
    assert debounce_reason("wg") is None


def test_debounce_disabled_when_window_zero(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_gather("wg")
    monkeypatch.setenv(debounce._MIN_INTERVAL_ENV, "0")
    assert debounce_reason("wg") is None


def test_debounce_honours_env_window(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_gather("wg")
    _backdate_hours("wg", hours=2)
    # 1h window: a 2h-old cache is now past it.
    monkeypatch.setenv(debounce._MIN_INTERVAL_ENV, "1")
    assert debounce_reason("wg") is None
    # 6h window: still fresh.
    monkeypatch.setenv(debounce._MIN_INTERVAL_ENV, "6")
    assert debounce_reason("wg") is not None


def test_debounce_explicit_interval_overrides_env(isolated_home: Path) -> None:
    record_gather("wg")
    _backdate_hours("wg", hours=3)
    assert debounce_reason("wg", min_interval_hours=2) is None
    assert debounce_reason("wg", min_interval_hours=4) is not None


def test_debounce_ignores_the_store_seam(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # debounce_reason guards a gather about to write the local workspace (the
    # CLI's pre-flight check, and the MCP gather-entry path), so it must read
    # local state regardless of the ambient IETF_LLM_STORE_BACKEND -- an
    # unconfigured/different cloud backend must neither raise nor silently
    # skip the debounce for a corpus this replica just gathered.
    record_gather("wg")
    monkeypatch.setattr(
        "ietf_llm.store.corpus.get_corpus_store", lambda: _FakeStore(None)
    )
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    assert debounce_reason("wg") is not None


# --- record_access / last_accessed round-trip -----------------------------


def test_record_access_round_trips(isolated_home: Path) -> None:
    from ietf_llm.freshness import local_last_accessed, record_access

    assert local_last_accessed("wg") is None
    record_access("wg")
    when = local_last_accessed("wg")
    assert when is not None
    delta = abs((datetime.now(timezone.utc) - when).total_seconds())
    assert delta < 60


def test_access_and_gather_stamps_are_independent(isolated_home: Path) -> None:
    from ietf_llm.freshness import local_last_accessed, record_access

    record_gather("wg")
    # Recording access must not disturb the gather sentinel, and vice versa.
    record_access("wg")
    assert last_gathered("wg") is not None
    assert local_last_accessed("wg") is not None
    # The access stamp lives outside the corpus tree, so replacing the tree
    # (seed install, --clear-cache) does not lose it.
    assert not Path(_sentinel_path("wg", "last-accessed")).exists()
    assert Path(_sentinel_path("wg")).is_file()


def test_parse_iso_handles_z_and_malformed() -> None:
    from ietf_llm.freshness import parse_iso

    assert parse_iso("") is None
    assert parse_iso("not-a-date") is None
    when = parse_iso("2026-06-04T00:00:00Z")
    assert when is not None
    assert when.tzinfo is not None
    assert when.year == 2026 and when.month == 6 and when.day == 4


# --- reader-side sentinels resolve through the CorpusStore seam (#223) -----
#
# `last_gathered` / `seed_source` must not compose `<cache>/<wg>/...`
# directly: on the cloud backend the current version lives in per-version
# scratch, never under the cache root, so that path finds nothing. A minimal
# fake store (matching the `documents_manifest` test pattern) stands in for
# `CloudCorpusStore` here without pulling in the real backend. It implements
# only `materialised_corpus_dir` (the non-fetching accessor `_read_sentinel_path`
# actually calls) — not `local_corpus_dir` — since the whole point of that
# choice is that freshness reads must never reach the fetching path.


class _FakeStore:
    """Reports `root` as the corpus's already-staged version root, or None."""

    def __init__(self, root: Optional[Path]) -> None:
        self._root = root

    def materialised_corpus_dir(self, corpus: str) -> Optional[str]:
        return str(self._root) if self._root is not None else None


def test_last_gathered_reads_through_the_corpus_store_seam(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    published = tmp_path / "published"
    published.mkdir()
    (published / "last-gathered").write_text("2026-06-04T00:00:00Z")
    monkeypatch.setattr(
        "ietf_llm.store.corpus.get_corpus_store", lambda: _FakeStore(published)
    )

    when = last_gathered("tls")
    assert when is not None
    assert when.isoformat() == "2026-06-04T00:00:00+00:00"


def test_last_gathered_none_when_store_has_no_current_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ietf_llm.store.corpus.get_corpus_store", lambda: _FakeStore(None)
    )
    assert last_gathered("ghost") is None


def test_seed_source_reads_through_the_corpus_store_seam(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    published = tmp_path / "published"
    published.mkdir()
    (published / "seed-source").write_text(
        '{"url": "https://seed/", "version": "v1", '
        '"gathered": "2026-07-01T00:00:00Z", "fetched": "2026-07-02T00:00:00Z"}'
    )
    monkeypatch.setattr(
        "ietf_llm.store.corpus.get_corpus_store", lambda: _FakeStore(published)
    )

    src = freshness.seed_source("tls")
    assert src is not None
    assert src["url"] == "https://seed/" and src["version"] == "v1"


def test_seed_source_none_when_store_has_no_current_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "ietf_llm.store.corpus.get_corpus_store", lambda: _FakeStore(None)
    )
    assert freshness.seed_source("ghost") is None


# --- local_* readers bypass the seam entirely ------------------------------
#
# Callers that only ever write/read the local gather workspace (the CLI's
# `--list`, `seed.fetch`/`seed.publish`) must
# see what's on local disk even when the ambient `IETF_LLM_STORE_BACKEND`
# selects cloud -- a store that would resolve to different, or no, state.


def test_local_last_gathered_ignores_the_store_seam(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record_gather("tls")
    seam = freshness.local_last_gathered("tls")
    assert seam is not None

    monkeypatch.setattr(
        "ietf_llm.store.corpus.get_corpus_store", lambda: _FakeStore(None)
    )
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    assert freshness.local_last_gathered("tls") == seam


def test_local_last_accessed_ignores_the_store_seam(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freshness.record_access("tls")
    seam = freshness.local_last_accessed("tls")
    assert seam is not None

    monkeypatch.setattr(
        "ietf_llm.store.corpus.get_corpus_store", lambda: _FakeStore(None)
    )
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    assert freshness.local_last_accessed("tls") == seam


def test_record_gather_writes_the_workspace_not_the_store_seam(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Writers always target the local gather workspace, whatever the corpus
    store resolves — that workspace is the tree `publish` turns into the new
    version, so reading it back through the store before publish would still
    see the *previous* version (or nothing, on a first gather)."""

    def _boom() -> None:
        raise AssertionError("record_gather must not consult the corpus store")

    monkeypatch.setattr("ietf_llm.store.corpus.get_corpus_store", _boom)
    record_gather("wg")
    assert Path(_sentinel_path("wg")).is_file()
