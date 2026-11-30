"""Validate URLs before submitting them to the remote webpage provider."""

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit


PUBLIC_URL_LIMIT = 8192
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_SPECIAL_SUFFIXES = (
    "localhost", "local", "localdomain", "internal", "intranet", "lan", "home.arpa",
    "ts.net", "onion", "test", "invalid", "example",
)
_V4_PROTOCOL_ASSIGNMENTS = ipaddress.IPv4Network("192.0.0.0/24")
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


@dataclass(frozen=True)
class PublicURL:
    original: str
    canonical: str
    hostname: str


def public_url(url: str) -> PublicURL:
    if not isinstance(url, str) or not 1 <= len(url) <= PUBLIC_URL_LIMIT:
        raise ValueError("invalid URL length")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\" for char in url):
        raise ValueError("invalid character in URL")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise ValueError("expected an HTTP(S) URL without credentials")
    if not parts.netloc.isascii() or "%" in parts.netloc or parts.netloc.endswith(":"):
        raise ValueError("invalid URL host")
    host = public_hostname(parts.hostname)
    if parts.netloc.startswith("[") and not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", parts.netloc):
        raise ValueError("invalid IPv6 authority")
    port = parts.port
    if port == 0:
        raise ValueError("invalid URL port")
    default_port = 443 if parts.scheme == "https" else 80
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != default_port:
        authority += f":{port}"
    clean = urlunsplit((parts.scheme, authority, parts.path or "/", parts.query, ""))
    return PublicURL(original=url, canonical=clean, hostname=host)


def public_hostname(host: str) -> str:
    if not host.isascii() or "%" in host:
        raise ValueError("invalid hostname")
    host = host.lower().removesuffix(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if (
            len(host) > 253 or len(labels) < 2 or not all(_LABEL.fullmatch(label) for label in labels)
            or labels[-1].isdigit() or labels[-1].startswith("0x")
            or any(domain_matches(host, special) for special in _SPECIAL_SUFFIXES)
        ):
            raise ValueError("expected a public hostname") from None
        return host
    if not address.is_global or address.is_multicast or address.is_reserved or address in _V4_PROTOCOL_ASSIGNMENTS:
        raise ValueError("expected a public IP address")
    if isinstance(address, ipaddress.IPv6Address) and (
        address.ipv4_mapped is not None or address.sixtofour is not None or address.teredo is not None
        or address in _NAT64
    ):
        raise ValueError("encoded IP addresses are not supported")
    return str(address)


def domain_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)
