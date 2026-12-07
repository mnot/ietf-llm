"""The draft-name key of the citations digest (`gather.sources.citations`)."""

from __future__ import annotations

import re

_VERSION_SUFFIX_RE = re.compile(r"-\d{2}(?:\.txt)?$|\.txt$")


def normalize_draft_name(raw: str) -> str:
    """Lowercase + strip version suffix and `.txt` extension.

    `draft-Foo-Bar-07`       → `draft-foo-bar`
    `draft-foo-bar-07.txt`   → `draft-foo-bar`
    `draft-foo-bar.txt`      → `draft-foo-bar`
    `draft-foo-bar`          → `draft-foo-bar`
    """
    return _VERSION_SUFFIX_RE.sub("", raw.strip().lower())
