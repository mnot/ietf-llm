"""A message stored under one archive form answers to the other (issue #121).

The round trips run the real gather writers (`write_thread_files`, the
index build, the citation digest) and read back through the tools. The
Message-ID / token pair is a real one from the tls archive, so the tests
pin the archive's token scheme rather than restating our own function.
"""

from __future__ import annotations

from pathlib import Path

from ietf_llm import mcp
from ietf_llm.formats.archive_urls import ArchiveUrlBridge, mailarchive_token
from ietf_llm.gather.sources.mail_threads import write_thread_files
from ietf_llm.gather.sources.message_citations import (
    build_message_citations,
    canonical_archive_url,
    scan_message_citations,
)
from ietf_llm.log import Verbosity
from ietf_llm.paths import get_wg_file_cache_dir

from test_mail_threads import _write_eml
from test_search_filters import _build_with_stub

_MID = "CAFpG3gdyk4Fwvw5KT7yeoNq14OLBzKbLrCs+RLdM_fj4FuBEVA@mail.gmail.com"
_MAILARCHIVE = "https://mailarchive.ietf.org/arch/msg/tls/4XyAf_jz44JooGiEupxmZqB2zBo"
_W3 = f"https://www.w3.org/mid/{_MID}"


def test_mailarchive_token_matches_the_archive() -> None:
    assert mailarchive_token(f"<{_MID}>", "tls") == "4XyAf_jz44JooGiEupxmZqB2zBo"
    mid = "<176772863352.3601227.5287439728960183533@dt-datatracker-5656579b89-p6k4r>"
    assert mailarchive_token(mid, "tls") == "H2D8c4Xzq1cEzLQIdKtlU-cMbw4"
    # Brackets strip unpaired, as the archive does: this one hashes with `>+HEX`.
    mid = "<202603090916474462508@chinaunicom.cn>+34E931D16C45875F"
    assert mailarchive_token(mid, "v6ops") == "fYZFN6VKWoRbtJgIGl9QXLQzyzQ"


def test_bridge_ignores_unrelated_urls() -> None:
    bridge = ArchiveUrlBridge([_W3])
    assert bridge.counterpart("https://github.com/org/repo/issues/1") is None
    assert bridge.counterpart("https://mailarchive.ietf.org/arch/msg/tls/nope") is None
    assert ArchiveUrlBridge([_MAILARCHIVE]).counterpart(
        "https://www.w3.org/mid/other@example.com"
    ) is None


def _gather(home: Path, stored: str, cited: str) -> str:
    """Gather a message stamped `stored`, a message with no Archived-At, and
    a later message citing both; return the cache dir."""
    _write_eml(
        home, "wg", 1, subject="Origin", sender="Alice <a@x>",
        date="Mon, 02 Mar 2026 10:00:00 +0000", message_id=f"<{_MID}>",
        body="the origin message body", archived_at=stored,
    )
    _write_eml(
        home, "wg", 2, subject="Unstamped", sender="Carol <c@x>",
        date="Tue, 03 Mar 2026 10:00:00 +0000", message_id="<c3@example.com>",
        body="a message the list never stamped",
    )
    _write_eml(
        home, "wg", 3, subject="Follow-up", sender="Bob <b@x>",
        date="Mon, 09 Mar 2026 10:00:00 +0000", message_id="<b2@example.com>",
        body=(
            f"As discussed in {cited}/ we should proceed.\n\n"
            "Also https://www.w3.org/mid/c3@example.com and "
            f"https://mailarchive.ietf.org/arch/msg/tls/{mailarchive_token('c3@example.com', 'tls')}\n"
        ),
        archived_at="https://mailarchive.ietf.org/arch/msg/tls/FOLLOWUPTOKEN",
    )
    cache = get_wg_file_cache_dir("wg")
    write_thread_files("wg", cache, verbose=Verbosity.QUIET)
    build_message_citations(cache, verbose=Verbosity.QUIET)
    _build_with_stub("wg", home)
    return cache


def _check(cache: str, cited: str) -> None:
    out = mcp.chunks.tool_get_by_url("wg", cited)
    assert "the origin message body" in out
    assert "_file:_ `threads/2026-03-02-origin.md`" in out

    targets = {c.url: c.target for c in scan_message_citations(cache, verbose=Verbosity.QUIET)}
    origin = targets[canonical_archive_url(cited)]
    assert origin is not None
    assert (origin.file, origin.chunk_idx) == ("threads/2026-03-02-origin.md", 1)
    cites = mcp.citations.tool_find_message_citations("wg", "threads/2026-03-02-origin.md")
    assert "threads/2026-03-09-follow-up.md" in cites.split("Outbound", 1)[0]

    # No Archived-At, so no URL stored for it: both forms stay unresolved
    # rather than landing on another message.
    unstamped = [url for url, target in targets.items() if "c3" in url or url.endswith(
        mailarchive_token("c3@example.com", "tls"))]
    assert len(unstamped) == 2
    assert all(targets[url] is None for url in unstamped)
    for url in unstamped:
        assert mcp.chunks.tool_get_by_url("wg", url).startswith("No cached chunk")


def test_mailarchive_citation_finds_w3_stamped_message(isolated_home: Path) -> None:
    cache = _gather(isolated_home, stored=_W3, cited=_MAILARCHIVE)
    _check(cache, _MAILARCHIVE)


def test_w3_citation_finds_mailarchive_stamped_message(isolated_home: Path) -> None:
    cache = _gather(isolated_home, stored=_MAILARCHIVE, cited=_W3)
    _check(cache, _W3)
