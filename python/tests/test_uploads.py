"""Direct uploads for large files, batch items, document status and the case report."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from conftest import TEST_BASE_URL, async_client, make_response, sync_client
from raidxai import MAX_REQUEST_BYTES, FileInput, RaidApiError
from raidxai.resources import _upload

STORAGE = "https://storage.example.test/session/abc"
UPLOAD_ID = "5b0d7c1e-2f3a-4b5c-8d9e-0a1b2c3d4e5f"
IMAGE_RESPONSE = {
    "images": [],
    "totalCreditsUsed": 0,
    "totalProcessingTimeMs": 0,
    "isSuccessful": True,
    "hasDetailedReport": False,
}
AUDIO_RESPONSE = {
    "isSuccessful": True,
    "workflowType": "AiDetectionOnly",
    "processingTimeMs": 1,
    "creditsUsed": 1,
}

Handler = Callable[[httpx.Request], httpx.Response]


def session(url: str = STORAGE) -> httpx.Response:
    return make_response(
        200, {"uploadId": UPLOAD_ID, "uploadUrl": url, "expiresAt": "2026-12-17T10:00:00Z"}
    )


def api(calls: list[httpx.Request], **overrides: Handler) -> Handler:
    """Happy path for every direct-upload route; override one by its key."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        url = str(request.url)
        key = "storage" if url.startswith(STORAGE) else request.url.path.rsplit("/", 1)[-1]
        if key in overrides:
            return overrides[key](request)
        if key == "storage":
            return httpx.Response(200)
        if key == "uploads":
            return session()
        if request.method == "DELETE":
            return httpx.Response(204)
        body = AUDIO_RESPONSE if "voice-analysis" in url else IMAGE_RESPONSE
        return make_response(200, body)

    return handler


def big(name: str = "scan.tiff") -> FileInput:
    return FileInput(data=bytes(MAX_REQUEST_BYTES + 1), file_name=name)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(_upload.time, "sleep", lambda _s: None)

    async def instant(_s):
        return None

    monkeypatch.setattr(_upload.asyncio, "sleep", instant)


def test_large_image_goes_through_storage_without_the_key():
    calls: list[httpx.Request] = []
    sync_client(api(calls)).images.process(big(), external_id="ext-1")

    assert [f"{c.method} {c.url}" for c in calls] == [
        f"POST {TEST_BASE_URL}/api/app/image-forensics/uploads",
        f"PUT {STORAGE}",
        f"POST {TEST_BASE_URL}/api/app/image-forensics/process-uploaded",
    ]
    assert json.loads(calls[0].content) == {
        "fileName": "scan.tiff",
        "sizeBytes": MAX_REQUEST_BYTES + 1,
    }
    put = calls[1]
    assert "authorization" not in put.headers and "x-api-key" not in put.headers
    assert len(put.content) == MAX_REQUEST_BYTES + 1
    assert json.loads(calls[2].content) == {"uploadIds": [UPLOAD_ID], "externalId": "ext-1"}


def test_x_api_key_is_also_kept_off_the_storage_url():
    calls: list[httpx.Request] = []
    sync_client(api(calls), auth_header="x-api-key").images.process(big())
    put = next(c for c in calls if c.method == "PUT")
    assert "x-api-key" not in put.headers and "authorization" not in put.headers


def test_small_image_keeps_the_single_request():
    calls: list[httpx.Request] = []
    sync_client(api(calls)).images.process(FileInput(data=b"\x01", file_name="a.jpg"))
    assert [c.url.path for c in calls] == ["/api/app/image-forensics/process"]


def test_large_audio_passes_the_workflow():
    calls: list[httpx.Request] = []
    sync_client(api(calls)).audio.process(big("talk.wav"), workflow_type=4)
    assert calls[-1].url.path == "/api/app/voice-analysis/process-uploaded"
    assert json.loads(calls[-1].content) == {"uploadId": UPLOAD_ID, "workflowType": 4}


async def test_async_large_audio_goes_through_storage():
    calls: list[httpx.Request] = []
    raid = async_client(api(calls))
    await raid.audio.process(big("talk.wav"))
    assert [c.method for c in calls] == ["POST", "PUT", "POST"]
    assert "authorization" not in calls[1].headers


def test_upload_unavailable_is_explained():
    calls: list[httpx.Request] = []
    unavailable = make_response(
        400, {"error": {"code": "UPLOAD:UNAVAILABLE", "message": "Large files can't be uploaded"}}
    )
    raid = sync_client(api(calls, uploads=lambda _r: unavailable))
    with pytest.raises(RaidApiError) as info:
        raid.audio.process(big("talk.wav"))
    assert info.value.code == "UPLOAD:UNAVAILABLE"
    assert "too large to send in one request" in info.value.message


def test_process_uploaded_is_never_resent_and_the_upload_is_discarded():
    calls: list[httpx.Request] = []
    failing = {"process-uploaded": lambda _r: make_response(503, {})}
    raid = sync_client(api(calls, **failing), max_retries=3)
    with pytest.raises(RaidApiError):
        raid.images.process(big())
    assert sum(c.url.path.endswith("process-uploaded") for c in calls) == 1
    assert calls[-1].method == "DELETE"
    assert calls[-1].url.path == f"/api/app/image-forensics/uploads/{UPLOAD_ID}"


def test_storage_send_resumes_from_what_was_kept():
    calls: list[httpx.Request] = []
    size = MAX_REQUEST_BYTES + 1
    puts = {"n": 0}

    def storage(request: httpx.Request) -> httpx.Response:
        puts["n"] += 1
        if puts["n"] == 1:
            return httpx.Response(503)
        if request.headers.get("content-range") == f"bytes */{size}":
            return httpx.Response(308, headers={"range": "bytes=0-99"})
        return httpx.Response(200)

    sync_client(api(calls, storage=storage)).images.process(big())
    resumed = [c for c in calls if c.method == "PUT"][2]
    assert resumed.headers["content-range"] == f"bytes 100-{size - 1}/{size}"
    assert len(resumed.content) == size - 100
    assert calls[-1].url.path.endswith("process-uploaded")


def test_storage_connection_error_never_names_the_url():
    calls: list[httpx.Request] = []

    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    raid = sync_client(api(calls, storage=drop))
    with pytest.raises(RaidApiError) as info:
        raid.images.process(big())
    assert info.value.status == 0
    assert STORAGE not in str(info.value) and info.value.__cause__ is None
    assert calls[-1].method == "DELETE"


def test_non_https_upload_url_is_refused():
    calls: list[httpx.Request] = []
    plain = "http://storage.example.test/session/secret-token"
    raid = sync_client(api(calls, uploads=lambda _r: session(plain)))
    with pytest.raises(ValueError) as info:
        raid.images.process(big())
    assert "secret-token" not in str(info.value)
    assert all(str(c.url) != plain for c in calls)
    assert calls[-1].method == "DELETE"


@pytest.mark.parametrize(
    ("resource", "base"),
    [
        ("images", "/api/app/image-forensics"),
        ("audio", "/api/app/voice-analysis"),
        ("documents", "/api/app/document-analysis"),
    ],
)
def test_batch_items(resource: str, base: str):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return make_response(200, {"items": [{"ordinal": 0, "status": "Failed"}], "totalCount": 1})

    page = getattr(sync_client(handler), resource).batch_items("a/b", status="Failed", take=10)
    assert str(calls[0].url) == f"{TEST_BASE_URL}{base}/batches/a%2Fb/items?take=10&status=Failed"
    assert page.total_count == 1


def test_document_status_repeats_ids_and_caps_at_fifty():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return make_response(200, [])

    raid = sync_client(handler)
    assert raid.documents.status(["a", "b"]) == []
    assert str(calls[0].url) == f"{TEST_BASE_URL}/api/app/document-analysis/status?ids=a&ids=b"
    with pytest.raises(ValueError, match="at most 50"):
        raid.documents.status([str(i) for i in range(51)])


def test_document_report_pdf_returns_bytes():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})

    pdf = sync_client(handler).documents.report_pdf("x y")
    assert calls[0].url.raw_path == b"/api/app/document-analysis/x%20y/report.pdf"
    assert pdf.data == b"%PDF" and pdf.content_type == "application/pdf"
