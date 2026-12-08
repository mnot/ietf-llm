"""The local-backend "not available" replies name a command that produces the data.

Housekeeping (RFC index and text, effort catalog, chartered-group mirror) runs
only from the CLI. The `start_gather` child runs the gather stages alone, so
"any gather" or "the next time you run `ietf-llm <corpus>`" is advice a stdio
user who gathers through the assistant cannot act on. `ietf-llm --init` is the
one command that does the housekeeping without a corpus.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable, List

import pytest

from ietf_llm.cli import main as cli_main
from ietf_llm.mcp import rfc_text
from ietf_llm.singletons import attendance, catalog, rfcs
from ietf_llm.singletons import groups as group_reader

_HINTS: List[Any] = [
    pytest.param(rfcs.not_gathered, "ensure_rfc_index", id="rfc-index"),
    pytest.param(
        lambda: rfc_text.not_available("`search_rfc_text`"),
        "ensure_rfc_corpus",
        id="rfc-text",
    ),
    pytest.param(group_reader.not_gathered, "ensure_groups_index", id="groups"),
    pytest.param(catalog.not_gathered, "ensure_catalog_index", id="catalog"),
    pytest.param(attendance.not_gathered, "ensure_attendance_index", id="attendance"),
]


@pytest.mark.parametrize(("message", "writer"), _HINTS)
def test_local_hint_names_init_and_init_runs_the_writer(
    isolated_home: Path,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
    message: Callable[[], str],
    writer: str,
) -> None:
    text = message()
    assert "`ietf-llm --init`" in text
    assert "any gather" not in text
    assert "next time you run" not in text

    calls: List[str] = []
    for name in (
        "ensure_rfc_index",
        "ensure_rfc_corpus",
        "ensure_catalog_index",
        "ensure_groups_index", "ensure_attendance_index",
        "sync_if_pristine",
    ):
        monkeypatch.setattr(
            cli_main, name, lambda *_a, _name=name, **_k: calls.append(_name)
        )
    monkeypatch.setattr(sys, "argv", ["ietf-llm", "--init"])
    with pytest.raises(SystemExit) as exc:
        cli_main.main()
    assert exc.value.code == 0
    assert writer in calls


@pytest.mark.parametrize(("message", "writer"), _HINTS)
def test_cloud_hint_names_init_not_any_gather(
    isolated_home: Path,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
    message: Callable[[], str],
    writer: str,  # noqa: ARG001
) -> None:
    # An in-session gather on a cloud host skips the housekeeping that
    # publishes these, so "any gather" would be wrong there too.
    monkeypatch.setenv("IETF_LLM_STORE_BACKEND", "cloud")
    text = message()
    assert "published" in text
    assert "`ietf-llm --init`" in text
    assert "285 MB" in text
    assert "any gather" not in text
