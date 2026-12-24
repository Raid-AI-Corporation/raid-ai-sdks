"""Document analysis — one upload returns both a document-level forensics verdict and
per-page tampering / AI-generation results. Asynchronous: analyze, then poll."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from .. import _specs
from .._core import BinaryResponse
from .._poll import poll_until, poll_until_async
from ..files import FileInput
from ..models import (
    TERMINAL_DOCUMENT_STATUSES,
    BatchSubmitResponse,
    DocumentAnalysis,
    DocumentAnalysisCreditInfo,
    DocumentBatchItemPage,
    DocumentBatchProgress,
    DocumentBatchResultPage,
    DocumentType,
)
from ._batch import AsyncBatchMixin, BatchMixin

if TYPE_CHECKING:
    from ..aio import AsyncRaidClient
    from ..client import RaidClient

_ANALYSES = TypeAdapter(list[DocumentAnalysis])

#: A full analysis runs for minutes, so the poll budget is far longer than the other
#: modalities' 5 minutes. Raise it with ``timeout_seconds`` for long documents.
DEFAULT_ANALYZE_TIMEOUT_SECONDS = 900.0


def _is_done(analysis: DocumentAnalysis) -> bool:
    """True once an analysis will not change again."""
    return analysis.status in TERMINAL_DOCUMENT_STATUSES


def _doc_type(doc_type: DocumentType | str | None) -> str | None:
    return doc_type.value if isinstance(doc_type, DocumentType) else doc_type


def _batch_spec(
    files: list[FileInput],
    doc_type: DocumentType | str | None,
    doc_types: list[DocumentType | str] | None,
    extract_data: bool | None,
    external_id: str | None,
) -> _specs.RequestSpec:
    return _specs.document_submit_batch(
        files,
        doc_type=_doc_type(doc_type),
        doc_types=[_doc_type(t) or "" for t in doc_types] if doc_types else None,
        extract_data=extract_data,
        external_id=external_id,
    )


class Documents(BatchMixin[DocumentBatchProgress, DocumentBatchResultPage, DocumentBatchItemPage]):
    _BATCH_BASE = "/api/app/document-analysis"
    _PROGRESS = DocumentBatchProgress
    _RESULT_PAGE = DocumentBatchResultPage
    _ITEM_PAGE = DocumentBatchItemPage

    def __init__(self, client: RaidClient) -> None:
        self._client = client

    def submit_batch(
        self,
        files: list[FileInput],
        *,
        doc_type: DocumentType | str | None = None,
        doc_types: list[DocumentType | str] | None = None,
        extract_data: bool | None = None,
        external_id: str | None = None,
    ) -> BatchSubmitResponse:
        """Queue documents for the full analysis in a later scheduled window, at the batch rate.

        Requires the ``document-image`` scope and batch mode enabled for the account. Returns
        immediately with a batch id -- **no verdicts**. Every file is validated first, then
        credits are deducted on acceptance; a document that produces no usable output is
        refunded. One request must stay under 31 MB, so split a large set into several batches.

        ``doc_type`` applies to the whole batch; ``doc_types`` gives one type per file, in file
        order, for a mixed batch (an empty entry falls back to ``doc_type``, then to automatic
        classification). Results (:meth:`batch_results`) carry the headline verdict and the
        ``job_id`` of the full analysis -- fetch :meth:`get` with it for the per-page detail.
        """
        spec = _batch_spec(files, doc_type, doc_types, extract_data, external_id)
        return self._client.request(spec, BatchSubmitResponse)

    def submit_batch_and_wait(
        self,
        files: list[FileInput],
        *,
        doc_type: DocumentType | str | None = None,
        doc_types: list[DocumentType | str] | None = None,
        extract_data: bool | None = None,
        external_id: str | None = None,
        interval_seconds: float = 3.0,
        timeout_seconds: float = DEFAULT_ANALYZE_TIMEOUT_SECONDS,
        on_poll: Callable[[DocumentBatchProgress], None] | None = None,
    ) -> DocumentBatchProgress:
        """Queue a batch and poll until it is terminal. **Rarely what you want**: a batch can take
        hours, so prefer :meth:`submit_batch`, persist the id, and collect results later."""
        submitted = self.submit_batch(
            files,
            doc_type=doc_type,
            doc_types=doc_types,
            extract_data=extract_data,
            external_id=external_id,
        )
        return self._wait(submitted, interval_seconds, timeout_seconds, on_poll)

    def analyze(
        self,
        file: FileInput,
        *,
        doc_type: DocumentType | str | None = None,
        extract_data: bool | None = None,
    ) -> DocumentAnalysis:
        """Upload a PDF or image for analysis. Requires the ``document-image`` scope.

        ``extract_data`` controls whether the document's data is also extracted and checked
        when ``doc_type`` is one of the extractable types (``commercial_registry``,
        ``tax_card``, ``utility_bill``). Defaults to on server-side; pass ``False`` to skip
        it for this upload. Ignored for every other type.

        Returns the analysis record whether the server finished inside its wait budget or
        not — the shape is identical either way, so check ``status`` (usually
        ``processing``) and poll :meth:`get` with ``id``. Never re-upload to "retry" a
        still-running analysis: the record already exists, and a second upload is a second
        charge.
        """
        spec = _specs.document_analyze(file, _doc_type(doc_type), extract_data)
        return self._client.request(spec, DocumentAnalysis)

    def get(self, analysis_id: str) -> DocumentAnalysis:
        """Fetch one analysis. ``pages`` grows and ``verdict`` fills in as it progresses."""
        return self._client.request(_specs.document_get(analysis_id), DocumentAnalysis)

    def status(self, analysis_ids: list[str]) -> list[DocumentAnalysis]:
        """Fetch up to 50 analyses in one call — one request per polling tick when you track
        several documents. Each entry has the shape :meth:`get` returns. Ids that are not found
        are left out rather than failing the call, so compare the returned ids with yours."""
        return _ANALYSES.validate_python(
            self._client.request(_specs.document_status(analysis_ids)) or []
        )

    def report_pdf(self, analysis_id: str) -> BinaryResponse:
        """Download a finished analysis as a PDF case report (``application/pdf``).

        It carries the verdict, risk level, summary, which checks passed or flagged, the issues
        with their pages and suggested next steps. Answers 404 while the analysis is still
        running, and for one that has no case summary (a failed analysis, or one completed
        before case reports existed).
        """
        return self._client.request(_specs.document_report_pdf(analysis_id))

    def analyze_and_wait(
        self,
        file: FileInput,
        *,
        doc_type: DocumentType | str | None = None,
        extract_data: bool | None = None,
        interval_seconds: float = 3.0,
        timeout_seconds: float = DEFAULT_ANALYZE_TIMEOUT_SECONDS,
        on_poll: Callable[[DocumentAnalysis], None] | None = None,
    ) -> DocumentAnalysis:
        """Upload a document and poll until it is ``completed`` or ``failed``.

        Terminal means the verdict is final. Data extraction finishes after the verdict, so
        ``data_status`` may still be ``pending`` on the returned record — keep polling
        :meth:`get` if you need the extracted data.
        """
        submitted = self.analyze(file, doc_type=doc_type, extract_data=extract_data)
        # The upload may already have come back terminal — don't spend a poll to learn that.
        if _is_done(submitted):
            if on_poll is not None:
                on_poll(submitted)
            return submitted
        return poll_until(
            lambda: self.get(str(submitted.id)),
            _is_done,
            lambda a: a.status.value,
            interval_seconds=interval_seconds,
            timeout_seconds=timeout_seconds,
            on_poll=on_poll,
        )

    def page_image(self, analysis_id: str, page_number: int) -> BinaryResponse:
        """Fetch the rendered raster for one page (``image/png``).

        These are the exact pixels a page's ``edited_regions`` coordinates are measured
        against, so region boxes can be drawn on it directly. Available while the page's
        ``has_image`` is true.
        """
        return self._client.request(_specs.document_page_image(analysis_id, page_number))

    def evidence(
        self,
        analysis_id: str,
        *,
        feature: str,
        page: int | None = None,
        redaction: str | None = None,
    ) -> BinaryResponse:
        """Fetch one forensics evidence raster for a feature lane and page.

        ``feature`` is ``tampering``, ``consistency`` or ``anomaly``. The storage URI is
        resolved server-side from this analysis's own verdict — a crop is addressed by lane
        and page, never by URI.
        """
        return self._client.request(
            _specs.document_evidence(analysis_id, feature, page, redaction)
        )

    def credit_info(self) -> DocumentAnalysisCreditInfo:
        """Read the live credit balance and upload constraints.

        Call it before a batch instead of hard-coding the defaults — the size ceilings,
        batch limit and concurrency are server-side settings and can change without an
        SDK release.
        """
        return self._client.request(_specs.document_credit_info(), DocumentAnalysisCreditInfo)


class AsyncDocuments(
    AsyncBatchMixin[DocumentBatchProgress, DocumentBatchResultPage, DocumentBatchItemPage]
):
    _BATCH_BASE = "/api/app/document-analysis"
    _PROGRESS = DocumentBatchProgress
    _RESULT_PAGE = DocumentBatchResultPage
    _ITEM_PAGE = DocumentBatchItemPage

    def __init__(self, client: AsyncRaidClient) -> None:
        self._client = client

    async def submit_batch(
        self,
        files: list[FileInput],
        *,
        doc_type: DocumentType | str | None = None,
        doc_types: list[DocumentType | str] | None = None,
        extract_data: bool | None = None,
        external_id: str | None = None,
    ) -> BatchSubmitResponse:
        spec = _batch_spec(files, doc_type, doc_types, extract_data, external_id)
        return await self._client.request(spec, BatchSubmitResponse)

    async def submit_batch_and_wait(
        self,
        files: list[FileInput],
        *,
        doc_type: DocumentType | str | None = None,
        doc_types: list[DocumentType | str] | None = None,
        extract_data: bool | None = None,
        external_id: str | None = None,
        interval_seconds: float = 3.0,
        timeout_seconds: float = DEFAULT_ANALYZE_TIMEOUT_SECONDS,
        on_poll: Callable[[DocumentBatchProgress], None] | None = None,
    ) -> DocumentBatchProgress:
        submitted = await self.submit_batch(
            files,
            doc_type=doc_type,
            doc_types=doc_types,
            extract_data=extract_data,
            external_id=external_id,
        )
        return await self._wait(submitted, interval_seconds, timeout_seconds, on_poll)

    async def analyze(
        self,
        file: FileInput,
        *,
        doc_type: DocumentType | str | None = None,
        extract_data: bool | None = None,
    ) -> DocumentAnalysis:
        spec = _specs.document_analyze(file, _doc_type(doc_type), extract_data)
        return await self._client.request(spec, DocumentAnalysis)

    async def get(self, analysis_id: str) -> DocumentAnalysis:
        return await self._client.request(_specs.document_get(analysis_id), DocumentAnalysis)

    async def status(self, analysis_ids: list[str]) -> list[DocumentAnalysis]:
        raw = await self._client.request(_specs.document_status(analysis_ids))
        return _ANALYSES.validate_python(raw or [])

    async def report_pdf(self, analysis_id: str) -> BinaryResponse:
        return await self._client.request(_specs.document_report_pdf(analysis_id))

    async def analyze_and_wait(
        self,
        file: FileInput,
        *,
        doc_type: DocumentType | str | None = None,
        extract_data: bool | None = None,
        interval_seconds: float = 3.0,
        timeout_seconds: float = DEFAULT_ANALYZE_TIMEOUT_SECONDS,
        on_poll: Callable[[DocumentAnalysis], None] | None = None,
    ) -> DocumentAnalysis:
        submitted = await self.analyze(file, doc_type=doc_type, extract_data=extract_data)
        if _is_done(submitted):
            if on_poll is not None:
                on_poll(submitted)
            return submitted
        return await poll_until_async(
            lambda: self.get(str(submitted.id)),
            _is_done,
            lambda a: a.status.value,
            interval_seconds=interval_seconds,
            timeout_seconds=timeout_seconds,
            on_poll=on_poll,
        )

    async def page_image(self, analysis_id: str, page_number: int) -> BinaryResponse:
        return await self._client.request(_specs.document_page_image(analysis_id, page_number))

    async def evidence(
        self,
        analysis_id: str,
        *,
        feature: str,
        page: int | None = None,
        redaction: str | None = None,
    ) -> BinaryResponse:
        return await self._client.request(
            _specs.document_evidence(analysis_id, feature, page, redaction)
        )

    async def credit_info(self) -> DocumentAnalysisCreditInfo:
        return await self._client.request(
            _specs.document_credit_info(), DocumentAnalysisCreditInfo
        )
