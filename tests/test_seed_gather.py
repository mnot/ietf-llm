"""Tests for the seed step wired into the gather sequencer (`_maybe_seed` and its
decision helpers). The decision logic is exercised as pure functions; the
end-to-end seed is driven against a real file-backed store (no network, no full
gather) by calling `_maybe_seed` directly with a parsed args namespace.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ietf_llm import embeddings, freshness
from ietf_llm.embeddings.chunking import CHUNKER_VERSION
from ietf_llm.embeddings.search import build_index
from ietf_llm.embeddings.storage import _SCHEMA_VERSION, _db_path
from ietf_llm.log import Verbosity
from ietf_llm.gather.cli import build_parser
from ietf_llm.gather.sequencer import (
    _maybe_seed,
    _seed_covers_config,
    _seed_decision,
)
from ietf_llm.paths import get_cache_dir, get_index_dir, get_wg_file_cache_dir
from ietf_llm.seed import format as fmt
from ietf_llm.seed import publish


class _StubModel:
    def embed(self, _text):
        return [1.0] + [0.0] * 7

    def embed_multi(self, texts):
        return [list(self.embed(t)) for t in texts]


def _entry(gathered, window=12):
    return fmt.IndexEntry("httpbis", "group", "HTTP WG", window, gathered,
                          "v", "httpbis/manifest.json", 1)


def _args(**over):
    base = dict(months=12, refresh_base=False, new_drafts=False, author=None,
                add_mentioned_drafts=False, draft=[], mailing_list=[])
    base.update(over)
    return SimpleNamespace(**base)


# --- pure decision logic ---------------------------------------------------- #


def test_decision_cold_when_no_prior():
    assert _seed_decision(_args(), _entry("2026-07-01T00:00:00+00:00"), None) == "cold"


def test_decision_refresh_flag():
    prior = datetime(2026, 6, 1, tzinfo=timezone.utc)
    assert _seed_decision(_args(refresh_base=True),
                          _entry("2026-01-01T00:00:00+00:00"), prior) == "refresh"


def test_decision_stale_when_well_behind():
    prior = datetime(2026, 1, 1, tzinfo=timezone.utc)  # ~6 months behind
    assert _seed_decision(_args(), _entry("2026-07-01T00:00:00+00:00"), prior) == "stale"


def test_decision_none_when_barely_stale():
    # Snapshot is newer, but only ~16 days: gathering incrementally re-embeds the
    # same delta a re-seed would, so no re-download (issue #187).
    prior = datetime(2026, 6, 15, tzinfo=timezone.utc)
    assert _seed_decision(_args(), _entry("2026-07-01T00:00:00+00:00"), prior) is None


def test_stale_jump_margin_env_override(monkeypatch):
    prior = datetime(2026, 6, 15, tzinfo=timezone.utc)
    entry = _entry("2026-07-01T00:00:00+00:00")  # ~16 days newer
    monkeypatch.setenv("IETF_LLM_SEED_STALE_DAYS", "7")  # lower the bar
    assert _seed_decision(_args(), entry, prior) == "stale"
    monkeypatch.setenv("IETF_LLM_SEED_STALE_DAYS", "365")  # raise it
    assert _seed_decision(_args(), entry, prior) is None


def test_decision_none_when_local_fresher():
    prior = datetime(2026, 7, 5, tzinfo=timezone.utc)
    assert _seed_decision(_args(), _entry("2026-07-01T00:00:00+00:00"), prior) is None


def test_covers_config_window_must_not_narrow():
    assert not _seed_covers_config(_args(months=24), _entry("g", window=12))
    assert _seed_covers_config(_args(months=12), _entry("g", window=12))
    assert not _seed_covers_config(_args(months=0), _entry("g", window=12))


def test_covers_config_custom_sources_block_stalejump():
    assert not _seed_covers_config(_args(draft=["draft-x"]), _entry("g"))
    assert not _seed_covers_config(_args(mailing_list=["extra"]), _entry("g"))
    assert not _seed_covers_config(_args(new_drafts=True), _entry("g"))
    assert not _seed_covers_config(_args(author="Jane"), _entry("g"))
    assert not _seed_covers_config(_args(add_mentioned_drafts=True), _entry("g"))


def test_covers_config_unknown_window():
    # An entry with no recorded window can't be proven a full stand-in.
    assert not _seed_covers_config(_args(months=12), _entry("g", window=None))


def test_decision_none_when_gathered_unparseable():
    prior = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert _seed_decision(_args(), _entry("not-a-date"), prior) is None


def test_stalejump_refused_when_window_narrows():
    prior = datetime(2026, 1, 1, tzinfo=timezone.utc)
    # Snapshot newer but only a 6-month window vs the configured 12.
    assert _seed_decision(_args(months=12),
                          _entry("2026-07-01T00:00:00+00:00", window=6), prior) is None


# --- end-to-end _maybe_seed against a real file store ----------------------- #


_REMOTE = "openai-embed/text-embedding-3-small"
_INDEX_MEMBERS = ("embeddings.db", "embeddings.db-wal", "embeddings.db-shm",
                  "topics.json")


def _gathered(name, *, model="sentence-transformers/BAAI/bge-small-en-v1.5",
              schema=None, chunker=None):
    files = os.path.join(get_cache_dir(), name, "files")
    os.makedirs(os.path.join(files, "drafts"), exist_ok=True)
    with open(os.path.join(files, "charter.txt"), "w") as fh:
        fh.write(f"charter {name}")
    with open(os.path.join(files, "drafts", "draft-x.txt"), "w") as fh:
        fh.write("some body text\n")
    # An incremental-gather manifest rides in the bundle beside the text.
    with open(os.path.join(get_cache_dir(), name, "documents.json"), "w") as fh:
        fh.write("{}")
    db = os.path.join(get_index_dir(), name, "embeddings.db")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.executemany("INSERT INTO meta VALUES (?, ?)", [
        ("model", model),
        ("schema_version", str(_SCHEMA_VERSION if schema is None else schema)),
        ("chunker_version", CHUNKER_VERSION if chunker is None else chunker),
        ("embed_dim", "384")])
    conn.commit()
    conn.close()
    # The index's other members: model-specific centroids and SQLite sidecars.
    for member in _INDEX_MEMBERS[1:]:
        with open(os.path.join(os.path.dirname(db), member), "wb") as fh:
            fh.write(b"")
    freshness.record_gather(name)


def _store(tmp_path, name="httpbis", **kw):
    """A published store, and the *base* a client is pointed at.

    Publishing goes into the generation subdirectory, exactly as the operator
    script does, so the tests exercise the same base-plus-generation
    resolution a real client performs rather than a flattened stand-in.
    """
    base = str(tmp_path / "store")
    _gathered(name, **kw)
    publish.publish_store(
        publish.generation_dir(base), add=[name], no_gather=True,
        gather=lambda n, m: None,
    )
    return base


def _seed_args(wg, **over):
    args = build_parser().parse_args([wg])
    for key, val in over.items():
        setattr(args, key, val)
    return args


def test_maybe_seed_cold_installs(isolated_home, tmp_path, monkeypatch):
    store = _store(tmp_path)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))  # cold consumer
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert os.path.isfile(
        os.path.join(get_cache_dir(), "httpbis", "files", "charter.txt"))


def test_maybe_seed_emits_note(isolated_home, tmp_path, monkeypatch):
    store = _store(tmp_path)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    notes = []
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET,
                note_fn=notes.append)
    assert any("seeded from" in n for n in notes)


def test_maybe_seed_not_covered_noop(isolated_home, tmp_path, monkeypatch):
    store = _store(tmp_path, name="tls")
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert not os.path.exists(os.path.join(get_cache_dir(), "httpbis"))


def test_maybe_seed_respects_persisted_disable(isolated_home, tmp_path, monkeypatch):
    from ietf_llm.config import service
    store = _store(tmp_path)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    service.set_seeding_enabled(False)  # a prior --no-seed persisted this
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert not os.path.exists(os.path.join(get_cache_dir(), "httpbis"))


def test_seed_toggle_applies_to_the_run_unless_saved(isolated_home, capsys):
    from ietf_llm.config import service
    from ietf_llm.gather.cli import parse_gather_argv
    from ietf_llm.gather.sequencer import resolve_global_settings

    def resolve(*flags, save=False):
        return resolve_global_settings(parse_gather_argv(["httpbis", *flags]), save=save)

    assert service.seeding_enabled() is True  # opt-out default
    args = resolve("--no-seed")
    assert service.seeding_enabled(args.seed) is False  # off for this run
    assert service.seeding_enabled() is True  # but not saved
    assert "`ietf-llm config set seed_enabled false`" in capsys.readouterr().err
    resolve("--no-seed", save=True)  # --init saves it
    assert service.seeding_enabled() is False
    resolve("--no-seed")  # matches the saved value: no note
    assert "config set" not in capsys.readouterr().err
    args = resolve("--seed")
    assert service.seeding_enabled(args.seed) is True
    assert service.seeding_enabled() is False


def test_env_beats_a_seed_flag(isolated_home, monkeypatch, capsys):
    from ietf_llm.config import service
    from ietf_llm.gather.cli import parse_gather_argv
    from ietf_llm.gather.sequencer import resolve_global_settings

    monkeypatch.setenv("IETF_LLM_SEED_ENABLED", "off")
    args = resolve_global_settings(parse_gather_argv(["httpbis", "--seed"]))
    assert service.seeding_enabled(args.seed) is False
    assert "Ignoring --seed" in capsys.readouterr().err


def test_maybe_seed_disabled_when_off(isolated_home, tmp_path, monkeypatch):
    store = _store(tmp_path)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    monkeypatch.setenv("IETF_LLM_SEED_URL", "off")  # explicit opt-out
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert not os.path.exists(os.path.join(get_cache_dir(), "httpbis"))


def test_maybe_seed_model_mismatch_installs_files_only(
        isolated_home, tmp_path, monkeypatch):
    # The snapshot's index is in another model's space, but its text and
    # manifests are model-independent: take those, leave the index to the gather.
    store = _store(tmp_path, model=_REMOTE)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    notes = []
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET,
                note_fn=notes.append)
    corpus = os.path.join(get_cache_dir(), "httpbis")
    assert os.path.isfile(os.path.join(corpus, "files", "charter.txt"))
    assert os.path.isfile(os.path.join(corpus, "documents.json"))
    assert freshness.local_last_gathered("httpbis") is not None
    for member in _INDEX_MEMBERS:
        assert not os.path.exists(os.path.join(corpus, member)), member
    assert freshness.local_seed_source("httpbis")["index_seeded"] is False
    assert any("without its index" in n and "build the index" in n for n in notes)


def test_files_only_seed_leaves_a_gather_that_builds_the_index(
        isolated_home, tmp_path, monkeypatch):
    # The follow-on gather's embed stage indexes the seeded text with the
    # client's own model.
    store = _store(tmp_path, model=_REMOTE)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert not os.path.exists(_db_path("httpbis"))
    embeddings._MODEL_CACHE["stub"] = _StubModel()
    build_index("httpbis", get_wg_file_cache_dir("httpbis"), model_name="stub",
                verbose=Verbosity.QUIET)
    conn = sqlite3.connect(_db_path("httpbis"))
    try:
        files = {r[0] for r in conn.execute("SELECT DISTINCT file FROM chunks")}
        model = conn.execute("SELECT value FROM meta WHERE key='model'").fetchone()
    finally:
        conn.close()
    assert any(f.endswith("draft-x.txt") for f in files)
    assert model[0] == "stub"


def test_files_only_seed_on_a_chunker_difference_too(
        isolated_home, tmp_path, monkeypatch):
    store = _store(tmp_path, chunker="999")
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    corpus = os.path.join(get_cache_dir(), "httpbis")
    assert os.path.isfile(os.path.join(corpus, "files", "charter.txt"))
    assert not os.path.exists(os.path.join(corpus, "embeddings.db"))


def test_files_only_seed_split_index_dir(isolated_home, tmp_path, monkeypatch):
    store = _store(tmp_path, model=_REMOTE)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    shutil.rmtree(os.path.join(get_index_dir(), "httpbis"), ignore_errors=True)
    index_root = tmp_path / "index"
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(index_root))
    (index_root / "httpbis").mkdir(parents=True)
    (index_root / "httpbis" / "keep.txt").write_text("keep")
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    corpus = os.path.join(get_cache_dir(), "httpbis")
    assert os.path.isfile(os.path.join(corpus, "files", "charter.txt"))
    # No index member lands in either place; what was in the index dir stays.
    assert os.listdir(index_root / "httpbis") == ["keep.txt"]
    assert not any(os.path.exists(os.path.join(corpus, m)) for m in _INDEX_MEMBERS)


def test_files_only_seed_failed_swap_changes_nothing(
        isolated_home, tmp_path, monkeypatch, capsys):
    # Torn-install guarantee: the swap failing leaves the cache as it was (a
    # pre-existing partial tree and a split index dir) and records no provenance.
    store = _store(tmp_path, model=_REMOTE)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    shutil.rmtree(os.path.join(get_index_dir(), "httpbis"), ignore_errors=True)
    index_root = tmp_path / "index"
    monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(index_root))
    corpus = os.path.join(get_cache_dir(), "httpbis")
    os.makedirs(corpus)
    open(os.path.join(corpus, "GOOD"), "w").close()
    (index_root / "httpbis").mkdir(parents=True)
    (index_root / "httpbis" / "keep.txt").write_text("OLD")
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    from ietf_llm.seed import fetch
    real_rename = os.rename

    def flaky(src, dst):
        # Only the staged tree's swap-in fails; restore renames still work.
        if dst == corpus and os.path.basename(src) == "tree":
            raise OSError("boom")
        return real_rename(src, dst)

    monkeypatch.setattr(fetch.os, "rename", flaky)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.STATUS)
    assert "cannot install" in capsys.readouterr().err  # it failed at the swap
    assert os.listdir(corpus) == ["GOOD"]
    assert (index_root / "httpbis" / "keep.txt").read_text() == "OLD"
    assert freshness.local_seed_source("httpbis") is None


def test_files_only_seed_not_used_over_a_local_copy(
        isolated_home, tmp_path, monkeypatch):
    # A re-seed replaces the corpus tree wholesale, which would throw away the
    # index this host built; with no index in the snapshot there is nothing to
    # gain, even for a corpus long out of date.
    store = _store(tmp_path, model=_REMOTE)
    corpus = os.path.join(get_cache_dir(), "httpbis")
    marker = os.path.join(corpus, "files", "LOCAL")
    open(marker, "w").close()
    with open(os.path.join(corpus, "last-gathered"), "w") as fh:
        fh.write("2020-01-01T00:00:00Z")  # older than the snapshot
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    for refresh in (False, True):
        _maybe_seed(_seed_args("httpbis", refresh_base=refresh),
                    on_cloud=False, verbosity=Verbosity.QUIET)
        assert os.path.exists(marker)
        assert os.path.isfile(os.path.join(corpus, "embeddings.db"))


def test_no_files_only_seed_across_a_schema_change(
        isolated_home, tmp_path, monkeypatch):
    # Schema is the one field that rules the whole bundle out.
    store = _store(tmp_path, schema=_SCHEMA_VERSION + 1)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert not os.path.exists(os.path.join(get_cache_dir(), "httpbis"))


def test_files_only_seed_honours_no_seed(isolated_home, tmp_path, monkeypatch):
    from ietf_llm.config import service
    store = _store(tmp_path, model=_REMOTE)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    service.set_seeding_enabled(False)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert not os.path.exists(os.path.join(get_cache_dir(), "httpbis"))


def test_decision_files_only_is_cold_only():
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    entry = _entry("2026-07-01T00:00:00+00:00")
    assert _seed_decision(_args(), entry, None, with_index=False) == "cold"
    assert _seed_decision(_args(), entry, old, with_index=False) is None
    assert _seed_decision(_args(refresh_base=True), entry, old,
                          with_index=False) is None
    assert _seed_decision(_args(), entry, old) == "stale"


def test_maybe_seed_soft_fails_on_bad_bundle(isolated_home, tmp_path, monkeypatch):
    # The feature's whole contract: a failed install must not break the gather —
    # it swallows the error, logs, and leaves no partial corpus behind.
    store = _store(tmp_path)
    shutil.rmtree(os.path.join(get_cache_dir(), "httpbis"))
    # `_store` returns the base a client is pointed at; the bundles live under
    # the generation segment.
    published = os.path.join(publish.generation_dir(store), "httpbis")
    bundle = next(
        os.path.join(published, f)
        for f in os.listdir(published)
        if f.endswith(".tar.gz")
    )
    with open(bundle, "ab") as fh:
        fh.write(b"corrupt")  # breaks the sha256 verify during install
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    # Must not raise, and must not leave a corpus dir.
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert not os.path.exists(os.path.join(get_cache_dir(), "httpbis"))


def _leftover_gather(corpus, where):
    """A first gather that a rate limit stopped: some text and the vectors
    embedded so far (`where` names a file `INDEX_FILE_NAMES` knows), with no
    `last-gathered`."""
    os.makedirs(os.path.join(corpus, "files"), exist_ok=True)
    open(os.path.join(corpus, "files", "partial.txt"), "w").write("x")
    open(where, "w").write("PARTIAL")
    assert freshness.local_last_gathered("httpbis") is None


@pytest.mark.parametrize("member", ["embeddings.db", "topics.json"])
@pytest.mark.parametrize("split", [False, True])
def test_files_only_seed_not_used_over_a_partial_index(
        isolated_home, tmp_path, monkeypatch, split, member):
    # "No local copy" must look at the index, not only `last-gathered`: a first
    # gather stopped at the embed stage keeps what it embedded and records
    # nothing, and the seed's tree swap would delete it.
    store = _store(tmp_path, model=_REMOTE)
    corpus = os.path.join(get_cache_dir(), "httpbis")
    shutil.rmtree(corpus)
    shutil.rmtree(os.path.join(get_index_dir(), "httpbis"), ignore_errors=True)
    index_dir = corpus
    if split:
        index_dir = str(tmp_path / "index" / "httpbis")
        os.makedirs(index_dir)
        monkeypatch.setenv("IETF_LLM_INDEX_DIR", str(tmp_path / "index"))
    os.makedirs(corpus, exist_ok=True)
    _leftover_gather(corpus, os.path.join(index_dir, member))
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    _maybe_seed(_seed_args("httpbis"), on_cloud=False, verbosity=Verbosity.QUIET)
    assert open(os.path.join(index_dir, member)).read() == "PARTIAL"
    assert os.path.isfile(os.path.join(corpus, "files", "partial.txt"))
    assert not os.path.exists(os.path.join(corpus, "files", "charter.txt"))
    assert freshness.local_seed_source("httpbis") is None


def test_files_only_seed_not_used_over_a_cloud_workspace_with_a_partial_index(
        isolated_home, tmp_path, monkeypatch):
    # Same guard, on the cloud path (no published version, leftover workspace).
    from ietf_llm.gather import sequencer
    store = _store(tmp_path, model=_REMOTE)
    corpus = os.path.join(get_cache_dir(), "httpbis")
    shutil.rmtree(corpus)
    os.makedirs(corpus)
    _leftover_gather(corpus, os.path.join(corpus, "embeddings.db"))
    monkeypatch.setattr(sequencer, "_has_published_version", lambda wg: False)
    monkeypatch.setenv("IETF_LLM_SEED_URL", store)
    _maybe_seed(_seed_args("httpbis"), on_cloud=True, verbosity=Verbosity.QUIET)
    assert open(os.path.join(corpus, "embeddings.db")).read() == "PARTIAL"


# --- a seeded corpus must not finish without an index ----------------------- #


def test_build_index_without_a_model_returns_quietly(isolated_home, monkeypatch):
    # The failure mode `_require_seeded_index` guards: an unconfigured remote
    # endpoint is logged, not raised, so the embed stage "succeeds" with no index.
    monkeypatch.delenv("IETF_LLM_EMBED_BASE_URL", raising=False)
    cache = get_wg_file_cache_dir("httpbis")
    assert build_index("httpbis", cache, model_name=_REMOTE,
                       verbose=Verbosity.QUIET) is False
    assert not os.path.exists(_db_path("httpbis"))


def test_require_seeded_index(isolated_home):
    from ietf_llm.gather.sequencer import _require_seeded_index
    # Not seeded, or seeded with its index: nothing to enforce.
    _require_seeded_index("httpbis")
    freshness.record_seed_source("httpbis", url="u", version="v",
                                 gathered="2026-07-01T00:00:00Z")
    _require_seeded_index("httpbis")
    # Seeded without one, and still none: fail.
    freshness.record_seed_source("httpbis", url="u", version="v",
                                 gathered="2026-07-01T00:00:00Z", index_seeded=False)
    with pytest.raises(RuntimeError, match="without its index"):
        _require_seeded_index("httpbis")
    # Once an index exists the same provenance passes.
    embeddings._MODEL_CACHE["stub"] = _StubModel()
    os.makedirs(os.path.join(get_cache_dir(), "httpbis", "files", "drafts"))
    open(os.path.join(get_cache_dir(), "httpbis", "files", "drafts", "d.txt"),
         "w").write("body\n")
    build_index("httpbis", get_wg_file_cache_dir("httpbis"), model_name="stub",
                verbose=Verbosity.QUIET)
    _require_seeded_index("httpbis")
