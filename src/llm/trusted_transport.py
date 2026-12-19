from __future__ import annotations

"""Trusted inference transport. Remote access is opt-in for local entry points."""

from contextlib import ExitStack
import contextvars
import functools
import http.client
import ipaddress
import math
import os
import socket
import ssl
import threading
import urllib.request
from urllib.parse import urlsplit

from src.net.url_guard import _default_resolver, _is_public_ip

_single_user = contextvars.ContextVar("single_user_inference", default=False)
_lock = threading.Lock()
_active = 0
_requests = 0


class InferenceBoundaryError(RuntimeError):
    pass


def single_user_inference(function):
    """Mark a trusted local entry point, never a SaaS request or worker."""
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        token = _single_user.set(True)
        try:
            return function(*args, **kwargs)
        finally:
            _single_user.reset(token)
    return wrapped


def _remote_target(url: str) -> tuple[str, int, str]:
    managed_mode = os.getenv("LEADBRAIN_MANAGED") == "1"
    if not managed_mode and (not _single_user.get() or os.environ.get("AI_REMOTE_DATA_CONSENT") != "1"):
        raise InferenceBoundaryError("Remote inference requires single-user authorization")
    if not url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise InferenceBoundaryError("Invalid inference endpoint")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or 443
        if (parts.scheme != "https" or not host or parts.username is not None or
                parts.password is not None or parts.fragment or parts.query or
                parts.port == 0 or host.endswith(".") or "%" in host):
            raise ValueError
        origin = f"https://{parts.netloc.lower()}"
        allowed = {item.strip().lower().rstrip("/") for item in
                   os.environ.get("AI_REMOTE_ALLOWED_ORIGINS", "").split(",") if item.strip()}
        if origin not in allowed or (managed_mode and len(allowed) != 1):
            raise ValueError
        addresses = _default_resolver(host)
        allowed_private = {str(ipaddress.ip_address(item.strip())) for item in
                           os.environ.get("AI_REMOTE_PRIVATE_IPS", "").split(",") if item.strip()}
        if not addresses:
            raise ValueError
        for item in addresses:
            ip = ipaddress.ip_address(item)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            private = (str(ip) in allowed_private and ip.is_private and not
                       (ip.is_loopback or ip.is_link_local or ip.is_multicast or
                        ip.is_unspecified or ip.is_reserved))
            if not (_is_public_ip(str(ip)) or (private and not managed_mode)):
                raise ValueError
        return host, port, str(ipaddress.ip_address(addresses[0]))
    except (ValueError, OSError) as exc:
        raise InferenceBoundaryError("Inference destination is not authorized") from exc


class _LimitedResponse:
    def __init__(self, response, resources):
        self._resources = resources
        self._response = response
        self._closed = False

    def __getattr__(self, name):
        return getattr(self._response, name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        global _active
        if not self._closed:
            self._closed = True
            try:
                self._response.close()
            finally:
                with _lock:
                    _active -= 1
                self._resources.close()


def local_inference_url(url: str) -> str:
    if not url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise InferenceBoundaryError("Invalid inference endpoint")
    try:
        parts = urlsplit(url)
        port = parts.port
        if (parts.scheme not in {"http", "https"} or parts.hostname not in {"localhost", "127.0.0.1", "::1"}
                or parts.username is not None or parts.password is not None or parts.fragment
                or port == 0):
            raise ValueError("untrusted inference endpoint")
        if parts.hostname == "localhost":
            if parts.scheme == "https":
                raise ValueError("local HTTPS needs an explicit loopback certificate name")
            parts = parts._replace(netloc="127.0.0.1" + (f":{port}" if port else ""))
        return parts.geturl()
    except ValueError as exc:
        raise InferenceBoundaryError("External inference is disabled until security controls are available") from exc


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_inference(request: urllib.request.Request, *, timeout: float, provider: str = ""):
    global _active, _requests
    try:
        local_url = local_inference_url(request.full_url)
        is_local = True
    except InferenceBoundaryError:
        is_local = False
    managed_mode = os.getenv("LEADBRAIN_MANAGED") == "1"
    if managed_mode and request.data is not None and len(request.data) > 131072:
        raise InferenceBoundaryError("Managed inference input too large")
    if managed_mode and is_local:
        raise InferenceBoundaryError("Managed inference requires an approved HTTPS origin")
    if is_local:
        if provider in {"openrouter", "groq", "cerebras", "gemini"}:
            raise InferenceBoundaryError("Cloud providers cannot use a loopback proxy")
        request.full_url = local_url
        handlers = []
    else:
        host, port, address = _remote_target(request.full_url)
        class PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self):
                raw = socket.create_connection((address, port), self.timeout)
                try:
                    self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
                except BaseException:
                    raw.close()
                    raise
        class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(PinnedHTTPSConnection, req)
        handlers = [PinnedHTTPSHandler()]
    try:
        limit = int(os.environ.get("AI_MAX_REQUESTS", "100"))
        concurrency = int(os.environ.get("AI_MAX_CONCURRENCY", "2"))
        deadline = float(os.environ.get("AI_MAX_REQUEST_SECONDS", "90"))
        if (limit <= 0 or concurrency <= 0 or not math.isfinite(deadline) or
                not math.isfinite(timeout) or deadline <= 0 or timeout <= 0):
            raise ValueError
    except (ValueError, OverflowError) as exc:
        raise InferenceBoundaryError("Invalid inference budget") from exc
    with _lock:
        if (not managed_mode and _requests >= limit) or _active >= concurrency:
            raise InferenceBoundaryError("Inference budget or concurrency limit reached")
        _requests += 1
        _active += 1
    resources = ExitStack()
    try:
        if managed_mode:
            from src.billing.managed import inference_slot
            try:
                resources.enter_context(inference_slot())
            except Exception as exc:
                raise InferenceBoundaryError("Workspace inference unavailable") from exc
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(), *handlers)
        return _LimitedResponse(opener.open(request, timeout=min(timeout, deadline)), resources)
    except BaseException:
        with _lock:
            _active -= 1
        resources.close()
        raise


def read_inference_response(response, *, max_bytes: int = 1_048_576) -> bytes:
    """Read at most the configured response limit plus one detection byte."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise InferenceBoundaryError("Inference response exceeded size limit")
    return data
