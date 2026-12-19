"""Task scope and robots decisions, independent of business qualification."""
from __future__ import annotations

import re
from urllib.parse import quote, urlsplit, urlunsplit, urljoin


READER_BLOCK_MARKERS = (
    "just a moment...",
    "verify you are human",
    "attention required! | cloudflare",
    "access denied",
    "enable javascript and cookies to continue",
    "checking if the site connection is secure",
    "please complete the security check",
    "captcha",
)


def read_only_path(path: str) -> bool:
    """Exclude action URLs from discovery and agent navigation."""
    from urllib.parse import unquote
    return not re.search(r"(?:logout|login|sign[-_]?in|checkout|purchase|delete|unsubscribe|submit)",
                         unquote(path), re.I)


def canonical(url: str) -> str:
    from src.net.url_guard import validate_public_http_url
    if len(url) > 2048 or "\\" in url or any(ord(c) < 32 for c in url):
        raise ValueError("Invalid URL")
    parts = urlsplit(validate_public_http_url(url, resolve_dns=False))
    host = parts.hostname.encode("idna").decode().lower().rstrip(".")
    if not host or not re.fullmatch(r"[a-z0-9.:-]+", host):
        raise ValueError("Invalid host")
    if ":" in host:
        host = "[" + host + "]"
    if parts.port not in (None, 443 if parts.scheme == "https" else 80):
        raise ValueError("Only standard public ports are supported")
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if any(_normalize(segment) in (".", "..") for segment in path.split("/")):
        raise ValueError("Ambiguous path segments")
    query = quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
    clean = urlunsplit((parts.scheme, host, path, query, ""))
    if len(clean) > 2048:
        raise ValueError("URL too long")
    return validate_public_http_url(clean, resolve_dns=False)


def scoped(scope, url, parent=None):
    try:
        target = canonical(urljoin(parent, url) if parent else url)
        parts = urlsplit(target)
        if not read_only_path(parts.path):
            return None
        host = parts.hostname
        if scope.allowed_domains and host not in scope.allowed_domains:
            return None
        if parent and parent.startswith("https:") and target.startswith("http:"):
            return None
        if parent and not scope.follow_external_links and host != urlsplit(parent).hostname:
            return None
        return target
    except (ValueError, UnicodeError):
        return None


def _normalize(value):
    def decode(match):
        ch = chr(int(match[1], 16))
        return ch if ch.isascii() and (ch.isalnum() or ch in "-._~") else match[0].upper()
    return re.sub(r"%([0-9a-fA-F]{2})", decode, quote(value, safe="/%:?&=*!$'()+,;@"))


def _matches(pattern, path):
    # Literal segments avoid untrusted regexes and exponential wildcard backtracking.
    exact = pattern.endswith("$")
    pieces = pattern.removesuffix("$").split("*")
    if not path.startswith(pieces[0]):
        return False
    if len(pieces) == 1:
        return not exact or path == pieces[0]
    index = len(pieces[0])
    for piece in pieces[1:-1]:
        start = path.find(piece, index)
        if start < 0:
            return False
        index = start + len(piece)
    return path.endswith(pieces[-1], index) if exact else path.find(pieces[-1], index) >= 0


def robots_decision(text, url, agent):
    groups = []
    names, rules = [], []
    for line in text.lstrip("\ufeff").splitlines():
        key, _, value = line.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if rules:
                groups.append((names, rules))
                names, rules = [], []
            if value:
                names.append(value.lower())
        elif names and key in {"allow", "disallow", "crawl-delay"}:
            rules.append((key, value))
    groups.append((names, rules))
    product = agent.lower().split("/")[0]
    selected = [r for n, r in groups if product in n] or [r for n, r in groups if "*" in n]
    parts = urlsplit(url)
    path = _normalize(parts.path + ("?" + parts.query if parts.query else ""))
    best, delay = (-1, True), 1.0
    for rules in selected:
        for key, value in rules:
            if key == "crawl-delay":
                try:
                    delay = max(delay, float(value))
                except ValueError:
                    pass
            elif value:
                pattern = _normalize(value)
                if _matches(pattern, path):
                    best = max(best, (len(pattern.rstrip("$").replace("*", "")), key == "allow"))
    return best[1], delay
