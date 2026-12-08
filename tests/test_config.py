"""Tests for ietf_llm.config — per-WG scoped argument persistence.

Verifies the contract described in config.py:
- scalars: CLI overrides persisted unless CLI value equals declared default
- lists: CLI extends persisted (set union, sorted, deduped)
- clear(): wipes the per-WG config directory
"""

from __future__ import annotations

import json
from pathlib import Path

from ietf_llm import config


def _config_file(home: Path, wg: str, scope: str) -> Path:
    return home / ".config" / "ietf-llm" / wg / f"{scope}.json"


def test_global_snapshot_rereads_a_same_size_edit_within_one_mtime_tick(
    isolated_home: Path,
) -> None:
    import os
    import time

    from ietf_llm.config import fs

    fs.write_global({"store_url": "s3://a"})
    path = fs._global_config_path()
    now = time.time_ns()
    os.utime(path, ns=(now, now))
    assert fs.load_global_if_changed()["store_url"] == "s3://a"
    with open(path, "r+", encoding="utf-8") as fh:
        text = fh.read().replace("s3://a", "s3://b")
        fh.seek(0)
        fh.write(text)
    os.utime(path, ns=(now, now))
    assert fs.load_global_if_changed()["store_url"] == "s3://b"


def test_save_load_roundtrip(isolated_home: Path) -> None:
    config.save("foo", "gather", {"months": 6, "github": ["a/b"]})
    assert config.load("foo", "gather") == {"months": 6, "github": ["a/b"]}


def test_load_missing_returns_empty(isolated_home: Path) -> None:
    assert config.load("nope", "gather") == {}


def test_load_malformed_returns_empty(isolated_home: Path) -> None:
    path = _config_file(isolated_home, "broken", "gather")
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert config.load("broken", "gather") == {}


def test_merge_scalar_cli_overrides_persisted(isolated_home: Path) -> None:
    config.save("wg", "gather", {"months": 6})
    args = {"months": 12}
    merged = config.merge(args, "wg", "gather", scalars=("months",), lists=())
    assert merged["months"] == 12
    assert args == {"months": 12}  # the caller's values are left as they were
    assert config.load("wg", "gather")["months"] == 12


def test_merge_scalar_uses_persisted_when_at_default(isolated_home: Path) -> None:
    config.save("wg", "gather", {"months": 6})
    args = {"months": 12}  # 12 is the declared default → treat as not supplied
    merged = config.merge(
        args,
        "wg",
        "gather",
        scalars=("months",),
        lists=(),
        defaults={"months": 12},
    )
    assert merged["months"] == 6


def test_merge_scalar_uses_persisted_when_none(isolated_home: Path) -> None:
    config.save("wg", "gather", {"destination": "/old/path"})
    args = {"destination": None}
    merged = config.merge(args, "wg", "gather", scalars=("destination",), lists=())
    assert merged["destination"] == "/old/path"


def test_merge_list_unions_cli_with_persisted(isolated_home: Path) -> None:
    config.save("wg", "gather", {"github": ["a/b", "c/d"]})
    args = {"github": ["e/f", "a/b"]}  # 'a/b' overlaps
    merged = config.merge(args, "wg", "gather", scalars=(), lists=("github",))
    assert merged["github"] == ["a/b", "c/d", "e/f"]  # set-union, sorted
    assert args["github"] == ["e/f", "a/b"]
    assert config.load("wg", "gather")["github"] == ["a/b", "c/d", "e/f"]


def test_merge_list_handles_legacy_string_form(isolated_home: Path) -> None:
    # Older configs sometimes stored a list as a single string.
    config.save("wg", "gather", {"github": "a/b"})
    args = {"github": ["c/d"]}
    merged = config.merge(args, "wg", "gather", scalars=(), lists=("github",))
    assert merged["github"] == ["a/b", "c/d"]


def test_merge_list_empty_returns_none(isolated_home: Path) -> None:
    args = {"github": None}
    merged = config.merge(args, "wg", "gather", scalars=(), lists=("github",))
    assert merged["github"] is None


def test_clear_removes_per_wg_dir(isolated_home: Path) -> None:
    config.save("wg", "gather", {"x": 1})
    config.save("wg", "export", {"y": 2})
    assert _config_file(isolated_home, "wg", "gather").exists()
    assert _config_file(isolated_home, "wg", "export").exists()
    assert config.clear("wg") is True
    assert not _config_file(isolated_home, "wg", "gather").exists()
    assert not _config_file(isolated_home, "wg", "export").exists()


def test_clear_returns_false_when_nothing_to_clear(isolated_home: Path) -> None:
    assert config.clear("never-existed") is False


def test_merge_persists_only_non_default_values(isolated_home: Path) -> None:
    # If the user passes the default, we shouldn't pollute the persisted
    # config with it — that would prevent the default itself from ever
    # changing in a future version.
    args = {"months": 12}
    config.merge(
        args,
        "wg",
        "gather",
        scalars=("months",),
        lists=(),
        defaults={"months": 12},
    )
    saved = json.loads(_config_file(isolated_home, "wg", "gather").read_text())
    assert "months" not in saved
