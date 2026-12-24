"""Voice analysis — detect AI-generated / cloned voices, plus optional transcription.

``detection_confidence`` on the response is confidence in the verdict that was reported,
measured as distance past the decision boundary — NOT the probability that the audio is
AI-generated. ``0.5`` means the clip landed on the boundary itself, and the opposite verdict's
confidence is not ``1 - detection_confidence``.

``metadata`` is typed as :class:`~raidxai.models.VoiceDetectionDetails` for the detection
workflow. Which detector runs is chosen per account by the Raid AI platform — there is no
selector on the request — and every field is optional. The number to show a user is
``metadata.score`` (a percentile against the detector's own genuine speech, valid when
``score_basis`` says so); ``metadata.p_fake`` is a raw ranking, not a probability, and must not
be shown as a percentage. ``metadata.provider`` names the detector that produced the verdict, as
an open string. Keys the spec leaves untyped are kept on ``metadata.model_extra``.

The response's ``workflow_type`` is the workflow's *name* (``"AiDetectionOnly"``) even though the
request takes the number from :class:`VoiceWorkflow`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from .. import _specs
from ..files import FileInput, needs_direct_upload
from ..models import (
    AudioBatchItemPage,
    AudioBatchProgress,
    AudioBatchResultPage,
    AudioBatchSubmitResponse,
    VoiceAnalysisCreditInfo,
    VoiceAnalysisResponse,
)
from ._batch import AsyncBatchMixin, BatchMixin
from ._upload import AsyncDirectUploadMixin, DirectUploadMixin

if TYPE_CHECKING:
    from ..aio import AsyncRaidClient
    from ..client import RaidClient


class VoiceWorkflow:
    """Voice workflow selector (mirrors the API's ``input.WorkflowType``)."""

    TRANSCRIPTION_ONLY = 1
    INTELLIGENCE_ONLY = 2
    COMBINED = 3
    AI_DETECTION_ONLY = 4  # default


class Audio(
    BatchMixin[AudioBatchProgress, AudioBatchResultPage, AudioBatchItemPage], DirectUploadMixin
):
    _BATCH_BASE = "/api/app/voice-analysis"
    _UPLOAD_BASE = "/api/app/voice-analysis"
    _PROGRESS = AudioBatchProgress
    _RESULT_PAGE = AudioBatchResultPage
    _ITEM_PAGE = AudioBatchItemPage

    def __init__(self, client: RaidClient) -> None:
        self._client = client

    def submit_batch(
        self, files: list[FileInput], *, external_id: str | None = None
    ) -> AudioBatchSubmitResponse:
        """Queue audio files for AI voice detection in a later scheduled window, at the batch rate
        per started minute of audio.

        Requires the ``audio`` scope and batch mode enabled for the account. Returns immediately
        with a batch id -- **no verdicts**. Every file is validated and measured first, then
        credits are deducted on acceptance (``credits_charged``, at ``credits_per_minute``) and
        refunded for any file that ultimately fails. Turnaround is up
        to a full processing window, so never put this where a person is waiting.

        Results (:meth:`batch_results`) carry ``verdict`` (``real`` / ``fake``) and
        ``confidence`` -- confidence in the stated verdict, not the probability that the voice
        is AI-generated.
        """
        spec = _specs.audio_submit_batch(files, external_id=external_id)
        return self._client.request(spec, AudioBatchSubmitResponse)

    def submit_batch_and_wait(
        self,
        files: list[FileInput],
        *,
        external_id: str | None = None,
        interval_seconds: float = 3.0,
        timeout_seconds: float = 300.0,
        on_poll: Callable[[AudioBatchProgress], None] | None = None,
    ) -> AudioBatchProgress:
        """Queue a batch and poll until it is terminal. **Rarely what you want**: a batch can take
        hours, so prefer :meth:`submit_batch`, persist the id, and collect results later."""
        submitted = self.submit_batch(files, external_id=external_id)
        return self._wait(submitted, interval_seconds, timeout_seconds, on_poll)

    def process(
        self,
        file: FileInput,
        *,
        workflow_type: int | None = None,
        text_input: str | None = None,
        context_hints: str | None = None,
        source_url: str | None = None,
    ) -> VoiceAnalysisResponse:
        """Analyze an audio file. Requires the ``audio`` scope.

        AI voice detection is charged per started minute of audio, measured from the file. The
        file must fit the account's ``max_file_size_mb`` (see :meth:`credit_info`). A file larger
        than one request can carry (``MAX_REQUEST_BYTES``) is sent straight to storage with the
        direct upload flow and then analyzed; the result and the credits are the same either
        way. Raise the client ``timeout`` for very large files.
        """
        if needs_direct_upload([file]):
            return self._run(
                [file],
                lambda ids: self.process_uploaded(
                    ids[0],
                    workflow_type=workflow_type,
                    text_input=text_input,
                    context_hints=context_hints,
                    source_url=source_url,
                ),
            )
        spec = _specs.audio_process(file, workflow_type, text_input, context_hints, source_url)
        return self._client.request(spec, VoiceAnalysisResponse)

    def process_uploaded(
        self,
        upload_id: str,
        *,
        workflow_type: int | None = None,
        text_input: str | None = None,
        context_hints: str | None = None,
        source_url: str | None = None,
    ) -> VoiceAnalysisResponse:
        """Direct upload, step 3: analyze a finished upload (from :meth:`upload`).

        Same checks, credits and response as :meth:`process`. Each upload is analyzed once; a
        refused call charges nothing and leaves the upload usable until it expires.
        """
        spec = _specs.audio_process_uploaded(
            upload_id, workflow_type, text_input, context_hints, source_url
        )
        return self._client.request(spec, VoiceAnalysisResponse)

    def process_from_url(
        self,
        url: str,
        *,
        workflow_type: int | None = None,
        text_input: str | None = None,
        context_hints: str | None = None,
    ) -> VoiceAnalysisResponse:
        """Analyze audio fetched from a public URL."""
        spec = _specs.audio_process_from_url(url, workflow_type, text_input, context_hints)
        return self._client.request(spec, VoiceAnalysisResponse)

    def credit_info(self) -> VoiceAnalysisCreditInfo:
        """Read the credit balance and the live audio limits: what each workflow costs, which ones
        the balance currently covers, max file size and the batch tier's rate and limits.

        AI detection is priced per started minute: a clip costs
        ``ceil(seconds / 60) * ai_detection_cost_per_minute`` (``batch_credit_cost_per_minute``
        on the batch tier). Read these rather than hard-coding the defaults — they are account
        settings and can change without an SDK release. Requires the ``audio`` scope.
        """
        return self._client.request(_specs.audio_credit_info(), VoiceAnalysisCreditInfo)


class AsyncAudio(
    AsyncBatchMixin[AudioBatchProgress, AudioBatchResultPage, AudioBatchItemPage],
    AsyncDirectUploadMixin,
):
    _BATCH_BASE = "/api/app/voice-analysis"
    _UPLOAD_BASE = "/api/app/voice-analysis"
    _PROGRESS = AudioBatchProgress
    _RESULT_PAGE = AudioBatchResultPage
    _ITEM_PAGE = AudioBatchItemPage

    def __init__(self, client: AsyncRaidClient) -> None:
        self._client = client

    async def submit_batch(
        self, files: list[FileInput], *, external_id: str | None = None
    ) -> AudioBatchSubmitResponse:
        spec = _specs.audio_submit_batch(files, external_id=external_id)
        return await self._client.request(spec, AudioBatchSubmitResponse)

    async def submit_batch_and_wait(
        self,
        files: list[FileInput],
        *,
        external_id: str | None = None,
        interval_seconds: float = 3.0,
        timeout_seconds: float = 300.0,
        on_poll: Callable[[AudioBatchProgress], None] | None = None,
    ) -> AudioBatchProgress:
        submitted = await self.submit_batch(files, external_id=external_id)
        return await self._wait(submitted, interval_seconds, timeout_seconds, on_poll)

    async def process(
        self,
        file: FileInput,
        *,
        workflow_type: int | None = None,
        text_input: str | None = None,
        context_hints: str | None = None,
        source_url: str | None = None,
    ) -> VoiceAnalysisResponse:
        if needs_direct_upload([file]):
            return await self._run(
                [file],
                lambda ids: self.process_uploaded(
                    ids[0],
                    workflow_type=workflow_type,
                    text_input=text_input,
                    context_hints=context_hints,
                    source_url=source_url,
                ),
            )
        spec = _specs.audio_process(file, workflow_type, text_input, context_hints, source_url)
        return await self._client.request(spec, VoiceAnalysisResponse)

    async def process_uploaded(
        self,
        upload_id: str,
        *,
        workflow_type: int | None = None,
        text_input: str | None = None,
        context_hints: str | None = None,
        source_url: str | None = None,
    ) -> VoiceAnalysisResponse:
        spec = _specs.audio_process_uploaded(
            upload_id, workflow_type, text_input, context_hints, source_url
        )
        return await self._client.request(spec, VoiceAnalysisResponse)

    async def process_from_url(
        self,
        url: str,
        *,
        workflow_type: int | None = None,
        text_input: str | None = None,
        context_hints: str | None = None,
    ) -> VoiceAnalysisResponse:
        spec = _specs.audio_process_from_url(url, workflow_type, text_input, context_hints)
        return await self._client.request(spec, VoiceAnalysisResponse)

    async def credit_info(self) -> VoiceAnalysisCreditInfo:
        return await self._client.request(_specs.audio_credit_info(), VoiceAnalysisCreditInfo)
