"""What the cache's files look like: names, manifests and parsers shared by the
gather that writes them and the tools that read them.

A leaf package: nothing here imports `ietf_llm.gather`, so the serve path can
use it without loading fetch code (`tests/test_layers.py`).
"""
