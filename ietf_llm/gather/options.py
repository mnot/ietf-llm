"""The typed options one gather runs with.

`GatherOptions` is built from the parsed CLI arguments (`gather.cli`), then
resolved against the corpus's persisted config and the global settings by the
sequencer. It is frozen: each step returns a new value rather than changing the
one it was given, so options shared by every corpus of a `refresh` sweep cannot
carry one corpus's settings into the next.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from ..months import DEFAULT_MONTHS


@dataclass(frozen=True)
class GatherOptions:
    """One corpus's gather settings. Defaults match the CLI parser's; `None`
    on a global setting means "not given", so the global config or the
    environment can supply it."""

    wg: str
    github: Optional[List[str]] = None
    draft: Optional[List[str]] = None
    mailing_list: Optional[List[str]] = None
    new_drafts: bool = False
    author: Optional[str] = None
    add_mentioned_drafts: bool = False
    include_related_drafts: bool = False
    months: int = DEFAULT_MONTHS
    # Retired flags: still accepted, only to warn that they do nothing.
    github_label: Optional[List[str]] = None
    exclude_github_label: Optional[List[str]] = None
    summarize: Optional[bool] = None
    summarize_model: Optional[str] = None
    no_embed: Optional[bool] = None
    embed_model: Optional[str] = None
    rebuild_embeddings: bool = False
    no_pdf: bool = False
    seed: Optional[bool] = None
    refresh_base: bool = False
    rfcs: bool = False
    force: bool = False
    clear_cache: bool = False
    clear_config: bool = False
    quiet: bool = False
    #: Where each global setting was resolved from (`env` / `cli` / `config` /
    #: `default`); None until the global settings have been resolved.
    global_sources: Optional[Dict[str, str]] = None
