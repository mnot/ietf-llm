"""Participant identities for a corpus.

`registry` holds the model (`Person`, `Registry`) and imports none of the
gather fetchers, so readers and renderers can load it cheaply; `build`
assembles a registry from the gathered cache.
"""

from .registry import Person, Registry

__all__ = ["Person", "Registry"]
