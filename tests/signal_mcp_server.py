"""The real MCP server (`ietf_llm.mcp.server.main`), run as `python -I signal_mcp_server.py`.

It serves over whatever `IETF_LLM_MCP_TRANSPORT` selects, with the real gather runner,
lease/slot lifecycle and child-process transport. Two things are replaced. The corpus
store is a cloud store whose control plane lives in files under `$SIG_DIR/kv`, so the
test process can read the lease and slot the server holds. And the gather child is
`signal_gather_child.py`, which blocks instead of fetching anything.

Releasing a lease writes `$SIG_DIR/releasing` first, so a test can tell the release
has begun. `SIG_RELEASE_DELAY=<seconds>` then makes it slow, as a remote object store
is, and `SIG_STUCK_RELEASE=1` makes it block for good, standing in for one that has
stopped answering.

`SIG_TIME_SCALE=<factor>` multiplies the server's shutdown budgets (the gather
runner's wait, release reserve and child grace, and uvicorn's drain), keeping their
ratios, so a test that only needs a budget to run out or to suffice need not wait
out the production lengths.
"""

import faulthandler
import json
import os
import signal
import sys
import time
from typing import List, Optional

from ietf_llm.gather import pipeline
from ietf_llm.store import corpus as corpus_store
from ietf_llm.store.blobs import FileBlobStore
from ietf_llm.store.cloud import CloudCorpusStore
from ietf_llm.store.control import KvControlPlane
from ietf_llm.store.kv import ABSENT, ANY, KvStore, Record

DIR = os.environ.get("SIG_DIR", "")
CHILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "signal_gather_child.py")


class FileKv(KvStore):
    """A `KvStore` persisted as one file per key, so another process can read it.
    Not safe against concurrent writers: only the server writes during a test."""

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
        tmp = self._path(key) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"value": value.decode("latin-1"), "token": token}, handle)
        os.replace(tmp, self._path(key))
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


class _Store(CloudCorpusStore):
    def release_lease(self, corpus: str, owner: str) -> None:
        with open(os.path.join(DIR, "releasing"), "w", encoding="utf-8"):
            pass
        if os.environ.get("SIG_STUCK_RELEASE"):
            time.sleep(120)
        time.sleep(float(os.environ.get("SIG_RELEASE_DELAY", "0")))
        super().release_lease(corpus, owner)


def main() -> None:
    if sys.stderr is not None:
        # A test whose server will not stop asks for every thread's stack.
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    kv = FileKv(os.path.join(DIR, "kv"))
    store = _Store(
        KvControlPlane(kv),
        FileBlobStore(os.path.join(DIR, "bucket")),
        os.path.join(DIR, "scratch"),
        kv=kv,
    )
    corpus_store.get_corpus_store = lambda: store  # type: ignore[assignment]
    pipeline._child_command = lambda spec: [  # type: ignore[assignment]
        sys.executable,
        "-I",
        CHILD,
        *spec.to_argv(),
    ]
    scale = float(os.environ.get("SIG_TIME_SCALE", "1"))
    if scale != 1:
        from ietf_llm.gather import runner  # noqa: PLC0415
        from ietf_llm.mcp import http_app as mcp_serve  # noqa: PLC0415

        runner.SHUTDOWN_WAIT_S *= scale
        runner._RELEASE_RESERVE_S *= scale
        runner._SHUTDOWN_CHILD_GRACE_S *= scale
        mcp_serve.DRAIN_TIMEOUT_S *= scale
    from ietf_llm.mcp.server import main as serve  # noqa: PLC0415

    serve()


if __name__ == "__main__":
    main()
