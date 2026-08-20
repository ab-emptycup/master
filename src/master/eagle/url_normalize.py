from __future__ import annotations

import string
import unicodedata
from ipaddress import AddressValueError, IPv4Address, IPv6Address
from urllib.parse import SplitResult, unquote, urlsplit

from master.eagle.errors import UnsupportedURL
from master.eagle.models import NormalizedURL

_HEX_DIGITS = frozenset(string.hexdigits)
_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_url(raw: str) -> NormalizedURL:
    if "\\" in raw:
        raise UnsupportedURL("backslash_in_url", "URL contains a literal backslash")

    parsed = urlsplit(raw)

    scheme = parsed.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        raise UnsupportedURL("unsupported_scheme", f"Unsupported URL scheme: {parsed.scheme!r}")

    if parsed.username is not None or parsed.password is not None:
        raise UnsupportedURL("url_credentials", "URL credentials are not allowed")

    host = _normalize_host(parsed)

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsupportedURL("invalid_host", "Invalid port") from exc

    if port is None or port == _DEFAULT_PORTS[scheme]:
        origin = f"{scheme}://{host}"
    else:
        origin = f"{scheme}://{host}:{port}"

    path = _normalize_path(parsed.path)

    return NormalizedURL(origin=origin, path=path, raw_url=raw)


def _normalize_host(parsed: SplitResult) -> str:
    hostname = parsed.hostname
    if not hostname:
        raise UnsupportedURL("invalid_host", "URL is missing a host")

    if parsed.netloc.startswith("["):
        return _normalize_ipv6_host(hostname)

    try:
        return str(IPv4Address(hostname))
    except AddressValueError:
        pass

    host = hostname[:-1] if hostname.endswith(".") else hostname
    if not host:
        raise UnsupportedURL("invalid_host", "URL host is empty")

    labels = []
    for label in host.split("."):
        if label.isascii():
            labels.append(label.lower())
            continue
        try:
            labels.append(label.encode("idna").decode("ascii"))
        except UnicodeError as exc:
            raise UnsupportedURL("invalid_host", f"Invalid IDNA host label: {label!r}") from exc
    return ".".join(labels)


def _normalize_ipv6_host(hostname: str) -> str:
    try:
        unquoted = unquote(hostname, encoding="utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise UnsupportedURL("invalid_host", "Invalid IPv6 host encoding") from exc
    if "%" in unquoted:
        raise UnsupportedURL("invalid_host", "IPv6 zone IDs are not allowed")
    try:
        address = IPv6Address(unquoted)
    except AddressValueError as exc:
        raise UnsupportedURL("invalid_host", f"Invalid IPv6 host: {hostname!r}") from exc
    return f"[{address.compressed}]"


def _normalize_path(raw_path: str) -> str:
    if raw_path == "":
        return "/"

    _reject_invalid_percent_encoding(raw_path)
    lowered = raw_path.lower()
    if "%2f" in lowered or "%5c" in lowered:
        raise UnsupportedURL("encoded_separator", "Encoded path separators are not allowed")

    try:
        decoded = unquote(raw_path, encoding="utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise UnsupportedURL("invalid_percent_encoding", "Invalid percent-encoded UTF-8") from exc
    decoded = unicodedata.normalize("NFC", decoded)

    # decoded always starts with "/"; segments[0] is the empty string before it.
    segments = decoded.split("/")
    kept: list[str] = []
    for segment in segments[1:]:
        if segment == ".":
            continue
        if segment == "..":
            if kept:
                kept.pop()
            continue
        kept.append(segment)

    # a single trailing slash is a directory marker and is dropped, except at root
    if len(kept) > 1 and kept[-1] == "":
        kept.pop()

    return "/" + "/".join(_quote_segment(segment) for segment in kept)


def _reject_invalid_percent_encoding(s: str) -> None:
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "%":
            if i + 3 > n or s[i + 1] not in _HEX_DIGITS or s[i + 2] not in _HEX_DIGITS:
                raise UnsupportedURL("invalid_percent_encoding", f"Invalid percent-encoding at {i}")
            i += 3
        else:
            i += 1


def _quote_segment(segment: str) -> str:
    out: list[str] = []
    for ch in segment:
        if ch in _UNRESERVED:
            out.append(ch)
        else:
            out.extend(f"%{byte:02X}" for byte in ch.encode("utf-8"))
    return "".join(out)
