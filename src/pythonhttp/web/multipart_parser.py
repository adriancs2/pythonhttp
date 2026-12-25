"""RFC 7578 multipart/form-data parser over a received request body."""

from __future__ import annotations

from .common import HeaderValue, HttpException, HttpValueCollection, RequestSettings, SHARED_REQUEST_SETTINGS
from .cookies_and_files import HttpFileCollection, HttpPostedFile

_CRLF_CRLF = b"\r\n\r\n"


class MultipartParser:
    """
    multipart/form-data parser (RFC 7578) over a fully received body.
    Zero-copy for files: each HttpPostedFile holds a memoryview slice into the body buffer.
    Malformed input raises HttpException(400).
    """

    @staticmethod
    def parse(
        body: bytes | bytearray,
        offset: int,
        count: int,
        boundary: str | None,
        encoding: str,
        form: HttpValueCollection,
        files: HttpFileCollection,
        settings: RequestSettings | None = None,
    ) -> None:
        if settings is None:
            settings = SHARED_REQUEST_SETTINGS
        if not encoding:
            encoding = "utf-8"
        if not boundary or len(boundary) > 200:
            raise HttpException(400, "Missing or invalid multipart boundary.")
        for ch in boundary:
            o = ord(ch)
            if o < 0x20 or o > 0x7E:
                raise HttpException(400, "Invalid multipart boundary.")

        dash = ("--" + boundary).encode("ascii")
        crlf_dash = ("\r\n--" + boundary).encode("ascii")
        end = offset + count

        # Find the first delimiter: at the very start, or after a preamble ending with CRLF.
        if body[offset : offset + len(dash)] == dash:
            p = offset + len(dash)
        else:
            idx = body.find(crlf_dash, offset, end)
            if idx < 0:
                raise HttpException(400, "Multipart body has no boundary.")
            p = idx + len(crlf_dash)

        parts = 0
        while True:
            # After a delimiter: '--' closes, otherwise optional padding then CRLF.
            if p + 1 < end and body[p] == 45 and body[p + 1] == 45:
                return
            while p < end and body[p] in (32, 9):
                p += 1
            if p + 1 >= end or body[p] != 13 or body[p + 1] != 10:
                raise HttpException(400, "Malformed multipart delimiter.")
            p += 2

            parts += 1
            if parts > settings.max_multipart_parts:
                raise HttpException(400, "Too many multipart parts.")

            # Part headers.
            if p + 1 < end and body[p] == 13 and body[p + 1] == 10:
                header_end = p
                data_start = p + 2
            else:
                window_end = min(end, p + settings.max_multipart_header_bytes + 4)
                idx = body.find(_CRLF_CRLF, p, window_end)
                if idx < 0:
                    raise HttpException(400, "Multipart part headers are too large or truncated.")
                header_end = idx
                data_start = idx + 4

            nxt = body.find(crlf_dash, data_start, end)
            if nxt < 0:
                raise HttpException(400, "Multipart body is truncated.")
            data_length = nxt - data_start

            header_text = bytes(body[p:header_end]).decode("utf-8", errors="replace")
            disposition: str | None = None
            content_type: str | None = None
            for line in header_text.split("\r\n"):
                if not line:
                    continue
                colon = line.find(":")
                if colon <= 0:
                    raise HttpException(400, "Malformed multipart part header.")
                hname = line[:colon].strip().lower()
                hvalue = line[colon + 1 :].strip()
                if hname == "content-disposition":
                    disposition = hvalue
                elif hname == "content-type":
                    content_type = hvalue

            name = HeaderValue.get_parameter(disposition, "name")
            if name is not None:
                file_name_star = HeaderValue.get_parameter(disposition, "filename*")
                file_name = HeaderValue.decode_ext_value(file_name_star) if file_name_star is not None else None
                if file_name is None:
                    file_name = HeaderValue.get_parameter(disposition, "filename")

                if file_name is not None:
                    if files.count >= settings.max_collection_keys:
                        raise HttpException(400, "Too many uploaded files.")
                    files.add(
                        name,
                        HttpPostedFile(
                            file_name,
                            content_type or "application/octet-stream",
                            body,
                            data_start,
                            data_length,
                        ),
                    )
                else:
                    if form.count >= settings.max_collection_keys and form.get_values(name) is None:
                        raise HttpException(
                            400,
                            f"The request contains more than {settings.max_collection_keys} form keys.",
                        )
                    form.add(name, bytes(body[data_start : data_start + data_length]).decode(encoding, errors="replace"))

            p = nxt + len(crlf_dash)
