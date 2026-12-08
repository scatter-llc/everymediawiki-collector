"""Domain normalization.

Every wiki is matched across sources by its *domain key*: the host, lowercased,
IDNA-encoded (punycode), with a single leading ``www.`` removed. The *literal*
domain (same normalization, ``www.`` kept) is stored as well, because other
systems -- Triplespace ``Domain:`` entities, for one -- keep ``www.`` distinct.

Ports, paths, user info and trailing dots are not part of a domain.

A domain alone does not identify a wiki: some farms serve several wikis under
path prefixes on one host (Fandom language wikis at ``x.fandom.com/es/``,
self-hosted farms at ``example.org/wiki1/w/``). A wiki's identity is therefore
its *location*: the domain key plus a *path prefix*, ``""`` for the host root.
See :func:`path_prefix` for how the prefix is derived from a URL.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import unquote
from dataclasses import dataclass
from urllib.parse import urlsplit

import idna

__all__ = [
    "Domain",
    "InvalidDomain",
    "Location",
    "domain_key",
    "host_from_url",
    "locate",
    "normalize",
    "path_prefix",
]

# Permissive on purpose: real wikis live on hosts with underscores, and we are
# matching what exists, not enforcing RFC 1123.
_ASCII_LABEL = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$")
# Full-width and ideographic dots that UTS #46 maps to '.'.
_DOTS = str.maketrans({"。": ".", "．": ".", "｡": "."})


class InvalidDomain(ValueError):
    """The input does not contain a usable host name."""


@dataclass(frozen=True, slots=True)
class Domain:
    literal: str
    """Normalized host as the wiki answers on it, ``www.`` kept."""
    key: str
    """Matching key: ``literal`` without one leading ``www.``."""


def host_from_url(value: str) -> str:
    """Extract the raw host from a URL, a scheme-less URL or a bare host.

    Accepts ``https://x.org/w/api.php``, ``//x.org/wiki``, ``x.org/wiki/Main``,
    ``x.org:8080`` and ``x.org``. The result is not yet normalized.
    """
    if not isinstance(value, str):
        raise InvalidDomain(f"not a string: {value!r}")
    text = value.strip()
    if not text:
        raise InvalidDomain("empty value")
    if "://" not in text and not text.startswith("//"):
        text = "//" + text
    try:
        parts = urlsplit(text)
        host = parts.hostname  # lowercases ASCII, strips port, user info and IPv6 brackets
    except ValueError as exc:  # e.g. an invalid port or unbalanced bracket
        raise InvalidDomain(f"cannot parse {value!r}: {exc}") from exc
    if not host:
        raise InvalidDomain(f"no host in {value!r}")
    return host


def _normalize_host(host: str) -> str:
    host = host.translate(_DOTS).strip().rstrip(".")
    if not host:
        raise InvalidDomain("empty host")

    try:
        return ipaddress.ip_address(host).compressed
    except ValueError:
        pass

    if host.isascii():
        host = host.lower()
    else:
        try:
            host = idna.encode(host, uts46=True).decode("ascii")
        except idna.IDNAError as exc:
            raise InvalidDomain(f"invalid internationalized host {host!r}: {exc}") from exc

    if len(host) > 253:
        raise InvalidDomain(f"host too long: {host!r}")
    labels = host.split(".")
    for label in labels:
        if not _ASCII_LABEL.match(label):
            raise InvalidDomain(f"invalid label {label!r} in {host!r}")
    if len(labels) < 2 and host != "localhost":
        raise InvalidDomain(f"not a fully qualified host: {host!r}")
    return host


def domain_key(literal: str) -> str:
    """Strip one leading ``www.`` from an already-normalized host.

    The prefix is kept when removing it would leave a single label
    (``www.example`` stays as it is) and for IP addresses.
    """
    if literal.startswith("www.") and "." in literal[4:]:
        return literal[4:]
    return literal


def normalize(value: str) -> Domain:
    """Normalize a URL or host into a :class:`Domain`.

    >>> normalize("https://WWW.Example.org:8080/w/api.php")
    Domain(literal='www.example.org', key='example.org')
    """
    literal = _normalize_host(host_from_url(value))
    try:
        ipaddress.ip_address(literal)
        return Domain(literal=literal, key=literal)
    except ValueError:
        return Domain(literal=literal, key=domain_key(literal))


# Directories MediaWiki is conventionally installed in. As the last segment of a
# script path they say where the software lives, not which wiki it is.
SCRIPT_DIRS = frozenset({"w", "mw", "wiki", "mediawiki"})


@dataclass(frozen=True, slots=True)
class Location:
    domain: Domain
    path: str
    """Path prefix: ``""`` for the host root, otherwise ``/seg[/seg...]``, lowercase."""

    @property
    def key(self) -> tuple[str, str]:
        """The identity used to match a wiki across sources."""
        return (self.domain.key, self.path)


def path_prefix(url: str) -> str:
    """Derive the path prefix that tells apart wikis sharing one host.

    Works on API URLs, script paths and site or article URLs:

    1. query and fragment are ignored;
    2. the path is cut at the first ``*.php`` segment (``api.php``,
       ``index.php/Title``) or else at an article path (``wiki/<Title>``);
    3. a trailing conventional install directory (``w``, ``mw``, ``wiki``,
       ``mediawiki``) is dropped;
    4. what remains is lowercased and percent-decoded.

    >>> path_prefix("https://en.wikipedia.org/w/api.php")
    ''
    >>> path_prefix("https://x.fandom.com/es/wiki/Main_Page")
    '/es'
    >>> path_prefix("https://example.org/wiki1/w/api.php")
    '/wiki1'

    Known limitation: a main-page URL using root short URLs
    (``https://x.org/Main_Page``) yields ``/main_page``. Prefer an API URL
    whenever the source has one; the checker settles the prefix from the
    wiki's own ``scriptpath`` once it answers.
    """
    text = url.strip()
    if "://" not in text and not text.startswith(("//", "/")):
        text = "//" + text
    try:
        path = urlsplit(text).path
    except ValueError as exc:
        raise InvalidDomain(f"cannot parse {url!r}: {exc}") from exc

    segments = [unquote(s) for s in path.split("/") if s]
    for i, seg in enumerate(segments):
        if seg.lower().endswith(".php"):
            segments = segments[:i]
            break
    else:
        for i, seg in enumerate(segments[:-1]):
            if seg.lower() == "wiki":
                segments = segments[:i]
                break
    if segments and segments[-1].lower() in SCRIPT_DIRS:
        segments = segments[:-1]
    return "".join("/" + s.lower() for s in segments)


def locate(url: str) -> Location:
    """Normalize a URL into a wiki :class:`Location` (domain and path prefix).

    >>> locate("https://www.X.fandom.com/es/api.php").key
    ('x.fandom.com', '/es')
    """
    return Location(domain=normalize(url), path=path_prefix(url))
