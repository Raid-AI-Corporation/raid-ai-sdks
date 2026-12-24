"""The direct upload steps images and audio share under ``<base>/uploads``.

A file larger than one request can carry is sent straight to storage: open a session, ``PUT`` the
bytes to its URL (never with the API key), then call the modality's ``process-uploaded``. That
last step differs per modality, so each resource builds it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar, TypeVar

from .. import _specs
from .._core import (
    STORAGE_ATTEMPTS,
    backoff_seconds,
    explain_upload_unavailable,
    resume_offset,
    storage_error,
)
from ..errors import RaidApiError
from ..files import FileInput
from ..models import DirectUploadSession

T = TypeVar("T")


def _transient(status: int) -> bool:
    return status == 429 or status >= 500


def _done(status: int) -> bool:
    return 200 <= status < 300


class DirectUploadMixin:
    _client: Any
    _UPLOAD_BASE: ClassVar[str]

    def upload(self, file: FileInput) -> str:
        """Direct upload, steps 1 and 2: open an upload session for one file and send its bytes
        straight to storage. Returns the ``upload_id`` for ``process_uploaded``.

        The storage URL is never sent the API key. ``process`` does this for you when a file is
        too large for one request; call it yourself only to upload ahead of time.
        """
        try:
            session = self._client.request(
                _specs.upload_start(self._UPLOAD_BASE, file.file_name, len(file.data)),
                DirectUploadSession,
            )
        except RaidApiError as err:
            raise explain_upload_unavailable(err, file.file_name) from None
        upload_id = str(session.upload_id)
        try:
            self._send(str(session.upload_url), file.data)
        except BaseException:
            self._discard_quietly([upload_id])
            raise
        return upload_id

    def discard_upload(self, upload_id: str) -> None:
        """Discard an upload you will not analyze. Unused uploads are also removed within a day."""
        self._client.request(_specs.upload_discard(self._UPLOAD_BASE, upload_id))

    def _run(self, files: list[FileInput], analyze: Callable[[list[str]], T]) -> T:
        """Upload every file, then analyze them. Leftover uploads are discarded on failure.

        ``analyze`` is a POST and is never resent: it is where credits move.
        """
        ids: list[str] = []
        try:
            for file in files:
                ids.append(self.upload(file))
            return analyze(ids)
        except BaseException:
            self._discard_quietly(ids)
            raise

    def _discard_quietly(self, ids: list[str]) -> None:
        for upload_id in ids:
            try:
                self.discard_upload(upload_id)
            except Exception:  # best effort: an unused upload expires within a day anyway
                pass

    def _send(self, url: str, data: bytes) -> None:
        """PUT the bytes; after a dropped connection or a 5xx / 429, ask the session how much it
        kept (an empty PUT, answered ``308`` with a ``Range`` header) and send the rest."""
        size = len(data)
        offset = 0
        failure = storage_error(0)
        for attempt in range(1, STORAGE_ATTEMPTS + 1):
            try:
                if attempt > 1:
                    time.sleep(backoff_seconds(min(attempt - 1, 6)))
                    probe = self._client._put_to_storage(
                        url, b"", {"Content-Range": f"bytes */{size}"}
                    )
                    if _done(probe.status_code):
                        return
                    if probe.status_code == 308:
                        offset = resume_offset(probe.headers.get("range"))
                    elif _transient(probe.status_code):
                        failure = storage_error(probe.status_code)
                        continue
                    else:
                        raise storage_error(probe.status_code)
                headers = (
                    {"Content-Range": f"bytes {offset}-{size - 1}/{size}"} if offset else {}
                )
                res = self._client._put_to_storage(url, data[offset:], headers)
                if _done(res.status_code):
                    return
                if not _transient(res.status_code):
                    raise storage_error(res.status_code)
                failure = storage_error(res.status_code)
            except RaidApiError as err:
                if err.status != 0:
                    raise
                failure = err
        raise failure


class AsyncDirectUploadMixin:
    _client: Any
    _UPLOAD_BASE: ClassVar[str]

    async def upload(self, file: FileInput) -> str:
        """Direct upload, steps 1 and 2. See the sync client's ``upload``."""
        try:
            session = await self._client.request(
                _specs.upload_start(self._UPLOAD_BASE, file.file_name, len(file.data)),
                DirectUploadSession,
            )
        except RaidApiError as err:
            raise explain_upload_unavailable(err, file.file_name) from None
        upload_id = str(session.upload_id)
        try:
            await self._send(str(session.upload_url), file.data)
        except BaseException:
            await self._discard_quietly([upload_id])
            raise
        return upload_id

    async def discard_upload(self, upload_id: str) -> None:
        """Discard an upload you will not analyze. Unused uploads are also removed within a day."""
        await self._client.request(_specs.upload_discard(self._UPLOAD_BASE, upload_id))

    async def _run(
        self, files: list[FileInput], analyze: Callable[[list[str]], Awaitable[T]]
    ) -> T:
        ids: list[str] = []
        try:
            for file in files:
                ids.append(await self.upload(file))
            return await analyze(ids)
        except BaseException:
            await self._discard_quietly(ids)
            raise

    async def _discard_quietly(self, ids: list[str]) -> None:
        for upload_id in ids:
            try:
                await self.discard_upload(upload_id)
            except Exception:  # best effort: an unused upload expires within a day anyway
                pass

    async def _send(self, url: str, data: bytes) -> None:
        size = len(data)
        offset = 0
        failure = storage_error(0)
        for attempt in range(1, STORAGE_ATTEMPTS + 1):
            try:
                if attempt > 1:
                    await asyncio.sleep(backoff_seconds(min(attempt - 1, 6)))
                    probe = await self._client._put_to_storage(
                        url, b"", {"Content-Range": f"bytes */{size}"}
                    )
                    if _done(probe.status_code):
                        return
                    if probe.status_code == 308:
                        offset = resume_offset(probe.headers.get("range"))
                    elif _transient(probe.status_code):
                        failure = storage_error(probe.status_code)
                        continue
                    else:
                        raise storage_error(probe.status_code)
                headers = (
                    {"Content-Range": f"bytes {offset}-{size - 1}/{size}"} if offset else {}
                )
                res = await self._client._put_to_storage(url, data[offset:], headers)
                if _done(res.status_code):
                    return
                if not _transient(res.status_code):
                    raise storage_error(res.status_code)
                failure = storage_error(res.status_code)
            except RaidApiError as err:
                if err.status != 0:
                    raise
                failure = err
        raise failure
