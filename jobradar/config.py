"""Settings from config.toml, overridden by config.local.toml when present."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_FILE = "config.toml"
LOCAL_CONFIG_FILE = "config.local.toml"


@dataclass
class HttpSettings:
    user_agent: str = "job-radar/0.1 (personal use; {contact})"
    fallback_user_agent: str = "Mozilla/5.0"
    timeout_seconds: float = 20
    max_per_host: int = 2
    page_delay_seconds: float = 0.5
    # A source that answers 429 (too many requests): first wait before retrying
    # (then 3x, 6x), unless it says how long in Retry-After; and the extra pause
    # before each later request to it in the same scan.
    rate_limit_wait_seconds: float = 5.0
    rate_limited_delay_seconds: float = 2.0


DEFAULT_SEARCH_TERMS = ["data", "machine learning", "artificial intelligence", "analyst", "analytics"]


@dataclass
class WorkdaySettings:
    # False pauses every Workday board: scans skip them entirely (no requests),
    # and they aren't counted as failing. For when Workday's bot protection
    # blocks the scan; set back to True to try again.
    enabled: bool = True
    max_list: int = 400
    max_details_per_scan: int = 15
    delay_seconds: float = 1.0
    # Every company's Workday site runs on Workday's own servers, which limit
    # requests from one address across all of them: one request at a time, at
    # least this far apart, for all Workday boards together.
    min_interval_seconds: float = 4.0
    # Used for big Workday boards until saved searches exist (phase 3).
    search_terms: list[str] = field(default_factory=lambda: list(DEFAULT_SEARCH_TERMS))
    # Empty: plain httpx, which Workday's bot protection challenges (HTTP 429 +
    # cf-mitigated: challenge) from every address we tried. A curl_cffi
    # impersonation such as "chrome" sends a browser's TLS handshake instead,
    # with our own user agent, which read every board tested on 2026-12-02
    # (docs/workday-block.md). "" turns it off; other values are curl_cffi's
    # own names: chrome, chrome124, safari, firefox, edge.
    impersonate: str = ""


@dataclass
class AdzunaSettings:
    app_id: str = ""
    app_key: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.app_id and self.app_key)


@dataclass
class OllamaSettings:
    """A local Ollama server, asked about job levels only when you run it."""
    url: str = "http://localhost:11434"
    model: str = "gemma4:31b-cloud"
    timeout_seconds: float = 180
    max_chars: int = 6000  # of each description sent


@dataclass
class ClaudeSettings:
    """Claude through the Claude Code CLI (`claude -p`), on your Claude subscription.

    Sign in once with `claude` (laptop), or set CLAUDE_CODE_OAUTH_TOKEN from
    `claude setup-token` (a server without a browser)."""
    command: str = "claude"
    model: str = "sonnet"  # an alias (haiku, sonnet, opus) or a full model name
    timeout_seconds: float = 180
    max_chars: int = 6000  # of each description sent


@dataclass
class Settings:
    root: Path
    database: Path
    contact: str = ""
    # Jobs posted longer ago than this aren't kept: scans skip them, old ones
    # are deleted after each scan (never ones you track), and undated ones
    # found that long ago are hidden. 0 keeps everything.
    max_age_days: int = 30
    http: HttpSettings = field(default_factory=HttpSettings)
    workday: WorkdaySettings = field(default_factory=WorkdaySettings)
    smartrecruiters_max_age_days: int = 180
    details_per_board: int = 60  # detail pages fetched per board per scan
    adzuna: AdzunaSettings = field(default_factory=AdzunaSettings)
    ollama: OllamaSettings = field(default_factory=OllamaSettings)
    claude: ClaudeSettings = field(default_factory=ClaudeSettings)
    ai_provider: str = "ollama"  # who "Ask AI" asks: "ollama" or "claude"

    @property
    def ai_name(self) -> str:
        """The model "Ask AI" uses, as shown on the button."""
        return f"Claude ({self.claude.model})" if self.ai_provider == "claude" else self.ollama.model

    @property
    def user_agent(self) -> str:
        contact = self.contact or "no contact set"
        return self.http.user_agent.replace("{contact}", contact)


def _read(path: Path) -> dict:
    if not path.is_file():
        return {}
    with path.open("rb") as f:
        return tomllib.load(f)


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _pick(cls, data: dict):
    """Build a settings dataclass from the keys it knows; ignore the rest."""
    known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
    return cls(**known)


def load_settings(root: Path | str | None = None) -> Settings:
    """Load settings for the project folder *root* (default: current folder)."""
    root = Path(root) if root is not None else Path.cwd()
    data = _merge(_read(root / CONFIG_FILE), _read(root / LOCAL_CONFIG_FILE))
    general = data.get("general", {})

    database = Path(general.get("database", "data/jobradar.db"))
    if not database.is_absolute():
        database = root / database

    return Settings(
        root=root,
        database=database,
        contact=general.get("contact", ""),
        max_age_days=int(general.get("max_age_days", 30)),
        http=_pick(HttpSettings, data.get("http", {})),
        workday=_pick(WorkdaySettings, data.get("workday", {})),
        smartrecruiters_max_age_days=data.get("smartrecruiters", {}).get("max_age_days", 180),
        details_per_board=data.get("details", {}).get("max_per_board", 60),
        adzuna=_pick(AdzunaSettings, data.get("adzuna", {})),
        ollama=_pick(OllamaSettings, data.get("ollama", {})),
        claude=_pick(ClaudeSettings, data.get("claude", {})),
        ai_provider=data.get("ai", {}).get("provider", "ollama"),
    )
