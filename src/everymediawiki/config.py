"""Settings: an optional TOML file, overridden by environment variables
(``EMW_DATABASE_URL``, ``EMW_CONTACT_EMAIL``).

Secrets (the database URL carries a password) belong in the environment, not
in the config file. See ``config.example.toml``.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path

from . import __version__

DEFAULT_CONTACT_URL = "https://librarybase.org/wiki/Project:Analytics/EveryMediaWiki"

DEFAULT_SOURCE_INTERVALS: Mapping[str, float] = {"wikiapiary": 10.0}
"""Sources slower than ``source_request_interval`` unless the config says otherwise.
WikiApiary answers 429 to most requests at 1 s; at 10 s pages still need a retry
now and then, but every one gets through."""

REQUESTS_PER_WIKI = 4
"""Requests a check takes on average, for sizing claims: one for a wiki that answers at its
known API, several for one that has to be found or has gone (Fandom's closed wikis averaged
about four seconds each at one request per second)."""

ENV_DATABASE_URL = "EMW_DATABASE_URL"
ENV_CONFIG = "EMW_CONFIG"
ENV_CONTACT_EMAIL = "EMW_CONTACT_EMAIL"
ENV_LIBRARYBASE_USER = "EMW_LIBRARYBASE_USER"
ENV_LIBRARYBASE_PASSWORD = "EMW_LIBRARYBASE_PASSWORD"

_EMAIL_FORBIDDEN = set("()<>;,\"\\") | {" ", "\t", "\r", "\n"}


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    database_url: str | None = None
    contact_url: str = DEFAULT_CONTACT_URL
    contact_email: str | None = None
    """Operator's address, added to the User-Agent so wiki admins can reach whoever runs this copy."""
    log_level: str = "INFO"
    defunct_after_failures: int = 3
    source_request_interval: float = 1.0
    """Minimum seconds between requests to one source host, unless source_request_intervals says otherwise."""
    source_request_intervals: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_SOURCE_INTERVALS))
    """Per-source minimum seconds between requests, by source name. Merged over DEFAULT_SOURCE_INTERVALS."""
    http_timeout: float = 30.0
    exclude_sources: tuple[str, ...] = ()
    """Sources whose wikis are recorded but never checked."""
    exclude_domains: tuple[str, ...] = ()
    """Domains (and their subdomains) whose wikis are recorded but never checked."""
    gone_on_404: tuple[str, ...] = ("fandom.com", "wikia.com", "wikia.org")
    """Domains (and subdomains) where a failed check that got 404 or 410 means the wiki is gone:
    defunct at once, without waiting for defunct_after_failures. Fandom answers 404 for closed wikis."""
    farm_hubs: tuple[str, ...] = ("community.fandom.com",)
    """Hosts where farms send their closed wikis. A wiki answering from one, when it isn't one
    of its own locations, is defunct."""

    # --- checker ---
    check_concurrency: int = 50
    """Requests in flight at once, across all hosts."""
    check_pending: int = 2000
    """Wikis claimed and waiting at once; more than check_concurrency, so a busy farm doesn't stall the rest."""
    host_interval: float = 1.0
    """Seconds between requests to one host, and to one IP address."""
    check_timeout: float = 20.0
    max_response_bytes: int = 5_000_000
    dns_precheck: bool = True
    check_interval_days: float = 7.0
    stable_interval_days: float = 30.0
    stable_sources: tuple[str, ...] = field(default=("wikimedia",))
    """Wikis listed by these sources are checked every stable_interval_days."""
    retry_delays_days: tuple[float, ...] = field(default=(7.0,))
    """Delay before the next check after the 1st, 2nd, ... consecutive failure (the last repeats).
    Weekly by default, like WikiApiary's production bots: defunct after three failed weekly checks."""
    private_recheck_days: float = 30.0
    defunct_recheck_days: float = 90.0
    lease_minutes: float = 120.0
    farm_pending: int | None = None
    """Wikis of one farm claimed at once. By default as many as the farm can be checked within
    half the lease, at an estimated REQUESTS_PER_WIKI requests of host_interval seconds each."""
    check_log_retention_months: int = 13
    """``emw maintain`` drops ``check_log`` months older than this. ``statistics`` is never pruned."""

    # --- emw news (World News) ---
    news_wikidata_classes: tuple[str, ...] = field(default=(
        "Q192283", "Q17232649", "Q1153191", "Q1110794", "Q1193236",
    ))
    """Wikidata classes whose items (direct instances with an official website) news-wikidata reads.
    The default is the small core: news agency, news website, online newspaper, daily newspaper, news media."""
    news_check_interval_days: float = 30.0
    """Days between checks of a news site that answered. Failures follow retry_delays_days and
    defunct_after_failures, as for wikis."""

    # --- emw librarybase ---
    librarybase_api: str = "https://librarybase.org/w/api.php"
    librarybase_edit_interval: float = 1.0
    """Seconds between edits to Librarybase (the plan's floor is 1)."""

    def __post_init__(self) -> None:
        if self.librarybase_edit_interval < 1.0:
            raise ConfigError("librarybase_edit_interval must be at least 1 second")
        for qid in self.news_wikidata_classes:
            if not isinstance(qid, str) or not qid.startswith("Q") or not qid[1:].isdigit():
                raise ConfigError(f"news_wikidata_classes must be Wikidata item ids like Q11032, got {qid!r}")
        if self.farm_pending is not None and (
            isinstance(self.farm_pending, bool) or not isinstance(self.farm_pending, int) or self.farm_pending < 1
        ):
            raise ConfigError(f"farm_pending must be a whole number >= 1, got {self.farm_pending!r}")
        for name, seconds in self.source_request_intervals.items():
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
                raise ConfigError(f"source_request_intervals.{name} must be a number of seconds >= 0, got {seconds!r}")
        email = self.contact_email
        if email is not None and (
            email.count("@") != 1 or email.startswith("@") or email.endswith("@")
            or any(c in _EMAIL_FORBIDDEN for c in email)
        ):
            raise ConfigError(f"contact_email is not a plain email address: {email!r}")

    def farm_claim_limit(self) -> int | None:
        """How many wikis of one farm a run holds at once; None for no limit (no pacing)."""
        if self.farm_pending is not None:
            return self.farm_pending
        if self.host_interval <= 0:
            return None
        return max(1, int(self.lease_minutes * 60 / 2 / (self.host_interval * REQUESTS_PER_WIKI)))

    def source_interval(self, source: str) -> float:
        """Minimum seconds between requests for ``source``.

        >>> s = Settings(source_request_interval=2.0, source_request_intervals={"slow": 30})
        >>> s.source_interval("slow"), s.source_interval("other")
        (30.0, 2.0)
        """
        return float(self.source_request_intervals.get(source, self.source_request_interval))

    @property
    def user_agent(self) -> str:
        """``EveryMediaWikiBot/<version> (+<contact_url>[; <contact_email>])``.

        >>> Settings(contact_url="https://x.example", contact_email="op@x.example").user_agent.split(" ", 1)[1]
        '(+https://x.example; op@x.example)'
        """
        contact = f"+{self.contact_url}"
        if self.contact_email:
            contact += f"; {self.contact_email}"
        return f"EveryMediaWikiBot/{__version__} ({contact})"

    def librarybase_login(self) -> tuple[str, str]:
        """The bot password from the environment; never from the config file."""
        user = os.environ.get(ENV_LIBRARYBASE_USER, "").strip()
        password = os.environ.get(ENV_LIBRARYBASE_PASSWORD, "")
        if not user or not password:
            raise ConfigError(
                f"Set {ENV_LIBRARYBASE_USER} (User@BotName) and {ENV_LIBRARYBASE_PASSWORD} to write to Librarybase"
            )
        return user, password

    def require_database_url(self) -> str:
        if not self.database_url:
            raise ConfigError(
                f"No database configured: set {ENV_DATABASE_URL}, "
                "e.g. postgresql://user:password@host/dbname"
            )
        return self.database_url


def load_settings(path: str | os.PathLike[str] | None = None) -> Settings:
    """Read settings from ``path`` (or ``$EMW_CONFIG``) and the environment."""
    values: dict[str, object] = {}
    path = path or os.environ.get(ENV_CONFIG)
    if path:
        try:
            with Path(path).open("rb") as fh:
                data = tomllib.load(fh)
        except FileNotFoundError as exc:
            raise ConfigError(f"Config file not found: {path}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc
        known = {f.name for f in fields(Settings)}
        unknown = set(data) - known
        if unknown:
            raise ConfigError(f"Unknown setting(s) in {path}: {', '.join(sorted(unknown))}")
        if "database_url" in data:
            raise ConfigError(
                f"Put the database URL in {ENV_DATABASE_URL}, not in {path}: it holds a password."
            )
        values.update(data)
        for key in ("exclude_sources", "exclude_domains", "farm_hubs", "gone_on_404", "stable_sources", "retry_delays_days",
                    "news_wikidata_classes"):
            if key in values:
                values[key] = tuple(values[key])  # type: ignore[arg-type]
        if "source_request_intervals" in values:
            given = values["source_request_intervals"]
            if not isinstance(given, dict):
                raise ConfigError(f"source_request_intervals in {path} must be a table, e.g. [source_request_intervals]")
            from .sources import SOURCES  # here, not at the top: sources pull in their parsers

            from .news.sources import news_sources

            known = set(SOURCES) | set(news_sources())
            unknown = set(given) - known
            if unknown:
                raise ConfigError(
                    f"Unknown source(s) in source_request_intervals in {path}: {', '.join(sorted(unknown))}; "
                    f"choose from {', '.join(sorted(known))}"
                )
            values["source_request_intervals"] = {**DEFAULT_SOURCE_INTERVALS, **given}

    if url := os.environ.get(ENV_DATABASE_URL):
        values["database_url"] = url
    if email := os.environ.get(ENV_CONTACT_EMAIL, "").strip():
        values["contact_email"] = email
    return Settings(**values)  # type: ignore[arg-type]
