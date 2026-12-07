"""`process_transcripts` copies only regular files that live inside the clone.

dulwich materialises git symlink entries as real symlinks, so the third-party
`cache` branch can plant a transcript-named link at a file on the gather host.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ietf_llm.gather.sources import transcripts

_NAME = "IETF125-TLS-20260316-0330.md"
_SECRET = "AWS_SECRET_ACCESS_KEY=hunter2\n"


@pytest.fixture
def clone(isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An existing clone dir (network sync stubbed), plus a secret outside it."""
    from ietf_llm.paths import get_cache_dir

    repo = Path(get_cache_dir()) / "transcripts-repo"
    (repo / "transcripts").mkdir(parents=True)
    monkeypatch.setattr(transcripts, "_sync_transcripts_repo", lambda *_a, **_k: True)
    return repo


def _run(tmp_path: Path) -> tuple[list[str], Path]:
    dest = tmp_path / "files"
    dest.mkdir()
    return transcripts.process_transcripts("tls", str(dest)), dest


def _written(dest: Path) -> list[Path]:
    return [p for p in dest.rglob("*") if p.is_file()]


def test_regular_transcript_is_copied(clone: Path, tmp_path: Path) -> None:
    (clone / "transcripts" / _NAME).write_text("hello\n", encoding="utf-8")
    out, dest = _run(tmp_path)
    assert len(out) == 1
    assert Path(out[0]).read_text(encoding="utf-8") == "hello\n"


def test_symlinked_transcript_is_skipped(
    clone: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = tmp_path / "server-secret.txt"
    secret.write_text(_SECRET, encoding="utf-8")
    os.symlink(secret, clone / "transcripts" / _NAME)
    out, dest = _run(tmp_path)
    assert out == []
    assert _written(dest) == []
    assert _NAME in capsys.readouterr().err


def test_symlinked_transcripts_dir_is_skipped(clone: Path, tmp_path: Path) -> None:
    # The directory itself is a link to a tree outside the clone, holding a
    # genuinely regular file with a transcript name.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / _NAME).write_text(_SECRET, encoding="utf-8")
    (clone / "transcripts").rmdir()
    os.symlink(outside, clone / "transcripts")
    out, dest = _run(tmp_path)
    assert out == []
    assert _written(dest) == []


def test_in_tree_symlink_to_other_file_is_skipped(clone: Path, tmp_path: Path) -> None:
    # Even a link that stays inside the clone is refused: git history, not the
    # link target, decides what a transcript is.
    (clone / "elsewhere.md").write_text(_SECRET, encoding="utf-8")
    os.symlink(clone / "elsewhere.md", clone / "transcripts" / _NAME)
    out, dest = _run(tmp_path)
    assert out == []
    assert _written(dest) == []


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
def test_open_refuses_link_swapped_in_after_check(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate the link appearing after the islink/isfile checks passed.
    secret = tmp_path / "server-secret.txt"
    secret.write_text(_SECRET, encoding="utf-8")
    os.symlink(secret, clone / "transcripts" / _NAME)
    # Scoped: on Python 3.14 Path.is_file() calls os.path.isfile, which
    # would make _written() count directories as files.
    with monkeypatch.context() as patch:
        patch.setattr(transcripts.os.path, "islink", lambda _p: False)
        patch.setattr(transcripts.os.path, "isfile", lambda _p: True)
        out, dest = _run(tmp_path)
    assert out == []
    assert _written(dest) == []
