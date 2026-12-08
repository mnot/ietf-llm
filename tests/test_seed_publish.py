"""Tests for the seed-store publisher (`ietf_llm.seed.publish`).

Uses the isolated_home sandbox so the local cache is a tmp dir. Gathering is
stubbed (a no-op or a recorder) — these exercise membership persistence,
bundling, up-to-date skipping, force, prune, the one-model-per-store guardrail,
and dry-run, not a real gather. Covers:
- --add / --remove persist members.json; a bare run publishes members
- a published corpus yields index.json + manifest + bundle, and re-publishing is
  skipped as up-to-date (--force overrides)
- a second corpus on a different embedding model is refused
- --prune drops non-members; --dry-run writes nothing
- an unknown positional corpus raises PublishError
- the default gather step is invoked with (corpus, window)
- a failed or interrupted build leaves the live bundle and manifest consistent;
  the previous bundle is retained across a manifest swap, including a
  same-version republish (which gets a distinct bundle name); temps left by a
  killed build are reaped
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading

import pytest

from ietf_llm import freshness
from ietf_llm.embeddings.storage import _SCHEMA_VERSION
from ietf_llm.paths import get_cache_dir, get_index_dir
from ietf_llm.seed import format as fmt
from ietf_llm.seed import publish


def _gathered(name, *, model="sentence-transformers/BAAI/bge-small-en-v1.5",
              schema=_SCHEMA_VERSION):
    """Materialise a minimal gathered corpus in the isolated cache."""
    corpus_dir = os.path.join(get_cache_dir(), name)
    files = os.path.join(corpus_dir, "files")
    os.makedirs(files, exist_ok=True)
    with open(os.path.join(files, "charter.txt"), "w") as fh:
        fh.write(f"charter for {name}")
    db = os.path.join(get_index_dir(), name, "embeddings.db")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.executemany("INSERT INTO meta VALUES (?, ?)", [
        ("model", model), ("schema_version", str(schema)),
        ("chunker_version", "2"), ("embed_dim", "384")])
    conn.commit()
    conn.close()
    freshness.record_gather(name)


def _no_gather(name, months):
    pass


def test_add_persists_members(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    publish.publish_store(store, add=["httpbis"], months=6, gather=_no_gather,
                          no_gather=True)
    members = publish.load_members(store)
    assert members["httpbis"].window_months == 6


def test_publish_creates_index_manifest_bundle(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    publish.publish_store(store, add=["httpbis"], no_gather=True, gather=_no_gather)
    assert os.path.isfile(os.path.join(store, "index.json"))
    assert os.path.isfile(os.path.join(store, "httpbis", "manifest.json"))
    idx = fmt.Index.from_json(open(os.path.join(store, "index.json")).read())
    entry = idx.entry("httpbis")
    assert entry is not None
    assert os.path.isfile(os.path.join(store, entry.name, os.path.basename(
        fmt.manifest_from_json(open(os.path.join(store, entry.manifest)).read()).bundle)))
    assert idx.compat.embedding_model.endswith("bge-small-en-v1.5")


def test_write_member_reads_gathered_via_local_last_gathered(
    isolated_home, tmp_path, monkeypatch
):
    """`_write_member` derives its manifest's `gathered` field from
    `freshness.local_last_gathered`, not the seam-routed `last_gathered`
    (issue #223) -- this script only ever bundles from the local cache
    (`_corpus_paths` composes straight from `get_cache_dir()`), regardless
    of what backend the ambient `IETF_LLM_STORE_BACKEND` selects. See
    `test_local_last_gathered_ignores_the_store_seam` in test_freshness.py
    for that reader in isolation; this checks the call site actually uses
    it."""
    _gathered("httpbis")
    real = freshness.local_last_gathered("httpbis")
    assert real is not None

    called = {}

    def _fake_local_last_gathered(corpus):
        called["corpus"] = corpus
        return real

    monkeypatch.setattr(freshness, "local_last_gathered", _fake_local_last_gathered)
    store = str(tmp_path / "store")
    report = publish.publish_store(store, add=["httpbis"], no_gather=True, gather=_no_gather)
    assert report.published and report.published[0][0] == "httpbis"
    assert called["corpus"] == "httpbis"


def test_uptodate_skip_then_force(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    publish.publish_store(store, add=["httpbis"], no_gather=True, gather=_no_gather)
    # Second run without a re-gather: same last-gathered -> same version -> skip.
    r2 = publish.publish_store(store, no_gather=True, gather=_no_gather)
    assert r2.uptodate == ["httpbis"]
    assert not r2.published
    # --force re-bundles it.
    r3 = publish.publish_store(store, force=True, no_gather=True, gather=_no_gather)
    assert [n for n, _, _ in r3.published] == ["httpbis"]


def test_model_mismatch_refused(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("aaa")  # default model — sorts first, sets the store tuple
    _gathered("zzz", model="openai-embed/text-embedding-3-small")
    report = publish.publish_store(
        store, add=["aaa", "zzz"], no_gather=True, gather=_no_gather)
    assert [n for n, _, _ in report.published] == ["aaa"]
    assert any(n == "zzz" for n, _ in report.skipped)
    idx = fmt.Index.from_json(open(os.path.join(store, "index.json")).read())
    assert idx.entry("zzz") is None


def test_schema_mismatch_names_field(isolated_home, tmp_path):
    # A corpus at a different *index schema* (same model) is refused, and the
    # skip names schema_version. Regression: the old message printed only the
    # model, so a schema bump read as "X but this store is X" — nonsensical.
    store = str(tmp_path / "store")
    _gathered("aaa")  # sets the store tuple at the current schema
    _gathered("zzz", schema=_SCHEMA_VERSION + 1)
    report = publish.publish_store(
        store, add=["aaa", "zzz"], no_gather=True, gather=_no_gather)
    assert [n for n, _, _ in report.published] == ["aaa"]
    reason = dict(report.skipped)["zzz"]
    assert "schema_version" in reason and str(_SCHEMA_VERSION) in reason
    assert "bge-small-en-v1.5" not in reason  # model agrees; not the culprit


def test_prune_drops_non_members(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    _gathered("tls")
    publish.publish_store(store, add=["httpbis", "tls"], no_gather=True,
                          gather=_no_gather)
    report = publish.publish_store(
        store, remove=["tls"], prune=True, no_gather=True, gather=_no_gather)
    assert report.pruned == ["tls"]
    assert not os.path.exists(os.path.join(store, "tls"))
    idx = fmt.Index.from_json(open(os.path.join(store, "index.json")).read())
    assert idx.entry("tls") is None and idx.entry("httpbis") is not None


def test_dry_run_writes_nothing(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    report = publish.publish_store(
        store, add=["httpbis"], dry_run=True, no_gather=True, gather=_no_gather)
    assert not os.path.exists(os.path.join(store, "index.json"))
    assert not os.path.exists(os.path.join(store, publish.MEMBERS_NAME))
    assert [n for n, _, _ in report.published] == ["httpbis"]


def test_unknown_positional_raises(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    with pytest.raises(publish.PublishError):
        publish.publish_store(store, process=["nope"], gather=_no_gather)


def test_default_gather_invoked(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    calls = []
    publish.publish_store(
        store, add=["httpbis"], months=9,
        gather=lambda name, months: calls.append((name, months)))
    assert calls == [("httpbis", 9)]


def test_gather_failure_skips(isolated_home, tmp_path):
    store = str(tmp_path / "store")

    def _boom(name, months):
        raise publish.PublishError("gather blew up")

    report = publish.publish_store(store, add=["httpbis"], gather=_boom)
    assert any(n == "httpbis" for n, _ in report.skipped)
    assert not report.published


def _write(store, version):
    spec = publish.MemberSpec(window_months=6, source=publish.SOURCE_GATHER)
    compat = fmt.CompatTuple(
        _SCHEMA_VERSION, "sentence-transformers/BAAI/bge-small-en-v1.5", "2", 384)
    return publish._write_member(store, "httpbis", spec, compat, version)


def _bundles(store):
    return sorted(f for f in os.listdir(os.path.join(store, "httpbis")) if f.endswith(".tar.gz"))


def _manifest_bundle(store):
    with open(os.path.join(store, "httpbis", "manifest.json")) as fh:
        return os.path.basename(fmt.manifest_from_json(fh.read()).bundle)


def test_failed_build_leaves_published_bundle_and_manifest(isolated_home, tmp_path, monkeypatch):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    _write(store, "v1")

    def _boom(members, dest):
        raise OSError("disk full")

    monkeypatch.setattr(fmt, "build_bundle", _boom)
    with pytest.raises(OSError):
        _write(store, "v2")
    assert _bundles(store) == ["httpbis-v1.tar.gz"]
    assert _manifest_bundle(store) == "httpbis-v1.tar.gz"


def test_old_bundle_survives_manifest_swap_then_goes_a_publish_later(
    isolated_home, tmp_path, monkeypatch
):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    _write(store, "v1")

    seen = {}
    real_replace = os.replace

    def _spy(src, dst):
        real_replace(src, dst)
        if dst.endswith("manifest.json"):
            seen["bundles"] = _bundles(store)

    monkeypatch.setattr(os, "replace", _spy)
    _write(store, "v2")
    assert seen["bundles"] == ["httpbis-v1.tar.gz", "httpbis-v2.tar.gz"]
    assert _bundles(store) == ["httpbis-v1.tar.gz", "httpbis-v2.tar.gz"]
    _write(store, "v3")
    assert _bundles(store) == ["httpbis-v2.tar.gz", "httpbis-v3.tar.gz"]
    assert _manifest_bundle(store) == "httpbis-v3.tar.gz"


def _manifest(store):
    with open(os.path.join(store, "httpbis", "manifest.json")) as fh:
        return fmt.manifest_from_json(fh.read())


def test_same_version_republish_keeps_live_bundle_and_previous(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    _write(store, "v1")
    _write(store, "v2")
    live = os.path.join(store, "httpbis", "httpbis-v2.tar.gz")
    with open(live, "rb") as fh:
        live_bytes = fh.read()
    _write(store, "v2")  # --force, or a rerun after a crash
    # The live bundle is untouched, the earlier one is retained, and the
    # manifest names the new bundle with a matching sha256.
    with open(live, "rb") as fh:
        assert fh.read() == live_bytes
    assert _bundles(store) == ["httpbis-v2-1.tar.gz", "httpbis-v2.tar.gz"]
    manifest = _manifest(store)
    assert os.path.basename(manifest.bundle) == "httpbis-v2-1.tar.gz"
    fmt.verify_sha256(os.path.join(store, manifest.bundle), manifest.bundle_sha256)
    _write(store, "v2")
    assert _bundles(store) == ["httpbis-v2-1.tar.gz", "httpbis-v2-2.tar.gz"]
    # Names are never reused, so a bundle name never carries different bytes.
    published = ["httpbis-v1.tar.gz", "httpbis-v2.tar.gz", "httpbis-v2-1.tar.gz",
                 "httpbis-v2-2.tar.gz"]
    for _ in range(3):
        _write(store, "v2")
        published.append(_manifest_bundle(store))
    assert len(set(published)) == len(published)
    assert published[-1] == "httpbis-v2-5.tar.gz"


def test_crash_before_manifest_swap_leaves_store_consistent(
    isolated_home, tmp_path, monkeypatch
):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    _write(store, "v1")
    before = _manifest(store)

    def _crash(manifest):
        raise RuntimeError("killed")

    with monkeypatch.context() as patch:
        patch.setattr(fmt, "manifest_to_json", _crash)
        with pytest.raises(RuntimeError):
            _write(store, "v1")  # the bundle is built, then the process dies
    # The manifest still verifies against the bundle it names.
    assert _manifest(store) == before
    fmt.verify_sha256(os.path.join(store, before.bundle), before.bundle_sha256)
    # The next publish clears the orphan and keeps the live bundle.
    _write(store, "v2")
    assert _bundles(store) == ["httpbis-v1.tar.gz", "httpbis-v2.tar.gz"]


def test_stale_build_temps_are_reaped(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    _write(store, "v1")
    stale = os.path.join(store, "httpbis", "httpbis-v0.tar.gz.tmp.12345")
    with open(stale, "wb") as fh:
        fh.write(b"partial")
    _write(store, "v2")
    assert not os.path.exists(stale)


def test_concurrent_publishers_are_serialised(isolated_home, tmp_path, monkeypatch):
    """Publisher B runs a full publish while A sits between building its bundle
    and swapping its manifest. Unserialised, B drops A's bundle and A then
    publishes a manifest naming it."""
    store = str(tmp_path / "store")
    _gathered("httpbis")
    publish.publish_store(store, add=["httpbis"], no_gather=True, gather=_no_gather)
    real_build = fmt.build_bundle
    a_built, release_a = threading.Event(), threading.Event()
    calls = []

    def _build(members, dest):
        out = real_build(members, dest)
        calls.append(dest)
        if len(calls) == 1:
            a_built.set()
            release_a.wait(10)
        return out

    monkeypatch.setattr(fmt, "build_bundle", _build)

    def _run():
        publish.publish_store(store, force=True, no_gather=True, gather=_no_gather)

    a = threading.Thread(target=_run)
    a.start()
    assert a_built.wait(10)
    b = threading.Thread(target=_run)
    b.start()
    b.join(0.5)
    assert b.is_alive()  # blocked on the lock
    release_a.set()
    a.join(10)
    b.join(10)
    manifest = _manifest(store)
    fmt.verify_sha256(os.path.join(store, manifest.bundle), manifest.bundle_sha256)


def _attendance_gathered():
    """The `_attendance` singleton as its refresh leaves it: JSON, no index."""
    files = os.path.join(get_cache_dir(), "_attendance", "files")
    os.makedirs(files, exist_ok=True)
    for name in ("plenary.json", "registration.json"):
        with open(os.path.join(files, name), "w") as fh:
            fh.write('{"version": 1}\n')
    freshness.record_gather("_attendance")


def test_an_index_less_member_takes_the_store_tuple(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _gathered("httpbis")
    _attendance_gathered()
    # `_attendance` sorts first; it must still publish after `httpbis` sets the tuple.
    report = publish.publish_store(
        store, add=["_attendance", "httpbis"], no_gather=True, gather=_no_gather
    )
    assert {name for name, _v, _b in report.published} == {"_attendance", "httpbis"}
    index = fmt.Index.from_json(open(os.path.join(store, "index.json")).read())
    entry = index.entry("_attendance")
    assert entry is not None
    manifest = fmt.manifest_from_json(
        open(os.path.join(store, fmt.manifest_relpath("_attendance"))).read()
    )
    assert manifest.compat == index.compat
    again = publish.publish_store(store, no_gather=True, gather=_no_gather)
    assert "_attendance" in again.uptodate


def test_an_index_less_member_alone_is_skipped_not_published(isolated_home, tmp_path):
    store = str(tmp_path / "store")
    _attendance_gathered()
    report = publish.publish_store(
        store, add=["_attendance"], no_gather=True, gather=_no_gather
    )
    assert report.published == []
    assert report.skipped and report.skipped[0][0] == "_attendance"
