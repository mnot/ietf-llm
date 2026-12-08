"""A gather that hit an upstream outage is stamped with a short debounce
window (issue #524), on both backends, while a clean gather keeps the normal
one."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, List, Optional

import pytest
import requests

from ietf_llm import config, net
from ietf_llm.gather import debounce
from ietf_llm.config import fs as config_fs
from ietf_llm.gather import runner as gather_runner
from ietf_llm.gather import sequencer
from ietf_llm.log import Verbosity
from ietf_llm.net import http_metrics
from ietf_llm.store.corpus import get_corpus_store


class _Resp:
    def __init__(self, status: int) -> None:
        self.status_code = status
        self.content = b""
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


_DT = "https://datatracker.ietf.org/api/v1/doc/document/"


def _gather(
    monkeypatch: pytest.MonkeyPatch, wg: str, status: Optional[int], url: str = _DT
) -> List[str]:
    """The tail of one gather: a request to `url` answered with `status` (None
    for no request), then the freshness stamp. Returns the notes."""
    http_metrics.reset()
    if status is not None:
        monkeypatch.setattr(net.http_session(), "get", lambda *a, **k: _Resp(status))
        net.fetch_resource(url)
    notes: List[str] = []
    sequencer._stamp_gathered(wg, Verbosity.QUIET, notes.append)
    return notes


def _later(monkeypatch: pytest.MonkeyPatch, minutes: int) -> None:
    """Move the debounce's clock `minutes` past the gather."""

    class _Shifted(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:  # type: ignore[override]
            return datetime.now(tz) + timedelta(minutes=minutes)

    monkeypatch.setattr(debounce, "datetime", _Shifted)


def _refusal(wg: str) -> Optional[str]:
    """What `start_gather` would say before queuing a plain re-gather."""
    refused = gather_runner._pre_start_refusal(gather_runner.GatherSpec(corpus=wg))
    return None if refused is None else str(refused.get("detail") or refused["reason"])


def test_outage_gather_can_be_retried_after_half_an_hour(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = _gather(monkeypatch, "tls", 503)
    assert notes and "0.5h" in notes[0]
    within = _refusal("tls")
    assert within is not None and "0.5h" in within and "upstream errors" in within
    _later(monkeypatch, 45)
    assert _refusal("tls") is None


def test_clean_gather_keeps_the_normal_window(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A 404 is an answer, not an outage.
    assert _gather(monkeypatch, "tls", 404) == []
    _later(monkeypatch, 45)
    refused = _refusal("tls")
    assert refused is not None and "6h" in refused


def test_consecutive_outages_back_off_and_a_clean_gather_resets(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gather(monkeypatch, "tls", 503)
    notes = _gather(monkeypatch, "tls", 429)
    assert "1h" in notes[0]
    _later(monkeypatch, 45)
    assert _refusal("tls") is not None  # second in a row: 1h
    monkeypatch.setattr(debounce, "datetime", datetime)
    _gather(monkeypatch, "tls", None)
    assert "degraded" not in config.load("tls", "gather")
    _later(monkeypatch, 90)
    assert _refusal("tls") is not None  # back to 6h


def test_outage_on_another_host_keeps_the_normal_window(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An extra-input URL or rfc-editor failing must not have the corpus
    # re-gathered (and Datatracker / GitHub re-hit) every half hour.
    assert _gather(monkeypatch, "tls", 503, "https://www.rfc-editor.org/x") == []
    _later(monkeypatch, 45)
    assert _refusal("tls") is not None


def test_request_skipped_while_datatracker_cools_down_counts(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ietf_llm.net import http_governor

    http_metrics.reset()
    http_governor.block("datatracker.ietf.org", 600)
    assert net.fetch_resource(_DT) is None  # refused without being sent
    notes: List[str] = []
    sequencer._stamp_gathered("tls", Verbosity.QUIET, notes.append)
    assert notes and "cooling down" in notes[0]
    assert config.load("tls", "gather")["degraded"] == 1


def test_count_stops_where_the_window_is_back_to_normal(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(4):
        _gather(monkeypatch, "tls", 503)
    notes = _gather(monkeypatch, "tls", 503)  # fifth: 0.5 * 2**4 > 6h
    assert config.load("tls", "gather")["degraded"] == 5
    assert notes and "re-gathered after" not in notes[0]
    _gather(monkeypatch, "tls", 503)
    assert config.load("tls", "gather")["degraded"] == 5
    refused = _refusal("tls")
    assert refused is not None and "6h" in refused and "shortened" not in refused


def test_cli_debounce_reads_the_same_record(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    _gather(monkeypatch, "tls", 502)
    _later(monkeypatch, 45)
    args = argparse.Namespace(wg="tls", force=False)
    assert debounce.cli_debounce_skip(args) is None


def test_degraded_window_is_capped_by_the_normal_window() -> None:
    assert debounce.degraded_window_hours(0, 6.0) == 6.0
    assert debounce.degraded_window_hours(1, 6.0) == 0.5
    assert debounce.degraded_window_hours(3, 6.0) == 2.0
    assert debounce.degraded_window_hours(50, 6.0) == 6.0
    assert debounce.degraded_window_hours(1, 0.25) == 0.25


def test_cloud_outage_gather_is_read_from_the_control_plane(
    cloud_replica: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On cloud the debounce reads the gather time from the published version
    # token, and the degraded count from the control plane, not local disk.
    workspace = isolated_home / "ws"
    (workspace / "files").mkdir(parents=True)
    (workspace / "files" / "group.md").write_text("# tls\n**Status:** active\n")
    _gather(monkeypatch, "tls", 503)
    get_corpus_store().publish("tls", str(workspace))
    assert config_fs.load("tls", "gather") == {}
    assert config.load("tls", "gather")["degraded"] == 1
    assert _refusal("tls") is not None
    _later(monkeypatch, 45)
    assert _refusal("tls") is None
