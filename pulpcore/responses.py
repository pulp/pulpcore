import asyncio
from contextlib import asynccontextmanager

from aiohttp import hdrs
from aiohttp.web import StreamResponse
from aiohttp.web_exceptions import (
    HTTPPartialContent,
    HTTPRequestRangeNotSatisfiable,
)
from asgiref.sync import sync_to_async

from pulpcore.app.loggers import deprecation_logger
from pulpcore.app.models import Artifact
from pulpcore.app.storage_backends import open_stream


class ArtifactResponse(StreamResponse):
    """Stream artifacts through Pulp instead of sending clients to storage.

    Used by artifact distributions and by content responses when Pulp must serve
    bytes from a Domain's storage rather than redirecting to the provider.
    """

    # Heavily borrowed from FileResponse

    def __init__(
        self,
        artifact=None,
        artifact_pk=None,
        chunk_size=256 * 1024,
        status=200,
        reason=None,
        headers=None,
        storage=None,
    ):
        assert (artifact is not None) ^ (artifact_pk is not None)

        super().__init__(status=status, reason=reason, headers=headers)

        self._artifact = artifact
        self._artifact_pk = artifact_pk
        self._chunk_size = chunk_size
        self._storage = storage

    async def _sendfile(self, request, storage, name, offset, count):
        """Send artifact bytes in bounded chunks from the selected storage."""
        # Keep memory usage low by transferring the response in bounded chunks
        # controlled by the constructor's chunk_size argument.

        writer = await super().prepare(request)
        assert writer is not None

        async with self._storage_stream(storage, name, offset, count) as stream:
            remaining = count
            while remaining:
                chunk = await asyncio.to_thread(stream.read, min(self._chunk_size, remaining))
                if not chunk:
                    break
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]
                await writer.write(chunk)
                remaining -= len(chunk)

        await writer.drain()
        return writer

    async def _get_storage(self):
        if self._storage is not None:
            return self._storage
        if not Artifact.pulp_domain.is_cached(self._artifact):
            deprecation_logger.warning(
                "ArtifactResponse received an Artifact without a preloaded pulp_domain. "
                "Use select_related('pulp_domain') or pass storage=. "
                "Loading it on demand is deprecated and will be removed in pulpcore 3.130."
            )
            await sync_to_async(lambda: self._artifact.pulp_domain)()
        return self._artifact.pulp_domain.get_storage()

    @staticmethod
    @asynccontextmanager
    async def _storage_stream(storage, name, offset, count):
        """Bridge Pulp's synchronous storage stream to the aiohttp response path.

        `_sendfile()` uses this for artifact distributions and for content served
        through Pulp when object-storage redirects are disabled. Django storage
        streams are synchronous, so open and close run in worker threads; reads
        are dispatched there by `_sendfile()`. Preserve cleanup after errors or
        early response termination.
        """
        context = await asyncio.to_thread(open_stream, storage, name, start=offset, length=count)
        stream = await asyncio.to_thread(context.__enter__)
        try:
            yield stream
        except BaseException as exc:
            if not await asyncio.to_thread(context.__exit__, type(exc), exc, exc.__traceback__):
                raise
        else:
            await asyncio.to_thread(context.__exit__, None, None, None)

    async def prepare(self, request):
        if self._artifact is None:
            self._artifact = await Artifact.objects.select_related("pulp_domain").aget(
                pk=self._artifact_pk
            )

        self._file = self._artifact.file

        if hdrs.CONTENT_TYPE not in self.headers:
            self.content_type = "application/octet-stream"

        status = self._status
        file_size = self._artifact.size
        count = file_size

        start = None

        ifrange = request.if_range
        if ifrange is None:
            try:
                rng = request.http_range
                start = rng.start
                end = rng.stop
            except ValueError:
                # https://tools.ietf.org/html/rfc7233:
                # A server generating a 416 (Range Not Satisfiable) response to
                # a byte-range request SHOULD send a Content-Range header field
                # with an unsatisfied-range value.
                # The complete-length in a 416 response indicates the current
                # length of the selected representation.
                #
                # Will do the same below. Many servers ignore this and do not
                # send a Content-Range header with HTTP 416
                self.headers[hdrs.CONTENT_RANGE] = f"bytes */{file_size}"
                self.set_status(HTTPRequestRangeNotSatisfiable.status_code)
                return await super().prepare(request)

            # If a range request has been made, convert start, end slice
            # notation into file pointer offset and count
            if start is not None or end is not None:
                if start < 0 and end is None:  # return tail of file
                    start += file_size
                    if start < 0:
                        # if Range:bytes=-1000 in request header but file size
                        # is only 200, there would be trouble without this
                        start = 0
                    count = file_size - start
                else:
                    # rfc7233:If the last-byte-pos value is
                    # absent, or if the value is greater than or equal to
                    # the current length of the representatin data,
                    # the byte range is interpreted as the remainder
                    # of the representation (i.e., the server replaces the
                    # value of last-byte-pos with a value that is one less than
                    # the current length of the selected representation).
                    count = min(end if end is not None else file_size, file_size) - start

                if start >= file_size:
                    # HTTP 416 should be returned in this case.
                    #
                    # According to https://tools.ietf.org/html/rfc7233:
                    # If a valid byte-range-set includes at least one
                    # byte-range-spec with a first-byte-pos that is less than
                    # the current length of the representation, or at least one
                    # suffix-byte-range-spec with a non-zero suffix-length,
                    # then the byte-range-set is satisfiable. Otherwise, the
                    # byte-range-set is unsatisfiable.
                    self.headers[hdrs.CONTENT_RANGE] = f"bytes */{file_size}"
                    self.set_status(HTTPRequestRangeNotSatisfiable.status_code)
                    return await super().prepare(request)

                status = HTTPPartialContent.status_code
                # Even though you are sending the whole file, you should still
                # return a HTTP 206 for a Range request.
                self.set_status(status)

        self.content_length = count

        self.headers[hdrs.ACCEPT_RANGES] = "bytes"

        if status == HTTPPartialContent.status_code:
            self.headers[hdrs.CONTENT_RANGE] = "bytes {}-{}/{}".format(
                start, start + count - 1, file_size
            )

        # If we are sending 0 bytes calling sendfile() will throw a ValueError
        if count == 0 or request.method == hdrs.METH_HEAD or self.status in [204, 304]:
            return await super().prepare(request)

        if start:  # be aware that start could be None or int=0 here.
            offset = start
        else:
            offset = 0

        return await self._sendfile(
            request,
            await self._get_storage(),
            self._file.name,
            offset,
            count,
        )
