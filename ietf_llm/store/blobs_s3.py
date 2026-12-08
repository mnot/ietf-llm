"""S3-compatible object store for the cloud blob plane.

`S3BlobStore` implements the `BlobStore` interface against any S3-compatible
service (AWS S3, Cloudflare R2, MinIO) using `boto3` (the `[s3]` extra). It
shares one `S3Bucket` (`store.s3`) — and so one endpoint and credential set —
with the control plane's `S3KvStore`. Addressed by an
`IETF_LLM_STORE_URL` locator of the form `s3://<bucket>/<prefix>`; for a non-AWS
endpoint (R2, MinIO) set `IETF_LLM_STORE_ENDPOINT_URL`. Credentials come from the
standard AWS environment / instance-role chain (a secret — the environment
only). Only whole-object operations are used, so it needs no store-special
features. See `docs/architecture.md`.
"""

from __future__ import annotations

import os
import shutil
import uuid
from functools import partial
from typing import Dict, List, Tuple, Union, cast

from typing_extensions import override

from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError
from s3transfer.utils import S3_RETRYABLE_DOWNLOAD_ERRORS

from ..log import LogLevel, Verbosity, log
from .blobs import BlobDeleteError, BlobStore, _safe_key, check_prefix, parallel_each
from .s3 import NOT_FOUND, S3AuthError, S3Bucket

# Re-exported for callers / tests that import it from here.
__all__ = ["S3AuthError", "S3BlobStore"]

#: The settings `upload_file` / `download_file` run with: boto3's defaults.
_TRANSFER = TransferConfig()

#: Below this, `upload_file` sends a file as a single PutObject (so there is
#: nothing to abort) and `download_file` fetches it with a single GetObject.
_MULTIPART_THRESHOLD = _TRANSFER.multipart_threshold


class S3BlobStore(BlobStore):
    """`BlobStore` over an S3-compatible bucket. Keys are stored under the
    bucket's prefix; the public key space is the same base-relative one as
    `FileBlobStore`. Accepts a shared `S3Bucket` (so it uses the same endpoint
    and credentials as the control plane) or, for convenience, an `s3://`
    locator string."""

    def __init__(self, bucket: Union[str, S3Bucket]) -> None:
        self._b = S3Bucket(bucket) if isinstance(bucket, str) else bucket
        # Exposed so a test can swap the client to exercise the auth guard.
        self._s3 = self._b.client

    def put(self, key: str, data: bytes) -> None:
        bkt = self._b
        bkt.call(
            "write an object",
            lambda: self._s3.put_object(Bucket=bkt.bucket, Key=bkt.key(key), Body=data),
        )

    def get(self, key: str) -> bytes:
        bkt = self._b
        try:
            obj = bkt.call(
                "read an object",
                lambda: self._s3.get_object(Bucket=bkt.bucket, Key=bkt.key(key)),
            )
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") in NOT_FOUND:
                raise FileNotFoundError(key) from err
            raise
        return cast(bytes, obj["Body"].read())

    @override
    def put_file(self, key: str, path: str) -> None:
        # Streamed (and multipart above the transfer threshold) so a large object
        # such as the RFC index is never held in memory.
        # A missing file is FileNotFoundError, as for `put`.
        size = os.stat(path).st_size
        bkt = self._b
        s3_key = bkt.key(key)
        try:
            bkt.call(
                "write an object",
                lambda: self._s3.upload_file(path, bkt.bucket, s3_key),
            )
        except S3AuthError:
            # Credentials are the problem, so the cleanup calls would be refused too.
            raise
        except BaseException:
            if size >= _MULTIPART_THRESHOLD:
                self._abort_multipart(s3_key)
            raise

    def _abort_multipart(self, s3_key: str) -> None:
        """Best-effort abort of any incomplete multipart upload to `s3_key`, for
        when s3transfer's own abort after a failed part itself failed
        transiently (it swallows the error). If the role lacks
        `s3:AbortMultipartUpload` this is refused too, and only a bucket
        lifecycle rule clears the parts. Aborting every upload under the exact
        key is safe because `CloudStore.publish` is never given a `version`, so
        each key carries a fresh uuid and has a single writer."""
        bkt = self._b
        try:
            paginator = self._s3.get_paginator("list_multipart_uploads")
            for page in paginator.paginate(Bucket=bkt.bucket, Prefix=s3_key):
                for upload in page.get("Uploads", []):
                    if upload["Key"] == s3_key:
                        self._s3.abort_multipart_upload(
                            Bucket=bkt.bucket, Key=s3_key, UploadId=upload["UploadId"]
                        )
        except Exception as err:  # noqa: BLE001
            log(
                f"store: could not abort the incomplete multipart upload of "
                f"{s3_key}: {type(err).__name__}: {err}; a bucket lifecycle rule "
                "for AbortIncompleteMultipartUpload will clear it",
                Verbosity.STATUS,
                level=LogLevel.WARN,
            )

    @override
    def get_file(self, key: str, dest: str) -> None:
        bkt = self._b
        try:
            bkt.call(
                "read an object",
                lambda: self._s3.download_file(bkt.bucket, bkt.key(key), dest),
            )
        except ClientError as err:
            if str(err.response.get("Error", {}).get("Code")) in NOT_FOUND:
                raise FileNotFoundError(key) from err
            raise

    def _get_small_file(self, key: str, dest: str) -> None:
        """`get_file` for an object a listing has shown to be below
        `_MULTIPART_THRESHOLD`: `download_file` would fetch it with the same one
        GetObject, but only after a HeadObject to learn its size. Written to a
        temporary name and renamed, as `download_file` does, and a body read cut
        short is retried as `download_file` retries it."""
        bkt = self._b
        tmp = f"{dest}.{uuid.uuid4().hex[:8]}"
        for attempt in range(1, _TRANSFER.num_download_attempts + 1):
            try:
                obj = bkt.call(
                    "read an object",
                    lambda: self._s3.get_object(Bucket=bkt.bucket, Key=bkt.key(key)),
                )
            except ClientError as err:
                if str(err.response.get("Error", {}).get("Code")) in NOT_FOUND:
                    raise FileNotFoundError(key) from err
                raise
            try:
                with open(tmp, "wb") as handle:
                    shutil.copyfileobj(obj["Body"], handle)
                os.replace(tmp, dest)
                return
            except S3_RETRYABLE_DOWNLOAD_ERRORS:
                if attempt == _TRANSFER.num_download_attempts:
                    raise
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)

    def exists(self, key: str) -> bool:
        bkt = self._b
        try:
            bkt.call(
                "stat an object",
                lambda: self._s3.head_object(Bucket=bkt.bucket, Key=bkt.key(key)),
            )
            return True
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") in NOT_FOUND:
                return False
            raise

    def list_prefix(self, prefix: str) -> List[str]:
        return [key for key, _size in self._list_sized(prefix)]

    def _list_sized(self, prefix: str) -> List[Tuple[str, int]]:
        """`list_prefix` with each object's size, which the listing carries."""
        bkt = self._b
        check_prefix(prefix, allow_empty=True)

        def _list() -> List[Tuple[str, int]]:
            keys: List[Tuple[str, int]] = []
            paginator = self._s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(
                Bucket=bkt.bucket, Prefix=bkt.prefixed(prefix)
            ):
                for obj in page.get("Contents", []):
                    keys.append((bkt.strip(obj["Key"]), int(obj["Size"])))
            return sorted(keys)

        return bkt.call("list objects", _list)

    def list_children(self, prefix: str) -> List[str]:
        bkt = self._b
        full = bkt.prefixed(check_prefix(prefix))

        def _list() -> List[str]:
            names = set()
            paginator = self._s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(
                Bucket=bkt.bucket, Prefix=full, Delimiter="/"
            ):
                for common in page.get("CommonPrefixes", []):
                    names.add(common["Prefix"][len(full) :].rstrip("/"))
                for obj in page.get("Contents", []):
                    names.add(obj["Key"][len(full) :])
            names.discard("")
            return sorted(names)

        return bkt.call("list objects", _list)

    def materialise_prefix(self, prefix: str, dest_dir: str) -> None:
        strip = check_prefix(prefix)
        keys = self._list_sized(prefix)
        # Key names come from the bucket, which a gather host (not this reader)
        # can write to: check every one before any directory is made or object
        # fetched, so a hostile key fails the whole version and nothing lands
        # outside `dest_dir`.
        for key, _size in keys:
            _safe_key(key[len(strip) :])

        def _fetch(item: Tuple[str, int]) -> None:
            key, size = item
            dest = os.path.join(dest_dir, key[len(strip) :])
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            # Below `download_file`'s own threshold it would make this same one
            # GET, after a HEAD that doubles the round trips of a version's many
            # small files; above it (the embeddings DB) its ranged GETs pay.
            if size < _MULTIPART_THRESHOLD:
                self._get_small_file(key, dest)
            else:
                self.get_file(key, dest)

        # Per-object GETs over the network: fan out so a version's hundreds of
        # blobs don't download one-round-trip-at-a-time (the cold-replica
        # `overview` hydration stall). Raises on the first lost blob.
        parallel_each(_fetch, keys)

    def delete(self, key: str) -> None:
        bkt = self._b
        try:
            bkt.call(
                "delete an object",
                lambda: self._s3.delete_object(Bucket=bkt.bucket, Key=bkt.key(key)),
            )
        except (ClientError, S3AuthError) as err:
            raise BlobDeleteError(f"{key} was not deleted: {err}") from err

    def delete_prefix(self, prefix: str) -> None:
        bkt = self._b
        check_prefix(prefix)
        keys = self.list_prefix(prefix)

        def _delete(objects: List[Dict[str, str]]) -> List[Dict[str, str]]:
            resp = self._s3.delete_objects(
                Bucket=bkt.bucket, Delete={"Objects": objects, "Quiet": True}
            )
            return list(resp.get("Errors") or [])

        # S3 DeleteObjects takes at most 1000 keys per request; a version is a
        # whole corpus copy, so chunk. `Quiet` suppresses only the successes: a
        # refused delete (no s3:DeleteObject, an object lock) comes back as a 200
        # with a per-key `Errors` list, so collect those across all batches and
        # raise once, after deleting what can be deleted.
        failed: List[Dict[str, str]] = []
        for start in range(0, len(keys), 1000):
            batch = [{"Key": bkt.key(k)} for k in keys[start : start + 1000]]
            failed.extend(bkt.call("delete objects", partial(_delete, batch)))
        if failed:
            first = failed[0]
            raise BlobDeleteError(
                f"{len(failed)} of {len(keys)} objects under {prefix} were not "
                f"deleted; first: {first.get('Key')} ({first.get('Code')}: "
                f"{first.get('Message')})"
            )

    @override
    def delete_problems(self, prefix: str) -> List[str]:
        # Large files go up in parts (`put_file`), and cleaning up after a
        # failed one (`_abort_multipart`) needs list and abort permissions of
        # its own.
        problems = super().delete_problems(prefix)
        bkt = self._b
        s3_key = bkt.key(f"{prefix}multipart")
        started = bkt.call(
            "start a multipart upload",
            lambda: self._s3.create_multipart_upload(Bucket=bkt.bucket, Key=s3_key),
        )
        upload_id = started["UploadId"]
        try:
            self._s3.list_multipart_uploads(Bucket=bkt.bucket, Prefix=s3_key)
        except ClientError as err:
            problems.append(f"listing incomplete multipart uploads was refused ({err})")
        finally:
            # Once the upload exists, whatever happened to the listing.
            try:
                self._s3.abort_multipart_upload(
                    Bucket=bkt.bucket, Key=s3_key, UploadId=upload_id
                )
            except ClientError as err:
                problems.append(
                    f"aborting the multipart upload to {s3_key} was refused "
                    f"({err}); it stays in the bucket until a lifecycle rule "
                    "removes it"
                )
        return problems
