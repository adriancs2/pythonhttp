"""Incremental, zero-copy decoder for 'Transfer-Encoding: chunked' (RFC 9112 7.1)."""

from __future__ import annotations

from enum import Enum

from .http_chars import HttpChars

_CR = 13
_LF = 10
_MAX_CHUNK_SHIFT_LIMIT = (1 << 59) - 1


class ChunkedStatus(Enum):
    NEED_MORE_DATA = 0
    DATA = 1
    COMPLETE = 2
    ERROR = 3


class _State(Enum):
    SIZE = 0
    AFTER_SIZE = 1
    EXTENSION = 2
    SIZE_LF = 3
    DATA = 4
    DATA_CR = 5
    DATA_LF = 6
    TRAILER_START = 7
    TRAILER_LINE = 8
    TRAILER_LINE_LF = 9
    FINAL_LF = 10
    DONE = 11
    FAILED = 12


class ChunkedDecoder:
    """
    Incremental, zero-copy decoder for 'Transfer-Encoding: chunked' (RFC 9112 7.1).
    Each call returns (status, consumed, data_offset, data_count) pointing into the caller's buffer.
    Chunk extensions and trailer fields are validated and discarded.
    """

    def __init__(
        self,
        max_line_length: int = 4096,
        max_trailer_bytes: int = 16 * 1024,
        allow_bare_lf: bool = False,
    ) -> None:
        self.max_line_length = max_line_length
        self.max_trailer_bytes = max_trailer_bytes
        self.allow_bare_lf = allow_bare_lf
        self.error_message: str | None = None
        self.total_data_bytes: int = 0

        self._state = _State.SIZE
        self._remaining = 0
        self._digits = 0
        self._line_length = 0
        self._trailer_bytes = 0

    @property
    def is_complete(self) -> bool:
        return self._state == _State.DONE

    def decode(
        self,
        buffer: bytes | bytearray,
        offset: int = 0,
        count: int | None = None,
    ) -> tuple[ChunkedStatus, int, int, int]:
        """Returns (status, consumed, data_offset, data_count)."""
        if count is None:
            count = len(buffer) - offset
        pos = offset
        end = offset + count

        while True:
            st = self._state
            if st == _State.DONE:
                return ChunkedStatus.COMPLETE, pos - offset, 0, 0
            if st == _State.FAILED:
                return ChunkedStatus.ERROR, pos - offset, 0, 0

            if st == _State.DATA:
                if pos >= end:
                    return ChunkedStatus.NEED_MORE_DATA, pos - offset, 0, 0
                n = min(self._remaining, end - pos)
                data_offset = pos
                pos += n
                self._remaining -= n
                self.total_data_bytes += n
                if self._remaining == 0:
                    self._state = _State.DATA_CR
                return ChunkedStatus.DATA, pos - offset, data_offset, n

            if pos >= end:
                return ChunkedStatus.NEED_MORE_DATA, pos - offset, 0, 0

            b = buffer[pos]
            pos += 1

            if st == _State.SIZE:
                self._line_length += 1
                if self._line_length > self.max_line_length:
                    return self._fail(pos, offset, "Chunk size line too long.")
                h = HttpChars.hex_value(b)
                if h >= 0:
                    if self._remaining > _MAX_CHUNK_SHIFT_LIMIT:
                        return self._fail(pos, offset, "Chunk size too large.")
                    self._remaining = (self._remaining << 4) | h
                    self._digits += 1
                    continue
                if self._digits == 0:
                    return self._fail(pos, offset, "Invalid chunk size.")
                if b == 32 or b == 9:
                    self._state = _State.AFTER_SIZE
                elif b == 59:  # ';'
                    self._state = _State.EXTENSION
                elif b == _CR:
                    self._state = _State.SIZE_LF
                elif b == _LF and self.allow_bare_lf:
                    self._end_size_line()
                else:
                    return self._fail(pos, offset, "Invalid chunk size line.")

            elif st == _State.AFTER_SIZE:
                self._line_length += 1
                if self._line_length > self.max_line_length:
                    return self._fail(pos, offset, "Chunk size line too long.")
                if b == 32 or b == 9:
                    continue
                if b == 59:
                    self._state = _State.EXTENSION
                elif b == _CR:
                    self._state = _State.SIZE_LF
                elif b == _LF and self.allow_bare_lf:
                    self._end_size_line()
                else:
                    return self._fail(pos, offset, "Invalid chunk size line.")

            elif st == _State.EXTENSION:
                self._line_length += 1
                if self._line_length > self.max_line_length:
                    return self._fail(pos, offset, "Chunk extension too long.")
                if b == _CR:
                    self._state = _State.SIZE_LF
                elif b == _LF and self.allow_bare_lf:
                    self._end_size_line()
                elif (b < 0x20 and b != 9) or b == 0x7F:
                    return self._fail(pos, offset, "Invalid character in chunk extension.")

            elif st == _State.SIZE_LF:
                if b != _LF:
                    return self._fail(pos, offset, "Bare CR in chunk size line.")
                self._end_size_line()

            elif st == _State.DATA_CR:
                if b == _CR:
                    self._state = _State.DATA_LF
                elif b == _LF and self.allow_bare_lf:
                    self._start_next_chunk()
                else:
                    return self._fail(pos, offset, "Missing CRLF after chunk data.")

            elif st == _State.DATA_LF:
                if b != _LF:
                    return self._fail(pos, offset, "Missing LF after chunk data.")
                self._start_next_chunk()

            elif st == _State.TRAILER_START:
                if b == _CR:
                    self._state = _State.FINAL_LF
                elif b == _LF and self.allow_bare_lf:
                    self._state = _State.DONE
                elif not HttpChars.is_token_byte(b):
                    return self._fail(pos, offset, "Invalid trailer field.")
                else:
                    self._trailer_bytes += 1
                    if self._trailer_bytes > self.max_trailer_bytes:
                        return self._fail(pos, offset, "Trailers too large.")
                    self._state = _State.TRAILER_LINE

            elif st == _State.TRAILER_LINE:
                self._trailer_bytes += 1
                if self._trailer_bytes > self.max_trailer_bytes:
                    return self._fail(pos, offset, "Trailers too large.")
                if b == _CR:
                    self._state = _State.TRAILER_LINE_LF
                elif b == _LF and self.allow_bare_lf:
                    self._state = _State.TRAILER_START
                elif not HttpChars.is_field_value_byte(b):
                    return self._fail(pos, offset, "Invalid character in trailer.")

            elif st == _State.TRAILER_LINE_LF:
                if b != _LF:
                    return self._fail(pos, offset, "Bare CR in trailer.")
                self._state = _State.TRAILER_START

            elif st == _State.FINAL_LF:
                if b != _LF:
                    return self._fail(pos, offset, "Bare CR after last chunk.")
                self._state = _State.DONE

    def _end_size_line(self) -> None:
        self._line_length = 0
        self._digits = 0
        self._state = _State.TRAILER_START if self._remaining == 0 else _State.DATA

    def _start_next_chunk(self) -> None:
        self._remaining = 0
        self._digits = 0
        self._line_length = 0
        self._state = _State.SIZE

    def _fail(self, pos: int, offset: int, message: str) -> tuple[ChunkedStatus, int, int, int]:
        self._state = _State.FAILED
        self.error_message = message
        return ChunkedStatus.ERROR, pos - offset, 0, 0
