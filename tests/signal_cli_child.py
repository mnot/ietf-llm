"""Entry point for `tests/test_cli_signals.py`, run as `python -I signal_cli_child.py`.

It runs the real `ietf-llm <corpus>` entry point (`ietf_llm.cli.main.main`, the
real `gather_and_publish` lifecycle and `held_gather`) against a cloud store
whose control plane lives in files, so the test process can see the lease the
child holds and whether it was released. Only the pipeline is replaced: the
gather writes `$SIG_DIR/ready` and then sleeps until a signal arrives.

`SIG_MODE=rfcs` runs `ietf-llm --init` instead, with the RFC full-text install
replaced by a block holding the real `singleton_sync.leased("rfcs", ...)` lease.

`SIG_STUCK_RELEASE=<seconds>` makes the lease release take that long (after
writing `$SIG_DIR/releasing`), standing in for an object store that is slow or
has stopped answering, so a test can send a second signal while cleanup is
running.

With `IETF_LLM_STORE_BACKEND=local` the real local store is used (no leases).
"""

import faulthandler
import json
import os
import signal
import sys
import time
from typing import Dict, List, Optional

from ietf_llm.cli import main as cli_main
from ietf_llm.gather import sequencer
from ietf_llm.gather.lifecycle import GatherOutcome
from ietf_llm.gather.sources import singleton_sync
from ietf_llm.store import corpus as corpus_store
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import ABSENT, ANY, KvStore, Record

DIR = os.environ.get("SIG_DIR", "")


class FileKv(KvStore):
    """A `KvStore` persisted as one file per key, so another process can read it.
    Not safe against concurrent writers: only one process writes at a time here."""

    def __init__(self, root: str) -> None:
        self._root = root
        os.makedirs(root, exist_ok=True)

    def _path(self, key: str) -> str:
        return os.path.join(self._root, key.replace("/", "__"))

    def get(self, key: str) -> Optional[Record]:
        try:
            with open(self._path(key), "rb") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return None
        return data["value"].encode("latin-1"), data["token"]

    def put(self, key: str, value: bytes, *, expect: object = ANY) -> Optional[str]:
        current = self.get(key)
        if expect is ABSENT:
            if current is not None:
                return None
        elif expect is not ANY:
            if current is None or current[1] != expect:
                return None
        token = str(time.monotonic_ns())
        with open(self._path(key), "w", encoding="utf-8") as handle:
            json.dump({"value": value.decode("latin-1"), "token": token}, handle)
        return token

    def delete(self, key: str) -> None:
        try:
            os.remove(self._path(key))
        except FileNotFoundError:
            pass

    def list_children(self, prefix: str) -> List[str]:
        names = {
            name.replace("__", "/")[len(prefix) :].split("/", 1)[0]
            for name in os.listdir(self._root)
            if name.replace("__", "/").startswith(prefix)
        }
        return sorted(n for n in names if n)


def build_control(root: str) -> KvControlPlane:
    """The control plane over `root`, for the test process to inspect."""
    return KvControlPlane(FileKv(os.path.join(root, "kv")))


def build_store(root: str) -> CloudCorpusStore:
    kv = FileKv(os.path.join(root, "kv"))
    return CloudCorpusStore(
        KvControlPlane(kv),
        FileBlobStore(os.path.join(root, "bucket")),
        os.path.join(root, "scratch"),
        kv=kv,
    )


def _block(seconds: float) -> None:
    """Sleep in short slices. A signal that arrives just before a sleep starts
    does not wake it, so one long sleep can leave the handler unrun."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        time.sleep(0.02)


class _Store(CloudCorpusStore):
    def release_lease(self, corpus: str, owner: str) -> None:
        if os.environ.get("SIG_STUCK_RELEASE"):
            with open(os.path.join(DIR, "releasing"), "w", encoding="utf-8"):
                pass
            _block(float(os.environ["SIG_STUCK_RELEASE"]))
        super().release_lease(corpus, owner)


def _gather_one(args: object, _v: object, **_kw: object) -> GatherOutcome:
    with open(os.path.join(DIR, "ready"), "w", encoding="utf-8"):
        pass
    _block(120)
    return GatherOutcome.GATHERED


def _install_rfcs(verbosity: object, **_kw: object) -> None:
    with singleton_sync.leased("rfcs", verbosity) as held:  # type: ignore[arg-type]
        assert held is not None
        with open(os.path.join(DIR, "ready"), "w", encoding="utf-8"):
            pass
        _block(120)


def main() -> None:
    if sys.stderr is not None and hasattr(signal, "SIGUSR1"):
        # A test whose child will not exit asks for every thread's stack.
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    base = build_store(DIR)
    store = _Store(
        base._control, base._blobs, base._scratch, kv=base._kv  # noqa: SLF001
    )
    if os.environ.get("IETF_LLM_STORE_BACKEND") != "local":
        corpus_store.get_corpus_store = lambda: store  # type: ignore[assignment]
        cli_main.get_corpus_store = lambda: store  # type: ignore[assignment]
        singleton_sync.get_corpus_store = lambda: store  # type: ignore[assignment]
    cli_main._gather_one = _gather_one  # type: ignore[assignment]
    cli_main.preflight = lambda a, *r, **k: sequencer.Preflight(None, {}, False, False, a)  # type: ignore[assignment]
    for name in (
        "ensure_rfc_index",
        "ensure_rfc_corpus",
        "ensure_catalog_index",
        "ensure_groups_index", "ensure_attendance_index",
        "sync_if_pristine",
    ):
        setattr(cli_main, name, lambda *a, **k: None)
    if os.environ.get("SIG_MODE") == "rfcs":
        cli_main.ensure_rfc_corpus = _install_rfcs  # type: ignore[assignment]
        sys.argv = ["ietf-llm", "--init"]
    else:
        sys.argv = ["ietf-llm", "tls"]
    cli_main.main()


if __name__ == "__main__":
    main()
