from __future__ import annotations

"""Bounded HTTP/1.1 GET with pinned direct DNS or an isolated egress proxy."""

import asyncio
import os
import ssl
import zlib
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

from src.net.network_policy import NetworkConfigError, validate_local_proxy_url
from src.net.url_guard import UnsafeUrlError, resolve_public_target, validate_public_http_url
from src.scraping.engine_contract import FailureKind

HEADER_LIMIT = 16_384
CHUNK = 8192
DEFAULT_USER_AGENT = "Lead-Brain/1.0 (+https://leadbrain.local; business website audit)"


def _crawler_user_agent() -> str:
    raw = os.environ.get("CRAWLER_USER_AGENT", "").replace("\r", "").replace("\n", "").strip()
    return (raw[:200] if raw else DEFAULT_USER_AGENT)


def _classify_proxy_failure(
    status: int, headers: dict[str, str], *, connect_phase: bool
) -> Optional[tuple[FailureKind, str]]:
    err_code = (headers.get("x-lead-egress-error") or "").strip().lower()
    if err_code == "policy_denied" or (connect_phase and status == 403):
        return FailureKind.POLICY_DENIED, "Egress gateway denied destination"
    if err_code == "limit_exceeded" or (connect_phase and status == 429):
        return FailureKind.LIMIT_EXCEEDED, "Egress resource limit exceeded"
    if err_code == "timeout" or (connect_phase and status == 504):
        return FailureKind.TIMEOUT, "Egress gateway timeout"
    if err_code == "malformed" or (connect_phase and status == 400):
        return FailureKind.MALFORMED, "Malformed proxy request"
    if err_code in {"connect_failed", "draining"} or connect_phase:
        return FailureKind.TRANSIENT, f"Egress proxy transient error ({status})"
    return None


@dataclass(frozen=True)
class LimitedResponse:
    status: Optional[int]
    headers: dict[str, str]
    body: bytes
    downloaded_bytes: int
    decompressed_bytes: int
    failure: Optional[FailureKind] = None
    error: Optional[str] = None


class _LimitError(Exception):
    pass


class _MalformedError(Exception):
    pass


async def _header(reader: asyncio.StreamReader, *, read_timeout_s: float) -> tuple[int, dict[str, str], int]:
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), read_timeout_s)
    except (asyncio.LimitOverrunError, asyncio.IncompleteReadError) as exc:
        raise _MalformedError("Malformed or oversized HTTP header") from exc
    if len(raw) > HEADER_LIMIT:
        raise _LimitError("HTTP header limit exceeded")
    try:
        lines = raw.decode("latin1").split("\r\n")
        words = lines[0].split(" ", 2)
        if len(words) < 2 or not words[0].startswith("HTTP/1."):
            raise ValueError()
        status = int(words[1])
        if status < 100 or status > 599:
            raise ValueError()
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line:
                continue
            if ":" not in line or line[0] in " \t":
                raise ValueError()
            name, value = line.split(":", 1)
            key = name.strip().lower()
            if key in headers and key in {"content-length", "transfer-encoding"}:
                raise ValueError()
            headers[key] = value.strip()
        return status, headers, len(raw)
    except ValueError as exc:
        raise _MalformedError("Malformed HTTP response header") from exc


async def bounded_get(
    url: str, *, timeout_s: float, connect_timeout_s: float, read_timeout_s: float,
    max_response_bytes: int, max_decompressed_bytes: int, proxy_url: Optional[str] = None,
    if_none_match: Optional[str] = None, if_modified_since: Optional[str] = None,
    document: bool = False,
) -> LimitedResponse:
    """Read at most the remaining wire budget; decompress under a second cap."""
    writer: Optional[asyncio.StreamWriter] = None
    downloaded = 0
    decoded_size = 0
    status: Optional[int] = None
    headers: dict[str, str] = {}
    try:
        async with asyncio.timeout(timeout_s):
            cleaned = validate_public_http_url(url, resolve_dns=False)
            parts = urlsplit(cleaned)
            hostname = parts.hostname or ""
            port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
            if proxy_url:
                try:
                    cleaned_proxy = validate_local_proxy_url(proxy_url)
                except NetworkConfigError as exc:
                    raise UnsafeUrlError(str(exc)) from exc
                proxy = urlsplit(cleaned_proxy)
                address, connect_port = proxy.hostname or "127.0.0.1", int(proxy.port or 8888)
            else:
                _, address, connect_port = await asyncio.to_thread(resolve_public_target, cleaned)
            ssl_context = ssl.create_default_context() if parts.scheme.lower() == "https" else None
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(address, connect_port,
                                        ssl=ssl_context if not proxy_url else None,
                                        server_hostname=hostname if ssl_context and not proxy_url else None,
                                        limit=HEADER_LIMIT), connect_timeout_s)
            if proxy_url and ssl_context:
                authority = f"[{hostname}]:{port}" if ":" in hostname else f"{hostname}:{port}"
                writer.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode())
                await writer.drain()
                proxy_status, proxy_headers, _ = await _header(reader, read_timeout_s=read_timeout_s)
                if proxy_status != 200:
                    classified = _classify_proxy_failure(proxy_status, proxy_headers, connect_phase=True)
                    if classified and classified[0] == FailureKind.POLICY_DENIED:
                        raise UnsafeUrlError(classified[1])
                    kind, msg = classified or (FailureKind.TRANSIENT, f"Egress proxy error ({proxy_status})")
                    return LimitedResponse(proxy_status, proxy_headers, b"", downloaded, 0, kind, msg)
                await asyncio.wait_for(writer.start_tls(ssl_context, server_hostname=hostname,
                                                       ssl_handshake_timeout=connect_timeout_s), connect_timeout_s)
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            request_target = cleaned if proxy_url and not ssl_context else path
            extra_headers = ""
            if if_none_match:
                clean_etag = if_none_match.replace("\r", "").replace("\n", "").strip()
                if clean_etag:
                    extra_headers += f"If-None-Match: {clean_etag}\r\n"
            if if_modified_since:
                clean_ims = if_modified_since.replace("\r", "").replace("\n", "").strip()
                if clean_ims:
                    extra_headers += f"If-Modified-Since: {clean_ims}\r\n"
            user_agent = _crawler_user_agent()
            writer.write((f"GET {request_target} HTTP/1.1\r\nHost: {parts.netloc}\r\n"
                          f"User-Agent: {user_agent}\r\n"
                          "Accept: text/html,application/xhtml+xml;q=0.9,*/*;q=0.8\r\n"
                          "Accept-Language: en-US,en;q=0.9\r\n"
                          f"Accept-Encoding: gzip, deflate\r\n{extra_headers}Connection: close\r\n\r\n").encode("latin1"))
            await writer.drain()
            status, headers, head_bytes = await _header(reader, read_timeout_s=read_timeout_s)
            downloaded += head_bytes
            if downloaded > max_response_bytes:
                raise _LimitError("Downloaded byte limit exceeded")
            if proxy_url and not ssl_context:
                classified = _classify_proxy_failure(status, headers, connect_phase=False)
                if classified is not None:
                    return LimitedResponse(status, headers, b"", downloaded, 0, classified[0], classified[1])
            if status in {301, 302, 303, 304, 307, 308, 401, 403, 429, 451, 465}:
                return LimitedResponse(status, headers, b"", downloaded, 0)
            content_type = headers.get("content-type", "").lower()
            if not document and content_type and "html" not in content_type:
                return LimitedResponse(status, headers, b"", downloaded, 0,
                                       FailureKind.UNSUPPORTED, "Unsupported content type")
            encoding = headers.get("content-encoding", "identity").lower().strip()
            if encoding not in {"identity", "gzip", "deflate"}:
                return LimitedResponse(status, headers, b"", downloaded, 0,
                                       FailureKind.UNSUPPORTED, "Unsupported content encoding")
            content_length = headers.get("content-length")
            if content_length:
                if not content_length.isdigit():
                    raise _MalformedError("Malformed Content-Length")
                if int(content_length) + downloaded > max_response_bytes:
                    raise _LimitError("Downloaded byte limit exceeded")
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS) if encoding != "identity" else None
            body: list[bytes] = []

            def consume(chunk: bytes) -> None:
                nonlocal decoded_size
                try:
                    part = decompressor.decompress(chunk, max_decompressed_bytes - decoded_size + 1) if decompressor else chunk
                except zlib.error as exc:
                    raise _MalformedError("Malformed compressed response") from exc
                decoded_size += len(part)
                if decoded_size > max_decompressed_bytes or (decompressor and decompressor.unconsumed_tail):
                    raise _LimitError("Decompressed byte limit exceeded")
                body.append(part)

            async def read_piece(count: int) -> bytes:
                nonlocal downloaded
                remaining = max_response_bytes - downloaded
                if remaining <= 0:
                    raise _LimitError("Downloaded byte limit exceeded")
                data = await asyncio.wait_for(reader.read(min(count, remaining + 1)), read_timeout_s)
                downloaded += len(data)
                if downloaded > max_response_bytes:
                    raise _LimitError("Downloaded byte limit exceeded")
                return data

            if "chunked" in headers.get("transfer-encoding", "").lower():
                while True:
                    line = await asyncio.wait_for(reader.readline(), read_timeout_s)
                    downloaded += len(line)
                    if len(line) > 128 or downloaded > max_response_bytes:
                        raise _LimitError("Chunk framing limit exceeded")
                    try:
                        length = int(line.split(b";", 1)[0].strip(), 16)
                    except ValueError as exc:
                        raise _MalformedError("Malformed chunk size") from exc
                    if length == 0:
                        footer = await asyncio.wait_for(reader.readline(), read_timeout_s)
                        downloaded += len(footer)
                        if footer != b"\r\n":
                            raise _MalformedError("Unsupported chunk trailers")
                        break
                    remaining_chunk = length
                    while remaining_chunk:
                        data = await read_piece(min(CHUNK, remaining_chunk))
                        if not data:
                            raise _MalformedError("Incomplete chunked response")
                        remaining_chunk -= len(data)
                        consume(data)
                    terminator = await asyncio.wait_for(reader.readexactly(2), read_timeout_s)
                    downloaded += 2
                    if terminator != b"\r\n" or downloaded > max_response_bytes:
                        raise _MalformedError("Malformed chunk terminator")
            else:
                remaining_body = int(content_length) if content_length else None
                while remaining_body is None or remaining_body > 0:
                    data = await read_piece(min(CHUNK, remaining_body) if remaining_body is not None else CHUNK)
                    if not data:
                        if remaining_body is not None:
                            raise _MalformedError("Incomplete HTTP response")
                        break
                    consume(data)
                    if remaining_body is not None:
                        remaining_body -= len(data)
            if decompressor:
                try:
                    tail = decompressor.flush(max_decompressed_bytes - decoded_size + 1)
                except zlib.error as exc:
                    raise _MalformedError("Malformed compressed response") from exc
                decoded_size += len(tail)
                if decoded_size > max_decompressed_bytes:
                    raise _LimitError("Decompressed byte limit exceeded")
                body.append(tail)
                if not decompressor.eof or decompressor.unused_data:
                    raise _MalformedError("Malformed compressed response")
            return LimitedResponse(status, headers, b"".join(body), downloaded, decoded_size)
    except asyncio.TimeoutError:
        return LimitedResponse(status, headers, b"", downloaded, decoded_size,
                               FailureKind.TIMEOUT, "HTTP deadline exceeded")
    except UnsafeUrlError as exc:
        return LimitedResponse(status, headers, b"", downloaded, decoded_size,
                               FailureKind.POLICY_DENIED, str(exc))
    except _LimitError as exc:
        return LimitedResponse(status, headers, b"", downloaded, decoded_size,
                               FailureKind.LIMIT_EXCEEDED, str(exc))
    except _MalformedError as exc:
        return LimitedResponse(status, headers, b"", downloaded, decoded_size,
                               FailureKind.MALFORMED, str(exc))
    except (OSError, ConnectionError, ssl.SSLError) as exc:
        return LimitedResponse(status, headers, b"", downloaded, decoded_size,
                               FailureKind.FETCH_FAILED, type(exc).__name__)
    finally:
        if writer:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ConnectionError, ssl.SSLError):
                pass
