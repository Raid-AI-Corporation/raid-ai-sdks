"""Asynchronous Raid AI client."""

from __future__ import annotations

import asyncio
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from ._core import (
    RequestSpec,
    backoff_seconds,
    build_headers,
    check_base_url,
    check_upload_url,
    is_retryable_error,
    is_retryable_status,
    parse_response,
    retry_delay,
    storage_error,
    strip_auth,
)
from .client import DEFAULT_BASE_URL, DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT_SECONDS
from .errors import RaidApiError
from .resources.audio import AsyncAudio
from .resources.documents import AsyncDocuments
from .resources.fact_checking import AsyncFactChecking
from .resources.images import AsyncImages
from .resources.video import AsyncVideo

TModel = TypeVar("TModel", bound=BaseModel)


class AsyncRaidClient:
    """Asynchronous client for the Raid AI detection API.

    ::

        from raidxai import AsyncRaidClient, FileInput

        async with AsyncRaidClient(api_key="<your-api-key>") as raid:
            res = await raid.images.process(FileInput.from_path("photo.jpg"))
            print(res.images[0].verdict)
    """

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        auth_header: str = "bearer",
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise ValueError(
                "AsyncRaidClient: api_key is required (your developer token)."
            )
        self._max_retries = max_retries
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            base_url=check_base_url(base_url or DEFAULT_BASE_URL),
            headers=build_headers(api_key, auth_header),
            timeout=timeout,
            transport=transport,
        )

        self.images = AsyncImages(self)
        self.audio = AsyncAudio(self)
        self.video = AsyncVideo(self)
        self.documents = AsyncDocuments(self)
        self.fact_checking = AsyncFactChecking(self)

    async def request(self, spec: RequestSpec, model: type[TModel] | None = None) -> Any:
        """Execute ``spec`` with retries; parse into ``model`` when given."""
        attempts = self._max_retries + 1
        last_exc: Exception | None = None

        for attempt in range(1, attempts + 1):
            try:
                # Never follow a redirect: it would carry the API key to wherever it points.
                response = await self._http.request(
                    spec.method, spec.path, follow_redirects=False, **spec.httpx_kwargs()
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < attempts and is_retryable_error(exc, spec.method):
                    await asyncio.sleep(backoff_seconds(attempt))
                    continue
                raise RaidApiError(0, f"Request to {spec.path} failed: {exc}", body=exc) from exc

            if is_retryable_status(response.status_code, spec.method) and attempt < attempts:
                await asyncio.sleep(retry_delay(response, attempt))
                continue

            parsed = parse_response(response, spec.path, binary=spec.binary)
            return model.model_validate(parsed) if model is not None else parsed

        raise RaidApiError(
            0, f"Request to {spec.path} failed after {attempts} attempts", body=last_exc
        )

    async def _put_to_storage(
        self, url: str, content: bytes, headers: dict[str, str]
    ) -> httpx.Response:
        """One ``PUT`` to a direct-upload storage URL.

        The URL is its own credential, so the request carries no API key (the client's default
        auth headers are stripped), never follows a redirect, and a transport error is reported
        without the URL.
        """
        request = strip_auth(
            self._http.build_request("PUT", check_upload_url(url), content=content, headers=headers)
        )
        try:
            return await self._http.send(request, follow_redirects=False)
        except (httpx.TimeoutException, httpx.TransportError):
            raise storage_error(0) from None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncRaidClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
