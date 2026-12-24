"""Status / list / items / results / cancel / wait routes shared by the audio and document
batch tiers.

The submit request differs per modality, so each resource builds its own; everything after the
batch id is identical under ``<base>/batches``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, ClassVar, Generic, TypeVar

from pydantic import BaseModel

from .. import _specs
from .._poll import poll_until, poll_until_async
from ..models import BatchCancelResult, BatchSummaryPage

P = TypeVar("P", bound=BaseModel)
R = TypeVar("R", bound=BaseModel)
Items = TypeVar("Items", bound=BaseModel)


def _status(batch: Any) -> str:
    return batch.status.value if batch.status else "unknown"


def _batch_id(submitted: Any) -> str:
    if submitted.batch_id is None:
        raise ValueError("submit_batch did not return a batch_id")
    return str(submitted.batch_id)


class BatchMixin(Generic[P, R, Items]):
    _client: Any
    _BATCH_BASE: ClassVar[str]
    _PROGRESS: ClassVar[type[BaseModel]]
    _RESULT_PAGE: ClassVar[type[BaseModel]]
    _ITEM_PAGE: ClassVar[type[BaseModel]]

    def get_batch(self, batch_id: str) -> P:
        """Current status and counters for one batch."""
        return self._client.request(_specs.batch_get(self._BATCH_BASE, batch_id), self._PROGRESS)

    def list_batches(self, *, skip: int | None = None, take: int | None = None) -> BatchSummaryPage:
        """Your batches, newest first."""
        spec = _specs.batch_list(self._BATCH_BASE, skip=skip, take=take)
        return self._client.request(spec, BatchSummaryPage)

    def batch_results(
        self, batch_id: str, *, skip: int | None = None, take: int | None = None
    ) -> R:
        """Per-file results in upload order, available as each file finishes.

        Match them to your inputs with ``ordinal``; file names are echoed back but are not
        guaranteed unique.
        """
        spec = _specs.batch_results(self._BATCH_BASE, batch_id, skip=skip, take=take)
        return self._client.request(spec, self._RESULT_PAGE)

    def batch_items(
        self,
        batch_id: str,
        *,
        skip: int | None = None,
        take: int | None = None,
        status: str | None = None,
    ) -> Items:
        """The queue state of every file in a batch, in upload order: status, attempts, error
        code and, once analyzed, the record. No verdicts; those are on :meth:`batch_results`.
        Filter with ``status``, for example ``"Failed"``."""
        spec = _specs.batch_items(self._BATCH_BASE, batch_id, skip=skip, take=take, status=status)
        return self._client.request(spec, self._ITEM_PAGE)

    def cancel_batch(self, batch_id: str) -> BatchCancelResult:
        """Cancel the files still waiting and refund their credits. Files already running finish."""
        spec = _specs.batch_cancel(self._BATCH_BASE, batch_id)
        return self._client.request(spec, BatchCancelResult)

    def _wait(
        self,
        submitted: Any,
        interval_seconds: float,
        timeout_seconds: float,
        on_poll: Callable[[P], None] | None,
    ) -> P:
        batch_id = _batch_id(submitted)
        return poll_until(
            lambda: self.get_batch(batch_id),
            lambda b: b.is_terminal is True,
            _status,
            interval_seconds=interval_seconds,
            timeout_seconds=timeout_seconds,
            on_poll=on_poll,
        )


class AsyncBatchMixin(Generic[P, R, Items]):
    _client: Any
    _BATCH_BASE: ClassVar[str]
    _PROGRESS: ClassVar[type[BaseModel]]
    _RESULT_PAGE: ClassVar[type[BaseModel]]
    _ITEM_PAGE: ClassVar[type[BaseModel]]

    async def get_batch(self, batch_id: str) -> P:
        spec = _specs.batch_get(self._BATCH_BASE, batch_id)
        return await self._client.request(spec, self._PROGRESS)

    async def list_batches(
        self, *, skip: int | None = None, take: int | None = None
    ) -> BatchSummaryPage:
        spec = _specs.batch_list(self._BATCH_BASE, skip=skip, take=take)
        return await self._client.request(spec, BatchSummaryPage)

    async def batch_results(
        self, batch_id: str, *, skip: int | None = None, take: int | None = None
    ) -> R:
        spec = _specs.batch_results(self._BATCH_BASE, batch_id, skip=skip, take=take)
        return await self._client.request(spec, self._RESULT_PAGE)

    async def batch_items(
        self,
        batch_id: str,
        *,
        skip: int | None = None,
        take: int | None = None,
        status: str | None = None,
    ) -> Items:
        spec = _specs.batch_items(self._BATCH_BASE, batch_id, skip=skip, take=take, status=status)
        return await self._client.request(spec, self._ITEM_PAGE)

    async def cancel_batch(self, batch_id: str) -> BatchCancelResult:
        spec = _specs.batch_cancel(self._BATCH_BASE, batch_id)
        return await self._client.request(spec, BatchCancelResult)

    async def _wait(
        self,
        submitted: Any,
        interval_seconds: float,
        timeout_seconds: float,
        on_poll: Callable[[P], None] | None,
    ) -> P:
        batch_id = _batch_id(submitted)
        return await poll_until_async(
            lambda: self.get_batch(batch_id),
            lambda b: b.is_terminal is True,
            _status,
            interval_seconds=interval_seconds,
            timeout_seconds=timeout_seconds,
            on_poll=on_poll,
        )
