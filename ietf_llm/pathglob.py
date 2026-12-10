"""The file-path patterns the read tools and `ietf-llm search --file` take: one
glob, matched the same way everywhere."""

from __future__ import annotations

import fnmatch
import re
from typing import Callable, Optional


def path_matcher(pattern: str) -> Callable[[str], bool]:
    """A test for whether a corpus-relative path matches the glob `pattern`.
    Case is ignored, and `*` crosses `/`."""
    match = re.compile(fnmatch.translate(pattern.lower())).match
    return lambda path: match(path.lower()) is not None


def like_refusal(pattern: Optional[str], name: str = "file_pattern") -> Optional[str]:
    """The reply to a SQL `LIKE` pattern, else None. Matched as a glob, its `%`
    would find nothing, which reads as an absence."""
    if not pattern or "%" not in pattern:
        return None
    # The `LIKE` pattern's other wildcard, `_`, is `?` in a glob.
    glob = pattern.replace("%", "*").replace("_", "?")
    return (
        f"`{name}` is a glob, where `*` is the wildcard and `%` isn't one: pass "
        f"`{glob}`. Nothing was searched, so this is **not** "
        "evidence of absence."
    )
