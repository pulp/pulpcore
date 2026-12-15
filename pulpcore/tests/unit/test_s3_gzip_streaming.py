import gzip
import io
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web

from pulpcore.app.storage_backends import open_stream
from pulpcore.content.handler import Handler


def s3_storage(data, encoding, gzip_enabled):
    pytest.importorskip("boto3")
    from pulpcore.vendor.storages.backends.s3 import S3Storage

    stored = gzip.compress(data) if encoding == "gzip" else data
    bodies = []

    def get_object(**kwargs):
        content = stored
        if byte_range := kwargs.get("Range"):
            start, end = byte_range.removeprefix("bytes=").split("-")
            content = content[int(start) : int(end) + 1 if end else None]
        body = io.BytesIO(content)
        bodies.append(body)
        return {"Body": body}

    client = SimpleNamespace(
        head_object=Mock(return_value={"ContentEncoding": encoding}),
        get_object=Mock(side_effect=get_object),
    )
    storage = SimpleNamespace(
        gzip=gzip_enabled,
        bucket_name="bucket",
        connection=SimpleNamespace(meta=SimpleNamespace(client=client)),
        get_object_parameters=lambda name: {"RequestPayer": "requester"},
        _normalize_name=lambda name: f"prefix/{name}",
    )
    storage.open_stream = MethodType(S3Storage.open_stream, storage)
    return storage, client, bodies, stored


@pytest.mark.parametrize(
    ("gzip_enabled", "encoding", "start", "length"),
    [
        (True, "gzip", 0, None),
        (True, "gzip", 0, 3),
        (True, "gzip", 4096, 17),
        (True, None, 4096, 17),
        (False, "gzip", 2, 8),
        (False, None, 5, None),
    ],
)
def test_s3_stream_preserves_logical_ranges(gzip_enabled, encoding, start, length):
    data = b"abcdefgh" * 2048
    storage, client, bodies, stored = s3_storage(data, encoding, gzip_enabled)
    expected = data if gzip_enabled and encoding == "gzip" else stored

    with storage.open_stream("artifact/name", start=start, length=length) as stream:
        assert stream.read() == expected[start : start + length if length is not None else None]
        assert stream.read() == b""

    params = {"Bucket": "bucket", "Key": "prefix/artifact/name", "RequestPayer": "requester"}
    if gzip_enabled:
        client.head_object.assert_called_once_with(**params)
    else:
        client.head_object.assert_not_called()
    if not (gzip_enabled and encoding == "gzip"):
        end = "" if length is None else start + length - 1
        params["Range"] = f"bytes={start}-{end}"
    client.get_object.assert_called_once_with(**params)
    assert bodies[0].closed


def test_s3_gzip_stream_closes_on_error():
    storage, _, bodies, _ = s3_storage(b"abcdefgh" * 1024, "gzip", True)
    with pytest.raises(RuntimeError, match="stopped"):
        with open_stream(storage, "artifact/name", start=10, length=5) as stream:
            assert stream.read(2) == b"cd"
            raise RuntimeError("stopped")
    assert bodies[0].closed


def test_s3_gzip_stream_closes_if_seek_fails():
    storage, client, _, _ = s3_storage(b"content", "gzip", True)
    body = io.BytesIO(b"not gzip")
    client.get_object.return_value = {"Body": body}
    client.get_object.side_effect = None

    with pytest.raises(gzip.BadGzipFile):
        with storage.open_stream("artifact/name", start=1, length=5):
            pass
    assert body.closed


@pytest.mark.asyncio
async def test_gzip_s3_content_response(aiohttp_client, monkeypatch):
    data = b"abcdefgh" * 2048
    storage, _, _, stored = s3_storage(data, "gzip", True)
    assert len(stored) < len(data) // 2
    artifact = SimpleNamespace(
        file=SimpleNamespace(name="artifact/name", size=len(stored)), size=len(data)
    )
    content_artifact = SimpleNamespace(artifact=artifact, relative_path="file")
    domain = SimpleNamespace(
        storage_backend="s3", redirect_to_object_storage=False, get_storage=lambda: storage
    )
    monkeypatch.setattr("pulpcore.content.handler.get_domain", lambda: domain)

    async def serve(request):
        return Handler()._build_response_from_content_artifact(content_artifact, {}, request)

    app = web.Application()
    app.router.add_route("*", "/file", serve)
    client = await aiohttp_client(app)

    response = await client.get("/file")
    assert response.status == 200
    assert await response.read() == data
    assert response.headers["Content-Length"] == str(len(data))
    assert response.headers["X-PULP-ARTIFACT-SIZE"] == str(len(data))

    response = await client.head("/file")
    assert response.status == 200
    assert response.headers["Content-Length"] == str(len(data))

    start = len(data) // 2
    response = await client.get("/file", headers={"Range": f"bytes={start}-{start + 15}"})
    assert response.status == 206
    assert await response.read() == data[start : start + 16]
    assert response.headers["Content-Length"] == "16"
    assert response.headers["Content-Range"] == f"bytes {start}-{start + 15}/{len(data)}"

    response = await client.get("/file", headers={"Range": "bytes=-5"})
    assert response.status == 206
    assert await response.read() == data[-5:]
    assert response.headers["Content-Range"] == f"bytes {len(data) - 5}-{len(data) - 1}/{len(data)}"

    response = await client.get("/file", headers={"Range": f"bytes={len(data)}-"})
    assert response.status == 416
    assert response.headers["Content-Range"] == f"bytes */{len(data)}"
