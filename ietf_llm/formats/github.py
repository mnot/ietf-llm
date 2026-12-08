"""Walk the GitHub issue archives under `github/` (`gather.sources.github`
downloads them)."""

from __future__ import annotations

import os
from typing import Any, Dict, Iterator

from ..log import LogLevel
from .github_schema import load_archive


def iter_issue_archives(archives_dir: str) -> "Iterator[Dict[str, Any]]":
    """Yield each parsed `<repo>.json` issue archive under `archives_dir`.

    Skips non-JSON files and any archive that fails to read / parse, and
    yields each in the normalised shape (see `github_schema`). Shared by the
    people registry and the timeline builder so they don't each re-implement
    the walk-and-load loop.
    """
    if not os.path.isdir(archives_dir):
        return
    for name in sorted(os.listdir(archives_dir)):
        if not name.endswith(".json"):
            continue
        data = load_archive(os.path.join(archives_dir, name), level=LogLevel.WARN)
        if data is not None:
            yield data


def label_descriptions(archives_dir: str) -> Dict[str, str]:
    """Map every defined GitHub label name to its description.

    The i-d-template archive carries a repo-level `labels` array
    (`{name, description, color}`) alongside `issues` and `pulls`. Issues
    and PRs record only the bare label *names*, so this is the only place
    the meaning of a tag like `ready to close` is written down. Colours
    are dropped — nothing here renders them.

    Labels with no description are included with an empty string, so a
    caller can distinguish "defined but undescribed" from "not defined
    here" (a label deleted from the repo after being applied still shows
    up on old issues). Later archives win on a name collision across
    repos; the descriptions are conventional enough across a WG's repos
    that picking one is better than rendering both.
    """
    out: Dict[str, str] = {}
    for data in iter_issue_archives(archives_dir):
        for label in data.get("labels") or []:
            if not isinstance(label, dict):
                continue
            name = label.get("name")
            if not isinstance(name, str) or not name:
                continue
            description = label.get("description")
            out[name] = description.strip() if isinstance(description, str) else ""
    return out
