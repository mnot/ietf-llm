"""One Internet-Draft revision's text, live from the IETF archive.

For `diff_draft`, which needs a revision a corpus may not cache: a WG gather
keeps only each draft's current revision. Archived revisions never change, so
a fetched text is kept in process with no TTL, bounded by count. Nothing is
written to disk.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Optional, Tuple

import requests

from ..net.transport import governed_get
from .cache import LiveUnavailable, _now_utc

ARCHIVE_BASE = "https://www.ietf.org/archive/id"

#: A revision is ~50-200 KB of text, and a session diffing a handful of drafts
#: rarely needs more than a few pairs at once.
_MAX_TEXTS = 16

#: `(connect, read)` seconds. No retry: a caller is waiting.
_TIMEOUT: Tuple[float, float] = (5.0, 20.0)

_texts: "OrderedDict[str, str]" = OrderedDict()
_lock = threading.Lock()


def archive_url(name: str, rev: str) -> str:
    return f"{ARCHIVE_BASE}/{name}-{rev}.txt"


def _fetch_text(url: str) -> Optional[str]:
    """The body at `url`, None for a 404; raises on any other failure."""
    response = governed_get(url, retrying=False, timeout=_TIMEOUT)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    # Decoded as gather decodes it (`_download_one`), so a revision fetched
    # here and one read from a corpus compare equal. Some archived drafts are
    # double-encoded UTF-8; that is their text, and is diffed as it stands.
    return response.text


def fetch_draft_text(name: str, rev: str) -> Optional[str]:
    """The text of revision `rev` (two digits) of draft `name`, or None when
    the archive has no such revision. Raises `LiveUnavailable` when the
    archive could not be asked."""
    url = archive_url(name, rev)
    with _lock:
        if url in _texts:
            _texts.move_to_end(url)
            return _texts[url]
    try:
        text = _fetch_text(url)
    except requests.RequestException as err:
        raise LiveUnavailable(_now_utc()) from err
    if text is None:
        return None
    if not text.strip():
        # A 200 with no body is a glitch, not an answer about the revision.
        raise LiveUnavailable(_now_utc())
    with _lock:
        _texts[url] = text
        _texts.move_to_end(url)
        while len(_texts) > _MAX_TEXTS:
            _texts.popitem(last=False)
    return text


def _reset_texts() -> None:
    """Drop the in-process texts. For tests."""
    with _lock:
        _texts.clear()
