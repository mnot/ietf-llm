"""The two archive permalinks a list message can have, and the bridge
between them.

A list stamps one form as `Archived-At:`: most IETF lists the mailarchive
`https://mailarchive.ietf.org/arch/msg/<list>/<token>`, W3C-hosted ones
(httpbis) `https://www.w3.org/mid/<message-id>`. Bodies cite either, so a
message stored under one form must also answer to the other.

The mailarchive token is `base64url(sha1(<message-id> + <list>))`, without
the angle brackets or the padding. That is the archive's implementation, not
a documented interface, but it reproduces all but a handful of the tokens in
gathered mail. So each form follows from URLs already stored: a stored
`w3.org/mid` URL carries the Message-ID and a cited mailarchive URL names the
list; a cited `w3.org/mid` URL carries the Message-ID and the stored
mailarchive URLs name the lists.
"""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Dict, Iterable, Optional, Set, Tuple
from urllib.parse import unquote

_MAILARCHIVE_RE = re.compile(
    r"^<?https?://(?:www\.)?mailarchive\.ietf\.org/arch/msg/"
    r"(?P<list>[^/?#\s]+)/(?P<token>[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_W3_MID_RE = re.compile(
    r"^<?https?://(?:www\.)?w3\.org/mid/(?P<mid>[^?#\s>]+)", re.IGNORECASE
)


def mailarchive_token(message_id: str, list_name: str) -> str:
    """The mailarchive token for `message_id` (brackets optional) on `list_name`."""
    # As ietf-tools/mailarch `get_msgid` (backend/mlarchive/archive/mail.py)
    # does: strip brackets unpaired, so `<id@host>+HEX` hashes as `id@host>+HEX`.
    bare = message_id.strip().strip("<>")
    digest = hashlib.sha1((bare + list_name).encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def w3_message_id(url: str) -> Optional[str]:
    """The Message-ID a `w3.org/mid/…` URL names, or None for another URL."""
    match = _W3_MID_RE.match(url.strip())
    if match is None:
        return None
    mid = unquote(match.group("mid")).rstrip("/")
    return mid.strip("<>") or None


def mailarchive_ref(url: str) -> Optional[Tuple[str, str]]:
    """`(list, token)` of a mailarchive message URL, or None for another URL."""
    match = _MAILARCHIVE_RE.match(url.strip())
    if match is None:
        return None
    return match.group("list").lower(), match.group("token")


def is_archive_url(url: str) -> bool:
    return w3_message_id(url) is not None or mailarchive_ref(url) is not None


class ArchiveUrlBridge:
    """Find which stored archive URL names the same message as a cited one
    in the other form."""

    def __init__(self, stored: Iterable[str]) -> None:
        self._by_mid: Dict[str, str] = {}
        self._by_token: Dict[Tuple[str, str], str] = {}
        self._lists: Set[str] = set()
        # Per list, the token of every stored `w3.org/mid` message; built on
        # the first citation of that list.
        self._derived: Dict[str, Dict[str, str]] = {}
        for url in stored:
            mid = w3_message_id(url)
            if mid is not None:
                self._by_mid.setdefault(mid, url)
                continue
            ref = mailarchive_ref(url)
            if ref is not None:
                self._by_token.setdefault(ref, url)
                self._lists.add(ref[0])

    def counterpart(self, url: str) -> Optional[str]:
        """The stored URL for the message `url` names in the other form, or
        None when no stored message matches."""
        mid = w3_message_id(url)
        if mid is not None:
            for list_name in sorted(self._lists):
                hit = self._by_token.get((list_name, mailarchive_token(mid, list_name)))
                if hit is not None:
                    return hit
            return None
        ref = mailarchive_ref(url)
        if ref is None or not self._by_mid:
            return None
        list_name, token = ref
        tokens = self._derived.get(list_name)
        if tokens is None:
            tokens = {
                mailarchive_token(mid, list_name): stored
                for mid, stored in self._by_mid.items()
            }
            self._derived[list_name] = tokens
        return tokens.get(token)
