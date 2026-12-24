"""Retry safety, path encoding, redirects, Retry-After bounds and base URL checks."""

from __future__ import annotations

import httpx
import pytest

from conftest import async_client, make_response, sync_client
from raidxai import RaidApiError, RaidClient
from raidxai._core import MAX_RETRY_AFTER_SECONDS, retry_after_seconds
from raidxai._specs import factcheck_cancel, factcheck_get_job, video_cancel, video_get_job


def _counting(response_or_exc):
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if isinstance(response_or_exc, Exception):
            raise response_or_exc
        return response_or_exc

    return calls, handler


# ── POST never retries once it may have been sent ─────────────────────────────
@pytest.mark.parametrize(
    "outcome",
    [
        httpx.Response(503),
        httpx.ReadTimeout("read timed out"),
        httpx.RemoteProtocolError("server disconnected"),
    ],
)
def test_post_is_not_retried_after_send(outcome):
    calls, handler = _counting(outcome)
    with pytest.raises(RaidApiError):
        sync_client(handler, max_retries=3).images.process_from_url("https://x/y.jpg")
    assert calls["n"] == 1


@pytest.mark.parametrize(
    "outcome",
    [httpx.Response(429, headers={"retry-after": "0"}), httpx.ConnectError("refused")],
)
def test_post_retries_429_and_connect_errors(outcome):
    calls, handler = _counting(outcome)
    with pytest.raises(RaidApiError):
        sync_client(handler, max_retries=1).images.process_from_url("https://x/y.jpg")
    assert calls["n"] == 2


async def test_async_post_is_not_retried_after_read_timeout():
    calls, handler = _counting(httpx.ReadTimeout("read timed out"))
    with pytest.raises(RaidApiError):
        await async_client(handler, max_retries=3).images.process_from_url("https://x/y.jpg")
    assert calls["n"] == 1


def test_get_still_retries_read_timeout():
    calls, handler = _counting(httpx.ReadTimeout("read timed out"))
    client = sync_client(handler, max_retries=1)
    with pytest.raises(RaidApiError):
        client.video.list_jobs()
    assert calls["n"] == 2


# ── job ids are one encoded path segment ──────────────────────────────────────
@pytest.mark.parametrize(
    "build", [video_get_job, video_cancel, factcheck_get_job, factcheck_cancel]
)
def test_job_paths_encode_the_id(build):
    path = build("a/b?c=d#e").path
    assert "a%2Fb%3Fc%3Dd%23e" in path
    assert "?" not in path and "#" not in path


@pytest.mark.parametrize("build", [video_get_job, factcheck_cancel])
@pytest.mark.parametrize("job_id", ["..", "."])
def test_dot_segment_ids_are_refused(build, job_id):
    with pytest.raises(ValueError):
        build(job_id)


def test_traversal_id_reaches_the_server_as_one_segment():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.raw_path.decode()
        return make_response(404, {"error": {"code": "x", "message": "nope"}})

    with pytest.raises(RaidApiError):
        sync_client(handler).video.get_job("../../admin")
    assert seen["path"] == "/api/app/video-forensics/jobs/..%2F..%2Fadmin"


# ── redirects are not followed ────────────────────────────────────────────────
def test_redirect_is_not_followed():
    hosts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        hosts.append(req.url.host)
        return httpx.Response(302, headers={"location": "https://evil.example.test/steal"})

    with pytest.raises(RaidApiError) as exc:
        sync_client(handler).video.list_jobs()
    assert exc.value.status == 302
    assert hosts == ["api.example.test"]


# ── Retry-After is bounded ────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("5", 5.0),
        ("99999", MAX_RETRY_AFTER_SECONDS),
        ("inf", None),
        ("nan", None),
        ("-3", None),
        ("Fri, 01 Jan 9999 00:00:00 GMT", MAX_RETRY_AFTER_SECONDS),
    ],
)
def test_retry_after_is_bounded(header, expected):
    assert retry_after_seconds(httpx.Response(429, headers={"retry-after": header})) == expected


# ── base URL must be https outside localhost ──────────────────────────────────
@pytest.mark.parametrize("url", ["http://api.example.test", "ftp://api.example.test", "api.x"])
def test_plain_http_base_url_is_refused(url):
    with pytest.raises(ValueError, match="https"):
        RaidClient(api_key="k", base_url=url)


@pytest.mark.parametrize(
    "url", ["http://localhost:44300", "http://127.0.0.1:8080/", "http://[::1]:8080"]
)
def test_http_localhost_is_allowed(url):
    RaidClient(api_key="k", base_url=url).close()


def test_repr_does_not_leak_the_key():
    client = RaidClient(api_key="secret-key-123", base_url="https://api.example.test")
    assert "secret-key-123" not in repr(client)
    assert "secret-key-123" not in str(client)
    client.close()
