"""Bounded, sequential streams over obstore GET responses."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager

from obstore.exceptions import NotFoundError


def _options(start: int, length: int | None) -> dict:
    """Validate a half-open byte range and build obstore GET options."""
    if not isinstance(start, int) or start < 0:
        raise ValueError("start must be a non-negative integer")
    if length is not None and (not isinstance(length, int) or length < 0):
        raise ValueError("length must be a non-negative integer or None")
    if length is not None:
        return {"range": (start, start + length)}
    if start:
        return {"range": {"offset": start}}
    return {}


class _BoundedStream:
    """Read sequential bytes, never returning beyond the requested range."""

    def __init__(self, result, *, length: int | None, chunk_size: int, asynchronous: bool):
        """Wrap an obstore GET result, or an empty result for a zero-length range."""
        self._result = result
        self._iterator = result.stream(min_chunk_size=chunk_size) if result is not None else None
        self._pending = b""
        self._remaining = length
        self._asynchronous = asynchronous
        self.closed = False

    def _take(self, size: int) -> bytes:
        """Consume up to `size` bytes from the pending chunk."""
        count = min(size, len(self._pending))
        if self._remaining is not None:
            count = min(count, self._remaining)
            self._remaining -= count
        data = self._pending[:count]
        self._pending = self._pending[count:]
        return data

    def _wanted(self, size: int) -> int | None:
        """Resolve a read size against the remaining range limit."""
        if self.closed:
            raise ValueError("I/O operation on closed stream")
        if size is None or size < 0:
            return self._remaining
        if self._remaining is not None:
            return min(size, self._remaining)
        return size

    def read(self, size: int = -1) -> bytes:
        """Read at most `size` bytes, or the remaining range when omitted."""
        if self._asynchronous:
            raise TypeError("use await stream.aread() for an asynchronous stream")
        wanted = self._wanted(size)
        output = bytearray()
        while wanted is None or len(output) < wanted:
            if not self._pending:
                if self._iterator is None:
                    break
                try:
                    self._pending = bytes(next(self._iterator))
                except StopIteration:
                    break
            take = len(self._pending) if wanted is None else wanted - len(output)
            output.extend(self._take(take))
        return bytes(output)

    async def aread(self, size: int = -1) -> bytes:
        """Asynchronously read at most `size` bytes."""
        if not self._asynchronous:
            raise TypeError("use stream.read() for a synchronous stream")
        wanted = self._wanted(size)
        output = bytearray()
        while wanted is None or len(output) < wanted:
            if not self._pending:
                if self._iterator is None:
                    break
                try:
                    chunk = bytes(await anext(self._iterator))
                except StopAsyncIteration:
                    break
                self._pending = chunk
            take = len(self._pending) if wanted is None else wanted - len(output)
            output.extend(self._take(take))
        return bytes(output)

    def close(self) -> None:
        """Release the GET result and any buffered bytes."""
        if not self.closed:
            iterator = self._iterator
            self._iterator = None
            self._result = None
            self._pending = b""
            self.closed = True
            if iterator is not None and callable(getattr(iterator, "close", None)):
                iterator.close()

    async def aclose(self) -> None:
        """Release an asynchronous GET result and any buffered bytes."""
        if not self.closed:
            iterator = self._iterator
            self._iterator = None
            self._result = None
            self._pending = b""
            self.closed = True
            if iterator is not None and callable(getattr(iterator, "aclose", None)):
                await iterator.aclose()
            elif iterator is not None and callable(getattr(iterator, "close", None)):
                iterator.close()


@contextmanager
def open_stream(
    store,
    key: str,
    *,
    start: int = 0,
    length: int | None = None,
    chunk_size: int = 256 * 1024,
):
    """Yield a bounded synchronous stream; always release it on exit."""
    options = _options(start, length)
    try:
        result = None if length == 0 else store.get(key, options=options or None)
    except (NotFoundError, FileNotFoundError) as exc:
        raise FileNotFoundError(key) from exc
    stream = _BoundedStream(result, length=length, chunk_size=chunk_size, asynchronous=False)
    try:
        yield stream
    finally:
        stream.close()


@asynccontextmanager
async def aopen_stream(
    store,
    key: str,
    *,
    start: int = 0,
    length: int | None = None,
    chunk_size: int = 256 * 1024,
):
    """Yield a bounded asynchronous stream; always release it on exit."""
    options = _options(start, length)
    try:
        result = None if length == 0 else await store.get_async(key, options=options or None)
    except (NotFoundError, FileNotFoundError) as exc:
        raise FileNotFoundError(key) from exc
    stream = _BoundedStream(result, length=length, chunk_size=chunk_size, asynchronous=True)
    try:
        yield stream
    finally:
        await stream.aclose()
