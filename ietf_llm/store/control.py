"""The cloud control plane over the `KvStore` seam: per-corpus current-version
pointers, gather leases, fleet-wide gather slots, and gather status — each a
`get` plus a conditional `put`, no SQL and no transaction.

Layout (keys in the shared object store):

    corpora/<name>/pointer          current version token   (compare-and-swap)
    corpora/<name>/lease            gather lease, TTL in-value (compare-and-swap)
    corpora/<name>/status           latest gather status JSON (compare-and-swap)
    corpora/<name>/access           last read-path access time (last-writer-wins)
    corpora/<name>/config/<scope>   per-WG config JSON      (last-writer-wins)
    fleet/slots                     cross-corpora gather semaphore (compare-and-swap)
    fleet/last-run                  latest `refresh` sweep record (compare-and-swap)
    fleet/singletons/<name>/...     the same per-corpus keys, for a fleet singleton
                                    (see `store.singleton`), plus `checked`

The `access` key is the one control-plane key the *read* fleet writes (an
ISO timestamp, stamped coarsely off the read path so a refresh cron can skip
unused corpora). Last-writer-wins like `status`: the value is "the most recent
access any reader saw", so a lost race only drops an older stamp for a newer
one — no CAS needed. See `docs/cloud.md`.

Per-corpus control lives under that corpus's own prefix; the cross-corpora
state — the gather-slot semaphore and the sweep record — lives outside any
corpus, under `fleet/`.
Version content and its manifest are immutable blobs under
`corpora/<name>/versions/<version>/`, owned by the blob plane, not here.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from ..last_run import declined
from ..log import LogLevel, log
from ..paths import checked_corpus
from .capabilities import PROBE_PREFIX, LeaseInfo, SlotInfo
from .kv import ABSENT, ANY, KvStore, Record
from .singleton import is_singleton

_CORPORA = "corpora/"
_SLOTS_KEY = "fleet/slots"
_LAST_RUN_KEY = "fleet/last-run"
#: Concurrent writers per race in the conditional-write probe, how long they
#: wait for each other before the probe gives up, and how many races with no
#: winner it runs before calling the result inconclusive.
_PROBE_WRITERS = 8
_PROBE_BARRIER_S = 30.0
_PROBE_RACES = 3
#: Bounded retries for a multi-writer compare-and-swap loop: `fleet/slots`, the
#: lease record and `fleet/last-run`.
_CAS_RETRIES = 8
#: `expires_at` of a released lease (see `release_lease`): the owner stays on the
#: record, which is what makes a zombie's later renewal or publish refusable.
_RELEASED = 0.0
#: How long `list_corpora` trusts a pointer it has seen before reading it again,
#: so one removed out of band stops being listed without a restart.
_POINTER_RECHECK = 3600.0


class LeaseConflict(RuntimeError):
    """The lease record could not be updated: every compare-and-swap in the retry
    budget lost to a concurrent writer. Not an answer about who holds the lease
    (that is `False`), so callers treat it as a store error, not a lost lease."""


def key_prefix(corpus: str) -> str:
    """The key prefix that owns `corpus`'s control keys and version content:
    `corpora/<name>`, or `fleet/singletons/<name>` for a fleet singleton."""
    name = checked_corpus(corpus)
    return f"fleet/singletons/{name}" if is_singleton(name) else f"corpora/{name}"


def _pointer_key(corpus: str) -> str:
    return f"{key_prefix(corpus)}/pointer"


def _lease_key(corpus: str) -> str:
    return f"{key_prefix(corpus)}/lease"


def _status_key(corpus: str) -> str:
    return f"{key_prefix(corpus)}/status"


def _access_key(corpus: str) -> str:
    return f"{key_prefix(corpus)}/access"


def _checked_key(corpus: str) -> str:
    return f"{key_prefix(corpus)}/checked"


def _config_prefix(corpus: str) -> str:
    return f"{key_prefix(corpus)}/config/"


def _config_key(corpus: str, config_scope: str) -> str:
    return f"{key_prefix(corpus)}/config/{config_scope}"


def _loads(record: Record) -> Tuple[Any, str]:
    data, token = record
    return json.loads(data), token


def _dumps(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True).encode("utf-8")


class KvControlPlane:
    """Pointer + lease + slot + status over a `KvStore`. The manifest is a blob,
    owned by the cloud store, so the control plane no longer records it."""

    def __init__(self, store: KvStore, *, recheck: float = _POINTER_RECHECK) -> None:
        self._kv = store
        # corpus -> monotonic time its pointer was last seen, and the version it
        # named then; see `published_versions`.
        self._recheck = recheck
        self._confirmed: Dict[str, float] = {}
        self._versions: Dict[str, str] = {}
        self._confirmed_lock = threading.Lock()

    # --- current pointer ---------------------------------------------------

    def resolve_current(self, corpus: str) -> Optional[str]:
        record = self._kv.get(_pointer_key(corpus))
        version = record[0].decode("utf-8") if record else None
        if version is not None:
            with self._confirmed_lock:
                if corpus in self._versions:
                    self._versions[corpus] = version
        return version

    def pointer_record(self, corpus: str) -> Optional[Tuple[str, str]]:
        """The version the pointer names and its token, or None when the corpus
        has none yet. Read at the *start* of a publish (or a rollback), and the
        token handed back to `set_current`, so the flip only lands if nobody
        else has flipped in between."""
        record = self._kv.get(_pointer_key(corpus))
        return None if record is None else (record[0].decode("utf-8"), record[1])

    def set_current(self, corpus: str, version: str, *, expect: object = ANY) -> bool:
        """Flip the pointer to `version`; False if `expect` (a `pointer_record`
        token, or `ABSENT` for a corpus with no pointer) no longer holds, i.e.
        another publisher got there first. The default `ANY` is an unconditional
        put, for callers that hold no token."""
        won = self._kv.put(_pointer_key(corpus), version.encode("utf-8"), expect=expect)
        if won is not None:
            with self._confirmed_lock:
                self._confirmed[corpus] = time.monotonic()
                self._versions[corpus] = version
        return won is not None

    def list_corpora(self) -> List[str]:
        return list(self.published_versions())

    def stored_corpora(self) -> List[str]:
        """Every name with any key under `corpora/`, pointer or not, except a
        name whose only key is its access stamp: a replica still serving a
        removed corpus can write that back after `ietf-llm rm`, and nothing else
        is stored. One delimiter LIST for the names, then one per name."""
        return sorted(
            name
            for name in self._kv.list_children(_CORPORA)
            if self._kv.list_children(f"{_CORPORA}{name}/") != ["access"]
        )

    def published_versions(self) -> Dict[str, str]:
        """Corpora that have a pointer, sorted, each with the version it names.
        One delimiter LIST names the children; the pointer GET is paid only for
        names not confirmed within `_recheck` seconds, so a warm call is the LIST
        alone (a delimiter-less listing would page through every version blob).
        A corpus with only a lease, status or orphaned versions never enters the
        memo and is re-read each call. The version is as old as the pointer's
        last read, which a `resolve_current` also refreshes, so it can trail a
        publish elsewhere by up to `_recheck`."""
        # Stamped before the LIST: a pointer confirmed after this (by a publish
        # here) may postdate the listing, so this call must neither purge nor
        # unset it.
        started = time.monotonic()
        names = self._kv.list_children(_CORPORA)
        with self._confirmed_lock:
            for gone in set(self._confirmed) - set(names):
                if self._confirmed[gone] < started:
                    del self._confirmed[gone]
                    self._versions.pop(gone, None)
            unconfirmed = [
                n
                for n in names
                if n not in self._confirmed
                or started - self._confirmed[n] >= self._recheck
            ]
        seen: Dict[str, str] = {}
        for name in unconfirmed:
            record = self._kv.get(_pointer_key(name))
            if record is not None:
                seen[name] = record[0].decode("utf-8")
        with self._confirmed_lock:
            for name in unconfirmed:
                if name in seen:
                    # A publish here since `started` is newer than what was read.
                    if self._confirmed.get(name, started) <= started:
                        self._confirmed[name] = started
                        self._versions[name] = seen[name]
                elif self._confirmed.get(name, started) < started:
                    self._confirmed.pop(name, None)
                    self._versions.pop(name, None)
            return {n: self._versions[n] for n in names if n in self._confirmed}

    # --- gather lease ------------------------------------------------------

    def acquire_lease(
        self, corpus: str, owner: str, ttl: float, now: Optional[float] = None
    ) -> bool:
        clock = time.time() if now is None else now
        key = _lease_key(corpus)
        record = self._kv.get(key)
        new = _dumps(
            {
                "owner": owner,
                "acquired_at": clock,
                "expires_at": clock + ttl,
                "ttl": ttl,
            }
        )
        expect: object = ABSENT
        if record is not None:
            held, expect = _loads(record)
            # Take it over only if the held lease has expired or is already ours.
            if held["expires_at"] > clock and held["owner"] != owner:
                return False
        if self._kv.put(key, new, expect=expect) is not None:
            return True
        # A transport retry of a write that already landed fails its own
        # precondition. Our `clock` in the record is the tell that it did; a
        # lease we have since released (`_RELEASED`) is not held.
        landed = self._kv.get(key)
        if landed is None:
            return False
        held, _ = _loads(landed)
        return (
            held["owner"] == owner
            and held["acquired_at"] == clock
            and held["expires_at"] != _RELEASED
        )

    def _touch_lease(
        self, corpus: str, owner: str, ttl: Optional[float], clock: float
    ) -> bool:
        """Extend `owner`'s lease record to `clock + ttl` under compare-and-swap
        (`ttl` None: by the span the record itself was granted for, never
        shortening it) and report whether `owner` still held it. The bytes always
        change, so the object store's ETag does too and the write is a real CAS
        against a taker's `acquire_lease`. A lost CAS is retried against a fresh
        read: the only other writer of a live lease is its owner's other thread
        (the heartbeat vs. a publish), and a CAS lost to that must not read as a
        lost lease. A different owner on the record is the real answer, as is
        the release marker (`expires_at == 0.0`): a released lease is not
        revived by a renewal that was already in flight. Raises `LeaseConflict`
        when the retry budget is spent, which says nothing about ownership."""
        key = _lease_key(corpus)
        for _ in range(_CAS_RETRIES):
            record = self._kv.get(key)
            if record is None:
                return False
            held, token = _loads(record)
            if held["owner"] != owner or held["expires_at"] == _RELEASED:
                return False
            if ttl is not None:
                held["ttl"] = ttl
                held["expires_at"] = clock + ttl
            else:
                span = held.get("ttl") or held["expires_at"] - held["acquired_at"]
                held["expires_at"] = max(held["expires_at"], clock + span)
            if self._kv.put(key, _dumps(held), expect=token) is not None:
                return True
        raise LeaseConflict(
            f"could not update the lease record for {corpus!r}: "
            f"{_CAS_RETRIES} write conflicts in a row"
        )

    def renew_lease(
        self, corpus: str, owner: str, ttl: float, now: Optional[float] = None
    ) -> bool:
        """Extend `owner`'s lease; False once it is no longer `owner`'s (taken
        over, or never held). A lease that merely lapsed unclaimed is revived: no
        one else holds it, and the compare-and-swap decides any race with a
        taker."""
        clock = time.time() if now is None else now
        return self._touch_lease(corpus, owner, ttl, clock)

    def confirm_lease(self, corpus: str, owner: str) -> bool:
        """Whether `owner` holds the lease *right now*, proven by a compare-and-
        swap write rather than a read, which also extends the lease by the span
        it was granted for. The extension is what makes it a CAS on an object
        store (the ETag is a hash of the body, so a byte-identical rewrite would
        not change it and a taker holding the old token would still win), and it
        keeps the flip and the reap that follows under a live lease. A taker's
        `acquire_lease` and this write race on the record, so exactly one wins.
        Expiry is not consulted: an unclaimed lapsed lease is still `owner`'s
        and is revived; the publisher's pointer compare-and-swap, not the clock,
        orders it against any later taker."""
        return self._touch_lease(corpus, owner, None, time.time())

    def release_lease(self, corpus: str, owner: str) -> None:
        # Free the lease by stamping it expired (compare-and-swap on our token),
        # so release needs only a conditional PUT, never a conditional DELETE.
        # Retried like a renewal: a heartbeat landing between our read and write
        # must not leave the lease standing for a full TTL.
        key = _lease_key(corpus)
        for _ in range(_CAS_RETRIES):
            record = self._kv.get(key)
            if record is None:
                return
            held, token = _loads(record)
            if held["owner"] != owner or held["expires_at"] == _RELEASED:
                return
            held["expires_at"] = _RELEASED
            if self._kv.put(key, _dumps(held), expect=token) is not None:
                return
        raise LeaseConflict(
            f"could not release the lease for {corpus!r}: "
            f"{_CAS_RETRIES} write conflicts in a row"
        )

    def lease_holder(
        self, corpus: str, now: Optional[float] = None, *, expired_ok: bool = False
    ) -> Optional[str]:
        """The live lease holder. `expired_ok` returns whoever the record names
        even once it has lapsed: a lapsed lease still names its last owner until
        someone else takes it, which is what a publisher checks."""
        clock = time.time() if now is None else now
        record = self._kv.get(_lease_key(corpus))
        if record is None:
            return None
        held, _ = _loads(record)
        return held["owner"] if expired_ok or held["expires_at"] > clock else None

    def lease_info(self, corpus: str) -> Optional[LeaseInfo]:
        """The lease record as stored, whether live, lapsed or released."""
        record = self._kv.get(_lease_key(corpus))
        if record is None:
            return None
        held, _ = _loads(record)
        return LeaseInfo(
            str(held["owner"]), float(held["acquired_at"]), float(held["expires_at"])
        )

    def break_lease(self, corpus: str, seen: LeaseInfo) -> bool:
        """Stamp the lease released, as its owner's `release_lease` would, but
        only while the record is still `seen`: one compare-and-swap, so a holder
        that renewed since the operator looked keeps it."""
        record = self._kv.get(_lease_key(corpus))
        if record is None:
            return False
        held, token = _loads(record)
        stored = LeaseInfo(
            str(held["owner"]), float(held["acquired_at"]), float(held["expires_at"])
        )
        if stored != seen or held["expires_at"] == _RELEASED:
            return False
        held["expires_at"] = _RELEASED
        if self._kv.put(_lease_key(corpus), _dumps(held), expect=token) is not None:
            return True
        # A transport retry of a stamp that landed fails its own precondition:
        # `seen`'s lease, now released, says it did (or its owner released it
        # meanwhile, which leaves the same state).
        landed = self._kv.get(_lease_key(corpus))
        if landed is None:
            return False
        now, _ = _loads(landed)
        return (
            now["owner"] == seen.owner
            and float(now["acquired_at"]) == seen.acquired_at
            and now["expires_at"] == _RELEASED
        )

    # --- removing a corpus (`ietf-llm rm`, under its lease) -----------------

    def delete_pointer(self, corpus: str) -> None:
        self._kv.delete(_pointer_key(corpus))
        with self._confirmed_lock:
            self._confirmed.pop(corpus, None)
            self._versions.pop(corpus, None)

    def delete_records(self, corpus: str) -> None:
        """The status record, access stamp and saved config of `corpus`."""
        self._kv.delete(_status_key(corpus))
        self._kv.delete(_access_key(corpus))
        self.clear_config(corpus)

    def delete_lease(self, corpus: str) -> None:
        self._kv.delete(_lease_key(corpus))

    def delete_stray_access(self, corpus: str) -> bool:
        if self._kv.list_children(f"{key_prefix(corpus)}/") != ["access"]:
            return False
        self._kv.delete(_access_key(corpus))
        return True

    # --- fleet-wide gather slots (cross-corpora concurrency cap) -----------

    def acquire_gather_slot(
        self,
        owner: str,
        corpus: str,
        ttl: float,
        max_inflight: int,
        now: Optional[float] = None,
    ) -> bool:
        clock = time.time() if now is None else now
        for _ in range(_CAS_RETRIES):
            record = self._kv.get(_SLOTS_KEY)
            expect: object = ABSENT if record is None else record[1]
            slots: Dict[str, Any] = {} if record is None else json.loads(record[0])
            live = {o: s for o, s in slots.items() if s["expires_at"] > clock}
            # Self-exclude so a re-acquire is idempotent and never self-blocks.
            if owner not in live and len(live) >= max_inflight:
                return False
            live[owner] = {"corpus": corpus, "expires_at": clock + ttl}
            if self._kv.put(_SLOTS_KEY, _dumps(live), expect=expect) is not None:
                return True
        return False

    def renew_gather_slot(
        self, owner: str, ttl: float, now: Optional[float] = None
    ) -> bool:
        clock = time.time() if now is None else now
        for _ in range(_CAS_RETRIES):
            record = self._kv.get(_SLOTS_KEY)
            if record is None:
                return False
            slots, token = _loads(record)
            if owner not in slots:
                return False
            slots[owner]["expires_at"] = clock + ttl
            if self._kv.put(_SLOTS_KEY, _dumps(slots), expect=token) is not None:
                return True
        return False

    def gather_slots(self) -> Dict[str, SlotInfo]:
        """Every entry in the slot semaphore, lapsed ones included."""
        record = self._kv.get(_SLOTS_KEY)
        if record is None:
            return {}
        slots, _ = _loads(record)
        return {
            owner: SlotInfo(str(slot["corpus"]), float(slot["expires_at"]))
            for owner, slot in slots.items()
        }

    def release_gather_slot(self, owner: str) -> None:
        for _ in range(_CAS_RETRIES):
            record = self._kv.get(_SLOTS_KEY)
            if record is None:
                return
            slots, token = _loads(record)
            if owner not in slots:
                return
            del slots[owner]
            if self._kv.put(_SLOTS_KEY, _dumps(slots), expect=token) is not None:
                return
        log(
            f"store: could not release fleet slot {owner}: {_CAS_RETRIES} write "
            f"conflicts in a row on {_SLOTS_KEY}; it is held until it lapses",
            level=LogLevel.WARN,
            fields={"slot": owner},
        )

    # --- gather status (fleet-visible) -------------------------------------

    def set_gather_status(
        self, corpus: str, payload: str, *, expect: object = ANY
    ) -> bool:
        """Write the status record; False if `expect` (a `status_record` token,
        or `ABSENT`) no longer holds, the record having been deleted included."""
        key = _status_key(corpus)
        try:
            put = self._kv.put(key, payload.encode("utf-8"), expect=expect)
        except Exception:
            # S3 answers If-Match on a deleted key with 404 rather than 412.
            if expect is ANY or expect is ABSENT or self._kv.get(key) is not None:
                raise
            return False
        return put is not None

    def status_record(self, corpus: str) -> Optional[Tuple[str, str]]:
        """The stored status and its token, for a conditional `set_gather_status`
        from a host that does not own the gather (a cross-host stop)."""
        record = self._kv.get(_status_key(corpus))
        return None if record is None else (record[0].decode("utf-8"), record[1])

    def get_gather_status(self, corpus: str) -> Optional[str]:
        record = self._kv.get(_status_key(corpus))
        return record[0].decode("utf-8") if record else None

    def list_gather_statuses(self) -> List[Tuple[str, str]]:
        result: List[Tuple[str, str]] = []
        for name in self._kv.list_children(_CORPORA):
            record = self._kv.get(_status_key(name))
            if record is not None:
                result.append((name, record[0].decode("utf-8")))
        return result

    # --- the last `refresh` sweep (fleet-visible, later finisher wins) -------

    def set_last_run(self, run: Dict[str, Any]) -> Optional[str]:
        """Store `run`, or return why it was not stored (see `last_run.declined`).
        Compare-and-swap so that of two overlapping sweeps on different hosts,
        the one that finished last keeps the key whatever order the writes land
        in."""
        for _ in range(_CAS_RETRIES):
            record = self._kv.get(_LAST_RUN_KEY)
            expect: object = ABSENT
            if record is not None:
                expect = record[1]
                try:
                    held = json.loads(record[0])
                except ValueError:
                    held = None
                why = declined(run, held)
                if why is not None:
                    return why
            if self._kv.put(_LAST_RUN_KEY, _dumps(run), expect=expect) is not None:
                return None
        return f"{_CAS_RETRIES} write conflicts in a row on {_LAST_RUN_KEY}"

    def get_last_run(self) -> Optional[Dict[str, Any]]:
        record = self._kv.get(_LAST_RUN_KEY)
        if record is None:
            return None
        try:
            run = json.loads(record[0])
        except ValueError:
            return None
        return run if isinstance(run, dict) else None

    # --- read-path access marker (fleet-visible, last-writer-wins) ---------

    def set_access(self, corpus: str, payload: str) -> None:
        self._kv.put(_access_key(corpus), payload.encode("utf-8"))

    def get_access(self, corpus: str) -> Optional[str]:
        record = self._kv.get(_access_key(corpus))
        return record[0].decode("utf-8") if record else None

    # --- singleton freshness (fleet-visible, last-writer-wins) -------------

    def set_checked(self, name: str, payload: str, *, expect: object = ANY) -> bool:
        """Write the record; False if `expect` (a `checked_record` token, or
        `ABSENT`) no longer holds."""
        put = self._kv.put(_checked_key(name), payload.encode("utf-8"), expect=expect)
        return put is not None

    def get_checked(self, name: str) -> Optional[str]:
        record = self._kv.get(_checked_key(name))
        return record[0].decode("utf-8") if record else None

    def checked_record(self, name: str) -> Optional[Tuple[str, str]]:
        """The record and its token, or None when there is none."""
        record = self._kv.get(_checked_key(name))
        return None if record is None else (record[0].decode("utf-8"), record[1])

    # --- per-WG config (fleet-visible, last-writer-wins) -------------------
    #
    # One key per scope under corpora/<name>/config/. A plain put: config is
    # written during a gather, which holds that corpus's gather lease, so the
    # writer is already serialised — no compare-and-swap needed here.

    def set_config(self, corpus: str, scope: str, payload: str) -> None:
        self._kv.put(_config_key(corpus, scope), payload.encode("utf-8"))

    def get_config(self, corpus: str, scope: str) -> Optional[str]:
        record = self._kv.get(_config_key(corpus, scope))
        return record[0].decode("utf-8") if record else None

    def clear_config(self, corpus: str) -> bool:
        """Delete every config scope key for `corpus`. Returns True if any
        existed (mirrors the local whole-directory clear)."""
        scopes = self._kv.list_children(_config_prefix(corpus))
        for scope in scopes:
            self._kv.delete(_config_key(corpus, scope))
        return bool(scopes)

    # --- conditional-write self-test --------------------------------------

    def _race(self, key: str, expect: object, label: str) -> int:
        """How many of `_PROBE_WRITERS` concurrent writes to `key` under `expect`
        succeed. A barrier releases them together, so a store that checks the
        precondition and then writes, rather than both at once, lets more than
        one through. Each body is distinct (`label` keeps it from matching an
        earlier race's): rewriting identical bytes keeps the ETag, so it would
        not be a compare-and-swap."""
        barrier = threading.Barrier(_PROBE_WRITERS, timeout=_PROBE_BARRIER_S)

        def attempt(i: int) -> bool:
            barrier.wait()
            body = f"{label}-{i}".encode("utf-8")
            return self._kv.put(key, body, expect=expect) is not None

        with ThreadPoolExecutor(max_workers=_PROBE_WRITERS) as pool:
            return sum(pool.map(attempt, range(_PROBE_WRITERS)))

    def _contest(self, key: str, expect: object, label: str) -> int:
        """Winners of the first of up to `_PROBE_RACES` races that has any. A
        correct bucket may refuse every overlapping write (S3 documents a 409
        for that), so a race with no winner is run again rather than judged."""
        for attempt in range(_PROBE_RACES):
            winners = self._race(key, expect, f"{label}{attempt}")
            if winners:
                return winners
        return 0

    def conditional_write_problems(self) -> List[str]:
        """Check that the KvStore enforces, atomically, the preconditions every
        compare-and-swap above depends on. Writes one throwaway key under
        `PROBE_PREFIX` and deletes it afterwards. Returns what it found wrong;
        empty when all hold. A bucket that ignores them, or checks them apart
        from the write, lets two hosts hold one lease (issue #533). Errors from
        the store itself (credentials, permissions, a refused header) propagate,
        except a refused delete of the probe, which is logged."""
        key = f"{PROBE_PREFIX}{uuid.uuid4().hex}/probe"
        problems: List[str] = []
        # None while a race that raised may or may not have written the key.
        landed: Optional[bool] = None
        try:
            created = self._contest(key, ABSENT, "create")
            landed = created > 0
            if created == 0:
                return [
                    f"inconclusive: no create-only write to a fresh key ({key}) "
                    f"succeeded in {_PROBE_RACES} races of {_PROBE_WRITERS} "
                    "concurrent writers"
                ]
            if created > 1:
                problems.append(
                    f"{created} of {_PROBE_WRITERS} concurrent create-only writes "
                    "(If-None-Match: *) succeeded, not exactly one"
                )
            if self._kv.put(key, b"recreate", expect=ABSENT) is not None:
                problems.append(
                    "a create-only write (If-None-Match: *) replaced an existing "
                    "object"
                )
            if self._kv.put(key, b"stale", expect='"stale-token"') is not None:
                problems.append("a write with a stale If-Match token was accepted")
            record = self._kv.get(key)
            if record is None:
                return problems + ["the probe object vanished after it was written"]
            swapped = self._contest(key, record[1], "swap")
            if swapped > 1:
                problems.append(
                    f"{_PROBE_WRITERS} concurrent writes with the same If-Match "
                    f"token gave {swapped} winners, not exactly one"
                )
            elif swapped == 0:
                problems.append(
                    "inconclusive: no write with the current If-Match token "
                    f"succeeded in {_PROBE_RACES} races of {_PROBE_WRITERS} "
                    "concurrent writers"
                )
        finally:
            if landed is not False:
                self._delete_probe(key, report=bool(landed))
        return problems

    def _delete_probe(self, key: str, *, report: bool) -> None:
        try:
            self._kv.delete(key)
        except Exception as err:  # noqa: BLE001
            # A role without delete rights still has its writes judged;
            # `delete_problems` is the check that reports the refusal.
            if report:
                log(
                    f"store: could not delete the probe object {key}, which is "
                    f"left in the bucket: {type(err).__name__}: {err}",
                    level=LogLevel.WARN,
                )

    def probe_reads(self) -> int:
        """List the corpora and read one pointer, the two reads every reader
        and gather starts with; returns how many corpora are listed. With
        none, the pointer read is of a key that does not exist, which still
        needs read access. Errors from the store propagate."""
        names = self._kv.list_children(_CORPORA)
        if names:
            self._kv.get(f"{_CORPORA}{names[0]}/pointer")
        else:
            self._kv.get(f"{PROBE_PREFIX}{uuid.uuid4().hex}/pointer")
        return len(names)
