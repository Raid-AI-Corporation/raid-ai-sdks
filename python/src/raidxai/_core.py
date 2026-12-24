"""Transport-agnostic request plumbing shared by the sync and async clients.

A :class:`RequestSpec` is a pure description of one HTTP call (built by the
functions in ``_specs.py``). The sync and async clients each know how to execute
a spec with retries; everything else — header/URL building, response parsing,
error mapping, backoff math — lives here so both paths behave identically.
"""

from __future__ import annotations

import json as _json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .errors import RaidApiError, extract_error

# A multipart file part: (field_name, (filename, data, content_type)).
FilePart = tuple[str, tuple[str, bytes, str]]


@dataclass(frozen=True)
class BinaryResponse:
    """A raw-bytes response — the document page rasters and evidence crops."""

    data: bytes
    #: The response's ``Content-Type``, e.g. ``image/png``.
    content_type: str


@dataclass
class RequestSpec:
    method: str
    path: str
    json: Any = None
    #: Form fields; a list value repeats the field once per entry.
    data: dict[str, str | list[str]] = field(default_factory=dict)
    files: list[FilePart] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    #: Expect raw bytes rather than JSON — resolves to a :class:`BinaryResponse`.
    binary: bool = False

    def __post_init__(self) -> None:
        # Percent-encoding leaves "." and ".." intact, and the URL layer resolves them,
        # so an id of ".." would silently retarget the call at a parent route.
        if any(segment in (".", "..") for segment in self.path.split("/")):
            raise ValueError(f"Invalid path segment in {self.path!r}")

    def httpx_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if self.binary:
            # A binary endpoint still answers errors as JSON, so accept both rather than
            # narrowing to one image type.
            kwargs["headers"] = {"Accept": "*/*"}
        if self.files:
            kwargs["files"] = self.files
            if self.data:
                kwargs["data"] = self.data
        elif self.json is not None:
            kwargs["json"] = self.json
        if self.params:
            kwargs["params"] = {k: v for k, v in self.params.items() if v is not None}
        return kwargs


def build_headers(api_key: str, auth_header: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if auth_header == "x-api-key":
        headers["X-Api-Key"] = api_key
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


#: Methods safe to resend after an unknown outcome. A POST uploads or submits, and a
#: second send can be a second charge, so it never retries once it may have been sent.
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "DELETE"})

#: Upper bound on a server-supplied ``Retry-After``, in seconds.
MAX_RETRY_AFTER_SECONDS = 60.0

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def check_base_url(base_url: str) -> str:
    """Strip a trailing slash and refuse plain ``http`` outside localhost."""
    url = base_url.rstrip("/")
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS:
        return url
    raise ValueError(
        f"base_url must be an https URL (plain http is allowed only for localhost): {base_url!r}"
    )


def check_upload_url(url: str) -> str:
    """A direct-upload URL must be ``https`` (plain ``http`` only on loopback, for testing).

    The URL is the upload's credential, so it never appears in the error.
    """
    parts = urlsplit(url)
    if parts.hostname and (
        parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS)
    ):
        return url
    raise ValueError("Refusing to upload to a non-https URL returned by the API")


def strip_auth(request: httpx.Request) -> httpx.Request:
    """Drop every credential the client adds by default, for a request to a storage URL."""
    for name in ("authorization", "x-api-key", "cookie"):
        request.headers.pop(name, None)
    return request


#: The most one request to the API may carry, all files and form fields included. A larger
#: file goes through the direct upload flow instead (``images.process`` / ``audio.process`` do
#: that for you).
MAX_REQUEST_BYTES = 30_000_000

#: Storage attempts for one file: the first send plus resumes after a dropped connection.
STORAGE_ATTEMPTS = 8


def resume_offset(range_header: str | None) -> int:
    """Next byte to send, from a ``308``'s ``Range: bytes=0-N`` (no header: nothing was kept)."""
    if range_header and range_header.startswith("bytes=0-"):
        try:
            return int(range_header[len("bytes=0-") :]) + 1
        except ValueError:
            return 0
    return 0


def storage_error(status: int) -> RaidApiError:
    """A failed storage send. Never carries the URL or the transport error, which can echo it."""
    if status == 0:
        return RaidApiError(0, "Upload to storage failed: the connection was lost or timed out")
    return RaidApiError(status, f"Upload to storage failed with HTTP {status}")


def explain_upload_unavailable(err: RaidApiError, file_name: str) -> RaidApiError:
    """Reword ``UPLOAD:UNAVAILABLE``: the account takes no direct uploads, so the file is too
    large for it."""
    if err.code != "UPLOAD:UNAVAILABLE":
        return err
    return RaidApiError(
        err.status,
        f"{file_name} is too large to send in one request ({MAX_REQUEST_BYTES:,} bytes), "
        "and direct uploads are not available on this account. Send a smaller file.",
        code=err.code,
        body=err.body,
        request_id=err.request_id,
    )


def is_retryable_status(status: int, method: str = "GET") -> bool:
    """429 always retries (the request was refused); a 5xx only on an idempotent method."""
    return status == 429 or (status >= 500 and method.upper() in IDEMPOTENT_METHODS)


def is_retryable_error(exc: Exception, method: str = "GET") -> bool:
    """Transport errors retry on idempotent methods. A POST retries only when the
    request never left (connection refused, DNS failure, connect or pool timeout)."""
    if method.upper() in IDEMPOTENT_METHODS:
        return True
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def backoff_seconds(attempt: int) -> float:
    """0.5s, 1s, 2s, … (attempt is 1-based)."""
    return 0.5 * (2 ** (attempt - 1))


def retry_after_seconds(response: httpx.Response) -> float | None:
    """Parse a ``Retry-After`` header — either delta-seconds or an HTTP-date.

    Returns ``None`` when absent, unparseable, negative or not finite; ``0.0`` is a
    valid "retry now" value and is preserved (callers must not treat it as falsy).
    The result is capped at :data:`MAX_RETRY_AFTER_SECONDS`.
    """
    header = response.headers.get("retry-after")
    if not header:
        return None
    try:
        seconds = float(header)
    except ValueError:
        # HTTP-date form, e.g. "Wed, 16 Jul 2026 12:00:05 GMT" (sent by many proxies/CDNs).
        try:
            when = parsedate_to_datetime(header)
        except (TypeError, ValueError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def retry_delay(response: httpx.Response, attempt: int) -> float:
    """The delay before a retry: the server's ``Retry-After`` if given, else backoff.

    Uses an explicit ``None`` check so a ``Retry-After: 0`` (retry immediately) is honored
    rather than falling through to exponential backoff.
    """
    after = retry_after_seconds(response)
    return after if after is not None else backoff_seconds(attempt)


def parse_response(response: httpx.Response, path: str, *, binary: bool = False) -> Any:
    """Return the parsed body, or raise :class:`RaidApiError` on a non-2xx.

    With ``binary`` the success path returns a :class:`BinaryResponse` and the bytes are
    never decoded as text; a failure still falls through to the JSON error mapping below,
    so error handling is identical either way.
    """
    request_id = response.headers.get("request-id") or response.headers.get("x-request-id")

    if response.status_code == 204:
        return None

    if binary and response.is_success:
        return BinaryResponse(
            data=response.content,
            content_type=response.headers.get("content-type", "application/octet-stream"),
        )

    text = response.text
    parsed: Any = text
    if "application/json" in response.headers.get("content-type", "") and text:
        try:
            parsed = _json.loads(text)
        except ValueError:
            parsed = text

    if not response.is_success:
        message, code = extract_error(parsed)
        raise RaidApiError(
            response.status_code,
            message or f"API error {response.status_code}: {response.reason_phrase}",
            code=code,
            body=parsed,
            request_id=request_id,
        )

    return parsed
