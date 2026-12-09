"""Settings: an optional TOML file, overridden by environment variables
(``EMW_DATABASE_URL``, ``EMW_CONTACT_EMAIL``).

Secrets (the database URL carries a password) belong in the environment, not
in the config file. See ``config.example.toml``.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from . import __version__

DEFAULT_CONTACT_URL = "https://librarybase.org/wiki/Project:Analytics/EveryMediaWiki"

ENV_DATABASE_URL = "EMW_DATABASE_URL"
ENV_CONFIG = "EMW_CONFIG"
ENV_CONTACT_EMAIL = "EMW_CONTACT_EMAIL"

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
    """Minimum seconds between requests to one source host (WikiApiary's firewall wants ~1 s)."""
    http_timeout: float = 30.0
    exclude_sources: tuple[str, ...] = field(default=("fandom",))
    """Sources whose wikis are recorded but never checked (open decision 2)."""
    exclude_domains: tuple[str, ...] = field(default=("fandom.com", "wikia.com", "wikia.org"))
    """Domains (and their subdomains) whose wikis are recorded but never checked."""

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
    check_log_retention_months: int = 13
    """``emw maintain`` drops ``check_log`` months older than this. ``statistics`` is never pruned."""

    def __post_init__(self) -> None:
        email = self.contact_email
        if email is not None and (
            email.count("@") != 1 or email.startswith("@") or email.endswith("@")
            or any(c in _EMAIL_FORBIDDEN for c in email)
        ):
            raise ConfigError(f"contact_email is not a plain email address: {email!r}")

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
        for key in ("exclude_sources", "exclude_domains", "stable_sources", "retry_delays_days"):
            if key in values:
                values[key] = tuple(values[key])  # type: ignore[arg-type]

    if url := os.environ.get(ENV_DATABASE_URL):
        values["database_url"] = url
    if email := os.environ.get(ENV_CONTACT_EMAIL, "").strip():
        values["contact_email"] = email
    return Settings(**values)  # type: ignore[arg-type]
