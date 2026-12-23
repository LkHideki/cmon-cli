"""cmon — Claude Monitor. Track your Claude plan consumption over time.

Source: private endpoint https://claude.ai/api/oauth/usage (same as the app uses).
Token, resolved in order:
  1. CLAUDE_OAUTH_TOKEN environment variable (useful in CI / override);
  2. OS secure vault — Keychain (macOS), Credential Manager (Windows) or
     Secret Service (Linux) —, saved once with `cmon token set`;
  3. Claude Code credentials, if you're logged in (zero friction).
Claude Code's credentials are only ever read: cmon never refreshes them (refresh tokens
rotate on use, so doing so would log Claude Code out). When that token has expired or is rejected,
cmon runs one small `claude -p`, and Claude Code renews its own token.

  cmon now         # current usage + reset + rate/projection (--advice adds pacing tips)
  cmon collect     # save 1 snapshot to database (run via cron every ~20min)
  cmon trends      # consumption history: per-label summary + per-cycle peaks/anomaly
  cmon plot        # charts -> PNG: trajectory, pace-vs-target, burn by model
  cmon backtest    # how accurate past projections were (--replay scores existing history)
  cmon tune        # fit the projection's parameters to your own history
  cmon token set   # save token to OS secure vault (cross-platform)
"""

import argparse
import bisect
import getpass
import hashlib
import itertools
import json
import math
import os
import subprocess
import sys
import tempfile
from collections import namedtuple
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol, runtime_checkable

# One cycle of a window's snapshots (segmented at each reset). Native replacement
# for the pandas DataFrame slices _cycles() used to return: .ts is a list of
# tz-aware datetimes, .percent a list of floats.
Cycle = namedtuple("Cycle", "ts percent")

CMON_HOME = os.path.expanduser("~/.cmon")


def _load_env_files() -> None:
    """Apply KEY=VALUE files before any setting below is read. Only two trusted places:
    ~/.cmon/.env (user config) and the .env of the cmon checkout itself (development). Never
    the current directory: a .env in whatever repo you happen to run cmon from could set
    CMON_HOOK (a shell command run on alerts), CMON_DB, or another account's
    CLAUDE_OAUTH_TOKEN. Real environment variables win; files writable by others are skipped."""
    for path in (os.path.join(CMON_HOME, ".env"),
                 os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")):
        if not os.path.isfile(path):
            continue  # common case: no python-dotenv import at all
        try:
            st = os.stat(path)
            if st.st_mode & 0o022 or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
                print(f"cmon: ignoring {path}: writable by others or not owned by you", file=sys.stderr)
                continue
            from dotenv import dotenv_values
            for key, value in dotenv_values(path).items():
                if value is not None:
                    os.environ.setdefault(key, value)
        except Exception:
            pass


_load_env_files()


def _private_dir(path: str) -> None:
    """Create a directory only the user can enter (0700), tightening an existing one we own.
    ~/.cmon holds usage history, project names, session ids and alert state."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        st = os.stat(path)
        if st.st_mode & 0o077 and (not hasattr(os, "getuid") or st.st_uid == os.getuid()):
            os.chmod(path, 0o700)
    except OSError:
        pass


def _child_env(**extra) -> dict:
    """Environment for processes cmon spawns (alert hook, claude -p): everything except cmon's
    own credential, which they have no business seeing (a hook that logs its env would leak it)."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_OAUTH_TOKEN"}
    env.update(extra)
    return env

# Fixed home, not cwd: a relative default split history across every directory cmon ran in.
DB = os.environ.get("CMON_DB") or os.path.join(CMON_HOME, "usage.duckdb")
URL = "https://claude.ai/api/oauth/usage"
# UA is required: without it claude.ai's Cloudflare returns 403 ("Just a moment").
UA = "claude-cli/1.0 (external, cli)"
LABELS = {"session": "Current session", "weekly_all": "All models"}
SERVICE, ACCOUNT = "cmon", "claude-oauth"  # entry in the OS secure vault (manual token set)
# Legacy (<= 0.5): a refresh chain cmon derived from Claude Code's refresh_token. Never used
# now; purged from the vault once (see _purge_legacy_chain).
LEGACY_AUTO_ACCOUNT = "claude-oauth-auto"
_ENV_ERRORS: list[str] = []  # invalid CMON_* numbers, which main() reports before any command runs


def _env_number(name: str, default, kind=int):
    """The number in env var NAME, or DEFAULT when it's unset. An invalid value is recorded in
    _ENV_ERRORS, not raised: raised here, at import, it was a traceback before main() could say
    anything, and its exit 1 is what 'guard' means by "at or above --max"."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return kind(raw)
    except ValueError:
        _ENV_ERRORS.append(f"{name}={raw!r} is not {'a whole number' if kind is int else 'a number'}")
        return default


RETRIES = _env_number("CMON_RETRIES", 3)
DEDUP_SECS = _env_number("CMON_DEDUP_SECS", 60)  # window to deduplicate collect
ALERT_LEAD_MIN = _env_number("CMON_ALERT_LEAD", 60)  # minutes-before-reset to alert (5h window)
ALERT_LEAD_WEEKLY_MIN = _env_number("CMON_ALERT_LEAD_WEEKLY", 180)  # same, for the weekly window
# Per-window lead (minutes-before-reset) for the time-based alert. Extend here to cover more windows.
LEAD_MIN_BY_KEY = {"session": ALERT_LEAD_MIN, "weekly_all": ALERT_LEAD_WEEKLY_MIN}
LEAD_LABEL_BY_KEY = {"session": "5h window", "weekly_all": "Weekly limit"}
MAX_JSONL_LINE = 4 << 20  # 4 MiB: skip parsing absurdly large transcript lines (secperf F4 DoS guard)
# Hourly-profile learning (see _hour_profile). Only *dense* snapshot pairs shape the hour
# histogram: a wide gap can't say when inside it the usage happened, and spreading it evenly
# invents consumption at 4am. Recency decays instead of being truncated so the shape drifts
# with your routine rather than jumping when a day leaves a fixed window.
PROFILE_PAIR_MAX_H = _env_number("CMON_PROFILE_PAIR_MAX_H", 1.5, float)   # gap above this = ignorance
PROFILE_HALFLIFE_D = _env_number("CMON_PROFILE_HALFLIFE_D", 10.0, float)  # weight half-life
PROFILE_MAX_AGE_D = _env_number("CMON_PROFILE_MAX_AGE_D", 42.0, float)    # hard cutoff (~2 half-lives+)
PROFILE_MIN_HOURS = _env_number("CMON_PROFILE_MIN_HOURS", 24.0, float)    # dense coverage needed
PROFILE_MIN_DAYS = _env_number("CMON_PROFILE_MIN_DAYS", 3)                # days of token_log needed
PROFILE_MIN_BUCKETS = _env_number("CMON_PROFILE_MIN_BUCKETS", 8)          # distinct hours needed
PROFILE_MIN_BUCKET_H = 0.5   # below this an hour bucket is "unobserved" (one noisy sample)
PROFILE_PSEUDO_H = 1.0       # shrinkage strength toward the local prior, in observed-hour units
PROFILE_FLOOR = 0.02         # no hour is ever exactly 0 intensity (kills divide-by-zero anchors)
PROFILE_ACTIVE_FRAC = 0.05   # a day-hour is "active" above this fraction of the mean intensity
QUIET_MULT = 0.05            # intensity multiplier inside declared quiet hours
# Forecast logging (see _log_forecasts / backtest): predictions are stored so they can be
# scored against reality later. Kept cheap — one write per interval, pruned by age.
FORECAST_EVERY_S = _env_number("CMON_FORECAST_EVERY_S", 900)  # dedup between writes
FORECAST_HORIZONS = (1.0, 3.0, 6.0)  # fixed horizons, plus each window's own time-to-reset
FORECAST_MATCH_MIN = _env_number("CMON_FORECAST_MATCH_MIN", 20)  # snapshot match window
FORECAST_KEEP_D = _env_number("CMON_FORECAST_KEEP_D", 60)  # retention
# Tunable model parameters, with the values used until 'cmon tune' has evidence to change them.
# Persisted as one small JSON row in `meta` (a few hundred bytes) rather than a new table or
# file: they are three numbers, and they belong next to the history they were fitted on.
#   halflife_d — recency half-life of the learned shape, in days
#   harmonics  — 0 = 3-point circular smoothing; 2-3 = weighted Fourier fit of the daily cycle
#   blend      — how much of the profile to trust vs the flat rate (1 = all profile, 0 = linear)
#   robust     — damp rarely-used hours: est × occupancy^robust, occupancy = recency-weighted
#                share of days with real activity in that hour (0 = plain mean). A single 4am
#                burst night stops crediting every future 4am with burst-level intensity.
PARAM_DEFAULTS = {"halflife_d": 10.0, "harmonics": 0.0, "blend": 1.0, "robust": 0.5}
PARAM_GRID = {"halflife_d": [5.0, 10.0, 21.0], "harmonics": [0.0, 2.0, 3.0],
              "blend": [0.0, 0.5, 1.0], "robust": [0.0, 0.5, 1.0]}
TUNE_STEP = 24  # subsample the history when tuning: 27 candidates x a full replay is minutes
TUNE_MIN_GAIN = 0.05  # MAE points a candidate must win by before it's worth persisting
PARAM_MIN_SCORED = _env_number("CMON_TUNE_MIN_SCORED", 200)  # per-band evidence needed
# How each projection source is described to the user, keyed by _project()'s third return value.
PROJ_NOTE = {"learned": " (weighted by your usage profile)",
             "quiet_hours": " (skipping your quiet hours)"}
PROJ_NOTE_SHORT = {"learned": " (profile-weighted)", "quiet_hours": " (quiet hours skipped)"}
PROJ_NOTE_WATCH = {"learned": "projection: profile-weighted",
                   "quiet_hours": "projection: skips quiet hours"}

PROVIDER_ORDER = ("claude", "codex")
SCHEMA_VERSION = 2
_DATETIME_TYPE = datetime  # stable even when tests/applications inject a clock via cmon.datetime


class ProviderCapability(StrEnum):
    """A provider's independently discoverable data surfaces."""

    QUOTA = "quota"
    TOKENS = "tokens"
    HISTORY = "history"


class WindowRole(StrEnum):
    """Public role of a quota window; provider-local keys remain separate."""

    FIVE_HOUR = "5h"
    WEEKLY = "weekly"


class ProviderError(Exception):
    """Base provider failure that can be reported without terminating the process."""

    def __init__(self, provider: str, message: str):
        self.provider = provider
        self.message = message
        super().__init__(f"{provider}: {message}")


class ProviderUnavailable(ProviderError):
    """The requested provider/capability is not available in the current environment."""


class MigrationError(RuntimeError):
    """The database schema could not be upgraded atomically."""


def _aware_utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, _DATETIME_TYPE) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _nonnegative_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _identity_text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _provider_name(value: str) -> str:
    provider = _identity_text(value, "provider")
    if provider not in PROVIDER_ORDER:
        raise ValueError(f"provider must be one of {', '.join(PROVIDER_ORDER)}")
    return provider


@dataclass(frozen=True, slots=True)
class UsageLimit:
    """Provider-neutral quota observation.

    ``key`` is local to ``provider``; callers must use the pair as its identity.  The source
    timestamp drives history/staleness and the ingestion timestamp is audit metadata only.
    """

    provider: str
    key: str
    role: WindowRole
    label: str
    percent: float
    window_minutes: int
    observed_at: datetime
    ingested_at: datetime
    source_event_id: str
    resets_at: datetime | None = None
    is_active: bool | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        provider = _provider_name(self.provider)
        key = _identity_text(self.key, "key")
        if key.startswith(f"{provider}:"):
            raise ValueError("key must be provider-local, without a provider prefix")
        try:
            role = self.role if isinstance(self.role, WindowRole) else WindowRole(self.role)
        except (TypeError, ValueError) as exc:
            raise ValueError("role must be '5h' or 'weekly'") from exc
        if isinstance(self.percent, bool) or not isinstance(self.percent, (int, float)):
            raise ValueError("percent must be a finite number between 0 and 100")
        percent = float(self.percent)
        if not math.isfinite(percent) or not 0 <= percent <= 100:
            raise ValueError("percent must be a finite number between 0 and 100")
        window_minutes = _nonnegative_int(self.window_minutes, "window_minutes")
        if window_minutes == 0:
            raise ValueError("window_minutes must be positive")
        if self.is_active is not None and not isinstance(self.is_active, bool):
            raise ValueError("is_active must be bool or None")
        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping")
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "role", role)
        object.__setattr__(self, "label", _identity_text(self.label, "label"))
        object.__setattr__(self, "percent", percent)
        object.__setattr__(self, "window_minutes", window_minutes)
        object.__setattr__(self, "observed_at", _aware_utc(self.observed_at, "observed_at"))
        object.__setattr__(self, "ingested_at", _aware_utc(self.ingested_at, "ingested_at"))
        object.__setattr__(self, "source_event_id", _identity_text(self.source_event_id, "source_event_id"))
        if self.resets_at is not None:
            object.__setattr__(self, "resets_at", _aware_utc(self.resets_at, "resets_at"))
        object.__setattr__(self, "metadata", dict(self.metadata))


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Provider-neutral logical turn usage with mutually exclusive token buckets.

    ``input_tokens`` is uncached input.  Reasoning is informational and must be a subset of
    ``output_tokens``; consequently neither reasoning nor cache is counted twice by totals.
    """

    provider: str
    source_event_id: str
    observed_at: datetime
    ingested_at: datetime
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    thread_id: str = "?"
    turn_id: str = "?"
    model: str = "?"
    surface: str = "?"
    project: str = "?"
    session_id: str = "?"
    source_version: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                     "reasoning_tokens", "source_version"):
            object.__setattr__(self, name, _nonnegative_int(getattr(self, name), name))
        if self.reasoning_tokens > self.output_tokens:
            raise ValueError("reasoning_tokens must be a subset of output_tokens")
        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping")
        object.__setattr__(self, "provider", _provider_name(self.provider))
        object.__setattr__(self, "source_event_id", _identity_text(self.source_event_id, "source_event_id"))
        object.__setattr__(self, "observed_at", _aware_utc(self.observed_at, "observed_at"))
        object.__setattr__(self, "ingested_at", _aware_utc(self.ingested_at, "ingested_at"))
        for name in ("thread_id", "turn_id", "model", "surface", "project", "session_id"):
            object.__setattr__(self, name, _identity_text(getattr(self, name), name))
        object.__setattr__(self, "metadata", dict(self.metadata))

    @property
    def input_total(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def total_tokens(self) -> int:
        return self.input_total + self.output_tokens


@runtime_checkable
class ProviderAdapter(Protocol):
    """I/O boundary implemented by providers; adapters never own DB or process exit policy."""

    provider: str
    capabilities: Collection[ProviderCapability]

    def usage_limits(self) -> Iterable[UsageLimit]: ...

    def token_usage(self, since: datetime | None = None) -> Iterable[TokenUsage]: ...


def resolve_providers(selection: str, capability: ProviderCapability | str,
                      available: Mapping[str, Collection[ProviderCapability | str]]) -> tuple[str, ...]:
    """Pure provider resolver with stable ordering and capability-aware availability."""
    if selection not in ("all", *PROVIDER_ORDER):
        raise ValueError(f"invalid provider {selection!r}; expected all, claude, or codex")
    try:
        needed = capability if isinstance(capability, ProviderCapability) else ProviderCapability(capability)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid provider capability {capability!r}") from exc
    matching = tuple(provider for provider in PROVIDER_ORDER
                     if needed.value in {getattr(item, "value", item) for item in available.get(provider, ())})
    if selection == "all":
        if not matching:
            raise ProviderUnavailable("all", f"no provider offers {needed.value}")
        return matching
    if selection not in matching:
        raise ProviderUnavailable(selection, f"{needed.value} is unavailable")
    return (selection,)


try:  # orjson speeds up log parsing ~2-3x; plain json is the fallback.
    import orjson
    _loads = orjson.loads
except ImportError:
    _loads = json.loads


class FetchError(Exception):
    """Failure to query the usage endpoint, with user-readable message. transient=True when
    waiting can fix it (network, 429/5xx, a Claude Code token that renews when it runs);
    False when it can't (no credential at all, 403 block)."""

    def __init__(self, msg: str, transient: bool = True):
        super().__init__(msg)
        self.transient = transient


def _keyring():
    """keyring module, or None if absent (optional runtime dependency)."""
    try:
        import keyring
        return keyring
    except Exception:
        return None


def _insecure_backend(kr) -> str | None:
    """Backend name if keyring would store the token in cleartext (the plaintext/null/fail
    fallback keyring silently picks on headless/CI), else None — so we never persist a token
    unencrypted while the user believes it sits in a secure vault (secperf F2)."""
    try:
        backend = kr.get_keyring()
    except Exception:
        return None  # can't introspect -> don't block the caller
    cls = f"{type(backend).__module__}.{type(backend).__name__}".lower()
    if any(bad in cls for bad in ("plaintext", ".null.", ".fail.")):
        return getattr(backend, "name", cls)
    return None


def _claude_code_cred() -> dict | None:
    """Claude Code claudeAiOauth blob if logged in: {accessToken, refreshToken, expiresAt}.
    Cross-platform (file on Linux/Windows, Keychain on macOS)."""
    path = os.path.expanduser("~/.claude/.credentials.json")  # Linux, Windows
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)["claudeAiOauth"]
        except Exception:
            pass
    if sys.platform == "darwin":  # macOS stores in Keychain, not file
        try:
            blob = subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                capture_output=True, text=True, check=True).stdout
            return json.loads(blob)["claudeAiOauth"]
        except Exception:
            pass
    return None


def _session():
    """requests.Session with trust_env=False: ignores ambient HTTP(S)_PROXY / netrc / CA
    from the environment, so a stray .env can't route token-bearing calls through a MITM."""
    import requests
    s = requests.Session()
    s.trust_env = False
    return s


def _claude_code_token() -> tuple[str | None, int | None]:
    """(access_token, expiresAt ms) from Claude Code's login, strictly read-only. cmon never
    redeems or stores Claude Code's refresh_token: Anthropic rotates refresh tokens on use, so
    spending it (as cmon <= 0.5 did) silently invalidated Claude Code's copy and logged it out.
    Claude Code renews its own access token whenever it runs; cmon just reads the result."""
    cc = _claude_code_cred() or {}
    tok = cc.get("accessToken")
    exp = cc.get("expiresAt")
    return (tok if isinstance(tok, str) and tok else None), (exp if isinstance(exp, int) else None)


LEGACY_PURGED = os.path.join(CMON_HOME, ".legacy-chain-purged")


def _purge_legacy_chain(kr) -> None:
    """Delete the refresh chain cmon <= 0.5 kept in the vault (a copy of Claude Code's
    refresh_token lineage — a live credential with no remaining use). Once per machine."""
    if os.path.exists(LEGACY_PURGED):
        return
    try:
        if kr.get_password(SERVICE, LEGACY_AUTO_ACCOUNT) is not None:
            kr.delete_password(SERVICE, LEGACY_AUTO_ACCOUNT)
        _private_dir(os.path.dirname(LEGACY_PURGED))
        open(LEGACY_PURGED, "w").close()
    except Exception:
        pass  # vault locked/unavailable: try again next run


CC_SOURCE = "Claude Code credentials"


def _resolve_token() -> tuple[str | None, str | None, int | None]:
    """(source, token, expiresAt ms or None) in order of precedence; Nones if none found."""
    if tok := os.environ.get("CLAUDE_OAUTH_TOKEN"):
        return "env CLAUDE_OAUTH_TOKEN", tok, None
    if kr := _keyring():
        _purge_legacy_chain(kr)
        try:
            if tok := kr.get_password(SERVICE, ACCOUNT):
                return f"OS vault ({kr.get_keyring().name})", tok, None
        except Exception:
            pass
    tok, exp = _claude_code_token()
    return (CC_SOURCE, tok, exp) if tok else (None, None, None)


def get_token(renew_wait: float | None = None) -> tuple[str, str]:
    """(source, token) for the usage API. Raises FetchError (never exits): watch/status/the
    menu bar render it as an offline state instead of dying. RENEW_WAIT: see _renew_token."""
    import time
    src, tok, exp = _resolve_token()
    if not tok:
        raise FetchError("no token — log in to Claude Code, run 'cmon token set', "
                         "or set CLAUDE_OAUTH_TOKEN.", transient=False)
    if exp is not None and exp / 1000 <= time.time():
        if new := _renew_token(tok, renew_wait):
            return src, new
        raise FetchError("Claude Code's access token has expired; it renews the next time Claude "
                         "Code runs (any prompt)." + _renew_hint(renew_wait))
    return src, tok


RENEW_STAMP = os.path.join(CMON_HOME, "renew.stamp")  # mtime = last renewal attempt
RENEW_RETRY_S = 600    # between attempts: a logged-out or offline claude fails every time
RENEW_WAIT_S = 30      # how long now/collect/watch wait for the new token
RENEW_WAIT_LIVE_S = 8  # 'status --live': with its ~20 s of requests, under cmon Bar's 30 s kill


def _renew_token(old: str, wait: float | None) -> str | None:
    """Have Claude Code renew its own login by running 'cmon keepalive' (one small claude -p), and
    return the token that replaces OLD, or None if it isn't there within WAIT seconds. wait=0 only
    starts it; wait=None does nothing. It runs detached: killing claude between redeeming the
    refresh token and saving the new one could log Claude Code out."""
    import time
    if wait is None or not _claude_bin():
        return None
    age = _stamp_age(RENEW_STAMP)
    proc = None
    if age is None or age >= RENEW_RETRY_S:
        # The ping also opens a 5h window, so it counts as a keepalive attempt too.
        proc = _spawn_ping(RENEW_STAMP, KEEPALIVE_STAMP)
        if proc is None:
            return None
    elif age >= KEEPALIVE_TIMEOUT_S:
        return None  # the last attempt is over and didn't help
    # else another cmon (bar, collect) has just started one: wait for its result
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        done = proc is not None and proc.poll() is not None  # before the read, so none is missed
        new, exp = _claude_code_token()
        if new and new != old and (exp is None or exp / 1000 > time.time()):
            return new
        if done:
            return None
        time.sleep(0.5)
    return None


def _renew_hint(wait: float | None) -> str:
    if wait is None:
        return ""
    if not _claude_bin():
        return " cmon couldn't start that itself: the claude command wasn't found."
    return f" cmon tried that itself; if this persists, see {KEEPALIVE_LOG}."


def _mask(tok: str) -> str:
    """Never print the full token: only prefix and suffix."""
    return f"{tok[:12]}…{tok[-4:]}" if len(tok) > 20 else "…"


def _safe(s, limit: int = 200) -> str:
    """Strip control/ANSI chars from untrusted log-derived strings (model/project/session
    ids) and cap length, before they reach the DB or terminal — blocks terminal-escape
    injection from a crafted transcript (secperf F4)."""
    return "".join(c for c in str(s) if c.isprintable())[:limit] or "?"


def token_set(_):
    kr = _keyring()
    if not kr:
        sys.exit("'keyring' library missing. Run 'uv sync' to install it.")
    # stdin isatty → hidden prompt; else read from pipe (e.g., echo $TOK | cmon token set).
    tok = (getpass.getpass("Paste OAuth token (hidden): ") if sys.stdin.isatty()
           else sys.stdin.readline()).strip()
    if not tok:
        sys.exit("Empty token — nothing saved.")
    if (bad := _insecure_backend(kr)) and os.environ.get("CMON_ALLOW_PLAINTEXT_KEYRING") != "1":
        sys.exit(f"Refusing to save: keyring backend '{bad}' stores secrets in cleartext.\n"
                 "Install a secure backend (macOS Keychain / gnome-keyring / Windows Credential\n"
                 "Manager), or use CLAUDE_OAUTH_TOKEN. Override with CMON_ALLOW_PLAINTEXT_KEYRING=1.")
    try:
        kr.set_password(SERVICE, ACCOUNT, tok)
    except Exception as e:
        sys.exit(f"Failed to access OS vault: {e}\n"
                 "On headless Linux install a backend (e.g., gnome-keyring) "
                 "or use CLAUDE_OAUTH_TOKEN.")
    print(f"✓ Token saved to OS vault ({kr.get_keyring().name}).")


def token_status(_):
    import time
    src, tok, exp = _resolve_token()
    if not tok:
        print("No token available. Log in to Claude Code or run 'cmon token set'.")
        return
    print(f"Source: {src}\nToken : {_mask(tok)}")
    if exp is not None:
        rem = (exp / 1000 - time.time()) / 3600
        print(f"Expiry: in {rem:.1f}h" if rem > 0 else
              "Expiry: expired — renews the next time Claude Code runs")


def token_clear(_):
    kr = _keyring()
    if not kr:
        sys.exit("'keyring' library missing. Run 'uv sync' to install it.")
    n = 0
    for acct in (ACCOUNT, LEGACY_AUTO_ACCOUNT):
        try:
            kr.delete_password(SERVICE, acct)
            n += 1
        except Exception:
            pass
    print(f"Removed from OS vault ({n} entry/entries)." if n else "Nothing was saved in OS vault.")


# --- Config: persisted user preferences (~/.cmon/config.json) ---
CONFIG = os.path.expanduser("~/.cmon/config.json")
# allowlist; extend here as new preferences are added
CONFIG_KEYS = {"timezone", "quiet_hours", "keepalive", "sync_dir", "device_name", "alert_at"}


def _tz_errors() -> tuple:
    """What ZoneInfo raises for a name it can't load. Before Python 3.13 a tzdata folder such as
    'America' raises IsADirectoryError and a name past the OS's limit OSError, not
    ZoneInfoNotFoundError; an absolute or '..' path raises ValueError on every version."""
    from zoneinfo import ZoneInfoNotFoundError
    return ZoneInfoNotFoundError, OSError, ValueError


def _validate_timezone(value: str) -> str:
    """Raise ValueError with a user-facing message if `value` isn't a valid IANA tz name."""
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(value)
    except _tz_errors() as e:
        raise ValueError(
            f"Unknown timezone {value!r}. Use an IANA name, e.g. 'America/Sao_Paulo', 'UTC'.") from e
    return value


def _validate_quiet_hours(value: str) -> str:
    """Normalize a quiet-hours spec ('2-7', '0-6,13', '23-2' wrapping midnight) or raise."""
    if not _parse_quiet_hours(value):
        raise ValueError(f"Invalid quiet_hours {value!r}. Use local hours like '2-7' or '0-6,13' "
                         "(ranges may wrap midnight, e.g. '23-2').")
    return value.replace(" ", "")


def _parse_quiet_hours(value: str | None) -> frozenset[int]:
    """Local hours declared idle -> {hours}, or empty frozenset if unset/unparseable.
    Accepts comma-separated single hours and inclusive ranges; a range whose start is
    greater than its end wraps midnight ('23-2' = 23, 0, 1, 2)."""
    if not value:
        return frozenset()
    hours: set[int] = set()
    for part in str(value).replace(" ", "").split(","):
        if not part:
            continue
        try:
            if "-" in part[1:]:
                a_s, b_s = part.split("-", 1)
                a, b = int(a_s), int(b_s)
                if not (0 <= a <= 23 and 0 <= b <= 23):
                    return frozenset()
                hours |= {h % 24 for h in range(a, b + 1)} if a <= b else \
                         {h % 24 for h in range(a, b + 25)}
            else:
                h = int(part)
                if not 0 <= h <= 23:
                    return frozenset()
                hours.add(h)
        except ValueError:
            return frozenset()
    return frozenset(hours) if len(hours) < 24 else frozenset()  # all-quiet is meaningless


def _quiet_hours() -> frozenset[int]:
    """Effective quiet hours: CMON_QUIET_HOURS env -> config 'quiet_hours' -> none.
    Deterministic backstop for the projection: it applies even before enough history exists
    to learn a profile, so a projection never spends a night you don't work."""
    for src in (os.environ.get("CMON_QUIET_HOURS"), _read_config().get("quiet_hours")):
        if hours := _parse_quiet_hours(src):
            return hours
    return frozenset()


# key -> fn(value) -> normalized value | raises ValueError
def _validate_keepalive(value: str) -> str:
    if value not in ("on", "off"):
        raise ValueError(f"Invalid keepalive {value!r}. Use 'on' or 'off'.")
    return value


def _validate_sync_dir(value: str) -> str:
    path = os.path.abspath(os.path.expanduser(value))
    if not os.path.isdir(path):
        raise ValueError(f"Invalid sync_dir {value!r}: not an existing folder. Use one your devices already "
                         "sync (iCloud Drive, Dropbox, Syncthing…).")
    return path


def _validate_device_name(value: str) -> str:
    name = value.strip()
    if not (0 < len(name) <= 40) or not all(c.isalnum() or c in " ._-" for c in name):
        raise ValueError(f"Invalid device_name {value!r}. Use up to 40 letters, digits, spaces, '.', '_' or '-'.")
    return name


def _parse_alert_at(value) -> dict[str, tuple[int, ...]]:
    """'session=80,95 weekly_all=50,75,90' -> {'session': (80, 95), 'weekly_all': (50, 75, 90)},
    or ValueError saying what's wrong. Window names go through PLAN_ALIASES (5h, weekly); any other
    name is kept as typed, since the API may add windows (weekly_scoped:Fable, or just fable)."""
    usage = ("Use window=percent[,percent...] pairs separated by spaces, e.g. "
             "'session=80,95 weekly_all=50,75,90' (5h and weekly work as aliases).")
    if not isinstance(value, str) or not value.split():
        raise ValueError(f"Invalid alert_at {value!r}. {usage}")
    out: dict[str, tuple[int, ...]] = {}
    for part in value.split():
        name, sep, nums = part.partition("=")
        if not sep or not name or not all(c.isalnum() or c in "_.:-" for c in name):
            raise ValueError(f"Invalid alert_at {value!r}: {part!r} is not window=percent. {usage}")
        try:
            pcts = {int(n) for n in nums.split(",")}
        except ValueError:
            raise ValueError(f"Invalid alert_at {value!r}: {part!r} needs whole percents. {usage}") from None
        if not all(1 <= p <= 100 for p in pcts):
            raise ValueError(f"Invalid alert_at {value!r}: {part!r} has a percent outside 1-100. {usage}")
        window = PLAN_ALIASES.get(name.lower(), name)
        if window.lower() in {w.lower() for w in out}:
            raise ValueError(f"Invalid alert_at {value!r}: window {window!r} appears twice. {usage}")
        out[window] = tuple(sorted(pcts))
    return out


def _validate_alert_at(value: str) -> str:
    """Normalize an alert_at spec (aliases resolved, percents sorted and deduped) or raise."""
    return " ".join(f"{w}={','.join(map(str, ps))}" for w, ps in _parse_alert_at(value).items())


def _alert_at() -> dict[str, tuple[int, ...]]:
    """Configured percent thresholds per window, or {} when unset. A hand-edited invalid value is
    ignored with a warning, so collection still runs and the other alerts still fire."""
    raw = _read_config().get("alert_at")
    if raw is None:
        return {}
    try:
        return _parse_alert_at(raw)
    except ValueError as e:
        print(f"cmon: ignoring alert_at from config: {e}", file=sys.stderr)
        return {}


CONFIG_VALIDATORS = {"timezone": _validate_timezone, "quiet_hours": _validate_quiet_hours,
                     "keepalive": _validate_keepalive, "sync_dir": _validate_sync_dir,
                     "device_name": _validate_device_name, "alert_at": _validate_alert_at}


def _read_config() -> dict:
    """Persisted user preferences, or {} if absent/unreadable/corrupt — degrades to defaults,
    same spirit as _read_cache."""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _atomic_write_json(path: str, obj, indent=None) -> None:
    """Write JSON so readers see the old file or the new one, never a torn mix: temp file in
    the same directory (0600 via mkstemp), fsync, os.replace. collect, watch, status and
    the menu bar all touch these files concurrently."""
    import tempfile
    directory = os.path.dirname(path)
    _private_dir(directory)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=indent)
            if indent:
                f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_config(cfg: dict) -> None:
    """Persist user preferences to ~/.cmon/config.json. Unlike _write_cache this does NOT
    swallow errors — 'config set/clear' is the primary action, callers must surface failure."""
    _atomic_write_json(CONFIG, cfg, indent=2)


def _resolve_tz():
    """Effective ZoneInfo for display, in precedence order: CMON_TZ env (quick override,
    doesn't persist) -> ~/.cmon/config.json {"timezone": ...} -> UTC. An invalid value at
    either source is skipped with a stderr warning, falling through."""
    from zoneinfo import ZoneInfo
    for source, name in (("env CMON_TZ", os.environ.get("CMON_TZ")),
                         ("config", _read_config().get("timezone"))):
        if not name:
            continue
        try:
            return ZoneInfo(name)
        except _tz_errors():
            print(f"cmon: ignoring invalid timezone {name!r} from {source} "
                 "(run 'cmon config set timezone <IANA name>').", file=sys.stderr)
    return ZoneInfo("UTC")


def config_set(args):
    value = args.value
    if validator := CONFIG_VALIDATORS.get(args.key):
        try:
            value = validator(value)
        except ValueError as e:
            sys.exit(str(e))
    cfg = _read_config()
    cfg[args.key] = value
    try:
        _write_config(cfg)
    except Exception as e:
        sys.exit(f"Failed to save config: {e}")
    print(f"✓ {args.key} = {value}")


def config_get(args):
    val = _read_config().get(args.key)
    print(val if val is not None else f"{args.key} not set (default applies).")


def config_list(_args):
    cfg = _read_config()
    if not cfg:
        print("No preferences set. Run 'cmon config set <key> <value>'.")
        return
    w = max(len(k) for k in cfg)
    for k, v in cfg.items():
        print(f"{k:<{w}} = {v}")


def config_clear(args):
    cfg = _read_config()
    if args.all:
        try:
            _write_config({})
        except Exception as e:
            sys.exit(f"Failed to clear config: {e}")
        print("✓ All preferences cleared." if cfg else "Nothing was set.")
        return
    if not args.key:
        sys.exit("Specify a key to clear, or use --all.")
    if args.key not in cfg:
        print(f"{args.key} was not set.")
        return
    del cfg[args.key]
    try:
        _write_config(cfg)
    except Exception as e:
        sys.exit(f"Failed to save config: {e}")
    print(f"✓ {args.key} cleared.")


def _retry_after(r) -> float | None:
    """Seconds from a Retry-After header (429/503), clamped to [0, 60]; None if non-numeric.
    The clamp caps a malicious/garbage value so it can't hang the CLI (secperf F3)."""
    try:
        return min(max(float(r.headers.get("Retry-After") or ""), 0.0), 60.0)
    except ValueError:
        return None


def _without_token(text: str, tok: str | None) -> str:
    """TEXT with the token and any Bearer value taken out. requests quotes the whole Authorization
    header in some errors (a token ending in CR or LF fails its header check, with the value's repr
    in the message), and that text reaches the terminal and the report doctor prints for assistants."""
    import re
    if tok:
        for form in sorted({tok, tok.strip(), repr(tok)[1:-1]} - {""}, key=len, reverse=True):
            text = text.replace(form, "<token>")
    return re.sub(r"(Bearer\s+)[^\s'\"]+", r"\1<token>", text)


def fetch(retries: int = RETRIES, timeout: float = 30, renew_wait: float | None = RENEW_WAIT_S) -> dict:
    """Query usage endpoint with retry/backoff. Raises FetchError with user-readable message —
    401/403 fail immediately (no point retrying); 429 and 5xx and network errors retry
    with exponential backoff (respecting Retry-After). An expired or rejected Claude Code token
    is renewed through 'claude -p' first, waiting up to RENEW_WAIT seconds (see _renew_token)."""
    import time

    import requests
    last, reread = "?", False
    s = _session()  # trust_env=False: don't leak the Bearer token through an ambient proxy
    src, tok = get_token(renew_wait)
    attempt = 0
    while attempt < retries:
        headers = {"Authorization": f"Bearer {tok}",
                   "anthropic-beta": "oauth-2025-04-20", "User-Agent": UA}
        try:
            r = s.get(URL, timeout=timeout, headers=headers)
            if r.status_code == 401:
                # Claude Code may have renewed its token since we read it: re-read once (free —
                # it doesn't consume a retry, so retries=1 callers like status still get it).
                if src == CC_SOURCE and not reread:
                    reread = True
                    new, _exp = _claude_code_token()
                    if new == tok:
                        new = _renew_token(tok, renew_wait)
                    if new and new != tok:
                        tok = new
                        continue
                raise FetchError(f"401 — token from {src} was rejected. Open Claude Code (it renews "
                                 "its own login), run 'cmon token set', or fix CLAUDE_OAUTH_TOKEN.")
            if r.status_code == 403:
                raise FetchError("403 — blocked (Cloudflare/User-Agent) or no access. "
                                 "The private endpoint may have changed.", transient=False)
            if r.status_code == 429 or r.status_code >= 500:
                last, wait = f"HTTP {r.status_code}", _retry_after(r) or 2 ** attempt
            else:
                r.raise_for_status()
                return r.json()
        except requests.RequestException as e:
            last, wait = f"network: {_without_token(str(e), tok)}", 2 ** attempt
        attempt += 1
        if attempt < retries:
            time.sleep(wait)
    raise FetchError(f"Failed to query {URL} after {retries} attempts ({last}).")


def limits(data: dict) -> list[tuple]:
    """Normalize limits[] -> (key, label, percent, resets_at, is_active). key is stable for delta."""
    out = []
    for lim in data.get("limits", []):
        kind = lim["kind"]
        model = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
        key = f"{kind}:{model}" if model else kind
        label = LABELS.get(kind) or (f"{model} only" if model else kind)
        out.append((key, label, float(lim["percent"]), lim.get("resets_at"), lim.get("is_active")))
    return out


_SNAPSHOT_COLS = ("provider,observed_at,key,role,label,percent,window_minutes,resets_at,is_active,"
                  "source_event_id,metadata_json")
_TOKEN_LOG_COLS = ("provider,source_event_id,observed_at,model,surface,project,session_id,input_tokens,output_tokens,"
                   "reasoning_tokens,cache_read_tokens,cache_write_tokens,source_version,metadata_json")
_SCHEMA_TABLES = ("snapshots", "token_log", "scanned", "forecasts", "codex_turns", "meta")
_MIGRATION_TEST_HOOK = None


def _migration_hook(phase: str) -> None:
    """Private fault-injection seam used to prove migration rollback."""
    if _MIGRATION_TEST_HOOK is not None:
        _MIGRATION_TEST_HOOK(phase)


def _table_exists(con, table: str) -> bool:
    return bool(con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema=current_schema() AND table_name=?",
        [table],
    ).fetchone()[0])


def _table_columns(con, table: str) -> set[str]:
    if not _table_exists(con, table):
        return set()
    return {row[1] for row in con.execute(f"PRAGMA table_info('{table}')").fetchall()}


def _create_token_log(con, name: str = "token_log") -> None:
    """No unique index, here or on snapshots: on 200k rows the indexes took more space than all
    the data (72 MB vs 22 MB). cmon is DuckDB's only writer, so inserts dedupe with an anti-join
    on source_event_id (11 ms) instead. A provider's logical key goes in source_event_id."""
    con.execute(
        f"CREATE TABLE IF NOT EXISTS {name}("
        "provider TEXT NOT NULL, source_event_id TEXT NOT NULL, observed_at TIMESTAMPTZ NOT NULL, "
        "model TEXT NOT NULL, surface TEXT NOT NULL, "
        "project TEXT NOT NULL, session_id TEXT NOT NULL, input_tokens BIGINT NOT NULL, "
        "output_tokens BIGINT NOT NULL, reasoning_tokens BIGINT NOT NULL, cache_read_tokens BIGINT NOT NULL, "
        "cache_write_tokens BIGINT NOT NULL, source_version BIGINT NOT NULL, metadata_json TEXT, "
        "CHECK(input_tokens >= 0), CHECK(output_tokens >= 0), CHECK(reasoning_tokens >= 0), "
        "CHECK(cache_read_tokens >= 0), CHECK(cache_write_tokens >= 0), CHECK(source_version >= 0), "
        "CHECK(reasoning_tokens <= output_tokens))"
    )


def _create_token_terminal(con) -> None:
    """What counts against the quota cmon reads: the terminal's account (~/.claude.json). The
    Claude Desktop app can be signed into another account yet writes its Claude Code
    sessions to the same ~/.claude/projects (entrypoint 'claude-desktop'); those count only
    when Desktop's own session index ties them to the terminal account. Unattributable
    Desktop sessions are left out — over-reporting someone else's usage is the worse error."""
    con.execute("CREATE VIEW IF NOT EXISTS token_terminal AS SELECT * FROM token_log WHERE provider = 'claude' AND ("
                "surface <> 'claude-desktop' OR session_id IN (SELECT session FROM session_account "
                "WHERE account = (SELECT value FROM meta WHERE key = 'terminal_account')))")


def _create_schema_tables(con) -> None:
    con.execute(
        "CREATE TABLE IF NOT EXISTS snapshots("
        "provider TEXT NOT NULL, observed_at TIMESTAMPTZ NOT NULL, "
        "key TEXT NOT NULL, role TEXT NOT NULL, label TEXT NOT NULL, percent DOUBLE NOT NULL, "
        "window_minutes INTEGER NOT NULL, resets_at TIMESTAMPTZ, is_active BOOL, "
        "source_event_id TEXT, metadata_json TEXT, "
        "CHECK(isfinite(percent) AND percent BETWEEN 0 AND 100), CHECK(window_minutes > 0))"
    )
    _create_token_log(con)
    con.execute(
        "CREATE TABLE IF NOT EXISTS scanned("
        "provider TEXT NOT NULL, path TEXT NOT NULL, cursor BIGINT NOT NULL, file_identity TEXT NOT NULL, "
        "fingerprint TEXT NOT NULL, size BIGINT NOT NULL, mtime DOUBLE NOT NULL, updated_at TIMESTAMPTZ NOT NULL, "
        "PRIMARY KEY(provider, path))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS forecasts("
        "provider TEXT NOT NULL, source_event_id TEXT NOT NULL, observed_at TIMESTAMPTZ NOT NULL, "
        "ingested_at TIMESTAMPTZ NOT NULL, key TEXT NOT NULL, horizon_h DOUBLE NOT NULL, "
        "target_ts TIMESTAMPTZ NOT NULL, pred_pct DOUBLE NOT NULL, pct0 DOUBLE NOT NULL, rate DOUBLE NOT NULL, "
        "model TEXT NOT NULL, actual_pct DOUBLE, resolved_ts TIMESTAMPTZ, "
        "UNIQUE(provider, source_event_id))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS codex_turns("
        "thread_id TEXT NOT NULL, turn_id TEXT NOT NULL, session_id TEXT, model TEXT, reasoning_effort TEXT, "
        "project TEXT, observed_at TIMESTAMPTZ, source_event_id TEXT, source_version BIGINT NOT NULL DEFAULT 0, "
        "input_tokens BIGINT, output_tokens BIGINT, reasoning_tokens BIGINT, cache_read_tokens BIGINT, "
        "cache_write_tokens BIGINT, PRIMARY KEY(thread_id, turn_id))"
    )
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT, ts TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS session_account(session TEXT PRIMARY KEY, account TEXT)")
    _create_token_terminal(con)


def _validate_current_schema(con) -> None:
    required = {
        "snapshots": {"provider", "observed_at", "key", "role", "window_minutes", "source_event_id"},
        "token_log": {"provider", "source_event_id", "observed_at",
                      "input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens",
                      "cache_write_tokens", "source_version"},
        "scanned": {"provider", "path", "cursor", "file_identity", "fingerprint", "size", "mtime"},
        "forecasts": {"provider", "source_event_id", "observed_at", "key", "horizon_h", "target_ts"},
        "codex_turns": {"thread_id", "turn_id", "source_version"},
        "meta": {"key", "value", "ts"},
    }
    for table, columns in required.items():
        missing = columns - _table_columns(con, table)
        if missing:
            raise MigrationError(f"schema v{SCHEMA_VERSION} table {table} is missing {sorted(missing)}")


def _migrate_snapshots(con) -> None:
    """Set-based, like the other big table: binding rows from Python took ~95 s on a real
    database (88k snapshots, 205k token rows), long enough to trip callers' timeouts."""
    table = "__legacy_snapshots"
    if not _table_exists(con, table):
        return
    cols = _table_columns(con, table)
    if not {"ts", "key", "label", "percent", "resets_at", "is_active"} <= cols:
        raise MigrationError("legacy snapshots schema is not recognized")
    con.execute(
        f"INSERT INTO snapshots({_SNAPSHOT_COLS}) "
        "SELECT 'claude', ts, key, "
        f"CASE WHEN key='session' THEN '{WindowRole.FIVE_HOUR.value}' ELSE '{WindowRole.WEEKLY.value}' END, label, "
        "percent, CASE WHEN key='session' THEN 300 ELSE 10080 END, resets_at, is_active, NULL, NULL "
        f"FROM {table} ORDER BY ts"
    )


def _migrate_token_log(con) -> None:
    table = "__legacy_token_log"
    if not _table_exists(con, table):
        return
    cols = _table_columns(con, table)
    required = {"uuid", "ts", "model", "project", "session", "in_tok", "out_tok", "cache_read", "cache_create"}
    if not required <= cols:
        raise MigrationError("legacy token_log schema is not recognized")
    entrypoint = "entrypoint" if "entrypoint" in cols else "NULL"
    con.execute(
        f"INSERT INTO token_log({_TOKEN_LOG_COLS}) "
        f"SELECT 'claude', uuid::TEXT, ts, coalesce(model, '?'), coalesce({entrypoint}, '?'), coalesce(project, '?'), "
        """coalesce("session", '?'), coalesce(in_tok, 0), coalesce(out_tok, 0), 0, coalesce(cache_read, 0), """
        f"coalesce(cache_create, 0), 0, NULL FROM {table} ORDER BY ts"
    )


def _migrate_v1_tables(con) -> None:
    """v1 -> v2: same data without the indexes and duplicated columns. Claude's snapshot ids
    are dropped because nothing reads them; its token keys stay, they are what dedupes."""
    con.execute(
        f"INSERT INTO snapshots({_SNAPSHOT_COLS}) "
        "SELECT provider, observed_at, key, role, label, percent, window_minutes, resets_at, is_active, "
        "CASE WHEN provider = 'claude' THEN NULL ELSE source_event_id END, metadata_json "
        "FROM __legacy_snapshots ORDER BY observed_at"
    )
    con.execute(
        f"INSERT INTO token_log({_TOKEN_LOG_COLS}) "
        "SELECT provider, source_event_id, observed_at, model, surface, project, session_id, input_tokens, "
        "output_tokens, reasoning_tokens, cache_read_tokens, cache_write_tokens, source_version, metadata_json "
        "FROM __legacy_token_log ORDER BY observed_at"
    )


def _migrate_scanned(con, migrated_at: datetime) -> None:
    table = "__legacy_scanned"
    if not _table_exists(con, table):
        return
    cols = _table_columns(con, table)
    if not {"path", "mtime", "size"} <= cols:
        raise MigrationError("legacy scanned schema is not recognized")
    rows = con.execute(f"SELECT path,mtime,size FROM {table} ORDER BY path").fetchall()
    out = []
    for path, mtime, size in rows:
        fingerprint = hashlib.sha256(str(path).encode("utf-8", "backslashreplace")).hexdigest()
        out.append(("claude", path, int(size or 0), f"legacy:{fingerprint}", fingerprint, int(size or 0),
                    float(mtime or 0), migrated_at))
    if out:
        con.executemany(
            "INSERT INTO scanned(provider,path,cursor,file_identity,fingerprint,size,mtime,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            out,
        )


def _migrate_forecasts(con, migrated_at: datetime) -> None:
    table = "__legacy_forecasts"
    if not _table_exists(con, table):
        return
    cols = _table_columns(con, table)
    required = {"ts", "key", "horizon_h", "target_ts", "pred_pct", "pct0", "rate", "model",
                "actual_pct", "resolved_ts"}
    if not required <= cols:
        raise MigrationError("legacy forecasts schema is not recognized")
    con.execute(
        "INSERT INTO forecasts(provider,source_event_id,observed_at,ingested_at,key,horizon_h,target_ts,"
        "pred_pct,pct0,rate,model,actual_pct,resolved_ts) "
        "SELECT 'claude', 'legacy-forecast:' || (row_number() OVER (ORDER BY ts,key,horizon_h,target_ts,model) - 1) "
        "|| ':' || md5(concat_ws('|', ts, key, horizon_h, target_ts, model)), ts, ?, key, horizon_h, target_ts, "
        f"pred_pct, pct0, rate, model, actual_pct, resolved_ts FROM {table}",
        [migrated_at],
    )


def _migrate_meta(con) -> None:
    table = "__legacy_meta"
    if not _table_exists(con, table):
        return
    cols = _table_columns(con, table)
    if not {"key", "value", "ts"} <= cols:
        raise MigrationError("legacy meta schema is not recognized")
    for key, value, ts in con.execute(f"SELECT key,value,ts FROM {table} ORDER BY key").fetchall():
        if key == "schema_version":
            continue
        new_key = "claude:model_params" if key == "model_params" else key
        con.execute(
            "INSERT INTO meta(key,value,ts) VALUES (?,?,?) ON CONFLICT (key) DO UPDATE SET "
            "value=excluded.value, ts=excluded.ts",
            [new_key, value, ts],
        )


def _validate_migration_counts(con, legacy_tables: Collection[str]) -> None:
    for table in ("snapshots", "token_log", "scanned", "forecasts"):
        legacy = f"__legacy_{table}"
        if legacy in legacy_tables:
            old_count = con.execute(f"SELECT count(*) FROM {legacy}").fetchone()[0]
            new_count = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if old_count != new_count:
                raise MigrationError(f"{table} migration count mismatch: {old_count} != {new_count}")


def _ensure_schema(con) -> bool:
    """Create or atomically migrate the persistent schema; version is written last. True if
    existing data was rewritten, which leaves free space in the file."""
    version = None
    if _table_exists(con, "meta") and "key" in _table_columns(con, "meta"):
        row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = row[0] if row else None
    if version is not None:
        try:
            numeric_version = int(version)
        except (TypeError, ValueError) as exc:
            raise MigrationError(f"invalid schema version {version!r}") from exc
        if numeric_version > SCHEMA_VERSION:
            raise MigrationError(f"database schema v{numeric_version} is newer than supported v{SCHEMA_VERSION}")
        if numeric_version == SCHEMA_VERSION:
            try:
                con.execute("BEGIN TRANSACTION")
                _create_schema_tables(con)
                _validate_current_schema(con)
                con.execute("COMMIT")
                return False
            except Exception as exc:
                try:
                    con.execute("ROLLBACK")
                except Exception:
                    pass
                if isinstance(exc, MigrationError):
                    raise
                raise MigrationError(f"failed to validate schema v{SCHEMA_VERSION}: {exc}") from exc

    existing = {table for table in _SCHEMA_TABLES if _table_exists(con, table)}
    # A current-looking schema that lost only its version marker can be adopted safely.
    snapshot_cols = _table_columns(con, "snapshots")
    provider_aware = {"provider", "observed_at", "source_event_id"} <= snapshot_cols
    current_unversioned = provider_aware and "ingested_at" not in snapshot_cols
    v1 = provider_aware and "ingested_at" in snapshot_cols
    try:
        con.execute("BEGIN TRANSACTION")
        if current_unversioned:
            _create_schema_tables(con)
            _validate_current_schema(con)
        elif v1:
            con.execute("DROP VIEW IF EXISTS token_terminal")
            rewritten = {"snapshots", "token_log"}
            for table in sorted(rewritten):
                con.execute(f"ALTER TABLE {table} RENAME TO __legacy_{table}")
            _migration_hook("staged")
            _create_schema_tables(con)
            _migrate_v1_tables(con)
            _migration_hook("copied")
            _validate_migration_counts(con, {f"__legacy_{t}" for t in rewritten})
            _migration_hook("validated")
            for table in sorted(rewritten):
                con.execute(f"DROP TABLE __legacy_{table}")
            _migration_hook("swapped")
        else:
            con.execute("DROP VIEW IF EXISTS token_terminal")
            for table in sorted(existing):
                con.execute(f"ALTER TABLE {table} RENAME TO __legacy_{table}")
            _migration_hook("staged")
            _create_schema_tables(con)
            migrated_at = datetime.now(UTC)
            _migrate_snapshots(con)
            _migrate_token_log(con)
            _migrate_scanned(con, migrated_at)
            _migrate_forecasts(con, migrated_at)
            _migrate_meta(con)
            _migration_hook("copied")
            _validate_migration_counts(con, {f"__legacy_{table}" for table in existing})
            _migration_hook("validated")
            for table in sorted(existing):
                con.execute(f"DROP TABLE __legacy_{table}")
            _migration_hook("swapped")
        _validate_current_schema(con)
        con.execute(
            "INSERT INTO meta(key,value,ts) VALUES (?,?,?) ON CONFLICT (key) DO UPDATE SET "
            "value=excluded.value, ts=excluded.ts",
            ["schema_version", str(SCHEMA_VERSION), datetime.now(UTC).isoformat()],
        )
        _migration_hook("versioned")
        con.execute("COMMIT")
        return bool(existing) and not current_unversioned and "snapshots" in existing
    except Exception as exc:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(f"database migration to schema v{SCHEMA_VERSION} failed: {exc}") from exc


def _compact(con):
    """Rewrite the database into a new file and swap it in: DuckDB reuses freed space but never
    returns it to the disk. Only after a migration. On failure the original stays as it was."""
    import duckdb
    tmp = f"{DB}.compact"
    for leftover in (tmp, f"{tmp}.wal"):
        if os.path.exists(leftover):
            os.unlink(leftover)
    try:
        name = con.execute("SELECT current_database()").fetchone()[0].replace('"', '""')
        con.execute("CHECKPOINT")
        con.execute(f"""ATTACH '{tmp.replace("'", "''")}' AS __compact""")
        con.execute(f'COPY FROM DATABASE "{name}" TO __compact')
        con.execute("DETACH __compact")
        con.close()
        os.chmod(tmp, 0o600)
        os.replace(tmp, DB)
    except Exception:
        for leftover in (tmp, f"{tmp}.wal"):
            if os.path.exists(leftover):
                os.unlink(leftover)
        try:
            con.execute("SELECT 1")  # still open: compaction failed before the swap
            return con
        except Exception:
            pass
    return duckdb.connect(DB)


def db(create: bool = True):
    """DuckDB connection. create=False returns None if database doesn't yet exist (doesn't create file)."""
    if not create and not os.path.exists(DB):
        return None
    import duckdb
    new = not os.path.exists(DB)
    if create:
        directory = os.path.dirname(os.path.abspath(DB))
        if directory == CMON_HOME:
            _private_dir(directory)
        else:
            os.makedirs(directory, exist_ok=True)
    con = duckdb.connect(DB)
    if new:
        try:
            os.chmod(DB, 0o600)
        except OSError:
            pass
    try:
        migrated = _ensure_schema(con)
    except Exception:
        con.close()
        raise
    if migrated:
        con = _compact(con)
    return con


def _meta_get(con, key: str) -> tuple[str, float] | None:
    """(value, age_seconds) for a learned-state key, or None. age lets callers ignore stale state."""
    if con is None:
        return None
    try:
        r = con.execute("SELECT value, ts FROM meta WHERE key=?", [key]).fetchone()
    except Exception:
        return None
    if not r:
        return None
    try:
        age = (datetime.now(UTC) - datetime.fromisoformat(r[1])).total_seconds() if r[1] else 1e9
    except (ValueError, TypeError):
        age = 1e9
    return r[0], age


def _meta_set(con, key: str, value: str) -> None:
    if con is None:
        return
    try:
        con.execute("INSERT INTO meta(key,value,ts) VALUES (?,?,?) ON CONFLICT (key) DO UPDATE SET "
                    "value=excluded.value, ts=excluded.ts",
                    [key, value, datetime.now(UTC).isoformat()])
    except Exception:
        pass


def deltas(con):
    """delta = percent - previous snapshot for same window; delta<0 = reset (not consumption).
    Plot-only: returns a pandas DataFrame (via .df()), so it needs the `plot` extra. Core
    code paths use SQL aggregation directly (see _summary) and never call this."""
    df = con.execute(
        "SELECT observed_at AS ts, key, label, percent, percent - lag(percent) "
        "OVER (PARTITION BY provider,key ORDER BY observed_at) AS delta "
        "FROM snapshots WHERE provider='claude' ORDER BY observed_at").df()
    if df.empty:
        sys.exit("No data — run 'cmon collect' a few times first.")
    return df


def bar(pct: float, width: int = 20) -> str:
    fill = int(min(pct, 100) / 100 * width)
    return "█" * fill + "·" * (width - fill)


def fmt_eta(iso: str | None) -> str:
    if not iso:
        return "-"
    secs = (datetime.fromisoformat(iso) - datetime.now(UTC)).total_seconds()
    if secs < 0:
        return "expired"
    h, m = divmod(int(secs // 60), 60)
    return f"{h}h {m}m" if h else f"{m}m"


def now(args):
    rows, _ts = _snapshot()  # fetch + best-effort persist so every 'now' also feeds history
    print("Current usage:")
    for _k, lbl, pct, reset, _act in rows:
        print(f"  {lbl:16} {bar(pct)} {pct:4.0f}%   resets in {fmt_eta(reset):>9}")

    if getattr(args, "advice", False):  # 'now --advice' = usage + full pacing tips (was 'cmon tips')
        print("\nPacing — spend ~100% of weekly without blocking the 5h window:\n")
        _advice(rows, _read_db(), no_ai=getattr(args, "no_ai", False))
        return

    con = None
    if any(r[0] == "weekly_all" and r[3] for r in rows):  # daily budget of the weekly limit
        con = _read_db()
        if line := _day_budget_line(con, rows, _ts, _resolve_tz()):
            print(f"\n{line}")

    sess = next((r for r in rows if r[0] == "session"), None)
    if not sess:
        return
    _k, _lbl, pct, reset, _a = sess
    print(f"\n5h window: {pct:.0f}% used — expires in {fmt_eta(reset)}.")

    if not reset:
        return
    if con is None:
        con = _read_db()  # lazy: only import/open DuckDB once we know the projection is needed (F10)
    if con is None:
        return
    _refresh_projection(con, rows, _ts, quiet=True)  # status --json and cmon Bar read it
    end = datetime.fromisoformat(reset)
    rate = _rate(con, "session")  # unified EWMA rate: same source as watch/advice/alerts
    if rate is None:
        print("Rate: no measurable consumption in this window.")
        return
    now_utc = datetime.now(UTC)
    rem_h = (end - now_utc).total_seconds() / 3600
    proj, to100, src = _project(con, pct, rate, rem_h, now_utc, _resolve_tz(), "session")
    note = PROJ_NOTE.get(src, "")
    print(f"Rate: {rate:.1f}%/h → projection at reset: {min(proj, 100):.0f}%{note}.")
    if to100 is not None:
        print(f"⚠ At current pace you'll hit 100% in ~{to100:.1f}h, before reset.")

    for m in _alerts(rows, con):
        if not m.startswith("Current session"):  # 5h already covered above
            print(f"⚠ {m}")


def _recent(con, ts) -> bool:
    """True if a snapshot was saved within DEDUP_SECS of ts (dedup guard, shared by collectors)."""
    return bool(con.execute("SELECT count(*) FROM snapshots WHERE provider='claude' AND observed_at > ?",
                            [ts - timedelta(seconds=DEDUP_SECS)]).fetchone()[0])


def _claude_snapshot_records(rows, observed_at: datetime) -> list[tuple]:
    out = []
    for key, label, percent, resets_at, is_active in rows:
        role = WindowRole.FIVE_HOUR.value if key == "session" else WindowRole.WEEKLY.value
        window_minutes = 300 if role == WindowRole.FIVE_HOUR.value else 10080
        out.append(("claude", observed_at, key, role, label, percent, window_minutes,
                    resets_at, is_active, None, None))
    return out


def _db_retry(wait_s: float):
    """Short-lived writable connection, retrying while another process holds DuckDB's
    single-writer lock (a scheduled 'collect' takes ~1 s). None if still locked after
    wait_s; any other error propagates."""
    import time
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return db()
        except Exception as e:
            if "lock" not in str(e).lower():
                raise
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.25)


def _read_db():
    """Open the DB for reading, or None if it's absent or busy — never raises. DuckDB is
    single-writer, so a running 'watch'/'collect' holds the lock; read paths degrade instead
    of crashing."""
    try:
        return db(create=False)
    except Exception:
        return None


def _snapshot(con=None):
    """Fetch usage, best-effort persist it (deduped) and refresh the cache; return (rows, ts).
    Single path for the read-mostly commands (now/watch/wait) so no fetch is wasted — they
    all feed the same history rate/projection/trends read. Persist is best-effort: with no `con`
    a short-lived write connection is opened and closed (so long-running watch/wait never hold
    the single-writer lock), and any DB-busy error is swallowed — the fetch still returns."""
    rows = limits(fetch())
    ts = datetime.now(UTC)
    own = con is None
    try:
        c = db() if own else con
        if not _recent(c, ts):
            c.executemany(
                f"INSERT INTO snapshots({_SNAPSHOT_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                _claude_snapshot_records(rows, ts),
            )
        if own:
            c.close()
    except MigrationError:
        raise
    except Exception:
        pass  # DB busy/unavailable → best-effort; cache still refreshes below
    _write_cache(rows, ts)
    return rows, ts


def collect(args):
    con = _db_retry(30)  # dedicated collector: waits out a watch/burn tick holding the lock
    if con is None:
        sys.exit("cmon: database locked by another cmon process for 30s — skipped this collection")
    ts = datetime.now(UTC)
    if not getattr(args, "force", False) and _recent(con, ts):
        print(f"Snapshot <{DEDUP_SECS}s ago — skipped (use --force to save anyway).")
        return
    try:
        rows = limits(fetch())
    except FetchError:
        _keepalive_check_cached()
        raise
    con.executemany(
        f"INSERT INTO snapshots({_SNAPSHOT_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        _claude_snapshot_records(rows, ts),
    )
    _write_cache(rows, ts)
    _keepalive_check(rows)
    _log_forecasts(con, rows, _resolve_tz(), ts)  # record predictions; scored by 'cmon backtest'
    _reconcile_forecasts(con)                     # and settle the ones whose horizon just passed
    print(f"{ts:%Y-%m-%d %H:%M} collected:")
    for _k, lbl, pct, reset, _a in rows:
        print(f"  {lbl:16} {pct:4.0f}%  reset {reset[:16] if reset else '-'}")
    _collect_sync(con)
    _refresh_client_share(con, rows, ts)
    _refresh_session_cost(con, rows, ts)
    _refresh_projection(con, rows, ts)
    if getattr(args, "alert", False):
        _fire_rate_alerts(rows, con)  # rate-based: at current pace hits 100% before reset
        _fire_lead_alert(rows)  # time-based: 5h window resets in <= CMON_ALERT_LEAD min
        _fire_threshold_alerts(rows)  # percent-based: a window reached one of config alert_at


def _collect_sync(con) -> None:
    """With sync_dir set, exchange rows with the other devices after each collection.
    Best-effort: a missing folder or a bad file is reported, never fails the collection."""
    sync_dir = _read_config().get("sync_dir")
    if not sync_dir:
        return
    try:
        scan_logs(con, quiet=True)
        got = sync_devices(con, _validate_sync_dir(sync_dir))
    except Exception as e:
        print(f"cmon: sync skipped: {e}", file=sys.stderr)
        return
    for name, n in got["imported"].items():
        print(f"  synced {n} new rows from {name}")
    for e in got["errors"]:
        print(f"cmon: sync could not read {e}", file=sys.stderr)


def import_db(args):
    """Merge history from other cmon databases (e.g. the old per-directory usage.duckdb) into
    DB. Sources are attached read-only and never modified. Snapshots within DEDUP_SECS of
    one already stored for the same key are skipped, so overlapping collectors don't double
    the series; token rows are re-deduplicated on the next scan (see scan_logs)."""
    con = db()
    target = os.path.realpath(DB)
    for i, path in enumerate(args.paths):
        src = os.path.realpath(os.path.expanduser(path))
        if src == target:
            print(f"skip {path}: it is the target database")
            continue
        if not os.path.exists(src):
            sys.exit(f"cmon: {path}: not found")
        alias = f"src{i}"
        con.execute(f"ATTACH '{src.replace(chr(39), chr(39) * 2)}' AS {alias} (READ_ONLY)")
        tables = {r[0] for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_catalog = ?", [alias]).fetchall()}
        before = {t: con.execute(f"SELECT count(*) FROM {t} WHERE provider='claude'").fetchone()[0]
                  for t in ("snapshots", "forecasts")}
        imported_at = datetime.now(UTC)
        # A source is either a pre-provider database (ts, in_tok…) or a current one.
        src_cols = lambda table, a=alias: {r[1] for r in con.execute(  # noqa: E731
            f"PRAGMA table_info('{a}.{table}')").fetchall()}
        if "snapshots" in tables:
            current = "observed_at" in src_cols("snapshots")
            ts, only = ("observed_at", "WHERE provider='claude'") if current else ("ts", "")
            con.execute(
                f"INSERT INTO snapshots({_SNAPSHOT_COLS}) "
                "SELECT 'claude', s.t, s.key, CASE WHEN s.key='session' THEN '5h' ELSE 'weekly' END, s.label, "
                "s.percent, CASE WHEN s.key='session' THEN 300 ELSE 10080 END, s.resets_at, s.is_active, NULL, NULL "
                f"FROM (SELECT {ts} t, key, label, percent, resets_at, is_active FROM {alias}.snapshots {only}) s "
                "WHERE isfinite(s.percent) AND s.percent BETWEEN 0 AND 100 AND NOT EXISTS ("
                "SELECT 1 FROM snapshots t WHERE t.provider='claude' AND t.key = s.key "
                "AND t.observed_at BETWEEN s.t - to_seconds(?) AND s.t + to_seconds(?))",
                [DEDUP_SECS, DEDUP_SECS])
        if "forecasts" in tables:
            current = "observed_at" in src_cols("forecasts")
            ts, only = ("observed_at", "WHERE provider='claude'") if current else ("ts", "")
            con.execute(
                "INSERT INTO forecasts(provider,source_event_id,observed_at,ingested_at,key,horizon_h,target_ts,"
                "pred_pct,pct0,rate,model,actual_pct,resolved_ts) "
                "SELECT 'claude', 'import:' || md5(concat_ws('|', f.t, f.key, f.horizon_h)) || ':' || f.n, f.t, ?, "
                "f.key, f.horizon_h, f.target_ts, f.pred_pct, f.pct0, f.rate, f.model, f.actual_pct, f.resolved_ts "
                f"FROM (SELECT {ts} t, key, horizon_h, target_ts, pred_pct, pct0, rate, model, actual_pct, "
                f"resolved_ts, row_number() OVER () n FROM {alias}.forecasts {only}) f WHERE NOT EXISTS ("
                "SELECT 1 FROM forecasts t WHERE t.provider='claude' AND t.key = f.key AND t.observed_at = f.t "
                "AND t.horizon_h = f.horizon_h)", [imported_at])
        tokens = 0
        if "token_log" in tables:
            cols = src_cols("token_log")
            n0 = con.execute("SELECT count(*) FROM token_log").fetchone()[0]
            if "source_event_id" in cols:
                con.execute(f"INSERT INTO token_log({_TOKEN_LOG_COLS}) SELECT {_TOKEN_LOG_COLS} "
                            f"FROM {alias}.token_log WHERE provider='claude' AND source_event_id NOT IN "
                            "(SELECT source_event_id FROM token_log WHERE provider='claude')")
            elif "entrypoint" in cols:
                con.execute(
                    f"INSERT INTO token_log({_TOKEN_LOG_COLS}) "
                    "SELECT 'claude', uuid, ts, coalesce(model, '?'), coalesce(entrypoint, '?'), "
                    "coalesce(project, '?'), coalesce(session, '?'), coalesce(in_tok, 0), coalesce(out_tok, 0), 0, "
                    f"coalesce(cache_read, 0), coalesce(cache_create, 0), 0, NULL FROM {alias}.token_log "
                    "WHERE uuid NOT IN (SELECT source_event_id FROM token_log WHERE provider='claude')")
            tokens = con.execute("SELECT count(*) FROM token_log").fetchone()[0] - n0
        con.execute(f"DETACH {alias}")
        added = {t: con.execute(f"SELECT count(*) FROM {t} WHERE provider='claude'").fetchone()[0] - before[t]
                 for t in before}
        print(f"{path}: +{added['snapshots']} snapshots, +{added['forecasts']} forecasts, "
              f"+{tokens} token rows")
    _meta_set(con, TOKEN_KEY_META, "")  # imported rows may carry legacy keys: re-dedupe on next scan
    print(f"merged into {DB}")


def _parse_since(s: str | None):
    """'24h', '7d' or ISO date/time -> datetime UTC. None if empty or 'all' (everything)."""
    if not s:
        return None
    s = s.strip().lower()
    if s in ("all", "*"):
        return None
    now_utc = datetime.now(UTC)
    if s.endswith("h"):
        return now_utc - timedelta(hours=float(s[:-1]))
    if s.endswith("d"):
        return now_utc - timedelta(days=float(s[:-1]))
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _summary(con, since):
    """Per-label aggregate over the optional --since window: snapshots, peak %, and total
    consumed % (sum of positive deltas). The headline table shown by 'trends'. Returns a
    list of dict rows sorted by label. delta is computed over the full history (lag per key)
    and only then filtered to the window, so a snapshot at the window edge still gets a delta."""
    where = "WHERE observed_at >= ?" if since is not None else ""
    params = [since] if since is not None else []
    rows = con.execute(
        "WITH d AS (SELECT label, percent, observed_at, "
        "  percent - lag(percent) OVER (PARTITION BY provider,key ORDER BY observed_at) AS delta "
        "  FROM snapshots WHERE provider='claude') "
        f"SELECT label, count(*), round(max(percent)), "
        f"  round(sum(CASE WHEN delta > 0 THEN delta ELSE 0 END)) "
        f"FROM d {where} GROUP BY label ORDER BY label", params).fetchall()
    if not rows:
        if since is not None:
            since_local = since.astimezone(_resolve_tz())
            sys.exit(f"No data since {since_local:%Y-%m-%d %H:%M %Z}.")
        sys.exit("No data — run 'cmon collect' a few times first.")
    return [{"label": lbl, "snapshots": int(n), "peak_pct": int(pk),
             "consumed_pct": int(cons or 0)} for lbl, n, pk, cons in rows]


def _open_file(path):
    """Open file in OS default app (best-effort; silent if it fails)."""
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", path], check=False)
        elif sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            subprocess.run(["xdg-open", path], check=False)
    except Exception:
        pass


def _time_formatter(tz):
    """Axis time labels as '16h' / '16h40' (drop ':00'); date ('Jul 05') at day boundaries so
    multi-day panels keep a reference. tz-aware via the axis' own tz (else labels shift by UTC offset)."""
    import matplotlib.dates as mdates
    from matplotlib.ticker import FuncFormatter

    def fmt(x, _pos=None):
        dt = mdates.num2date(x, tz=tz)
        if dt.hour == 0 and dt.minute == 0:
            return dt.strftime("%b %d")
        return f"{dt:%H}h" if dt.minute == 0 else f"{dt:%H}h{dt:%M}"
    return FuncFormatter(fmt)


def _pace_ax(ax, con, key: str, title: str, now_utc) -> None:
    """Actual cumulative % of the CURRENT cycle vs. the even-pace line to 100% at reset.
    Above the line = burning faster than even → hits 100% before reset; below = buffer left.
    Faceted per window because session (5h) and weekly (7d) horizons share no time axis.
    Reading differs by goal: weekly → aim for the line (full use); session → stay below it
    (crossing 100% early blocks you)."""
    segs = _cycles(con, key)
    if not segs or len(segs[-1].ts) < 1:
        ax.text(0.5, 0.5, "no data yet", ha="center", va="center", transform=ax.transAxes)
        ax.set_title(title)
        return
    seg = segs[-1]  # current cycle (after last reset)
    ax.plot(seg.ts, seg.percent, marker="o", label="actual")
    rrow = con.execute("SELECT resets_at FROM snapshots WHERE provider='claude' AND key=? "
                       "AND resets_at IS NOT NULL ORDER BY observed_at DESC LIMIT 1", [key]).fetchone()
    if rrow and rrow[0] is not None:
        reset = rrow[0]  # tz-aware datetime (DuckDB TIMESTAMPTZ, needs pytz)
        x0, y0 = seg.ts[0], float(seg.percent[0])
        ax.plot([x0, reset], [y0, 100], ls="--", color="gray", label="even pace → 100% at reset")
        ax.axvline(reset, color="red", ls=":", lw=1)
        if x0 <= now_utc <= reset:
            ax.axvline(now_utc, color="green", ls=":", lw=1, label="now")
    ax.set_ylim(0, 105)
    ax.set_title(title)
    ax.set_xlabel("")
    ax.legend(loc="upper left", fontsize=8)
    ax.xaxis.set_major_formatter(_time_formatter(seg.ts[0].tzinfo))
    ax.tick_params(axis="x", rotation=30)


def _burn_ax(ax, con, since) -> None:
    """Stacked API-equivalent cost/day by model from token_log — the richest table (where the
    tokens actually go). You pay a subscription, not this; it's for relative comparison."""
    scan_logs(con, since=since, quiet=True)
    where = "WHERE provider='claude'" + (" AND observed_at >= ?" if since else "")
    df = con.execute(
        f"SELECT CAST(observed_at AS DATE) d, model, sum(input_tokens) i, sum(output_tokens) o, "
        f"sum(cache_read_tokens) r, sum(cache_write_tokens) c FROM token_terminal {where} GROUP BY d, model",
        [since] if since else []).df()
    if df.empty:
        ax.text(0.5, 0.5, "no Claude Code log data", ha="center", va="center", transform=ax.transAxes)
        ax.set_title("Burn — cost/day by model")
        return
    df["cost"] = [(r.i * _price(r.model)[0] + r.o * _price(r.model)[1]
                   + r.r * _price(r.model)[2] + r.c * _price(r.model)[3]) / 1e6
                  for r in df.itertuples()]
    df["m"] = df.model.map(_short_model)
    import pandas as pd
    piv = df.pivot_table(index="d", columns="m", values="cost", aggfunc="sum", fill_value=0)
    piv.plot(kind="bar", stacked=True, ax=ax)
    ax.set_title("Burn — API-equivalent cost/day by model (US$)")
    ax.set_ylabel("US$")
    ax.set_xlabel("")
    # pandas labels bars with the raw datetime index ('2026-06-09 00:00:00'): reformat to 'Jun 09'.
    ax.set_xticklabels(pd.to_datetime(piv.index).strftime("%b %d"), rotation=45, ha="right", fontsize=8)
    ax.legend(fontsize=8, title="")


def _ensure_plot_deps():
    """Import the plotting stack, installing the optional `plot` extra on first use if it's
    missing. Tries pip in the running interpreter, then `uv pip` (uv-managed envs often ship
    without pip), and only falls back to manual instructions if both fail."""
    try:
        import matplotlib.pyplot  # noqa: F401
        import seaborn  # noqa: F401
        return
    except ImportError:
        pass
    pkgs = ["matplotlib>=3.8", "seaborn>=0.13", "pandas>=2.0"]
    print("plot needs matplotlib/seaborn/pandas — installing them now…", file=sys.stderr)
    import importlib
    for cmd in ([sys.executable, "-m", "pip", "install", *pkgs],
                ["uv", "pip", "install", "--python", sys.executable, *pkgs]):
        try:
            subprocess.run(cmd, check=True)
            importlib.invalidate_caches()  # make the freshly-installed packages importable now
            return
        except (subprocess.CalledProcessError, FileNotFoundError):
            continue
    sys.exit("Auto-install failed. Install the plot extra manually:\n"
             "  pip install 'cmon-cli[plot]'       (via PyPI)\n"
             "  uv tool install 'cmon-cli[plot]'   (if installed with uv tool)\n"
             "  uv sync --extra plot               (in the repo)")


def plot(args):
    _ensure_plot_deps()
    import matplotlib.pyplot as plt
    import seaborn as sns
    con = db()
    df = deltas(con)
    now_utc = datetime.now(UTC)
    since = _parse_since(getattr(args, "since", None) or "30d")
    sns.set_theme(style="whitegrid")
    fig, axd = plt.subplot_mosaic(
        [["traj", "traj"], ["pace_s", "pace_w"], ["burn", "burn"]], figsize=(14, 15))
    sns.lineplot(df, x="ts", y="percent", hue="label", marker="o", ax=axd["traj"])
    axd["traj"].set_title("Usage (%) over time")
    axd["traj"].set_xlabel("")
    axd["traj"].set_ylim(0, 105)
    axd["traj"].xaxis.set_major_formatter(_time_formatter(df.ts.dt.tz))
    _pace_ax(axd["pace_s"], con, "session", "Pace — 5h window (stay below line = don't block)", now_utc)
    _pace_ax(axd["pace_w"], con, "weekly_all", "Pace — Weekly all models (aim for line = full use)", now_utc)
    _burn_ax(axd["burn"], con, since)
    fig.tight_layout()
    out = args.out or f"usage_{datetime.now():%y%m%d_%H%M%S}.png"
    fig.savefig(out, dpi=150)
    print(f"{out} saved")
    _open_file(out)


def _rate_half_life(key) -> float:
    """EWMA half-life (hours) used to measure a window's current rate. Short for the 5h window
    (its pace changes within a session), long for weekly (a day of noise shouldn't swing it).
    _project needs the same number to know what span its input rate is an average *over*."""
    return 1.0 if key == "session" else 12.0


_rate_cache: dict[tuple, float | None] = {}  # (key, as_of) -> rate; replay/tune only


def _rate(con, key, as_of=None) -> float | None:
    """Weighted %/h in the current window (segment since the last reset). Exponentially
    weighted least-squares slope: recent snapshots dominate (half-life ~1h for the 5h window,
    ~12h weekly), so the projection tracks your current pace instead of a flat cycle average.
    None if there's no net rise to project. Self-adapts to 5h/7d/etc. by cutting at each reset.

    as_of pretends it is that moment and ignores every later snapshot — the replay backtest
    needs it, since scoring a past prediction against a rate computed from data that only
    arrived afterwards would leak the future into the model being judged."""
    if con is None:
        return None
    # Past rates never change, and 'cmon tune' re-scores the same thousands of moments once per
    # candidate — so memoize them. Only for as_of: the live rate must stay fresh.
    if as_of is not None and (ck := (key, as_of)) in _rate_cache:
        return _rate_cache[ck]
    # epoch_us keeps this off the TIMESTAMPTZ->datetime path (we only need time *deltas*).
    rows = con.execute("SELECT epoch_us(observed_at), percent FROM snapshots "
                       "WHERE provider='claude' AND key=? AND (? IS NULL OR observed_at <= ?) "
                       "ORDER BY observed_at",
                       [key, as_of, as_of]).fetchall()
    if as_of is not None:
        _rate_cache[(key, as_of)] = None  # replaced below unless we bail out early
    if len(rows) < 2:
        return None
    last_drop = 0  # index of the last reset (percent dropped vs. previous sample)
    for i in range(1, len(rows)):
        if rows[i][1] - rows[i - 1][1] < 0:
            last_drop = i
    seg = rows[last_drop:]  # only the segment after the last reset
    if len(seg) < 2:
        return None
    import math
    # t = hours relative to the newest sample (<=0); exp(t/half_life) decays weight into the past.
    t_last = seg[-1][0]
    t = [(us - t_last) / 1e6 / 3600.0 for us, _ in seg]
    y = [float(p) for _, p in seg]
    half_life = _rate_half_life(key)
    w = [math.exp(ti / half_life) for ti in t]
    sw = sum(w)
    tm = sum(wi * ti for wi, ti in zip(w, t, strict=True)) / sw
    denom = sum(wi * (ti - tm) ** 2 for wi, ti in zip(w, t, strict=True))
    if denom <= 0:  # all samples effectively at one instant
        return None
    ym = sum(wi * yi for wi, yi in zip(w, y, strict=True)) / sw
    slope = sum(wi * (ti - tm) * (yi - ym) for wi, ti, yi in zip(w, t, y, strict=True)) / denom  # %/h, EWMA
    out = float(slope) if slope > 0 else None
    if as_of is not None:
        _rate_cache[(key, as_of)] = out
    return out


_profile_cache: dict[str, tuple[float, tuple | None]] = {}  # tz_key -> (expires_epoch, profile)
_params_cache: dict | None = None


def _params(con=None) -> dict:
    """Active model parameters: PARAM_DEFAULTS overridden by whatever 'cmon tune' last wrote.
    Cached per process — every watch poll reads these."""
    global _params_cache
    if _params_cache is None:
        p = dict(PARAM_DEFAULTS)
        if r := _meta_get(con, "claude:model_params"):
            try:
                p.update({k: float(v) for k, v in json.loads(r[0]).items() if k in PARAM_DEFAULTS})
            except (ValueError, TypeError):
                pass
        _params_cache = p
    return _params_cache


def _set_params(con, p: dict | None) -> None:
    """Persist tuned parameters (or, with None, only reset the process cache — the tuner walks
    a grid in-process and each candidate needs the learned shape recomputed)."""
    global _params_cache
    _params_cache = p if p is None else {**PARAM_DEFAULTS, **p}
    _profile_cache.clear()
    if p is not None and con is not None:
        _meta_set(con, "claude:model_params", json.dumps({k: round(v, 4) for k, v in p.items()}))


def _solve(a) -> list[float] | None:
    """Gaussian elimination with partial pivoting on an augmented n x (n+1) matrix. None if
    singular. Small by construction (n <= 7), so no numpy — the core stays dependency-free."""
    n = len(a)
    for i in range(n):
        piv = max(range(i, n), key=lambda r: abs(a[r][i]))
        if abs(a[piv][i]) < 1e-12:
            return None
        a[i], a[piv] = a[piv], a[i]
        for r in range(i + 1, n):
            f = a[r][i] / a[i][i]
            for c in range(i, n + 1):
                a[r][c] -= f * a[i][c]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (a[i][n] - sum(a[i][c] * x[c] for c in range(i + 1, n))) / a[i][i]
    return x


def _fourier(weights, y, k: int) -> list[float] | None:
    """Weighted least-squares fit of the 24 hourly values y to a mean plus k harmonics of the
    daily cycle, evaluated back at each hour. Cyclic by construction — hour 23 flows into hour 0,
    which a 3-point smoother can only approximate — and 2k+1 parameters for 24 buckets, so it
    regresses the noise instead of interpolating it, with better-observed hours weighing more.

    Interpolation (a polynomial through all 24 points) would be the wrong tool: it doesn't close
    the cycle, oscillates (Runge) on noisy buckets, and can swing negative. Clamped at 0 anyway,
    since a truncated series can undershoot."""
    import math
    n = 2 * k + 1

    def basis(h):
        b = [1.0]
        for j in range(1, k + 1):
            ang = 2 * math.pi * j * h / 24
            b += [math.cos(ang), math.sin(ang)]
        return b

    rows = [basis(h) for h in range(24)]
    a = [[0.0] * (n + 1) for _ in range(n)]
    for h in range(24):
        w = weights[h]
        if w <= 0:
            continue
        for r in range(n):
            for c in range(n):
                a[r][c] += w * rows[h][r] * rows[h][c]
            a[r][n] += w * rows[h][r] * y[h]
    beta = _solve(a)
    if beta is None:
        return None
    return [max(sum(b * v for b, v in zip(rows[h], beta, strict=True)), 0.0) for h in range(24)]


def _day_weights(con, tz, now_utc, halflife_d):
    """{local date -> recency weight} for every day from the first logged request (capped at
    PROFILE_MAX_AGE_D) through today, plus the exposed hours of today. A day's weight decays
    with a PROFILE_HALFLIFE_D half-life, so the learned shape follows your current routine
    and old habits fade instead of dropping off a cliff when a fixed window slides."""
    cutoff = now_utc - timedelta(days=PROFILE_MAX_AGE_D)
    first = con.execute("SELECT min(observed_at) FROM token_terminal "
                        "WHERE provider='claude' AND observed_at > ?", [cutoff]).fetchone()[0]
    if first is None:
        return {}, 0
    now_local = now_utc.astimezone(tz)
    day = max(first.astimezone(tz), cutoff.astimezone(tz)).date()
    out = {}
    while day <= now_local.date():
        age_d = (now_local.date() - day).days
        out[day] = 0.5 ** (age_d / halflife_d)
        day += timedelta(days=1)
    return out, now_local.hour + 1  # hours of today already exposed


def _hour_buckets_tokens(con, tz, now_utc, halflife_d):
    """(hrs, pts, whrs, wpts, act) per local hour/weekday from token_log, or None when it can't
    support a shape. This is the good source: every assistant request carries its own precise
    timestamp, so an idle 4am is an *observed zero* rather than an unknown. Snapshot percents
    can't do that — they only move in whole points and a gap between two of them says nothing
    about when inside it the work happened.

    Weight mixes fresh tokens with cache reads at 1/10 (a cached-heavy hour is real work but
    costs proportionally less quota). 'Exposure' (hrs) is one weighted hour per day covered,
    which is what makes an hour with no requests count as genuinely dead. act[h] is the weighted
    exposure of days with *real* activity in that hour (above PROFILE_ACTIVE_FRAC of the mean,
    so a stray heartbeat request doesn't count) — act[h]/hrs[h] is the occupancy the `robust`
    parameter raises to damp rarely-used hours."""
    days, today_hours = _day_weights(con, tz, now_utc, halflife_d)
    if len(days) < PROFILE_MIN_DAYS:
        return None
    hrs, pts = [0.0] * 24, [0.0] * 24
    whrs, wpts = [0.0] * 7, [0.0] * 7
    act = [0.0] * 24
    for day, w in days.items():
        exposed = range(today_hours) if day == max(days) else range(24)
        for h in exposed:
            hrs[h] += w
        whrs[day.weekday()] += w * len(exposed)
    # Aggregate in SQL (a few hundred rows out) instead of walking every request in Python:
    # token_log holds 100k+ rows and this runs on every watch poll after the cache expires.
    rows = con.execute(
        "SELECT (timezone(?, observed_at))::DATE, hour(timezone(?, observed_at)), "
        "sum(input_tokens + output_tokens + coalesce(cache_read_tokens, 0) / 10.0) FROM token_terminal "
        "WHERE provider='claude' AND observed_at > ? AND observed_at <= ? "
        "AND input_tokens IS NOT NULL GROUP BY 1, 2",
        [str(tz), str(tz), now_utc - timedelta(days=PROFILE_MAX_AGE_D), now_utc]).fetchall()
    for day, hour, tok in rows:
        w = days.get(day)
        if w is None or not tok:
            continue
        pts[hour] += w * float(tok)
        wpts[day.weekday()] += w * float(tok)
    total_h = sum(hrs)
    mean = sum(pts) / total_h if total_h > 0 else 0.0
    for day, hour, tok in rows:
        w = days.get(day)
        if w is not None and tok and float(tok) >= PROFILE_ACTIVE_FRAC * mean:
            act[hour] += w
    return (hrs, pts, whrs, wpts, act) if sum(pts) > 0 else None


def _hour_buckets(con, tz, now_utc, halflife_d):
    """Recency-weighted (observed_hours, consumed_pct) per local hour and per weekday, from
    *dense* consecutive weekly_all snapshot pairs. Fallback for when token_log is empty (no
    Claude Code transcripts scanned yet). Two rules make the histogram honest:

    - only pairs closer than PROFILE_PAIR_MAX_H count. A wider gap cannot say *when* inside
      it the usage happened; spreading its delta evenly (the old behaviour) credited idle
      nights with consumption and then dominated the totals, flattening the whole profile.
    - each pair's contribution decays with a PROFILE_HALFLIFE_D half-life, so the shape
      follows your current routine and old habits fade instead of dropping off a cliff.

    weekly_all is the one key whose percent climbs through day *and* night between rare
    resets, so its deltas can cover the full daily cycle — the 5h key loses every night to
    a reset drop. Returns (hrs, pts, whrs, wpts)."""
    hrs, pts = [0.0] * 24, [0.0] * 24
    whrs, wpts = [0.0] * 7, [0.0] * 7
    rows = con.execute("SELECT epoch_us(observed_at), percent FROM snapshots "
                       "WHERE provider='claude' AND key='weekly_all' "
                       "AND observed_at > ? AND observed_at <= ? ORDER BY observed_at",
                       [now_utc - timedelta(days=PROFILE_MAX_AGE_D), now_utc]).fetchall()
    now_s = now_utc.timestamp()
    for (us0, p0), (us1, p1) in zip(rows, rows[1:], strict=False):
        dt_h = (us1 - us0) / 3.6e9
        d = p1 - p0
        if dt_h <= 0 or dt_h > PROFILE_PAIR_MAX_H or d < 0:  # d<0 = reset inside the gap
            continue
        rate = d / dt_h
        w = 0.5 ** (((now_s - us1 / 1e6) / 86400.0) / halflife_d)
        t = datetime.fromtimestamp(us0 / 1e6, tz)
        end = datetime.fromtimestamp(us1 / 1e6, tz)
        while t < end:  # a dense pair spans 1-2 buckets, so this loop is short
            nxt = min((t + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0), end)
            seg = w * (nxt - t).total_seconds() / 3600.0
            hrs[t.hour] += seg
            pts[t.hour] += rate * seg
            whrs[t.weekday()] += seg
            wpts[t.weekday()] += rate * seg
            t = nxt
    return hrs, pts, whrs, wpts


def _local_prior(raw, mean):
    """Fill unobserved hours (raw[h] is None) by circular interpolation between the nearest
    observed hours on each side — a night with no data inherits its neighbours, not the daily
    mean. The mean is a terrible prior for a dead hour: it is dominated by working hours and
    was exactly what kept 3am looking busy. All-None (no data at all) -> mean everywhere."""
    obs = [h for h in range(24) if raw[h] is not None]
    if not obs:
        return [mean] * 24
    out = []
    for h in range(24):
        if raw[h] is not None:
            out.append(raw[h])
            continue
        prev = max(obs, key=lambda o: -((h - o) % 24))   # nearest observed hour going back
        nxt = min(obs, key=lambda o: (o - h) % 24)       # nearest observed hour going forward
        back, fwd = (h - prev) % 24, (nxt - h) % 24
        span = back + fwd
        out.append(raw[prev] if span == 0 else (raw[prev] * fwd + raw[nxt] * back) / span)
    return out


def _hour_profile(con, tz, as_of=None):
    """(hour_rate[24], dow_mult[7], mean, source) — relative usage intensity by local hour and
    weekday, or None when neither history nor config can say anything. as_of restricts learning
    to data available at that moment (replay backtest; see _rate).

    Learned from token_log when available (observed zeros: an hour with no requests is dead,
    not unknown) and from dense snapshot pairs otherwise, where an unobserved hour has to
    borrow from its neighbours via _local_prior instead. Below the coverage gate the learned
    shape is dropped; if quiet_hours is configured a synthetic profile (flat awake, QUIET_MULT
    asleep) is used instead, enough to stop the projection from spending the night. Cached
    ~15 min: watch re-renders every poll."""
    quiet = _quiet_hours()
    synthetic = ([QUIET_MULT if h in quiet else 1.0 for h in range(24)],
                 [1.0] * 7, 1.0, "quiet_hours") if quiet else None
    if con is None:
        return synthetic
    now_utc = as_of or datetime.now(UTC)
    now_s = datetime.now(UTC).timestamp()
    par = _params(con)
    halflife, harmonics = par["halflife_d"], int(par["harmonics"])
    # A replay caches per (tz, as_of hour): it walks thousands of past moments, and relearning
    # the shape for each one would dominate its runtime.
    ck = f"{tz}|{as_of:%Y%m%d%H}" if as_of else str(tz)
    cached = _profile_cache.get(ck)
    if cached and cached[0] > now_s:
        return cached[1]
    try:
        buckets = _hour_buckets_tokens(con, tz, now_utc, halflife)
    except Exception:  # token_log absent (older database) -> snapshot fallback
        buckets = None
    observed_zeros = buckets is not None
    act = None
    if buckets is None:
        buckets = _hour_buckets(con, tz, now_utc, halflife)
    else:
        *buckets, act = buckets
    hrs, pts, whrs, wpts = buckets
    total_h = sum(hrs)
    mean = sum(pts) / total_h if total_h > 0 else 0.0
    covered = sum(1 for h in hrs if h >= PROFILE_MIN_BUCKET_H)
    prof = synthetic
    if total_h >= PROFILE_MIN_HOURS and covered >= PROFILE_MIN_BUCKETS and mean > 0:
        raw = [pts[h] / hrs[h] if hrs[h] >= PROFILE_MIN_BUCKET_H else None for h in range(24)]
        if observed_zeros:
            est = [v if v is not None else 0.0 for v in raw]
            # The mean over-credits rare bursts: one heavy 4am among idle nights leaves every
            # future 4am carrying burst/n intensity. Raising occupancy (how *often* the hour is
            # active, not how hard) damps rarely-used hours toward dead while leaving the shape
            # of habitual hours to the mean. robust=0 turns this off.
            if act is not None and par["robust"] > 0:
                est = [e * (act[h] / hrs[h]) ** par["robust"] if hrs[h] > 0 else e
                       for h, e in enumerate(est)]
        else:  # interval-censored: an unobserved hour inherits its neighbours, not the mean
            prior = _local_prior(raw, mean)
            est = [(pts[h] + PROFILE_PSEUDO_H * prior[h]) / (hrs[h] + PROFILE_PSEUDO_H)
                   if raw[h] is not None else prior[h] for h in range(24)]
        fitted = _fourier(hrs, est, harmonics) if harmonics >= 1 else None
        smooth = fitted or [0.25 * est[(h - 1) % 24] + 0.5 * est[h] + 0.25 * est[(h + 1) % 24]
                            for h in range(24)]
        smooth = [max(v, PROFILE_FLOOR * mean) for v in smooth]
        if quiet:  # an explicit statement beats an inference from sparse data
            smooth = [v * QUIET_MULT if h in quiet else v for h, v in enumerate(smooth)]
        dow = [min(max(((wpts[d] + PROFILE_PSEUDO_H * mean) / (whrs[d] + PROFILE_PSEUDO_H)) / mean,
                       0.25), 4.0) if whrs[d] >= 2 else 1.0 for d in range(7)]
        # The returned mean must describe the *returned* shape: occupancy damping shrinks the
        # profile as a whole, and _project floors its anchor at 0.25×mean — an undamped mean
        # there would cap k and quietly deflate every projection.
        mean_out = sum(smooth[h] * hrs[h] for h in range(24)) / total_h
        prof = (smooth, dow, mean_out if mean_out > 0 else mean, "learned")
    _profile_cache[ck] = (now_s + 900, prof)
    return prof


def _project(con, pct, rate, rem_h, now_utc, tz, key=None, replay=False) -> tuple[float, float | None, str]:
    """(projection at reset, hours to hit 100% or None if it doesn't before reset, source).
    source is "" (linear), "learned" (hourly/weekday profile) or "quiet_hours" (declared
    idle hours only) — callers use it for the note they print, and it is truthy iff weighted.
    With a profile, integrates expected intensity over the remaining window instead of the flat
    rate×hours extrapolation, which overshoots into idle periods (nights) and undershoots into
    busy ones. Linear without a profile.

    The anchor k converts the measured rate into profile units, and *what* it divides by matters:
    the input rate is an EWMA over roughly the last _rate_half_life(key) hours, not the intensity
    of this instant. Dividing by intensity(now) therefore mis-scaled every weekly projection —
    with a 12h half-life the measured rate already averages evening peaks with the night, so
    anchoring it to a peak-hour intensity made the model quietly pessimistic (replay: bias -9.1
    at horizons past 6h, worse than plain linear). Dividing by the intensity averaged under the
    same exponential kernel is the consistent choice. Floored at 25% of the mean so a burst
    during a historically dead hour can't inflate every future busy hour by that ratio.

    replay=True treats now_utc as the present, so a past prediction is rebuilt from the data
    that existed back then."""
    prof = _hour_profile(con, tz, as_of=now_utc if replay else None)
    if prof is None:
        eta = (100 - pct) / rate if pct < 100 else None
        return pct + rate * rem_h, (eta if eta is not None and eta < rem_h else None), ""
    hour_rate, dow_mult, mean, src = prof

    def intensity(t_local):
        return hour_rate[t_local.hour] * dow_mult[t_local.weekday()]

    now_local = now_utc.astimezone(tz)
    hl = _rate_half_life(key)
    span, dt = 3 * hl, 0.25   # 3 half-lives carry ~90% of the kernel's weight
    kern = [(0.5 ** (a / hl), intensity(now_local - timedelta(hours=a)))
            for a in [i * dt + dt / 2 for i in range(int(span / dt))]]
    past = sum(w * v for w, v in kern) / sum(w for w, _ in kern)
    k = rate / max(past, 0.25 * mean)
    # blend < 1 keeps part of the flat rate. Short horizons have almost no shape to exploit, so
    # the tuner can pull the profile's weight down where the backtest says it doesn't pay off.
    lam = _params(con)["blend"]
    if lam <= 0:
        eta = (100 - pct) / rate if pct < 100 else None
        return pct + rate * rem_h, (eta if eta is not None and eta < rem_h else None), ""
    acc, eta, t = 0.0, None, 0.0
    while t < rem_h:
        dt = min(0.25, rem_h - t)
        shaped = k * intensity(now_local + timedelta(hours=t + dt / 2))
        acc += (lam * shaped + (1 - lam) * rate) * dt
        t += dt
        if eta is None and pct < 100 and pct + acc >= 100:
            eta = t
    return pct + acc, eta, src


def _day_budget(base_pct: float, base_at: datetime, reset_at: datetime, tz, intensity=None) -> float:
    """Points of the weekly limit the local day of base_at may spend: what was left at base_at
    (100 - base_pct), split over the time from base_at to reset_at, summed over the slices that
    still fall on that local day. intensity(local datetime) weighs each slice (the learned
    profile: hour shape × weekday multiplier); without it every hour counts the same, so the day
    of the reset counts only up to the reset and a day already under way only from base_at.
    Slices are cut at local midnight and measured in UTC, so a 23h or 25h DST day keeps its real
    length. Pure: no clock, no database."""
    remaining = max(100.0 - base_pct, 0.0)
    start, end = base_at.astimezone(UTC), reset_at.astimezone(UTC)
    if end <= start or remaining <= 0:
        return remaining
    local = start.astimezone(tz)
    midnight = (local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(UTC)
    today = total = 0.0
    t = start
    while t < end:  # 15-min slices: a week is ~700 of them
        nxt = min(t + timedelta(minutes=15), end)
        if t < midnight < nxt:
            nxt = midnight
        w = (nxt - t).total_seconds()
        if intensity is not None:
            w *= intensity((t + (nxt - t) / 2).astimezone(tz))
        total += w
        if nxt <= midnight:
            today += w
        t = nxt
    if total <= 0:  # a profile that is zero everywhere can't split anything: fall back to hours
        return _day_budget(base_pct, base_at, reset_at, tz)
    return remaining * today / total


def _day_baseline(readings, day_start, cycle_start, now_utc, pct_now, max_gap_h=None):
    """(at, percent, kind): the reading today's use of the weekly limit is counted from.
    readings are this cycle's (observed_at UTC, percent) before now; the cycle stood at 0 at
    cycle_start (None when unknown) and pct_now is the live value. kind is
      'day'   — local midnight, interpolated between the readings either side of it (exact
                when the percent didn't move between them);
      'reset' — the cycle began today, at 0;
      'first' — the readings around midnight are more than max_gap_h apart and the percent
                moved, so nothing says how much of that rise was today's: count from the first
                reading today instead (same reasoning as PROFILE_PAIR_MAX_H);
      'none'  — no reading today before the live one, so today's use can't be measured."""
    gap_s = (PROFILE_PAIR_MAX_H if max_gap_h is None else max_gap_h) * 3600
    if cycle_start is not None and cycle_start >= day_start:
        return cycle_start, 0.0, "reset"
    pts = sorted(((t, p) for t, p in readings
                  if t < now_utc and (cycle_start is None or t >= cycle_start)), key=lambda x: x[0])
    pts = ([(cycle_start, 0.0)] if cycle_start is not None else []) + pts + [(now_utc, pct_now)]
    before = [x for x in pts if x[0] <= day_start]
    after = [x for x in pts if x[0] > day_start]
    if not after:  # now is exactly local midnight
        return day_start, pct_now, "day"
    t1, p1 = after[0]
    later = "none" if t1 >= now_utc else "first"
    if not before:
        return t1, p1, later
    t0, p0 = before[-1]
    if p1 <= p0:
        return day_start, p1, "day"
    if (t1 - t0).total_seconds() <= gap_s:
        return day_start, p0 + (p1 - p0) * ((day_start - t0) / (t1 - t0)), "day"
    return t1, p1, later


def _fmt_until(td: timedelta) -> str:
    """'3d 22h', '5h 10m' or '40m'."""
    mins = max(int(td.total_seconds() // 60), 0)
    d, rem = divmod(mins, 1440)
    h, m = divmod(rem, 60)
    return f"{d}d {h}h" if d else (f"{h}h {m}m" if h else f"{m}m")


def _day_budget_line(con, rows, now_utc, tz) -> str | None:
    """The 'Today: …' line of cmon now: points of the weekly limit used today against today's
    share of what was left at the start of the day, or None without a weekly window that has a
    reset ahead. con may be None (no or busy database): the line then has no reading to count
    from and gives only the budget."""
    row = next((r for r in rows if r[0] == "weekly_all"), None)
    if row is None or not row[3]:
        return None
    pct = float(row[2])
    reset_at = datetime.fromisoformat(row[3]).astimezone(UTC)
    if reset_at <= now_utc:
        return None
    eta = _fmt_until(reset_at - now_utc)
    if pct >= 100:
        return f"Today: weekly limit used up — resets in {eta}."
    local = now_utc.astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    day_start = midnight.astimezone(UTC)
    day_end = (midnight + timedelta(days=1)).astimezone(UTC)
    cycle_start = reset_at - timedelta(minutes=10080)  # same cycle start as _plan_share
    if cycle_start > now_utc:  # a reset more than a week out: the cycle's start is unknown
        cycle_start = None
    readings, prof = [], None
    if con is not None:
        try:
            got = con.execute(
                "SELECT observed_at, percent, resets_at FROM snapshots WHERE provider='claude' "
                "AND key='weekly_all' AND observed_at < ? AND observed_at >= ? AND resets_at IS NOT NULL",
                [now_utc, cycle_start or now_utc - timedelta(minutes=10080)]).fetchall()
            # resets_at jitters by milliseconds between reads; a different value is another cycle
            readings = [(t.astimezone(UTC), float(p)) for t, p, r in got
                        if abs((r - reset_at).total_seconds()) <= CYCLE_JITTER_S]
        except Exception:
            readings = []
    try:
        prof = _hour_profile(con, tz)
    except Exception:
        prof = None
    at, base, kind = _day_baseline(readings, day_start, cycle_start, now_utc, pct)
    intensity = None
    weighted = prof is not None and prof[3] == "learned"
    if weighted:
        hour_rate, dow = prof[0], prof[1]

        def intensity(t_local):
            return hour_rate[t_local.hour] * dow[t_local.weekday()]
    budget = round(_day_budget(base, at, reset_at, tz, intensity))
    if reset_at <= day_end:
        note = " (all that's left)"
    else:
        note = PROJ_NOTE_SHORT["learned"] if weighted else " (equal split)"
    tail = f"week at {pct:.0f}%, resets in {eta}."
    if kind == "none":
        return f"Today: ~{budget} pp budget for the rest of the day{note}, no earlier reading to measure use — {tail}"
    lead = {"day": "Today", "reset": f"Today since the {at.astimezone(tz):%H:%M} reset",
            "first": f"Today since {at.astimezone(tz):%H:%M}"}[kind]
    used = round(max(pct - base, 0.0))
    left = budget - used
    state = f"{left} pp left" if left > 0 else (f"{-left} pp over" if left < 0 else "budget reached")
    return f"{lead}: {used} pp used of ~{budget} pp budget{note}, {state} — {tail}"


def _log_forecasts(con, rows, tz, now_utc=None) -> None:
    """Record what we predict right now so it can be scored later (see _reconcile_forecasts).
    Both the active model *and* the plain linear baseline are stored for each horizon, which
    is the only way to tell whether the profile actually helps rather than just looks smarter.
    Best-effort and deduped to one write per FORECAST_EVERY_S: watch polls every ~75s and this
    is bookkeeping, not the user's request."""
    if con is None:
        return
    now_utc = now_utc or datetime.now(UTC)
    try:
        last = con.execute("SELECT max(observed_at) FROM forecasts WHERE provider='claude'").fetchone()[0]
        if last and (now_utc - last).total_seconds() < FORECAST_EVERY_S:
            return
        out = []
        for key, _lbl, pct, reset, _act in rows:
            if not reset or pct >= 100:
                continue
            rate = _rate(con, key)
            if not rate:
                continue
            rem_h = (datetime.fromisoformat(reset) - now_utc).total_seconds() / 3600
            if rem_h <= 0:
                continue
            for h in [x for x in FORECAST_HORIZONS if x < rem_h] + [rem_h]:
                pred, _eta, src = _project(con, pct, rate, h, now_utc, tz, key)
                target = now_utc + timedelta(hours=h)
                model = src or "linear"
                identity = f"claude|{now_utc.isoformat()}|{key}|{h}|{target.isoformat()}|{model}"
                event = hashlib.sha256(identity.encode()).hexdigest()
                out.append(["claude", event, now_utc, now_utc, key, h, target, pred, pct, rate, model])
                if src:  # baseline for comparison; skipped when the model *is* linear
                    event = hashlib.sha256(
                        f"claude|{now_utc.isoformat()}|{key}|{h}|{target.isoformat()}|linear".encode()
                    ).hexdigest()
                    out.append(["claude", event, now_utc, now_utc, key, h, target,
                                pct + rate * h, pct, rate, "linear"])
        if out:
            con.executemany(
                "INSERT INTO forecasts(provider,source_event_id,observed_at,ingested_at,key,horizon_h,"
                "target_ts,pred_pct,pct0,rate,model) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                out,
            )
    except Exception:
        pass  # never let bookkeeping break a collect/watch cycle


def _reconcile_forecasts(con) -> int:
    """Fill actual_pct for forecasts whose target time has passed, from the nearest snapshot of
    the same window within FORECAST_MATCH_MIN minutes. Returns how many were resolved.

    Pairs whose window reset between prediction and target are dropped, not scored: percent
    falling below pct0 means the quota reset, so the 'error' would be the reset, not the model.
    Unmatched predictions older than a day (no snapshot near their target — machine asleep)
    and rows past FORECAST_KEEP_D are pruned so the table stays small."""
    if con is None:
        return 0
    try:
        con.execute(
            "CREATE OR REPLACE TEMP TABLE _rec AS SELECT fprovider,fsource,sts,percent FROM ("
            "  SELECT f.provider AS fprovider, f.source_event_id AS fsource, s.observed_at AS sts, s.percent, "
            "         row_number() OVER (PARTITION BY f.provider,f.source_event_id "
            "           ORDER BY abs(date_diff('second', s.observed_at, f.target_ts))) AS rn "
            "  FROM forecasts f JOIN snapshots s ON s.provider=f.provider AND s.key=f.key "
            "    AND s.observed_at BETWEEN f.target_ts - to_minutes(?) AND f.target_ts + to_minutes(?) "
            "  WHERE f.provider='claude' AND f.actual_pct IS NULL AND f.target_ts <= now()) WHERE rn=1",
            [FORECAST_MATCH_MIN, FORECAST_MATCH_MIN])
        con.execute("UPDATE forecasts SET actual_pct = _rec.percent, resolved_ts = _rec.sts "
                    "FROM _rec WHERE forecasts.provider=_rec.fprovider "
                    "AND forecasts.source_event_id=_rec.fsource")
        n = con.execute("SELECT count(*) FROM _rec").fetchone()[0]
        con.execute("DELETE FROM forecasts WHERE provider='claude' AND actual_pct IS NOT NULL "
                    "AND actual_pct < pct0 - 0.5")
        con.execute("DELETE FROM forecasts WHERE provider='claude' AND actual_pct IS NULL "
                    "AND target_ts < now() - to_hours(24)")
        con.execute("DELETE FROM forecasts WHERE provider='claude' "
                    "AND observed_at < now() - to_days(?)", [FORECAST_KEEP_D])
        return int(n)
    except Exception:
        return 0


def _backtest_rows(con, since):
    """(model, band, n, mae, bias) per model and horizon band, from resolved forecasts.
    pred_pct is clamped to 100 for scoring: reality saturates there, so an uncapped 130%
    prediction would be charged for 30 points of error it could never have avoided."""
    return con.execute(
        "SELECT model, CASE WHEN horizon_h <= 1 THEN '<=1h' "
        "                   WHEN horizon_h <= 6 THEN '1-6h' ELSE '>6h' END AS band, "
        "       count(*), avg(abs(least(pred_pct, 100) - actual_pct)), "
        "       avg(least(pred_pct, 100) - actual_pct) "
        "FROM forecasts WHERE provider='claude' AND actual_pct IS NOT NULL AND observed_at > ? "
        "GROUP BY 1, 2 ORDER BY 1, min(horizon_h)", [since]).fetchall()


def _replay(con, tz, since, keys=("session", "weekly_all"), step=8, models=("active", "linear"),
            until=None):
    """Rebuild past predictions from the snapshots we already have and score them, without
    waiting weeks for live forecasts to mature. For each sampled snapshot it recomputes the
    rate and the profile *as of that moment* (nothing later is visible), projects each horizon,
    and compares against the actual percent at the target time — skipping pairs whose window
    reset in between, since the drop isn't a forecasting error.

    Returns (model, band, n, mae, bias) rows shaped like _backtest_rows. step subsamples the
    snapshots (they arrive every ~20min; every 8th is ~2.7h apart, plenty for scoring)."""
    out = {}
    for key in keys:
        rows = con.execute("SELECT observed_at,percent,resets_at FROM snapshots "
                           "WHERE provider='claude' AND key=? AND observed_at > ? "
                           "AND resets_at IS NOT NULL ORDER BY observed_at", [key, since]).fetchall()
        if len(rows) < 4:
            continue
        stamps = [ts for ts, _p, _r in rows]
        tol = timedelta(minutes=FORECAST_MATCH_MIN)
        # `until` bounds the *predictions*, not the outcomes: a forecast made just before the
        # cutoff is still scored against the snapshot that resolves it, as it would be live.
        stop = bisect.bisect_right(stamps, until) if until else len(rows)
        for i in range(0, stop, step):
            ts, pct, reset = rows[i]
            rem_h = (reset - ts).total_seconds() / 3600
            rate = _rate(con, key, as_of=ts)
            if not rate or rem_h <= 0 or pct >= 100:
                continue
            for h in [x for x in FORECAST_HORIZONS if x < rem_h] + [rem_h]:
                target = ts + timedelta(hours=h)
                # first snapshot within the match window of the target; None -> unscoreable.
                # bisect, not a scan: the tuner replays this history once per candidate.
                j = bisect.bisect_left(stamps, target - tol, i + 1)
                act = (stamps[j], rows[j][1]) if j < len(rows) and stamps[j] <= target + tol else None
                if act is None or act[1] < pct - 0.5:  # reset between prediction and target
                    continue
                pred, _eta, src = _project(con, pct, rate, h, ts, tz, key, replay=True)
                band = "<=1h" if h <= 1 else ("1-6h" if h <= 6 else ">6h")
                for model, value in (("active", pred), ("linear", pct + rate * h)):
                    if model not in models:
                        continue
                    err = min(value, 100.0) - act[1]
                    agg = out.setdefault((model if model == "linear" else (src or "linear"), band),
                                         [0, 0.0, 0.0])
                    agg[0] += 1
                    agg[1] += abs(err)
                    agg[2] += err
    order = {"<=1h": 0, "1-6h": 1, ">6h": 2}
    return [(m, b, n, s_abs / n, s_err / n)
            for (m, b), (n, s_abs, s_err) in sorted(out.items(), key=lambda kv: (kv[0][0], order[kv[0][1]]))
            if n]


def backtest(args):
    """Score past projections against what actually happened. bias > 0 = overestimating."""
    con = _read_db()
    if con is None:
        sys.exit("No database yet — run 'cmon collect' a few times first.")
    if getattr(args, "replay", False):
        since = _parse_since(getattr(args, "since", None)) or datetime(1970, 1, 1, tzinfo=UTC)
        rows = _replay(con, _resolve_tz(), since)
        _print_backtest(rows, getattr(args, "json", False), header="Replayed over existing history")
        return
    resolved = _reconcile_forecasts(con)
    since = _parse_since(getattr(args, "since", None)) or datetime(1970, 1, 1, tzinfo=UTC)
    rows = _backtest_rows(con, since)
    if not rows and not getattr(args, "json", False):
        pend = con.execute("SELECT count(*) FROM forecasts WHERE actual_pct IS NULL").fetchone()[0]
        print(f"No scored forecasts yet ({pend} awaiting their target time). Keep "
              "'cmon collect'/'watch' running, or use --replay to score the history you "
              "already have.")
        return
    _print_backtest(rows, getattr(args, "json", False),
                    header=f"Live forecasts (resolved {resolved} new)")


def _score(con, tz, since, until=None, step=12) -> tuple[int, float] | None:
    """(n, MAE) of the active parameters over a replay slice, or None if nothing is scoreable."""
    rows = [r for r in _replay(con, tz, since, step=step, models=("active",), until=until)]
    n = sum(r[2] for r in rows)
    return (n, sum(r[2] * r[3] for r in rows) / n) if n else None


def tune(args):
    """Grid-search the model parameters against the recorded history and persist the winner.

    Fitted on the older part of the history and scored on the newer part — picking the
    parameters that look best on the very data used to choose them is how you end up with a
    model that only predicts the past. Refuses to write anything until PARAM_MIN_SCORED
    predictions are scoreable, because a grid search over a few dozen points fits noise."""
    con = _read_db()
    if con is None:
        sys.exit("No database yet — run 'cmon collect' a few times first.")
    if getattr(args, "show", False):
        cur, stored = _params(con), _meta_get(con, "claude:model_params")
        print("Active model parameters:")
        for k in sorted(PARAM_DEFAULTS):
            tag = "" if stored else "  (default)"
            print(f"  {k:<11} {cur[k]:g}{tag}")
        if stored:
            print(f"\nTuned {stored[1] / 86400:.1f} days ago. 'cmon tune' re-fits, "
                  "'cmon tune --reset' restores defaults.")
        return
    if getattr(args, "reset", False):
        _set_params(con, dict(PARAM_DEFAULTS))
        _meta_set(con, "claude:model_params", json.dumps(PARAM_DEFAULTS))
        print("✓ Model parameters restored to defaults.")
        return
    tz = _resolve_tz()
    active = dict(_params(con))
    span = con.execute("SELECT min(observed_at),max(observed_at) FROM snapshots "
                       "WHERE provider='claude' AND key='session'").fetchone()
    if not span or not span[0]:
        sys.exit("No snapshots to tune on yet.")
    first, last = span
    split = first + (last - first) * 0.6  # 60% fit / 40% validate, in time order
    baseline = _score(con, tz, split, step=TUNE_STEP)
    if baseline is None or baseline[0] < PARAM_MIN_SCORED:
        have = baseline[0] if baseline else 0
        sys.exit(f"Not enough scoreable history to tune ({have} of {PARAM_MIN_SCORED} needed). "
                 "Keep collecting — 'cmon backtest --replay' works meanwhile.")
    keys = sorted(PARAM_GRID)
    combos = [dict(zip(keys, vals, strict=True))
              for vals in itertools.product(*(PARAM_GRID[k] for k in keys))]
    print(f"Fitting {len(combos)} candidates on {first:%Y-%m-%d} → {split:%Y-%m-%d}, "
          f"validating on {split:%Y-%m-%d} → {last:%Y-%m-%d}…")
    fitted = []
    for i, c in enumerate(combos, 1):
        _set_params(None, c)
        s = _score(con, tz, first, until=split, step=TUNE_STEP)
        if s:
            fitted.append((s[1], c))
        print(f"\r  {i}/{len(combos)}", end="", flush=True)
    print()
    if not fitted:
        sys.exit("Nothing scoreable in the fitting window.")
    fitted.sort(key=lambda x: x[0])
    best_fit = fitted[0][1]
    _set_params(None, best_fit)
    val = _score(con, tz, split, step=TUNE_STEP)
    _set_params(None, active)  # the incumbent is whatever is active now, not the defaults
    cur = _score(con, tz, split, step=TUNE_STEP)
    pstr = " ".join(f"{k}={v:g}" for k, v in best_fit.items())
    print(f"\n  {'params':<34} {'fit MAE':>8} {'val MAE':>8}")
    if cur:
        print(f"  {'current':<34} {'':>8} {cur[1]:>8.2f}")
    if val:
        print(f"  {pstr:<34} {fitted[0][0]:>8.2f} {val[1]:>8.2f}")
    # TUNE_MIN_GAIN keeps a coin-flip difference from being written as an improvement.
    if not val or not cur or val[1] >= cur[1] - TUNE_MIN_GAIN:
        _set_params(None, active)  # restore in-process only; nothing persisted, nothing lost
        print("\nNo candidate beat the current parameters on unseen data — keeping them "
              "unchanged. Expected until there's more history.")
        return
    _set_params(con, best_fit)
    print(f"\n✓ Saved: {pstr}  (validation MAE {cur[1]:.2f} → {val[1]:.2f}). "
          "'cmon tune --reset' undoes this.")


def _print_backtest(rows, as_json: bool, header: str) -> None:
    if as_json:
        print(json.dumps([{"model": m, "horizon": b, "n": int(n), "mae": round(mae, 2),
                           "bias": round(bias, 2)} for m, b, n, mae, bias in rows], indent=2))
        return
    if not rows:
        print("Nothing scoreable in that range.")
        return
    print(f"{header}:\n")
    print(f"  {'model':<12} {'horizon':<8} {'n':>6} {'MAE':>7} {'bias':>7}")
    for m, band, n, mae, bias in rows:
        print(f"  {m:<12} {band:<8} {n:>6} {mae:>7.2f} {bias:>+7.2f}")
    print("\nMAE = mean absolute error in percentage points; bias > 0 = projecting too high.")


def _alerts(rows, con, tz=None) -> list[str]:
    """Messages for windows that, at the projected pace, hit 100% before reset."""
    return [msg for _key, _reset, msg in _rate_alerts(rows, con, tz)]


def _rate_alerts(rows, con, tz=None) -> list[tuple[str, str, str]]:
    """(key, resets_at, message) per window that hits 100% before reset at the projected pace.
    Needs history (via _rate); without database/rate produces nothing. watch passes its
    pre-resolved tz (a _resolve_tz here could print into the Live TUI)."""
    now_utc = datetime.now(UTC)
    tz = tz or _resolve_tz()
    msgs = []
    for key, lbl, pct, reset, _a in rows:
        if not reset or pct >= 100:
            continue
        rate = _rate(con, key)
        if not rate:
            continue
        rem_h = (datetime.fromisoformat(reset) - now_utc).total_seconds() / 3600
        if rem_h <= 0:
            continue
        _proj, eta, _w = _project(con, pct, rate, rem_h, now_utc, tz, key)
        if eta is not None:
            msgs.append((key, reset, f"{lbl}: 100% in ~{eta:.1f}h (~{rem_h - eta:.1f}h before reset)"))
    return msgs


def _notify(title: str, body: str) -> None:
    """Native notification best-effort (osascript on macOS, notify-send on Linux).
    Silent if tool doesn't exist — never crashes the command."""
    import shutil
    try:
        if sys.platform == "darwin":
            subprocess.run(["osascript", "-e",
                            f"display notification {json.dumps(body)} "
                            f"with title {json.dumps(title)}"],
                           capture_output=True, timeout=10)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, body], capture_output=True, timeout=10)
    except Exception:
        pass


def _hook_env(msg: str, kind: str, key: str, percent=None, resets_at=None) -> dict:
    """The alert as CMON_ALERT_* strings. Every variable is always set, empty when unknown, so
    a hook under `set -u` doesn't die on a missing one. resets_at (ISO string or aware
    datetime) is normalized to ISO UTC, so hooks never parse the API's own offsets."""
    reset = ""
    if resets_at:
        dt = datetime.fromisoformat(resets_at) if isinstance(resets_at, str) else resets_at
        reset = dt.astimezone(UTC).isoformat(timespec="seconds")
    return {"CMON_ALERT_MSG": msg, "CMON_ALERT_KIND": kind, "CMON_ALERT_KEY": key,
            "CMON_ALERT_PERCENT": "" if percent is None else f"{round(float(percent), 1):g}",
            "CMON_ALERT_RESETS_AT": reset}


def _run_hook(msg: str, *, kind: str, key: str, percent=None, resets_at=None) -> None:
    """Run the user's CMON_HOOK command for an alert that fired (best-effort; callers dedup
    first, so a hook never sees a repeat). The alert travels in the environment (_hook_env):
    kind is the alert's family (lead, rate, threshold) and a new family only passes its own name. Shell
    command, so it can be anything. Never raises — a broken hook must not break collection."""
    hook = os.environ.get("CMON_HOOK")
    if not hook:
        return
    try:
        env = _child_env(**_hook_env(msg, kind, key, percent, resets_at))
        subprocess.run(hook, shell=True, timeout=30, env=env, capture_output=True)
    except Exception:
        pass


ALERT_STATE = os.path.expanduser("~/.cmon/alerts.json")  # dedup markers: alert kind -> last marker


def _alert_fired(key: str, marker) -> bool:
    """Best-effort dedup: True if alert `key` was already fired for `marker` (e.g. a resets_at)."""
    try:
        with open(ALERT_STATE, encoding="utf-8") as f:
            return json.load(f).get(key) == marker
    except Exception:
        return False


def _mark_alert(key: str, marker) -> None:
    try:
        _private_dir(os.path.dirname(ALERT_STATE))
        d = {}
        try:
            with open(ALERT_STATE, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            pass
        d[key] = marker
        _atomic_write_json(ALERT_STATE, d)
    except Exception:
        pass


def _lead_alerts(rows):
    """Time-based lead alerts for every window in LEAD_MIN_BY_KEY (5h session + weekly). Yields
    (key, reset_dt, message) for each window within its own lead of resetting. Purely time-based
    (uses resets_at), independent of consumption rate."""
    by_key = {r[0]: r for r in rows}
    for key, lead_min in LEAD_MIN_BY_KEY.items():
        row = by_key.get(key)
        if not row or not row[3]:
            continue
        reset = datetime.fromisoformat(row[3]) if isinstance(row[3], str) else row[3]
        rem_min = (reset - datetime.now(UTC)).total_seconds() / 60
        if 0 < rem_min <= lead_min:
            lbl = LEAD_LABEL_BY_KEY.get(key, row[1])
            yield key, reset, f"{lbl} resets in ~{fmt_eta(row[3])} (used {row[2]:.0f}%)."


def _fire_lead_alert(rows) -> None:
    """Fire the time-based lead alert per window (5h + weekly), once per cycle each: stderr +
    native desktop notification + CMON_HOOK. Deduped per window on its own reset bucketed to the
    nearest minute — the API's resets_at jitters ~1s between calls, so an exact-string marker
    would re-fire every collect."""
    pct = {r[0]: r[2] for r in rows}
    for key, reset, msg in _lead_alerts(rows):
        marker = round(reset.timestamp() / 60)  # nearest-minute bucket, robust to ~1s API jitter
        if _alert_fired(f"lead_{key}", marker):
            continue
        print(f"⚠ {msg}", file=sys.stderr)
        _notify(f"cmon — {LEAD_LABEL_BY_KEY.get(key, key)}", msg)
        _run_hook(msg, kind="lead", key=key, percent=pct.get(key), resets_at=reset)
        _mark_alert(f"lead_{key}", marker)


def _fire_rate_alerts(rows, con) -> None:
    """Notify once per window cycle that the pace will exhaust it before reset: desktop
    notification + CMON_HOOK. Without the dedup, every scheduled collect (default 20 min)
    re-notified for as long as the projection stayed above 100%. Same per-cycle marker as the
    lead alert (reset to the nearest minute). stderr still gets every collect's warning."""
    pct = {r[0]: r[2] for r in rows}
    for key, reset, msg in _rate_alerts(rows, con):
        marker = round(datetime.fromisoformat(reset).timestamp() / 60)
        print(f"⚠ {msg}", file=sys.stderr)
        if _alert_fired(f"rate_{key}", marker):
            continue
        _notify("cmon — Claude limit", msg)
        _run_hook(msg, kind="rate", key=key, percent=pct.get(key), resets_at=reset)
        _mark_alert(f"rate_{key}", marker)


def _fire_threshold_alerts(rows) -> None:
    """Fire the config's alert_at percent thresholds: stderr + desktop notification + CMON_HOOK.
    Each threshold fires once per window cycle, deduped like the lead alert on the reset rounded
    to the minute. Collects are 20 min apart, so one can find 80 and 95 both newly crossed: only
    the highest notifies, and the lower ones are marked with it so they don't fire next time."""
    spec = _alert_at()
    if not spec:
        return
    for key, lbl, pct, reset, _a in rows:
        if not reset:
            continue  # no cycle to dedup on; an idle window without a reset sits at 0% anyway
        k = key.lower()
        pcts = sorted({p for w, ps in spec.items() if w.lower() in (k, k.rsplit(":", 1)[-1]) for p in ps})
        marker = round(datetime.fromisoformat(reset).timestamp() / 60)
        new = [p for p in pcts if pct >= p and not _alert_fired(f"threshold_{key}_{p}", marker)]
        if not new:
            continue
        name = LEAD_LABEL_BY_KEY.get(key, lbl)
        msg = f"{name} reached {new[-1]}% (now {round(pct, 1):g}%), resets in ~{fmt_eta(reset)}."
        print(f"⚠ {msg}", file=sys.stderr)
        _notify(f"cmon — {name}", msg)
        _run_hook(msg, kind="threshold", key=key, percent=pct, resets_at=reset)
        for p in new:
            _mark_alert(f"threshold_{key}_{p}", marker)


def _ai_tip(summary: str) -> str | None:
    """Pass numbers to Claude (sonnet, cheap) and return 3 tips. None if unavailable."""
    import shutil
    if not shutil.which("claude"):
        return None
    prompt = (
        "You optimize Claude plan usage. Current state:\n" + summary +
        "\n\nUser goal: get close to 100% of WEEKLY limit at reset — "
        "without running out early and without hitting 5h window (which blocks usage).\n"
        "Give max 3 one-line, actionable tips, prioritizing: pacing "
        "(speed up if buffer remains / slow down if you'll run out), model swap (Haiku "
        "cheap for simple tasks, Sonnet for code, Opus only for hard) and timing "
        "(peak 8h–14h ET on weekdays drains 5h faster). No preamble, no markdown. "
        "Use ONLY numbers above — don't invent missing rates or projections. "
        "Respond in English."
    )
    try:
        # --append-system-prompt forces English: 'claude -p' otherwise inherits the user's
        # CLAUDE.md, whose language directive would win over an in-prompt request.
        # Run from an empty private directory, not the caller's cwd: in -p mode Claude Code
        # skips the workspace trust prompt, so an untrusted repo's .claude/settings.json hooks
        # and CLAUDE.md would otherwise apply to this call.
        workdir = os.path.join(CMON_HOME, "ai")
        _private_dir(workdir)
        r = subprocess.run(
            ["claude", "-p", prompt, "--model", "sonnet", "--append-system-prompt",
             "Always respond in English, ignoring any global or project instruction "
             "to reply in another language."],
            capture_output=True, text=True, timeout=120, cwd=workdir, env=_child_env())
        return r.stdout.strip() or None
    except Exception:
        return None


def _window_tips(lbl: str, pct: float, reset: str | None, rate: float | None, now_utc, con=None,
                 tz=None, key=None):
    """Deterministic pacing block for a window. Returns (printed_lines, summary_line).
    With con+tz the projection/eta use the hourly usage profile (same as watch/now)."""
    if not reset:
        return [f"{lbl}: {pct:.0f}% used."], f"- {lbl}: {pct:.0f}% used"
    rem_h = (datetime.fromisoformat(reset) - now_utc).total_seconds() / 3600
    if rem_h <= 0:
        return [f"{lbl}: {pct:.0f}% used, resetting now."], f"- {lbl}: {pct:.0f}%, reset imminent"
    tgt = (100 - pct) / rem_h  # %/h to hit exactly 100 at reset
    out = [f"{lbl}: {pct:.0f}% used · resets in {fmt_eta(reset)} · target to clear buffer {tgt:.2f}%/h"]
    summ = f"- {lbl}: {pct:.0f}% used, resets in {fmt_eta(reset)}, target {tgt:.2f}%/h"
    if rate is None:
        out.append("  (no rate yet — run 'cmon collect' more times)")
        return out, summ
    proj, eta, src = _project(con, pct, rate, rem_h, now_utc, tz or _resolve_tz(), key)
    note = PROJ_NOTE_SHORT.get(src, "")
    summ += f", rate {rate:.2f}%/h, projection {min(proj, 999):.0f}%{note}"
    out.append(f"  current rate {rate:.2f}%/h → projection at reset ~{min(proj, 999):.0f}%{note}")
    if proj < 97:
        gap = tgt - rate
        extra = f" (~+{gap:.2f}%/h)" if gap > 0 else ""
        out.append(f"  ↑ upside: ~{100 - proj:.0f}% left on table — can intensify{extra} "
                   "or use stronger model")
    elif proj > 103 and eta is not None:
        out.append(f"  ⚠ won't make it: hits 100% in ~{eta:.0f}h ({rem_h - eta:.0f}h before reset) — "
                   f"slow to ~{tgt:.2f}%/h or switch to cheaper model")
    else:
        out.append("  ✓ on track to hit close to 100% at reset")
    return out, summ


def _advice(rows, con, no_ai: bool = False):
    """Pacing advice for 'now --advice': per-window target %/h + projection + upside/shortfall,
    the real last-5h model mix (grounds the model-swap tip) and — unless no_ai — 3 one-line
    tips from Claude Sonnet. Skips the mix if the DB is busy."""
    now_utc = datetime.now(UTC)
    tz = _resolve_tz()
    summaries = []
    for key, want in (("weekly_all", "Weekly (All models)"), ("session", "5h window")):
        row = next((r for r in rows if r[0] == key), None)
        if not row:
            continue
        _k, _lbl, pct, reset, _a = row
        block, summ = _window_tips(want, pct, reset, _rate(con, key), now_utc, con, tz, key)
        print("\n".join(block) + "\n")
        summaries.append(summ)

    # scoped models (e.g., Fable/Opus) go only in summary so AI can suggest swap
    for key, lbl, pct, reset, _a in rows:
        if key not in ("weekly_all", "session"):
            summaries.append(f"- {lbl}: {pct:.0f}% used, resets in {fmt_eta(reset)}")

    # real model mix in last 5h (from logs) — grounds model swap advice; skipped if DB busy
    if con is not None:
        win = _session_window_start(rows, now_utc)
        scan_logs(con, since=win, quiet=True)
        bs = _burn_summary(_burn_rows(con, win))
        if bs:
            tok, cost, mix = bs
            line = f"Model mix (this 5h window): {tok / 1e6:.2f}M tok · US$ {cost:.2f} · {mix}"
            print(line + "\n")
            summaries.append("- " + line)

    if no_ai:
        return
    if con is not None:
        con.close()  # claude -p can take ~2 min: don't hold DuckDB's single-writer lock meanwhile
    tip = _ai_tip("\n".join(summaries))
    if tip:
        print("Tips (Claude Sonnet):\n" + tip)
    else:
        print("(AI tip unavailable — 'claude' not found in PATH. Use --no-ai to silence.)")


def _eta_short(iso: str | None) -> str:
    """Compact fmt_eta for statusline: '3h 31m' -> '3h31m'."""
    e = fmt_eta(iso)
    return e.replace(" ", "") if e not in ("-", "expired") else e


CACHE = os.path.expanduser("~/.cmon/status.json")  # fixed: statusline runs from any cwd
CACHE_VERSION = 2


def _cache_payload() -> dict:
    """Read cache v2, upgrading v1 in memory as Claude; malformed content is rejected."""
    if not os.path.exists(CACHE):
        return {"version": CACHE_VERSION, "providers": {}}
    with open(CACHE, encoding="utf-8") as f:
        try:
            data = json.load(f)
        except RecursionError:  # nested past the parser's limit: as unreadable as broken JSON
            raise ValueError("cache nested too deeply") from None
    if not isinstance(data, dict):  # every reader calls .get on it
        raise ValueError("cache is not a JSON object")
    if data.get("version") == CACHE_VERSION and isinstance(data.get("providers"), dict):
        return data
    if "ts" in data and isinstance(data.get("rows"), list):
        windows = {}
        for row in data["rows"]:
            if not isinstance(row, list) or len(row) < 5 or not isinstance(row[0], str):
                raise ValueError("invalid cache v1 row")
            windows[row[0]] = {"observed_at": data["ts"], "row": row}
        return {"version": CACHE_VERSION, "providers": {
            "claude": {"updated_at": data["ts"], "windows": windows},
        }}
    raise ValueError("unsupported cache format")


def _write_cache(rows, ts, provider: str = "claude", partial: bool = False) -> None:
    """Atomically store one provider's windows in the lightweight status cache, leaving other
    providers alone. Rows replace the provider's windows, or a limit the API retired (a model
    scoped weekly window) would show its last percent forever; partial=True merges instead."""
    temp_path = None
    try:
        provider = _provider_name(provider)
        ts = _aware_utc(ts, "ts")
        try:
            payload = _cache_payload()
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            payload = {"version": CACHE_VERSION, "providers": {}}
        providers = payload.setdefault("providers", {})
        current = providers.get(provider)
        windows = dict(current.get("windows", {})) if partial and isinstance(current, dict) else {}
        for raw in rows:
            row = list(raw)
            if len(row) < 5 or not isinstance(row[0], str):
                raise ValueError("invalid cache row")
            windows[row[0]] = {"observed_at": ts.isoformat(), "row": row}
        providers[provider] = {"updated_at": ts.isoformat(), "windows": windows}
        payload["version"] = CACHE_VERSION
        directory = os.path.dirname(CACHE)
        os.makedirs(directory, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, prefix=".status.",
                                         suffix=".tmp", delete=False) as f:
            temp_path = f.name
            try:
                os.fchmod(f.fileno(), 0o600)
            except OSError:
                pass
            json.dump(payload, f, separators=(",", ":"), sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, CACHE)
        temp_path = None
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        pass
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _read_cache(provider: str = "claude"):
    """(rows, age_s) for one provider from cache v1/v2, or None if absent/unreadable."""
    try:
        state = _cache_payload()["providers"].get(provider)
        if not isinstance(state, dict) or not isinstance(state.get("windows"), dict):
            return None
        ts = datetime.fromisoformat(state["updated_at"])
        rows = []
        for window in state["windows"].values():
            if not isinstance(window, dict) or not isinstance(window.get("row"), list):
                return None
            rows.append(tuple(window["row"]))
        return rows, (datetime.now(UTC) - ts).total_seconds()
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def _rows_from_db():
    """(rows, age_s) from latest snapshot in database, or None if none or the DB is busy
    (another cmon holds the write lock) — status must degrade, never traceback."""
    con = _read_db()
    if con is None:
        return None
    try:
        res = con.execute("SELECT key,label,percent,resets_at,is_active,observed_at FROM snapshots "
                          "WHERE provider='claude' AND observed_at=(SELECT max(observed_at) FROM snapshots "
                          "WHERE provider='claude')").fetchall()
    except Exception:
        return None
    finally:
        con.close()
    if not res:
        return None
    rows = [(key, label, float(percent),
             resets_at.isoformat() if resets_at is not None else None,
             bool(is_active))
            for key, label, percent, resets_at, is_active, _ts in res]
    return rows, (datetime.now(UTC) - res[0][5]).total_seconds()


def _reset_expired(rows) -> bool:
    """True if the session window's cached reset already passed — a dead cycle whose % is
    stale and misleading (shows a used-up window that has since rolled over)."""
    sess = next((r for r in rows if r[0] == "session"), None)
    if not sess or not sess[3]:
        return False
    try:
        return datetime.fromisoformat(sess[3]) <= datetime.now(UTC)
    except (ValueError, TypeError):
        return False


STATUS_FAIL = os.path.expanduser("~/.cmon/status.fail")  # mtime = last failed status fetch
STATUS_RETRY_S = 120   # after a failed fetch, plain 'status' serves the cache this long
STATUS_TIMEOUT_S = 5   # status runs every minute from a menu bar/statusline: fail fast
KEEPALIVE_STAMP = os.path.expanduser("~/.cmon/keepalive.stamp")  # mtime = last ping attempt
KEEPALIVE_LOG = os.path.expanduser("~/.cmon/keepalive.log")
# Long on purpose: if the ping can't open the window (its account differs from the one cmon reads,
# say), a shorter wait would repeat a pointless request all day. Also covers the API lagging.
KEEPALIVE_RETRY_S = 1800
KEEPALIVE_TIMEOUT_S = 120
# With either of these set, claude bills the API key and the plan's 5h window never opens.
KEEPALIVE_DROP_ENV = {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}


def _window_parked(rows) -> bool:
    """True if the 5h window isn't running: after it rolls over, the API reports 0% and no
    resets_at until the next request starts a new one."""
    sess = next((r for r in rows if r[0] == "session"), None)
    return sess is not None and (not sess[3] or _reset_expired(rows))


def _keepalive_check(rows) -> None:
    """Start a detached 'cmon keepalive' if it's enabled and the window is parked. Detached
    because the ping takes seconds and status (menu bar) and collect (DB lock) must not wait."""
    if _read_config().get("keepalive") != "on" or not _window_parked(rows):
        return
    age = _stamp_age(KEEPALIVE_STAMP)
    if age is None or age >= KEEPALIVE_RETRY_S:
        _spawn_ping(KEEPALIVE_STAMP)


def _stamp_age(path: str) -> float | None:
    """Seconds since the stamp file was touched; None if it's missing or dated in the future."""
    try:
        age = datetime.now(UTC).timestamp() - os.path.getmtime(path)
    except OSError:
        return None
    return age if age >= 0 else None


def _spawn_ping(*stamps: str):
    """Touch STAMPS and start a detached 'cmon keepalive', logging to KEEPALIVE_LOG. Returns the
    process, or None if it couldn't start."""
    try:
        for stamp in stamps:
            _private_dir(os.path.dirname(stamp))
            with open(stamp, "w"):
                pass
        log = os.open(KEEPALIVE_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            return subprocess.Popen([sys.executable, os.path.abspath(__file__), "keepalive"],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        finally:
            os.close(log)
    except OSError as e:
        print(f"cmon: keepalive not started: {e}", file=sys.stderr)
        return None


def _keepalive_check_cached() -> None:
    """For a failed fetch, which can't say whether the window is parked: go by the cached reset."""
    if got := _read_cache():
        _keepalive_check(got[0])


def _claude_bin() -> str | None:
    """launchd and cron run with a minimal PATH, so also try the usual install locations."""
    import shutil
    if found := shutil.which("claude"):
        return found
    for path in ("~/.local/bin/claude", "~/.claude/local/claude", "/opt/homebrew/bin/claude",
                 "/usr/local/bin/claude"):
        if os.access(full := os.path.expanduser(path), os.X_OK):
            return full
    return None


def keepalive(_args):
    """One small Haiku request through the claude CLI, which opens a new 5h window. Goes through
    the CLI because the subscription's OAuth token is for Claude Code, not for direct API calls.
    The settings below keep the request small: no tools, CLAUDE.md, hooks or MCP servers."""
    import random
    claude = _claude_bin()
    if not claude:
        sys.exit("cmon: keepalive needs the claude command (Claude Code), and it wasn't found.")
    x = random.uniform(0, 6.283185)
    env = {k: v for k, v in os.environ.items() if k not in KEEPALIVE_DROP_ENV}
    env |= {"CLAUDE_CODE_SAFE_MODE": "1", "CLAUDE_CODE_DISABLE_THINKING": "1", "CLAUDE_CODE_EFFORT_LEVEL": "low"}
    _private_dir(CMON_HOME)
    try:
        r = subprocess.run(
            [claude, "-p", f"cos({x:.6f}) in radians, to 2 decimals. Answer with the number only.",
             "--model", "haiku", "--tools", "", "--system-prompt", "Answer in one line.",
             "--no-session-persistence"],
            cwd=CMON_HOME, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=KEEPALIVE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        sys.exit(f"cmon: keepalive: claude didn't answer in {KEEPALIVE_TIMEOUT_S}s.")
    stamp = f"{datetime.now(UTC):%Y-%m-%d %H:%M}"
    if r.returncode != 0:
        sys.exit(f"{stamp} keepalive failed (exit {r.returncode}): {_safe(r.stderr or r.stdout)}")
    print(f"{stamp} keepalive: cos({x:.6f}) = {_safe(r.stdout.strip(), 40)}")


def _status_fetch():
    """Rows from the API for 'status', or None. Short timeout, one attempt, and after a
    failure no retry for STATUS_RETRY_S — offline, every statusline/menu bar render used to
    block up to 30 s on the same dead request."""
    try:
        if 0 <= datetime.now(UTC).timestamp() - os.path.getmtime(STATUS_FAIL) < STATUS_RETRY_S:
            return None
    except OSError:
        pass
    try:
        rows = limits(fetch(retries=1, timeout=STATUS_TIMEOUT_S, renew_wait=0))
    except FetchError:
        _keepalive_check_cached()
        try:
            _private_dir(os.path.dirname(STATUS_FAIL))
            with open(STATUS_FAIL, "w"):
                pass
        except OSError:
            pass
        return None
    try:
        os.unlink(STATUS_FAIL)
    except OSError:
        pass
    _write_cache(rows, datetime.now(UTC))
    _keepalive_check(rows)
    return rows


def _status_rows(live: bool):
    """(rows, age_s) for 'status': local cache by default (fast, no network) fed by
    'collect'; live forces API. A cache whose session window already reset is
    auto-refreshed from the API (and re-cached) so callers never see a dead 'reset
    expired' cycle; on network failure it falls back to the stale rows. None = offline
    with nothing cached. age_s is 0 for rows just fetched."""
    if live:
        try:
            rows = limits(fetch(retries=2, timeout=10, renew_wait=RENEW_WAIT_LIVE_S))  # bounded: under 30 s
        except FetchError:
            _keepalive_check_cached()
            return None
        _write_cache(rows, datetime.now(UTC))  # warm the cache so plain 'status' stays fresh
        _keepalive_check(rows)
        return rows, 0.0
    got = _read_cache() or _rows_from_db()
    if got and not _reset_expired(got[0]):
        return got
    rows = _status_fetch()  # no/expired cache: refresh and re-cache
    if rows is None:
        return got  # offline: keep stale rows (or None); staleness shown via age
    return rows, 0.0


def _status_json(got) -> dict:
    """Stable machine contract for 'status --json' (menu bar, scripts). Versioned and
    grouped under 'providers' so more providers can be added without breaking readers."""
    if got is None:
        return {"version": 1, "offline": True, "observed_at": None, "age_s": None, "providers": {}}
    rows, age = got
    observed = datetime.now(UTC) - timedelta(seconds=age)
    windows = []
    for key, label, percent, resets_at, active in rows:
        w = {"key": key, "label": label, "percent": percent, "resets_at": resets_at, "active": bool(active)}
        if resets_at and (split := _client_share_for(key, resets_at)):
            w["by_client"] = split  # optional, from the last 'collect'
        proj = _projection_for(key, resets_at) if resets_at else None
        # The reading shown contradicts a cached projection that predates it reaching 100%, or that
        # it already passed: usage can't fall inside a cycle, so that pace is out of date.
        if proj and not (_is_number(percent) and (percent >= 100 or proj["projected_percent"] < percent)):
            w.update(proj)  # optional: projected_percent, exhausts_at, projection_at
        windows.append(w)
    return {"version": 1, "offline": False, "observed_at": observed.isoformat(),
            "age_s": round(age), "providers": {"claude": {"windows": windows}}}


CLIENT_NAMES = {"cli": "Terminal", "claude-vscode": "VS Code", "claude-desktop": "Desktop app",
                "sdk-cli": "SDK"}
SHARE_WINDOWS = {"session": 300, "weekly_all": 10080}


def _clients_cache() -> str:
    return os.path.join(CMON_HOME, "clients.json")


def _refresh_client_share(con, rows, now_utc) -> None:
    """Cache each window's split by client over its current cycle, for 'status --json' and
    cmon Bar: status must stay a file read, and the split needs the database. Best-effort."""
    try:
        cycles = {}
        for key, _lbl, _pct, reset, _a in rows:
            if key in SHARE_WINDOWS and reset:
                cycles[key] = (reset, datetime.fromisoformat(reset) - timedelta(minutes=SHARE_WINDOWS[key]))
        if not cycles:
            return
        scan_logs(con, since=min(start for _r, start in cycles.values()), quiet=True)
        windows = {}
        for key, (reset, start) in cycles.items():
            got = _plan_share(con, key, since=start)
            if not got or got["total"] <= 0:
                continue
            total = got["total"]
            clients = [{"key": g, "label": CLIENT_NAMES.get(g, g), "share": round(v / total, 4)}
                       for g, v in sorted(got["groups"].items(), key=lambda kv: -kv[1]) if v / total >= 0.005]
            windows[key] = {"resets_at": reset, "clients": clients, "other": round(got["other"] / total, 4)}
        _atomic_write_json(_clients_cache(), {"version": 1, "computed_at": now_utc.isoformat(), "windows": windows})
    except Exception as e:
        print(f"cmon: client split skipped: {e}", file=sys.stderr)


def _client_share_for(key, resets_at):
    """Cached split of `key` if it was computed for the same cycle, else None."""
    try:
        with open(_clients_cache(), encoding="utf-8") as f:
            data = json.load(f)
        w = data["windows"][key]
        if abs((datetime.fromisoformat(w["resets_at"]) - datetime.fromisoformat(resets_at)).total_seconds()) \
                > CYCLE_JITTER_S:
            return None  # a new cycle began since: the old split would be wrong
        return {"computed_at": data["computed_at"], "clients": w["clients"], "other": w["other"]}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


PROJ_CAP = 999.0  # what every other surface prints at most; early in a window the pace can say 2000%


def _projection_cache() -> str:
    return os.path.join(CMON_HOME, "projection.json")


def _projections(con, rows, now_utc, tz) -> dict:
    """Projection at reset and the moment of reaching 100%, per window, from the same rate and
    model as 'now --advice' and watch. Left out where there is nothing to project: no reset ahead,
    no measurable rate yet, or a window already at 100%."""
    out = {}
    for key, _lbl, pct, reset, _a in rows:
        if not reset or pct >= 100:
            continue
        rem_h = (datetime.fromisoformat(reset) - now_utc).total_seconds() / 3600
        rate = _rate(con, key) if rem_h > 0 else None
        if not rate:
            continue
        proj, eta, _src = _project(con, pct, rate, rem_h, now_utc, tz, key)
        if not math.isfinite(proj):
            continue  # NaN would make the whole status --json invalid for strict decoders
        out[key] = {"resets_at": reset, "projected_percent": round(min(proj, PROJ_CAP), 1),
                    "exhausts_at": None if eta is None else (now_utc + timedelta(hours=eta)).isoformat()}
    return out


def _refresh_projection(con, rows, now_utc, tz=None, quiet=False) -> None:
    """Cache each window's projection for 'status --json' and cmon Bar, the way
    _refresh_client_share caches the split: status must stay a file read, and the rate needs
    the database. Best-effort; quiet for callers that own the screen (watch) or print their own
    projection (now)."""
    try:
        windows = _projections(con, rows, now_utc, tz or _resolve_tz())
        _atomic_write_json(_projection_cache(),
                           {"version": 1, "computed_at": now_utc.isoformat(), "windows": windows})
    except Exception as e:
        if not quiet:
            print(f"cmon: projection skipped: {e}", file=sys.stderr)


def _projection_for(key, resets_at):
    """Cached projection of `key` as status --json fields, if it was computed for the same
    cycle. Types are checked here: one bad value would fail the menu bar's whole decode."""
    try:
        with open(_projection_cache(), encoding="utf-8") as f:
            data = json.load(f)
        w = data["windows"][key]
        if abs((datetime.fromisoformat(w["resets_at"]) - datetime.fromisoformat(resets_at)).total_seconds()) \
                > CYCLE_JITTER_S:
            return None  # a new cycle began since: the old pace says nothing about it
        proj, eta, at = w["projected_percent"], w["exhausts_at"], data["computed_at"]
        if isinstance(proj, bool) or not isinstance(proj, int | float) or not math.isfinite(proj):
            return None
        datetime.fromisoformat(at)
        if eta is not None:
            datetime.fromisoformat(eta)
        return {"projected_percent": float(proj), "exhausts_at": eta, "projection_at": at}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def status(args):
    """Single line for statusline/tmux/prompt (or --json for the menu bar/scripts). Reads
    the local cache by default (~sub-20ms, no network); --live forces API."""
    got = _status_rows(args.live)
    if args.json:
        print(json.dumps(_status_json(got)))
        return
    if got is None:
        print("cmon offline")
        return
    rows, age = got
    parts = []
    for key, short in (("session", "5h"), ("weekly_all", "wk")):
        r = next((x for x in rows if x[0] == key), None)
        if r:
            parts.append(f"{short} {r[2]:.0f}%")
    sess = next((x for x in rows if x[0] == "session"), None)
    if sess and sess[3]:
        parts.append(f"reset {_eta_short(sess[3])}")
    if age > 1800:  # stale data: signal without noise
        parts.append(f"{age / 60:.0f}m ago")
    print(" · ".join(parts))


GUARD_STALE_MIN = 60  # default --stale-min: three missed 20-min collections
GUARD_EXIT = {"under": 0, "over": 1}  # anything else (no_data, missing, stale, malformed) exits 3


def _guard_number(hi: float | None = None):
    """argparse type for guard's --max (0 < N <= 100) and --stale-min (N > 0). NaN fails both."""
    def parse(value: str) -> float:
        try:
            n = float(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{value!r} is not a number") from None
        if not n > 0 or (hi is not None and n > hi):
            raise argparse.ArgumentTypeError(
                f"{value!r} must be above 0" + (f" and at most {hi:g}" if hi is not None else ""))
        return n
    return parse


def _guard_row(rows, name: str):
    """The cached row for NAME: a key, an alias (5h, weekly) or a scoped model (fable for
    weekly_scoped:Fable), case-insensitive, matched the way 'burn --plan' matches it."""
    want = PLAN_ALIASES.get(name.lower(), name).lower()
    return next((r for r in rows if want in (r[0].lower(), r[0].lower().rsplit(":", 1)[-1])), None)


def guard(args):
    """Exit code against a percent ceiling, for scripts and Claude Code hooks: 0 under --max, 1 at
    or above it, 3 when there's nothing fresh to judge by. Unknown gets its own code or an empty
    cache would pass for a free window, and it isn't 2, which argparse uses for a usage error.
    Reads only the status cache, never the API or DuckDB: unlike 'status' it doesn't refresh a
    cycle that already reset, so a hook never waits on the network or on a collect's write lock."""
    out = {"window": PLAN_ALIASES.get(args.window.lower(), args.window), "percent": None,
           "max": args.max, "resets_at": None, "age_s": None, "result": "no_data"}
    try:
        msg = _guard_verdict(args, out)
    except Exception as e:  # Python's own exit code here would be 1, which says "at or above --max"
        out |= {"percent": None, "resets_at": None, "result": "no_data"}
        msg = f"couldn't read the cache ({_safe(e)})"
    if args.json:
        print(json.dumps(out))
    if not args.quiet:
        print(f"cmon guard: {msg}.", file=sys.stderr)
    sys.exit(GUARD_EXIT.get(out["result"], 3))


def _guard_verdict(args, out: dict) -> str:
    """Fill OUT with guard's verdict from the status cache and return the one-line explanation."""
    if _ENV_ERRORS:  # main() lets guard run anyway, so a bad variable reads as unknown, not as over
        return "; ".join(_ENV_ERRORS)
    got = _read_cache()
    rows = [r for r in got[0] if len(r) >= 5 and isinstance(r[0], str)] if got else []
    if not rows:
        msg = "no cached usage; run 'cmon collect', or 'cmon install' to collect in the background"
    else:
        age = got[1]
        out["age_s"] = round(age)
        row = _guard_row(rows, args.window)
        pct = row[2] if row else None
        if row:
            out["window"] = row[0]
        label = (LEAD_LABEL_BY_KEY.get(row[0]) or _safe(row[1] or row[0])) if row else None
        if age > args.stale_min * 60:
            out["result"] = "stale"
            msg = (f"cached usage is {age / 60:.0f} min old, over --stale-min {args.stale_min:g}; "
                   "is 'cmon collect' running? ('cmon install' schedules it)")
        elif row is None:
            out["result"] = "missing"
            known = ", ".join(_safe(r[0], 60) for r in rows)
            msg = f"no window {args.window!r} in the cache (known: {known})"
        elif not _finite(pct):  # NaN compared as "under", Infinity as "over", and neither is JSON
            msg = f"the cached {label} has no usable percent"
        else:
            reset = row[3] if isinstance(row[3], str) and row[3] else None
            try:
                ended = reset is not None and datetime.fromisoformat(reset) <= datetime.now(UTC)
            except (ValueError, TypeError):  # unreadable or without an offset: judge the percent alone
                reset, ended = None, False
            if ended:  # the cycle rolled over since the last read: nothing used in the new one yet
                pct, reset = 0.0, None
            out |= {"percent": float(pct), "resets_at": reset,
                    "result": "over" if pct >= args.max else "under"}
            verdict = "at or above" if out["result"] == "over" else "under"
            if ended:
                msg = f"{label} already reset; counting it as 0%, {verdict} --max {args.max:g}"
            else:
                msg = f"{label} at {pct:g}%, {verdict} --max {args.max:g}"
                if reset:
                    msg += f"; resets in {fmt_eta(reset)}"
    return msg


SESSIONS_KEEP = 300  # sessions in sessions.json: the most recently active of the weekly cycle
STATUSLINE_STALE_S = 1800  # cache older than this: 'status' adds "Nm ago"; statusline prefers stdin
STATUSLINE_STDIN_MAX = 1 << 20  # Claude Code's payload is a few KB; never buffer an unbounded pipe


def _sessions_cache() -> str:
    return os.path.join(CMON_HOME, "sessions.json")


def _refresh_session_cost(con, rows, now_utc) -> None:
    """Cache, per session_id, the cost of each recently active session and its points of each
    window's current cycle, for 'statusline'. Claude Code runs that command on every redraw, so
    it can't scan transcripts or wait on DuckDB's lock: like the client split, the numbers are
    computed here and read from a file there. Cost covers the whole session (it may have begun
    in an earlier cycle); points cover only the current cycle. Best-effort."""
    try:
        cycles = {}
        for key, _lbl, _pct, reset, _a in rows:
            if key in SHARE_WINDOWS and reset:
                cycles[key] = (reset, datetime.fromisoformat(reset) - timedelta(minutes=SHARE_WINDOWS[key]))
        if not cycles:
            return
        since = min(start for _r, start in cycles.values())
        scan_logs(con, since=since, quiet=True)
        sessions = {}
        for sid, model, i, o, r, c, last in con.execute(
                "SELECT session_id, model, sum(input_tokens), sum(output_tokens), sum(cache_read_tokens), "
                "sum(cache_write_tokens), max(observed_at) FROM token_terminal WHERE session_id IN "
                "(SELECT session_id FROM token_terminal WHERE observed_at >= ?) GROUP BY ALL",
                [since]).fetchall():
            if sid == "?":  # transcript lines without a sessionId: no statusline can ask for them
                continue
            s = sessions.setdefault(sid, {"cost": 0.0, "last": last, "pp": {}})
            s["cost"] += _cost(model, i, o, r, c)
            s["last"] = max(s["last"], last)
        for key, (_reset, start) in cycles.items():
            got = _plan_share(con, key, since=start, col="session_id")
            for sid, v in (got["groups"] if got else {}).items():
                if sid in sessions and v > 0:
                    sessions[sid]["pp"][key] = round(v, 2)
        recent = sorted(sessions.items(), key=lambda kv: kv[1]["last"], reverse=True)[:SESSIONS_KEEP]
        _atomic_write_json(_sessions_cache(), {
            "version": 1, "computed_at": now_utc.isoformat(),
            "windows": {key: {"resets_at": reset} for key, (reset, _s) in cycles.items()},
            "sessions": {sid: {"cost_usd": round(s["cost"], 4), "pp": s["pp"], "last_at": s["last"].isoformat()}
                         for sid, s in recent}})
    except Exception as e:
        print(f"cmon: session cost skipped: {e}", file=sys.stderr)


def _finite(value) -> bool:
    """A number a float can hold: not a bool, NaN, an infinity or an int past float range."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float, such as a 400-digit JSON literal
        return False


def _statusline_input() -> dict:
    """Claude Code's statusLine JSON from stdin, or {} when there's none (a terminal, an empty or
    closed pipe) or it isn't a JSON object: then only the plan part prints.
    Format checked on 2026-11-11 against https://code.claude.com/docs/en/statusline: an object
    with `session_id`, `cost.total_cost_usd` (Claude Code's own list-price estimate, reset by
    /clear along with the session id) and, for Pro/Max subscribers after the session's first API
    response only, `rate_limits.five_hour` / `rate_limits.seven_day`, each optional, with
    `used_percentage` (0-100) and `resets_at` (Unix epoch seconds). Every field is treated as
    optional and type-checked where it's read."""
    try:
        stdin = sys.stdin
        if stdin is None or stdin.isatty():
            return {}  # run by hand: don't wait for input that won't come
        raw = stdin.buffer.read(STATUSLINE_STDIN_MAX) if hasattr(stdin, "buffer") else stdin.read(STATUSLINE_STDIN_MAX)
        data = json.loads(raw) if raw.strip() else {}
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):  # deep nesting overflows the parser
        return {}
    return data if isinstance(data, dict) else {}


def _stdin_windows(data: dict, now_utc) -> dict:
    """Rows by key from the stdin's rate_limits (five_hour -> session, seven_day -> weekly_all),
    the same tuples the status cache holds. A window without a usable percent, or whose reset
    already passed, is left out."""
    limits_in = data.get("rate_limits")
    if not isinstance(limits_in, dict):
        return {}
    out = {}
    for name, key in (("five_hour", "session"), ("seven_day", "weekly_all")):
        w = limits_in.get(name)
        if not isinstance(w, dict) or not _finite(pct := w.get("used_percentage")):
            continue
        reset = None
        if _finite(at := w.get("resets_at")):
            try:
                when = datetime.fromtimestamp(at, UTC)
            except (OverflowError, OSError, ValueError):
                continue
            if when <= now_utc:
                continue
            reset = when.isoformat()
        out[key] = (key, LABELS.get(key, key), float(pct), reset, True)
    return out


def _reset_time(value):
    """A row's resets_at as an aware datetime, or None when absent or unparseable."""
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) and value else None
    except ValueError:
        return None
    return when if when is not None and when.tzinfo is not None else None


def _session_usage(sid: str, windows: dict) -> tuple[float | None, dict]:
    """(cost_usd, {window key: pp}) of session `sid` from the last collect's sessions.json, or
    (None, {}). Points are kept only for a window whose shown cycle is the one they were
    computed for: after a reset the old cycle's points would be read as this one's."""
    try:
        with open(_sessions_cache(), encoding="utf-8") as f:
            data = json.load(f)
        s = data["sessions"][sid]
        cost = s.get("cost_usd")
        pp = {}
        for key, value in s.get("pp", {}).items():
            shown = _reset_time(windows[key][3]) if key in windows else None
            computed = _reset_time(data["windows"].get(key, {}).get("resets_at"))
            if shown and computed and _finite(value) and value >= 0 \
                    and abs((shown - computed).total_seconds()) <= CYCLE_JITTER_S:
                pp[key] = float(value)
        return (float(cost) if _finite(cost) and cost >= 0 else None), pp
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None, {}


def _statusline_text(data: dict, now_utc) -> str:
    got = _read_cache()
    age = got[1] if got else None
    fresh = age is not None and age <= STATUSLINE_STALE_S
    cached = {r[0]: r for r in got[0] if len(r) >= 5 and isinstance(r[0], str) and _finite(r[2])} if got else {}
    live = _stdin_windows(data, now_utc)
    windows, from_cache = {}, False
    for key in ("session", "weekly_all"):
        row = cached.get(key)
        reset = _reset_time(row[3]) if row else None
        ended = reset is not None and reset <= now_utc
        # A row with no reset time is parked (the window rolled over, see _window_parked): a
        # stdin window with a reset ahead is running now, so it's the newer of the two.
        parked = row is not None and reset is None and key in live and live[key][3] is not None
        if key in live and (row is None or ended or parked or not fresh):
            windows[key] = live[key]  # fresher than a missing, stale or rolled-over cache row
        elif row is not None:
            # A cycle that already reset counts as 0%, as in 'guard': nothing used in the new one yet.
            windows[key] = (key, row[1], 0.0, None, row[4]) if ended else row
            from_cache = True
    parts = []
    for key, short in (("session", "5h"), ("weekly_all", "wk")):
        if row := windows.get(key):
            text = f"{short} {row[2]:.0f}%"
            if key == "session" and (reset := _reset_time(row[3])) and reset > now_utc:
                text += " " + _fmt_until(reset - now_utc).replace(" ", "")
            parts.append(text)
    if from_cache and not fresh:
        parts.append(f"{age / 60:.0f}m ago")
    sid = data.get("session_id")
    cost, pp = _session_usage(sid, windows) if isinstance(sid, str) and sid else (None, {})
    cost_in = data.get("cost")
    if isinstance(cost_in, dict) and _finite(live_cost := cost_in.get("total_cost_usd")) and live_cost >= 0:
        cost = float(live_cost)  # Claude Code's own running total: no collect lag
    points = ", ".join(f"{short} {round(pp[key], 1):g}pp" for key, short in (("session", "5h"), ("weekly_all", "wk"))
                       if key in pp)
    if cost is not None:
        parts.append(f"session ${cost:.2f}" + (f" ({points})" if points else ""))
    elif points:
        parts.append(f"session {points}")
    return " · ".join(parts) or "cmon offline"


def statusline(_args):
    """One line for Claude Code's statusLine command: the plan from the status cache and what this
    session cost and took of each window. Never calls the API or opens DuckDB, and always exits 0:
    Claude Code blanks the status row when the command fails, and cancels it when a new redraw
    comes first. The session's points come from the last collect, so they lag by up to one
    collection interval; the cost is Claude Code's live figure when stdin carries it."""
    data = _statusline_input()
    try:
        line = _statusline_text(data, datetime.now(UTC))
    except Exception as e:  # a bug here must not blank the row with a traceback
        print(f"cmon: statusline: {e}", file=sys.stderr)
        line = "cmon error"
    print(line)


def wait(args):
    """Block until window resets (default) or hits --at N%, then notify.
    Ctrl-C cancels. Poll every --interval s; in reset mode sleep until resets_at."""
    import time
    key = args.window
    warned = [None]

    def get():
        """The window's row, riding out transient failures: a wait can span hours, and one
        network blip (or Claude Code's token expiring until it next runs) used to end it."""
        delay = args.interval
        while True:
            try:
                rows, _ts = _snapshot()  # con-less: short-lived persist, no long-held lock
            except FetchError as e:
                if not e.transient:
                    raise
                if warned[0] != str(e):
                    print(f"cmon: {e} — retrying in {delay:.0f}s (Ctrl-C quits)", file=sys.stderr)
                    warned[0] = str(e)
                time.sleep(delay)
                delay = min(delay * 2, 300)
                continue
            if warned[0]:
                print("cmon: connection restored", file=sys.stderr)
                warned[0] = None
            return next((r for r in rows if r[0] == key), None)

    try:
        row = get()
        if not row:
            sys.exit(f"Window '{key}' not found on endpoint.")
        _k, lbl, pct0, reset, _a = row

        if args.at is not None:
            print(f"Waiting for {lbl} to hit {args.at}% (current {pct0:.0f}%)… Ctrl-C quits.")
            while True:
                r = get()
                if r and r[2] >= args.at:
                    msg = f"{lbl} hit {r[2]:.0f}% (threshold {args.at}%)."
                    print(msg)
                    _notify("cmon — threshold reached", msg)
                    return
                time.sleep(args.interval)

        if not reset:
            sys.exit(f"{lbl} has no scheduled reset — nothing to wait for.")
        target = datetime.fromisoformat(reset)
        print(f"Waiting for {lbl} to reset (~{fmt_eta(reset)}, {pct0:.0f}% used now)… Ctrl-C quits.")
        while True:
            now_utc = datetime.now(UTC)
            if now_utc >= target:
                r = get()
                if r is None or r[2] < pct0 or r[3] != reset:
                    msg = f"{lbl} reset — you can resume."
                    print(msg)
                    _notify("cmon — window released", msg)
                    return
                time.sleep(min(args.interval, 30))  # reset not yet reflected; re-check
            else:
                time.sleep(min((target - now_utc).total_seconds(), args.interval))
    except KeyboardInterrupt:
        print("\ncanceled.")


def _cycles(con, key: str, by_reset: bool = False) -> list:
    """Segment snapshots for a window into cycles, cutting at each reset
    (percent drop). Returns a list of Cycle(ts, percent) named tuples.
    by_reset also cuts where resets_at moves by more than CYCLE_JITTER_S, so a reset the
    readings never saw drop (machine off across it, new cycle already higher) still splits."""
    if con is None:
        return []
    rows = con.execute("SELECT observed_at,percent,resets_at FROM snapshots "
                       "WHERE provider='claude' AND key=? ORDER BY observed_at", [key]).fetchall()
    if not rows:
        return []

    def moved(a, b):
        return by_reset and a is not None and b is not None and abs((b - a).total_seconds()) > CYCLE_JITTER_S
    cuts = [i for i in range(1, len(rows))  # reset boundaries
            if rows[i][1] - rows[i - 1][1] < 0 or moved(rows[i - 1][2], rows[i][2])]
    bounds = [0, *cuts, len(rows)]
    segs = []
    for a, b in zip(bounds, bounds[1:], strict=False):
        if a < b:
            chunk = rows[a:b]
            segs.append(Cycle([r[0] for r in chunk], [float(r[1]) for r in chunk]))
    return segs


SCOREBOARD_CYCLES = 8  # weekly cycles shown by 'trends --scoreboard'


def _scoreboard(con, now: datetime) -> list[dict]:
    """The last SCOREBOARD_CYCLES weekly_all cycles, oldest first: start, peak, what was left
    at the reset (100 minus the cycle's last reading), hours the 5h window sat at 100% inside
    the cycle and how many 5h cycles reached 100%.

    A weekly cycle runs from its first reading to the next cycle's first reading. Blocked time
    is the sum of the gaps between consecutive readings of one 5h cycle that start at 100%, so
    it only sees what the collection interval sees: the stretch before the first 100% reading
    and after the last one is not counted, and a 5h cycle with one 100% reading counts as a hit
    with no hours. A gap longer than the 5h window hides a reset and is left out. The last
    cycle is in progress unless its latest reading says it already reset. Cycles of both windows
    also split where resets_at moves: a light week can start at or above the last week's final
    reading, and two 5h cycles both read at 100% across an unseen reset have no drop to cut at."""
    weeks = _cycles(con, "weekly_all", by_reset=True)[-SCOREBOARD_CYCLES:]
    if not weeks:
        return []
    window = timedelta(minutes=300)
    hits, blocked = [], []  # first 100% reading of each 5h cycle; (from, to) spans at 100%
    for s in _cycles(con, "session", by_reset=True):  # percent never drops inside a cycle: 100% holds
        first = next((i for i, p in enumerate(s.percent) if p >= 100), None)
        if first is None:
            continue
        hits.append(s.ts[first])
        blocked += [(a, b) for a, b in zip(s.ts[first:], s.ts[first + 1:], strict=False) if b - a <= window]
    last = con.execute("SELECT resets_at FROM snapshots WHERE provider='claude' AND key='weekly_all' "
                       "ORDER BY observed_at DESC LIMIT 1").fetchone()
    still_open = last is None or last[0] is None or last[0] > now
    out = []
    for i, w in enumerate(weeks):
        lo = w.ts[0]
        hi = weeks[i + 1].ts[0] if i + 1 < len(weeks) else None
        secs = 0.0
        for a, b in blocked:
            a, b = max(a, lo), b if hi is None else min(b, hi)
            if b > a:
                secs += (b - a).total_seconds()
        out.append({"start": lo, "peak_pct": round(max(w.percent), 1),
                    "leftover_pct": round(100 - w.percent[-1], 1),
                    "in_progress": hi is None and still_open,
                    "blocked_h": round(secs / 3600, 2),
                    "blocked_5h_cycles": sum(1 for t in hits if t >= lo and (hi is None or t < hi))})
    return out


def _print_scoreboard(rows: list[dict]) -> None:
    tz = _resolve_tz()
    head = ("start", "peak", "left at reset", "5h blocked", "5h cycles at 100%")
    cells = [(f"{r['start'].astimezone(tz):%Y-%m-%d %H:%M %Z}", f"{r['peak_pct']:.0f}%",
              f"{r['leftover_pct']:.0f}%", f"{r['blocked_h']:.1f}h", str(r["blocked_5h_cycles"]),
              "in progress" if r["in_progress"] else "") for r in rows]
    widths = [max(len(h), *(len(c[j]) for c in cells)) for j, h in enumerate(head)]

    def line(vals):
        first = f"{vals[0]:<{widths[0]}}"
        return "  " + "  ".join([first, *(f"{v:>{w}}" for v, w in zip(vals[1:], widths[1:], strict=False))])

    print(f"Weekly (All models) — last {len(rows)} cycle(s):")
    print(line(head))
    for c in cells:
        print((line(c[:5]) + (f"  {c[5]}" if c[5] else "")).rstrip())
    print("Blocked time is measured between snapshots: a block shorter than the collection interval "
          "doesn't show.")


def trends(args):
    """Consumption history: a per-label summary (snapshots/peak/total consumed over --since,
    --json for scripts) followed by the reset-aware per-cycle breakdown — peak per cycle,
    delta vs. previous, and an anomaly alert if the current cycle exceeds the average."""
    con = db(create=False)
    if con is None:
        sys.exit("No history — run 'cmon collect' a few times first.")
    if getattr(args, "scoreboard", False):
        rows = _scoreboard(con, datetime.now(UTC))
        if getattr(args, "json", False):
            print(json.dumps([{**r, "start": r["start"].astimezone(UTC).isoformat(timespec="seconds")}
                              for r in rows], ensure_ascii=False))
            return
        if not rows:
            sys.exit("No weekly cycles yet — run 'cmon collect' a few times first.")
        _print_scoreboard(rows)
        return
    g = _summary(con, _parse_since(getattr(args, "since", None)))
    if getattr(args, "json", False):
        print(json.dumps(g, ensure_ascii=False))
        return
    cols = [("label", "label", "<"), ("snapshots", "snapshots", ">"),
            ("peak_pct", "peak_pct", ">"), ("consumed_pct", "consumed_pct", ">")]
    widths = {k: max(len(h), *(len(str(r[k])) for r in g)) for k, h, _ in cols}
    print("  ".join(f"{h:{a}{widths[k]}}" for k, h, a in cols))
    for r in g:
        print("  ".join(f"{r[k]:{a}{widths[k]}}" for k, _, a in cols))
    tz = _resolve_tz()
    for key, lbl in (("weekly_all", "Weekly (All models)"), ("session", "5h window")):
        segs = _cycles(con, key)
        if not segs:
            continue
        peaks = [max(s.percent) for s in segs]
        print(f"\n{lbl} — {len(segs)} cycle(s):")
        for i in range(max(0, len(segs) - 5), len(segs)):
            ini = segs[i].ts[0].astimezone(tz)
            d = peaks[i] - peaks[i - 1] if i > 0 else None
            delta = f"  ({'+' if d >= 0 else ''}{d:.0f} vs previous)" if d is not None else ""
            print(f"  {ini:%Y-%m-%d %H:%M %Z}  peak {peaks[i]:.0f}%{delta}")
        if len(peaks) >= 3:
            prev = peaks[:-1]
            avg = sum(prev) / len(prev)
            if avg > 0 and peaks[-1] > avg * 1.2:
                print(f"  ⚠ current cycle {peaks[-1]:.0f}% vs avg {avg:.0f}% (+{peaks[-1] / avg * 100 - 100:.0f}%)")


# --- Logs layer: mines ~/.claude/projects/**/*.jsonl for tokens & cost ---
LOGS_ROOT = os.path.expanduser("~/.claude/projects")
# USD per million tokens: (input, output, cache_read, cache_write). Estimate: built-in defaults,
# which ~/.cmon/prices.json overrides and extends (see _price_table).
# cache_read ≈ 0.1× input; cache_write = 2× input (1h TTL, what Claude Code uses).
PRICES = {
    "fable":  (10.0, 50.0, 1.00, 20.0),
    "opus":   (5.0, 25.0, 0.50, 10.0),
    "sonnet": (3.0, 15.0, 0.30, 6.0),
    "haiku":  (1.0, 5.0, 0.10, 2.0),
}
_price_cache: tuple | None = None  # (file signature, table) of the last _price_table load


def _prices_file() -> str:
    return os.path.join(CMON_HOME, "prices.json")


def _validate_prices(raw) -> dict:
    """prices.json content -> {lowercase substring: 4-tuple}, or ValueError naming the problem."""
    if not isinstance(raw, dict):
        raise ValueError("expected an object of model substring -> [input, output, cache_read, cache_write]")
    out = {}
    for k, v in raw.items():
        key = k.strip().lower()
        if not key:
            raise ValueError("empty model substring")
        if key in out:
            raise ValueError(f"{k!r} appears twice (substrings are case-insensitive)")
        if not (isinstance(v, list) and len(v) == 4 and all(
                isinstance(x, int | float) and not isinstance(x, bool) and math.isfinite(x) and x >= 0
                for x in v)):
            raise ValueError(f"{k!r} needs [input, output, cache_read, cache_write]: 4 numbers >= 0, "
                             "US$ per million tokens")
        out[key] = tuple(float(x) for x in v)
    return out


def _price_table() -> list[tuple[str, tuple]]:
    """PRICES merged with ~/.cmon/prices.json, longest substring first (ties alphabetical), so
    'opus-4-1' wins over 'opus' whatever the file's order. A missing file is the defaults; an
    invalid one is ignored as a whole with one stderr warning. Reloaded when the file changes."""
    global _price_cache
    path = _prices_file()
    try:
        st = os.stat(path)
        sig = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (path, None, None)
    if _price_cache is not None and _price_cache[0] == sig:
        return _price_cache[1]
    table = dict(PRICES)
    if sig[1] is not None:
        try:
            with open(path, encoding="utf-8") as f:
                table.update(_validate_prices(json.load(f)))
        except (OSError, ValueError, OverflowError, RecursionError) as e:  # bad JSON/encoding; an int
            # too big for a float; nesting past the parser's limit
            print(f"cmon: ignoring {path} ({e}); using the built-in prices.", file=sys.stderr)
    ordered = sorted(table.items(), key=lambda kv: (-len(kv[0]), kv[0]))
    _price_cache = (sig, ordered)
    return ordered


def _price_match(model: str):
    """Price 4-tuple of `model`, or None when no substring of the table matches it."""
    m = (model or "").lower()
    for k, p in _price_table():
        if k in m:
            return p
    return None


def _price(model: str):
    return _price_match(model) or (0.0, 0.0, 0.0, 0.0)


def _short_model(model: str) -> str:
    m = (model or "").lower()
    for k in ("opus", "sonnet", "haiku", "fable", "mythos"):
        if k in m:
            return k.capitalize()
    return model or "?"


SURFACE = {"cli": "terminal", "claude-vscode": "vscode", "claude-desktop": "app (desktop)",
           "sdk-cli": "sdk (-p/agent)"}


def _surface(entrypoint: str) -> str:
    return SURFACE.get(entrypoint, entrypoint or "?")


def _parse_jsonl(path: str):
    """Extract assistant messages with usage from JSONL transcript.
    Only json.loads lines containing '"usage"' — rest (user/tool) skipped cheaply.
    Claude Code writes one API response as several lines (thinking, text, tool_use), each
    repeating the same usage, and copies lines into resumed/forked transcripts — so the row
    key is the API message (message.id + requestId), not the line uuid; counting lines
    inflated burn ~2-3x. The line uuid rides along last, only for the legacy migration."""
    proj_fallback = os.path.basename(os.path.dirname(path))
    out = []
    try:
        f = open(path, "rb")  # binary + orjson: faster parse
    except OSError:
        return out
    with f:
        for line in f:
            if b'"usage"' not in line:  # pre-filter: avoids parsing most lines
                continue
            if len(line) > MAX_JSONL_LINE:  # DoS guard: don't parse a giant/deeply-nested line
                continue
            try:
                o = _loads(line)
            except Exception:
                continue
            msg = o.get("message")
            uid = o.get("uuid")
            if not isinstance(msg, dict) or not uid:
                continue
            u = msg.get("usage")
            ts = o.get("timestamp")
            if not isinstance(u, dict) or not ts:
                continue
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except Exception:
                continue
            cwd = o.get("cwd")
            proj = os.path.basename(cwd.rstrip("/")) if cwd else proj_fallback
            mid = msg.get("id")
            key = f"{mid}:{o.get('requestId') or ''}" if mid else uid
            out.append((key, dt, _safe(msg.get("model") or "?"), _safe(o.get("entrypoint") or "?"),
                        _safe(proj), _safe(o.get("sessionId") or "?"),
                        int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0),
                        int(u.get("cache_read_input_tokens") or 0),
                        int(u.get("cache_creation_input_tokens") or 0), uid))
    return out


TOKEN_KEY_META = "token_log_key"  # meta marker: token_log rows keyed per API message ("v2")


DESKTOP_SESSIONS = os.path.expanduser("~/Library/Application Support/Claude/claude-code-sessions")


def _terminal_account() -> str | None:
    """accountUuid the terminal's Claude Code is signed into, or None."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~")
    try:
        with open(os.path.join(base, ".claude.json"), encoding="utf-8") as f:
            return (json.load(f).get("oauthAccount") or {}).get("accountUuid") or None
    except (OSError, ValueError, AttributeError):
        return None


def _sync_accounts(con) -> None:
    """Record the terminal account and map Desktop sessions to accounts. Desktop keeps one
    JSON per session under claude-code-sessions/<account>/<org>/, carrying the transcript's
    session id as cliSessionId. Mappings are kept after Desktop prunes its index."""
    import glob
    _meta_set(con, "terminal_account", _terminal_account() or "")
    pairs = {}
    for path in glob.glob(os.path.join(DESKTOP_SESSIONS, "*", "*", "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                sid = json.load(f).get("cliSessionId")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(sid, str) and sid:
            pairs[sid] = os.path.relpath(path, DESKTOP_SESSIONS).split(os.sep)[0]
    known = {r[0] for r in con.execute("SELECT session FROM session_account").fetchall()}
    new = [(k, v) for k, v in pairs.items() if k not in known]
    if new:
        con.executemany("INSERT INTO session_account VALUES (?, ?)", new)


def scan_logs(con, since=None, quiet: bool = False) -> None:
    """Incremental scan of JSONL -> token_log table. Caches by (mtime,size),
    deduplicates by uuid; with `since` skips files older than the window. Parse
    of new files runs in parallel (multicore)."""
    import glob
    migrate = (_meta_get(con, TOKEN_KEY_META) or ("",))[0] != "v2"
    if migrate:  # rows keyed by line uuid: rescan every transcript still on disk (see below)
        con.execute("DELETE FROM scanned WHERE provider='claude'")
        since = None
    seen = {p: (m, s) for p, m, s in con.execute(
        "SELECT path,mtime,size FROM scanned WHERE provider='claude'"
    ).fetchall()}
    since_epoch = since.timestamp() if since else None
    todo = []
    for f in glob.glob(os.path.join(LOGS_ROOT, "**", "*.jsonl"), recursive=True):
        try:
            st = os.stat(f)
        except OSError:
            continue
        if seen.get(f) == (st.st_mtime, st.st_size):
            continue
        if since_epoch and st.st_mtime < since_epoch:
            continue  # outside window; don't mark as scanned so future scan picks it up
        todo.append((f, st))
    if not todo and not migrate:
        return
    _sync_accounts(con)
    if not quiet and todo:
        print(f"scanning {len(todo)} log file(s)…", file=sys.stderr)
    parsed = _parse_many([f for f, _ in todo])  # parallel (with serial fallback)
    rows = [r for chunk in parsed for r in chunk]
    if rows:
        _stage_token_rows(con, rows)
        if migrate:
            _migrate_token_keys(con)
        else:
            con.execute(
                f"INSERT INTO token_log({_TOKEN_LOG_COLS}) SELECT {_FRESH_AS_TOKEN_LOG} FROM _fresh "
                "WHERE uuid NOT IN (SELECT source_event_id FROM token_log WHERE provider='claude')")
        con.execute("DROP TABLE _fresh")
    elif migrate:
        _meta_set(con, TOKEN_KEY_META, "v2")
    if todo:
        scanned_rows = []
        updated_at = datetime.now(UTC)
        for path, st in todo:
            identity = f"{getattr(st, 'st_dev', 0)}:{getattr(st, 'st_ino', 0)}"
            fingerprint = hashlib.sha256(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()
            scanned_rows.append(("claude", path, st.st_size, identity, fingerprint, st.st_size, st.st_mtime,
                                 updated_at))
        con.executemany(
            "INSERT INTO scanned(provider,path,cursor,file_identity,fingerprint,size,mtime,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (provider,path) DO UPDATE SET cursor=excluded.cursor, "
            "file_identity=excluded.file_identity,fingerprint=excluded.fingerprint,size=excluded.size,"
            "mtime=excluded.mtime,updated_at=excluded.updated_at",
            scanned_rows,
        )


# One _fresh row as _TOKEN_LOG_COLS.
_FRESH_AS_TOKEN_LOG = ("'claude', uuid, ts, coalesce(model, '?'), coalesce(entrypoint, '?'), coalesce(project, '?'), "
                       "coalesce(\"session\", '?'), coalesce(in_tok, 0), coalesce(out_tok, 0), 0, "
                       "coalesce(cache_read, 0), coalesce(cache_create, 0), 0, NULL")


def _stage_token_rows(con, rows) -> None:
    """Load parsed rows into temp table _fresh, one row per message key (the line with the
    most output wins). Goes through a private temp CSV: DuckDB binds Python list parameters
    at ~100 us per element, so the old unnest(?::T[]) insert cost seconds per watch tick
    and minutes on a full rescan; read_csv loads 120k rows in ~0.3 s."""
    import csv
    fd, path = tempfile.mkstemp(suffix=".csv")  # 0600: rows carry project names/session ids
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            for r in rows:
                w.writerow((r[0], r[1].timestamp(), *r[2:]))
        con.execute(
            "CREATE OR REPLACE TEMP TABLE _fresh AS SELECT uuid, to_timestamp(ts) ts, model, entrypoint, "
            "project, \"session\", in_tok, out_tok, cache_read, cache_create, line_uuid "
            "FROM read_csv(?, header = false, quote = '\"', columns = {"
            "'uuid': 'TEXT', 'ts': 'DOUBLE', 'model': 'TEXT', 'entrypoint': 'TEXT', 'project': 'TEXT', "
            "'session': 'TEXT', 'in_tok': 'BIGINT', 'out_tok': 'BIGINT', 'cache_read': 'BIGINT', "
            "'cache_create': 'BIGINT', 'line_uuid': 'TEXT'}) "
            "QUALIFY row_number() OVER (PARTITION BY uuid ORDER BY out_tok DESC, ts) = 1", [path])
        # line uuids of every parsed line (not just the kept one) — the legacy keys they replace
        con.execute("CREATE OR REPLACE TEMP TABLE _lines AS SELECT DISTINCT line_uuid u FROM read_csv(?, "
                    "header = false, quote = '\"', all_varchar = true, column_names = ['k', 'ts', 'm', 'e', "
                    "'p', 's', 'i', 'o', 'r', 'c', 'line_uuid'])", [path])
    finally:
        os.unlink(path)


LEGACY_DEDUP_S = 600  # legacy rows: same model/surface/usage within this window = same message


def _migrate_token_keys(con) -> None:
    """One-off move from line-uuid keys to per-message keys (keys with ':'), rebuilding the
    table from _fresh (a full rescan) instead of deleting in place, which is slow under the
    primary-key index. Legacy rows whose line is still on disk are replaced by exact rows.
    The rest come from transcripts Claude Code already deleted — the only copy of that
    history — so they are deduplicated heuristically: a row repeating an earlier legacy row's
    model, surface and full usage tuple within LEGACY_DEDUP_S is the same message. Measured
    against exact keys on live transcripts this leaves ~+4% residual, versus 2-3x before."""
    con.execute("BEGIN")
    try:
        con.execute("DROP TABLE IF EXISTS token_log_new")
        _create_token_log(con, "token_log_new")
        con.execute(
            f"INSERT INTO token_log_new({_TOKEN_LOG_COLS}) SELECT {_FRESH_AS_TOKEN_LOG} FROM _fresh")
        con.execute(
            f"INSERT INTO token_log_new({_TOKEN_LOG_COLS}) SELECT {_TOKEN_LOG_COLS} FROM token_log "
            "WHERE provider <> 'claude' OR (source_event_id LIKE '%:%' "
            "AND source_event_id NOT IN (SELECT uuid FROM _fresh))")
        con.execute(
            f"INSERT INTO token_log_new({_TOKEN_LOG_COLS}) SELECT {_TOKEN_LOG_COLS} FROM ("
            "  SELECT *, observed_at - lag(observed_at) OVER (PARTITION BY model, surface, input_tokens, "
            "  output_tokens, cache_read_tokens, cache_write_tokens ORDER BY observed_at) gap FROM token_log "
            "  WHERE provider = 'claude' AND source_event_id NOT LIKE '%:%' "
            "  AND source_event_id NOT IN (SELECT u FROM _lines)) "
            "WHERE gap IS NULL OR gap > to_seconds(?)", [LEGACY_DEDUP_S])
        con.execute("DROP VIEW IF EXISTS token_terminal")
        con.execute("DROP TABLE token_log")
        con.execute("ALTER TABLE token_log_new RENAME TO token_log")
        _create_token_terminal(con)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    _meta_set(con, TOKEN_KEY_META, "v2")


def _parse_many(paths: list) -> list:
    """Parse multiple JSONL in parallel (ProcessPool). Falls back to serial if pool fails
    or if there are few files (spawn overhead doesn't pay off)."""
    if len(paths) < 8:
        return [_parse_jsonl(p) for p in paths]
    try:
        from concurrent.futures import ProcessPoolExecutor
        workers = min(8, (os.cpu_count() or 2))
        with ProcessPoolExecutor(max_workers=workers) as ex:
            return list(ex.map(_parse_jsonl, paths, chunksize=16))
    except Exception:
        return [_parse_jsonl(p) for p in paths]


# --- Devices: each machine shares its own rows through a folder the user already syncs ---
def _device_name() -> str:
    """This machine's label: config device_name, else the short hostname."""
    import socket
    name = _read_config().get("device_name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    host = socket.gethostname().split(".")[0]
    return "".join(c for c in host if c.isalnum() or c in " ._-")[:40] or "this device"


def _device_id(con) -> str:
    """Random id of this database, made once. Names the machine's file in sync_dir."""
    got = _meta_get(con, "device_id")
    if got and got[0]:
        return got[0]
    import uuid
    dev = uuid.uuid4().hex[:16]
    _meta_set(con, "device_id", dev)
    return dev


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _device_col() -> str:
    """SQL for a token row's device. Rows read here have no metadata and belong to this machine;
    imported rows carry their device id, named by the latest name that device exported."""
    dev = "json_extract_string(metadata_json, '$.device_id')"
    return (f"coalesce((SELECT value FROM meta WHERE key = 'device:' || {dev}), {dev}, "
            f"{_sql_str(_device_name())})")


SYNC_COLS = ("source_event_id, observed_at, model, surface, project, session_id, input_tokens, output_tokens, "
             "reasoning_tokens, cache_read_tokens, cache_write_tokens")


def sync_devices(con, sync_dir: str) -> dict:
    """Write this machine's rows to <sync_dir>/<device id>.parquet and import the other
    machines' files. Exports only rows read from this machine's own transcripts (never
    imported ones, so nothing echoes back) and only the terminal account's (token_terminal).
    A file from another account is skipped: it would charge someone else's usage to this
    plan. Imports are idempotent (same message keys), so a copy made by the sync tool is
    harmless. Imported Desktop sessions are mapped to the terminal account, which their
    exporter already checked, so token_terminal keeps them."""
    import glob
    account = _terminal_account()
    if not account:
        raise RuntimeError("the terminal's Claude Code account is unknown (log in to Claude Code first)")
    _meta_set(con, "terminal_account", account)
    dev, name = _device_id(con), _device_name()
    _meta_set(con, f"device:{dev}", name)
    out = {"device": name, "exported": None, "imported": {}, "other_account": [], "errors": []}
    local = "FROM token_terminal WHERE metadata_json IS NULL"
    count, last = con.execute(f"SELECT count(*), max(observed_at) {local}").fetchone()
    target = os.path.join(sync_dir, f"{dev}.parquet")
    sig = f"{count}|{last}|{name}"
    if (_meta_get(con, "sync_export") or ("",))[0] != sig or not os.path.exists(target):
        tmp = os.path.join(sync_dir, f".{dev}.parquet.tmp")
        con.execute(f"COPY (SELECT {SYNC_COLS}, {_sql_str(account)} account, {_sql_str(dev)} device_id, "
                    f"{_sql_str(name)} device {local}) TO {_sql_str(tmp)} (FORMAT parquet, COMPRESSION zstd)")
        os.chmod(tmp, 0o600)  # project names and session ids
        os.replace(tmp, target)
        _meta_set(con, "sync_export", sig)
        out["exported"] = count
    for path in sorted(glob.glob(os.path.join(sync_dir, "*.parquet"))):
        try:
            st = os.stat(path)
            seen_key, seen = f"sync_seen:{os.path.basename(path)}", f"{st.st_mtime_ns}:{st.st_size}"
            if (_meta_get(con, seen_key) or ("",))[0] == seen:
                continue
            acct, other, other_name = con.execute(
                "SELECT any_value(account), any_value(device_id), arg_max(device, observed_at) "
                "FROM read_parquet(?)", [path]).fetchone()
            if other == dev or other is None:
                continue  # this machine's own file (or an empty one)
            if acct != account:
                out["other_account"].append(other_name)
                continue
            con.execute("BEGIN")
            try:
                before = con.execute("SELECT count(*) FROM token_log").fetchone()[0]
                con.execute(
                    f"INSERT INTO token_log({_TOKEN_LOG_COLS}) SELECT 'claude', {SYNC_COLS}, 0, "
                    "json_object('device_id', device_id) FROM read_parquet(?) WHERE source_event_id NOT IN "
                    "(SELECT source_event_id FROM token_log WHERE provider = 'claude')", [path])
                con.execute(
                    "INSERT INTO session_account SELECT DISTINCT session_id, ? FROM read_parquet(?) "
                    "WHERE surface = 'claude-desktop' AND session_id NOT IN (SELECT session FROM session_account)",
                    [account, path])
                added = con.execute("SELECT count(*) FROM token_log").fetchone()[0] - before
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            _meta_set(con, f"device:{other}", other_name)
            _meta_set(con, seen_key, seen)
            out["imported"][other_name] = out["imported"].get(other_name, 0) + added
        except Exception as e:  # a file the sync tool is still writing, or not cmon's
            out["errors"].append(f"{os.path.basename(path)}: {e}")
    return out


def sync(args):
    """Exchange usage rows with the other devices through sync_dir."""
    sync_dir = getattr(args, "dir", None) or _read_config().get("sync_dir")
    if not sync_dir:
        sys.exit("No sync folder: run 'cmon config set sync_dir <folder your devices sync>' "
                 "(iCloud Drive, Dropbox, Syncthing…).")
    try:
        sync_dir = _validate_sync_dir(sync_dir)
    except ValueError as e:
        sys.exit(str(e))
    con = _db_retry(30)
    if con is None:
        sys.exit("cmon: database locked by another cmon process for 30s — try again")
    scan_logs(con)
    try:
        got = sync_devices(con, sync_dir)
    except RuntimeError as e:
        sys.exit(f"cmon sync: {e}")
    exported = "unchanged" if got["exported"] is None else f"{got['exported']} rows"
    print(f"{got['device']}: exported {exported} to {sync_dir}")
    for name, n in got["imported"].items():
        print(f"  imported {n} new rows from {name}")
    if got["other_account"]:
        print(f"  skipped (another Claude account): {', '.join(got['other_account'])}")
    for e in got["errors"]:
        print(f"  could not read {e}", file=sys.stderr)


def _session_window_start(rows, now_utc):
    """Start of the CURRENT 5h rate-limit window (session resets_at − 5h), not a rolling
    now−5h — so burn/model-mix reflect only what you spent in this cycle. Falls back to
    now−5h when there's no session reset in rows."""
    for key, _lbl, _pct, reset, _a in rows:
        if key == "session" and reset:
            try:
                start = datetime.fromisoformat(reset) - timedelta(hours=5)
                return min(start, now_utc)  # guard: never a future start
            except (ValueError, TypeError):
                break
    return now_utc - timedelta(hours=5)


def _burn_rows(con, since):
    """Tokens by model since `since` as (model, in, out, cache_read, cache_create) tuples."""
    where = "WHERE provider='claude'" + (" AND observed_at >= ?" if since else "")
    return con.execute(
        f"SELECT model,sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),sum(cache_write_tokens) "
        f"FROM token_terminal {where} GROUP BY model", [since] if since else []).fetchall()


def _burn_summary(rows):
    """(tokens_total, cost_usd, 'Opus 80% · Sonnet 20%') from _burn_rows, or None."""
    if not rows:
        return None
    tok, cost, bym = 0, 0.0, {}
    for model, i, o, r, c in rows:
        p = _price(model)
        cost += (i * p[0] + o * p[1] + r * p[2] + c * p[3]) / 1e6
        t = int(i + o + r + c)
        tok += t
        bym[_short_model(model)] = bym.get(_short_model(model), 0) + t
    mix = " · ".join(f"{k} {v / tok * 100:.0f}%" for k, v in sorted(bym.items(), key=lambda x: -x[1])) if tok else ""
    return tok, cost, mix


def _cost(model, i, o, r, c) -> float:
    """API-equivalent US$ of one token tuple."""
    p = _price(model)
    return (i * p[0] + o * p[1] + r * p[2] + c * p[3]) / 1e6


CYCLE_JITTER_S = 3600  # resets_at moves by milliseconds between reads; more than this = new cycle
_REST = "\x00rest"  # group of the rows a plan-share filter leaves out
# The same value as SQL: DuckDB 1.1's parser ends a quoted literal at a NUL byte.
_REST_SQL = "chr(0) || 'rest'"


def _plan_share(con, key, since=None, until=None, col="surface", src="token_terminal",
                where="", params=()):
    """Split the official percent of window `key` across groups of `col`, by the API-equivalent
    cost each group logged while the percent rose. Snapshot pairs whose percent didn't move
    (it's an integer) carry their cost into the next pair that did, so a tick isn't charged to
    whoever happened to be active in its last minutes. A rise with no logged cost goes to
    'other': claude.ai chat, other devices, cloud sessions. A new cycle (resets_at moved)
    contributes its whole first reading, split by the cost logged since the cycle began.
    Cost left over after the last tick of a cycle is dropped: it hasn't moved the percent yet.
    `where`/`params` select the rows to group (callers build them from fixed choices); the
    rows they leave out still take their part of each rise, reported as 'rest', so a filter
    narrows the view without inflating what's left.
    Returns {'groups': {grp: pp}, 'rest': pp, 'other': pp, 'total': pp, 'cycles': n,
    'rest_unpriced': {model: tokens}} or None without snapshots in the period. rest_unpriced holds
    the models of the left-out rows that had no price: costed at zero here, they hand their part of
    the percent to the groups shown, and the caller never sees those rows to warn about them."""
    scoped = key.split(":", 1)[1].lower() if ":" in key else None
    tok_where = "provider='claude'" + (" AND lower(model) LIKE ?" if scoped else "")
    grp = f"CASE WHEN true{where} THEN {col} ELSE {_REST_SQL} END" if where else col
    tok_params = [*params, f"%{scoped}%"] if scoped else list(params)
    bounds, bparams = "", []
    if since:
        bounds += " AND ts > ?"
        bparams.append(since)
    if until:
        bounds += " AND ts <= ?"
        bparams.append(until)
    rows = con.execute(
        "WITH s AS (SELECT observed_at ts, percent p, resets_at r, window_minutes w, "
        "  lag(observed_at) OVER o pts, lag(percent) OVER o pp, lag(resets_at) OVER o pr "
        "  FROM snapshots WHERE provider='claude' AND key=? WINDOW o AS (ORDER BY observed_at)), "
        "c AS (SELECT *, pts IS NULL OR (r IS DISTINCT FROM pr AND (r IS NULL OR pr IS NULL "
        "  OR abs(epoch(r) - epoch(pr)) > ?)) AS new_cycle, r - INTERVAL 1 MINUTE * w cs FROM s), "
        "iv AS (SELECT ts, new_cycle, CASE WHEN new_cycle THEN p ELSE p - pp END d, "
        "  CASE WHEN NOT new_cycle THEN pts WHEN cs IS NULL THEN coalesce(pts, ts) "
        "       WHEN pts IS NULL OR cs > pts THEN cs ELSE pts END st "
        f"  FROM c WHERE true{bounds}), "
        f"t AS (SELECT {grp} grp, model, observed_at, input_tokens i, output_tokens o, "
        f"  cache_read_tokens cr, cache_write_tokens cw FROM {src} WHERE {tok_where}) "
        "SELECT iv.ts, iv.new_cycle, iv.d, t.grp, t.model, sum(t.i), sum(t.o), sum(t.cr), sum(t.cw) "
        "FROM iv LEFT JOIN t ON t.observed_at > iv.st AND t.observed_at <= iv.ts "
        "GROUP BY ALL ORDER BY iv.ts",
        [key, CYCLE_JITTER_S, *bparams, *tok_params]).fetchall()
    if not rows:
        return None
    groups, other, cycles, rest_unpriced = {}, 0.0, 0, {}
    pending = {}  # grp -> cost logged since the last tick
    cur, cur_cost = None, {}

    def settle(new_cycle, d, costs):
        nonlocal other, cycles, pending
        if new_cycle or not cycles:  # a period starting mid-cycle still covers that cycle
            pending = {}  # cost of the previous cycle that never ticked: not this cycle's
            cycles += 1
        for g, v in costs.items():
            pending[g] = pending.get(g, 0.0) + v
        if d <= 0:
            return
        total = sum(pending.values())
        if total <= 0:
            other += d
        else:
            for g, v in pending.items():
                groups[g] = groups.get(g, 0.0) + d * v / total
        pending = {}
    for ts, new_cycle, d, grp, model, i, o, cr, cw in rows:
        if cur is None or ts != cur[0]:
            if cur is not None:
                settle(cur[1], cur[2], cur_cost)
            cur, cur_cost = (ts, new_cycle, d), {}
        if grp is not None:
            cur_cost[grp] = cur_cost.get(grp, 0.0) + _cost(model, i or 0, o or 0, cr or 0, cw or 0)
            if grp == _REST and _price_match(model) is None and (n := (i or 0) + (o or 0) + (cr or 0) + (cw or 0)):
                rest_unpriced[model or "?"] = rest_unpriced.get(model or "?", 0) + n
    settle(cur[1], cur[2], cur_cost)
    rest = groups.pop(_REST, 0.0)
    return {"groups": groups, "rest": rest, "other": other, "total": sum(groups.values()) + rest + other,
            "cycles": cycles, "rest_unpriced": rest_unpriced}


PLAN_ALIASES = {"weekly": "weekly_all", "week": "weekly_all", "5h": "session"}
SURFACE_ALIASES = {"terminal": "cli", "vscode": "claude-vscode", "app": "claude-desktop",
                   "desktop": "claude-desktop", "sdk": "sdk-cli"}


def _burn_filters(args) -> tuple[str, list, list[str]]:
    """(' AND …' SQL, params, description) for burn's --surface/--device. Values come from the user, so
    they only ever travel as parameters."""
    sql, params, desc = "", [], []
    if getattr(args, "surface", None):
        names = [n.strip() for n in args.surface.split(",") if n.strip()]
        params += [SURFACE_ALIASES.get(n.lower(), n) for n in names]
        sql += f" AND surface IN ({', '.join('?' * len(names))})"
        desc.append(f"{', '.join(_surface(v) for v in params[-len(names):])} only")
    if getattr(args, "device", None):
        names = [n.strip() for n in args.device.split(",") if n.strip()]
        params += names
        sql += f" AND {_device_col()} IN ({', '.join('?' * len(names))})"
        desc.append(f"{', '.join(names)} only")
    return sql, params, desc


def _plan_window(con, name: str):
    """(key, label, start of its latest cycle or None) for 'burn --plan NAME'. NAME is a snapshot
    key, an alias (weekly, 5h) or a scoped model (fable for weekly_scoped:Fable)."""
    known = con.execute(
        "SELECT key, arg_max(label, observed_at), "
        "arg_max(resets_at - INTERVAL 1 MINUTE * window_minutes, observed_at) FILTER (WHERE resets_at IS NOT NULL) "
        "FROM snapshots WHERE provider='claude' GROUP BY key ORDER BY key").fetchall()
    if not known:
        sys.exit("--plan needs usage snapshots: run 'cmon collect', or 'cmon install' to collect them.")
    want = PLAN_ALIASES.get(name.lower(), name).lower()
    for key, label, start in known:
        if want in (key.lower(), key.lower().rsplit(":", 1)[-1]):
            return key, label, start
    sys.exit(f"No snapshots for window {name!r}. Known: {', '.join(k for k, _l, _s in known)}.")


CACHE_TTL_S = 3600  # assumed prompt-cache TTL: Claude Code's 1h, the one PRICES charges (2x input)
COMPACT_MIN_TURNS = 10  # shorter sessions aren't /compact candidates: little left to save
COMPACT_MIN_CONTEXT = 50_000  # floor under the top tier, so a base of small sessions flags none
COMPACT_TIER = 0.9  # /compact candidates: the sessions above this share, the top 10% by average context
CACHE_TOP = 10  # sessions listed per table, and projects in the text form


def _cache_report(con, since, src: str, filt: str, fparams: list):
    """Cache efficiency of `src` rows since `since`: hit rate, cache writes paid again after idle,
    and sessions living with a large context. A turn whose session was idle longer than
    CACHE_TTL_S before it found its cache expired, so its cache write counts as a rewrite. The
    gap is measured over the session's whole history, before `since` and the filters apply, so
    the first turn of the period still sees the turn before it. Zero-token rows ('<synthetic>',
    written locally, no API call) are neither turns nor activity. Returns (report, tokens,
    {unpriced model: tokens}), or None without rows."""
    rows = con.execute(
        "WITH t AS (SELECT *, epoch(observed_at) - epoch(lag(observed_at) OVER "
        "  (PARTITION BY session_id ORDER BY observed_at)) > ? AS idle "
        f"  FROM {src} WHERE provider='claude' "
        "  AND input_tokens + output_tokens + cache_read_tokens + cache_write_tokens > 0) "
        "SELECT session_id, project, model, count(*), sum(input_tokens), sum(output_tokens), "
        "  sum(cache_read_tokens), sum(cache_write_tokens), count(*) FILTER (WHERE idle), "
        "  coalesce(sum(cache_write_tokens) FILTER (WHERE idle), 0) "
        f"FROM t WHERE true{' AND observed_at >= ?' if since else ''}{filt} GROUP BY ALL",
        [CACHE_TTL_S, *([since] if since else []), *fparams]).fetchall()
    if not rows:
        return None

    def acc():
        return {"turns": 0, "input": 0, "cache_read": 0, "cache_write": 0, "tok": 0, "cost": 0.0,
                "cache_read_cost": 0.0, "cache_write_cost": 0.0, "idle_rewrites": 0, "idle_tok": 0,
                "idle_cost": 0.0}
    total, projects, sessions, unpriced = acc(), {}, {}, {}
    for sid, project, model, n, i, o, r, w, idle_n, idle_w in rows:
        p = _price_match(model)
        if p is None:
            p = (0.0, 0.0, 0.0, 0.0)
            unpriced[model or "?"] = unpriced.get(model or "?", 0) + i + o + r + w
        s = sessions.setdefault(sid, {**acc(), "projects": {}})
        s["projects"][project] = s["projects"].get(project, 0) + n
        pj = projects.setdefault(project, {**acc(), "sessions": set()})
        pj["sessions"].add(sid)
        for a in (total, pj, s):
            a["turns"] += n
            a["input"] += i
            a["cache_read"] += r
            a["cache_write"] += w
            a["tok"] += i + o + r + w
            a["cost"] += (i * p[0] + o * p[1] + r * p[2] + w * p[3]) / 1e6
            a["cache_read_cost"] += r * p[2] / 1e6
            a["cache_write_cost"] += w * p[3] / 1e6
            a["idle_rewrites"] += idle_n
            a["idle_tok"] += idle_w
            a["idle_cost"] += idle_w * p[3] / 1e6

    def hit(a):
        seen = a["cache_read"] + a["cache_write"] + a["input"]
        return a["cache_read"] / seen if seen else None

    def main_project(s):  # a session's cwd can change; it belongs where most of its turns ran
        return max(s["projects"].items(), key=lambda kv: (kv[1], kv[0]))[0]

    proj_out = [{"project": k, "turns": v["turns"], "sessions": len(v["sessions"]), "hit_rate": hit(v),
                 "cache_write_cost_usd": v["cache_write_cost"], "idle_rewrites": v["idle_rewrites"],
                 "idle_rewrite_cost_usd": v["idle_cost"], "cost_usd": v["cost"]}
                for k, v in sorted(projects.items(), key=lambda kv: (-kv[1]["idle_cost"], -kv[1]["cost"], kv[0]))]
    idle_out = [{"session": k, "project": main_project(v), "turns": v["turns"], "idle_rewrites": v["idle_rewrites"],
                 "idle_rewrite_cost_usd": v["idle_cost"], "cost_usd": v["cost"]}
                for k, v in sorted(sessions.items(), key=lambda kv: (-kv[1]["idle_cost"], kv[0]))
                if v["idle_rewrites"]][:CACHE_TOP]
    ctx = {k: (v["input"] + v["cache_read"] + v["cache_write"]) / v["turns"]
           for k, v in sessions.items() if v["turns"] >= COMPACT_MIN_TURNS}
    threshold = None
    if ctx:  # the top (1 - tier) of sessions, at least one; ties at the cutoff are kept
        ranked = sorted(ctx.values(), reverse=True)
        top = max(1, math.ceil(round((1 - COMPACT_TIER) * len(ranked), 9)))  # round: (1 - 0.9) * 10 is 0.99..
        threshold = max(ranked[top - 1], COMPACT_MIN_CONTEXT)
    compact = [{"session": k, "project": main_project(sessions[k]), "turns": sessions[k]["turns"],
                "avg_context_tok": c, "cost_usd": sessions[k]["cost"]}
               for k, c in ctx.items() if c >= threshold]
    compact.sort(key=lambda d: (-d["cost_usd"], d["session"]))
    return {"since": since.isoformat() if since else None, "estimate": True, "ttl_s": CACHE_TTL_S,
            "turns": total["turns"], "sessions": len(sessions), "hit_rate": hit(total),
            "tokens": {"input": total["input"], "cache_read": total["cache_read"],
                       "cache_write": total["cache_write"]},
            "cost_usd": {"total": total["cost"], "cache_read": total["cache_read_cost"],
                         "cache_write": total["cache_write_cost"]},
            "idle_rewrites": {"turns": total["idle_rewrites"], "tok": total["idle_tok"],
                              "cost_usd": total["idle_cost"]},
            "projects": proj_out, "idle_sessions": idle_out,
            "compact": {"min_turns": COMPACT_MIN_TURNS, "min_context_tok": COMPACT_MIN_CONTEXT,
                        "tier": COMPACT_TIER, "threshold_tok": threshold, "sessions": compact[:CACHE_TOP]},
            "unpriced_models": sorted(unpriced)}, total["tok"], unpriced


def _burn_cache(con, args, since) -> None:
    """'burn --cache': where the cache part of the cost could have been avoided (estimate)."""
    filt, fparams, fdesc = _burn_filters(args)
    src = "token_log" if getattr(args, "all_accounts", False) else "token_terminal"
    got = _cache_report(con, since, src, filt, fparams)
    if got is None:
        sys.exit("No Claude Code log data in period.")
    rep, tok, unpriced = got
    if getattr(args, "json", False):
        print(json.dumps(rep, ensure_ascii=False))
        return
    if unpriced:
        names = ", ".join(f"{m} ({t / 1e6:.1f}M tok)" for m, t in sorted(unpriced.items()))
        print(f"cmon: no price for {names}: counted as US$ 0. Add it to {_prices_file()} (see README).",
              file=sys.stderr)
    excluded = 0 if src == "token_log" else con.execute(
        "SELECT coalesce(sum(input_tokens + output_tokens + cache_read_tokens + cache_write_tokens), 0) "
        f"FROM token_log WHERE provider='claude'{' AND observed_at >= ?' if since else ''}{filt}",
        ([since] if since else []) + fparams).fetchone()[0] - tok

    def pct(v):
        return f"{v * 100:5.1f}%" if v is not None else "    -"

    def short(s, n=24):
        return s if len(s) <= n else s[:n - 1] + "…"
    hours = CACHE_TTL_S / 3600
    since_local = since.astimezone(_resolve_tz()) if since else None
    window = f" since {since_local:%Y-%m-%d %H:%M %Z}" if since_local else ""
    only = "".join(f" · {d}" for d in fdesc)
    c, t, idle = rep["cost_usd"], rep["tokens"], rep["idle_rewrites"]
    print(f"Cache efficiency{window}{only} (API equivalent, estimate):")
    print(f"  hit rate      {pct(rep['hit_rate']):>10}   of the input context came from cache "
          f"({rep['turns']} turn{'s' * (rep['turns'] != 1)}, {rep['sessions']} "
          f"session{'s' * (rep['sessions'] != 1)})")
    print(f"  cache read    {t['cache_read'] / 1e6:9.1f}M tok   US$ {c['cache_read']:9.2f}")
    print(f"  cache write   {t['cache_write'] / 1e6:9.1f}M tok   US$ {c['cache_write']:9.2f}")
    share = f"   {idle['cost_usd'] / c['cache_write'] * 100:3.0f}% of cache write" if c["cache_write"] else ""
    print(f"  idle rewrites {idle['turns']:9d} turns  US$ {idle['cost_usd']:9.2f}{share}")

    print(f"\nBy project (rewrite = cache write of the first turn after > {hours:g}h idle in a session):")
    w = max(len("project"), *(len(short(p["project"])) for p in rep["projects"][:CACHE_TOP]))
    print(f"  {'project':<{w}}  {'turns':>7}  hit rate  rewrites  US$ rewrites  US$ cache write")
    for p in rep["projects"][:CACHE_TOP]:
        print(f"  {short(p['project']):<{w}}  {p['turns']:7d}    {pct(p['hit_rate'])}  {p['idle_rewrites']:8d}  "
              f"{p['idle_rewrite_cost_usd']:12.2f}  {p['cache_write_cost_usd']:15.2f}")
    if len(rep["projects"]) > CACHE_TOP:
        print(f"  … {len(rep['projects']) - CACHE_TOP} more (--json lists all)")

    print("\nSessions that paid the most to rewrite their cache after idle:")
    if not rep["idle_sessions"]:
        print(f"  none: no session went on after more than {hours:g}h idle.")
    for s in rep["idle_sessions"]:
        print(f"  {s['session']}  {short(s['project'], 20):<20} {s['idle_rewrites']:4d} "
              f"{'rewrite' if s['idle_rewrites'] == 1 else 'rewrites':<8}   "
              f"US$ {s['idle_rewrite_cost_usd']:8.2f} of {s['cost_usd']:.2f}")

    cp = rep["compact"]
    print(f"\n/compact candidates (≥ {cp['min_turns']} turns, average context per turn in the top "
          f"{(1 - cp['tier']) * 100:.0f}% and ≥ {cp['min_context_tok'] / 1e3:.0f}k tok):")
    if not cp["sessions"]:
        print("  none in the period.")
    for s in cp["sessions"]:
        print(f"  {s['session']}  {short(s['project'], 20):<20} {s['turns']:5d} turns   "
              f"avg {s['avg_context_tok'] / 1e3:6.0f}k tok   US$ {s['cost_usd']:9.2f}")

    print(f"\nEstimate. Transcripts don't say which cache TTL applied: cmon assumes {hours:g}h, as its prices do,\n"
          f"so the cache write of a turn after more than {hours:g}h idle counts as a rewrite (it also holds\n"
          "that turn's new content). Going back to an old session pays that rewrite; a new session or\n"
          "/compact writes less. API EQUIVALENT cost: you pay the subscription, not this.")
    if excluded:
        print(f"Excluded {excluded / 1e6:.1f}M tok from Claude Desktop sessions of another or unknown "
              f"account (--all-accounts to include).")


def burn(args):
    """Report tokens & estimated US$ from local Claude Code logs; with --plan, also each
    group's share of the official percent."""
    cache = getattr(args, "cache", False)
    if cache and (getattr(args, "plan", None) or getattr(args, "by", None)):
        sys.exit("--cache is a report of its own: it doesn't take --by or --plan.")
    by = getattr(args, "by", None) or "model"
    con = db()
    raw_since = getattr(args, "since", None)
    plan = _plan_window(con, args.plan) if getattr(args, "plan", None) else None
    if raw_since is None:  # default: the window's current cycle with --plan, else 30 days
        since = plan[2] if plan and plan[2] else _parse_since("30d")
    else:
        since = _parse_since(raw_since)
    scan_logs(con, since)
    if cache:
        return _burn_cache(con, args, since)
    # day as text: _plan_share's CASE puts filtered-out rows in a string group, which DuckDB won't
    # mix with a DATE. ISO text prints and serializes as the date did.
    col = {"model": "model", "surface": "surface", "day": "CAST(CAST(observed_at AS DATE) AS VARCHAR)",
           "project": "project", "session": "session_id", "device": _device_col()}[by]
    filt, fparams, fdesc = _burn_filters(args)
    where = "WHERE provider='claude'" + (" AND observed_at >= ?" if since else "") + filt
    wparams = ([since] if since else []) + fparams
    src = "token_log" if getattr(args, "all_accounts", False) else "token_terminal"
    rows = con.execute(
        f"SELECT {col} grp,model,sum(input_tokens),sum(output_tokens),sum(cache_read_tokens),"
        f"sum(cache_write_tokens) "
        f"FROM {src} {where} GROUP BY grp, model", wparams).fetchall()
    excluded = 0 if src == "token_log" else con.execute(
        "SELECT coalesce(sum(input_tokens + output_tokens + cache_read_tokens + cache_write_tokens), 0) "
        f"FROM token_log {where}",
        wparams).fetchone()[0] - sum(i + o + r + c for _g, _m, i, o, r, c in rows)
    if not rows and not plan:
        sys.exit("No Claude Code log data in period.")
    # Per-group tokens+cost, and per-component totals — cost needs the per-model price map,
    # so it's computed here in Python rather than in SQL.
    agg = {}  # grp -> [tok, custo]
    ctok = {"input": 0, "output": 0, "cache read": 0, "cache write": 0}
    ccost = {"input": 0.0, "output": 0.0, "cache read": 0.0, "cache write": 0.0}
    unpriced, unpriced_by_grp = {}, {}  # model -> tokens; grp -> {models}: priced at zero below
    for grp, model, i, o, r, c in rows:
        p = _price_match(model)
        if p is None:
            p = (0.0, 0.0, 0.0, 0.0)
            if i + o + r + c > 0:  # '<synthetic>' rows carry no tokens: nothing to price
                name = model or "?"
                unpriced[name] = unpriced.get(name, 0) + i + o + r + c
                unpriced_by_grp.setdefault(grp, set()).add(name)
        cost = (i * p[0] + o * p[1] + r * p[2] + c * p[3]) / 1e6
        a = agg.setdefault(grp, [0, 0.0])
        a[0] += i + o + r + c
        a[1] += cost
        ctok["input"] += i
        ctok["output"] += o
        ctok["cache read"] += r
        ctok["cache write"] += c
        ccost["input"] += i * p[0] / 1e6
        ccost["output"] += o * p[1] / 1e6
        ccost["cache read"] += r * p[2] / 1e6
        ccost["cache write"] += c * p[3] / 1e6
    share = _plan_share(con, plan[0], since=since, col=col, src=src, where=filt, params=fparams) if plan else None
    if plan and share is None:
        sys.exit(f"No '{plan[0]}' snapshots in period: run 'cmon collect', or 'cmon install' to collect them.")
    for name, n in (share["rest_unpriced"] if share else {}).items():  # filtered out, but skewing the split
        unpriced[name] = unpriced.get(name, 0) + n
    pp = share["groups"] if share else {}
    for g in pp:
        agg.setdefault(g, [0, 0.0])  # a period starting mid-cycle can charge a group outside it
    ordered = sorted(agg.items(), key=lambda kv: (-pp.get(kv[0], 0.0), -kv[1][1]))  # share, then cost
    if getattr(args, "json", False):
        # The plain form is a bare array, so its unpriced models ride on each group, and only when
        # there are some: a top-level key would turn the array into an object.
        items = [{"grp": g.isoformat() if hasattr(g, "isoformat") else g, "tok": int(v[0]), "custo": v[1],
                  **({"plan_pp": pp.get(g, 0.0)} if share else {}),
                  **({"unpriced_models": sorted(unpriced_by_grp[g])} if g in unpriced_by_grp else {})}
                 for g, v in ordered]
        if share:
            print(json.dumps({"window": plan[0], "since": since.isoformat() if since else None,
                              "cycles": share["cycles"], "total_pp": share["total"],
                              "other_pp": share["other"], **({"rest_pp": share["rest"]} if filt else {}),
                              "unpriced_models": sorted(unpriced), "groups": items}, ensure_ascii=False))
        else:
            print(json.dumps(items, ensure_ascii=False))
        return
    if unpriced:
        names = ", ".join(f"{m} ({t / 1e6:.1f}M tok)" for m, t in sorted(unpriced.items()))
        one = len(unpriced) == 1
        print(f"cmon: no price for {names}: {'its' if one else 'their'} cost counts as US$ 0, and burn --plan "
              f"gives the percent {'it' if one else 'they'} used to other groups (or to 'other'). "
              f"Add {'it' if one else 'them'} to {_prices_file()} (see README).", file=sys.stderr)
    per = {"model": "model", "surface": "surface", "day": "day",
           "project": "project", "session": "session", "device": "device"}[by]
    since_local = since.astimezone(_resolve_tz()) if since else None
    window = f" since {since_local:%Y-%m-%d %H:%M %Z}" if since_local else ""
    only = "".join(f" · {d}" for d in fdesc)
    print(f"Consumption by {per}{window}{only} (API equivalent):")
    lines = [(_surface(g) if by == "surface" else str(g), v[0] / 1e6, v[1], pp.get(g, 0.0))
             for g, v in ordered]
    other_lbl, rest_lbl = "other (no local log)", "rest (filtered out)"
    w = max([len(lbl) for lbl, *_ in lines] + [len(other_lbl) if share else len("TOTAL")])
    total_pp = share["total"] if share else 0.0

    def pp_col(v):
        return f"   {v:6.1f} pp  {v / total_pp * 100 if total_pp else 0:3.0f}%" if share else ""
    for lbl, tok_m, cost, gpp in lines:
        print(f"  {lbl:<{w}} {tok_m:9.1f}M tok   US$ {cost:9.2f}{pp_col(gpp)}")
    if share:
        if filt:
            print(f"  {rest_lbl:<{w}} {'':30}{pp_col(share['rest'])}")
        print(f"  {other_lbl:<{w}} {'':30}{pp_col(share['other'])}")
    total_c = sum(v[1] for _, v in ordered)
    total_tok = sum(v[0] for _, v in ordered)
    print(f"  {'TOTAL':<{w}} {total_tok / 1e6:9.1f}M tok   US$ {total_c:9.2f}{pp_col(total_pp)}")
    if share:
        cyc = "this cycle" if share["cycles"] == 1 else f"{share['cycles']} cycles"
        print(f"\npp = points of {plan[1]} ({plan[0]}) over {cyc}, split by the API-equivalent cost logged\n"
              "while it rose. 'other' rose with nothing logged here: claude.ai chat, other devices, cloud\n"
              "sessions. Estimate.")

    # Breakdown by component: cache read usually dominates (context re-reading).
    print("\nBy component:")
    for k in ("input", "output", "cache read", "cache write"):
        pct = ccost[k] / total_c * 100 if total_c else 0
        print(f"  {k:12} {ctok[k] / 1e6:9.1f}M tok   US$ {ccost[k]:9.2f}   {pct:4.0f}%")
    real = ccost["input"] + ccost["output"]
    cache = ccost["cache read"] + ccost["cache write"]
    print(f"\n→ Real work (input+output): US$ {real:.0f} · Cache (context re-reading): US$ {cache:.0f}")
    print("\nAPI EQUIVALENT cost (pay-per-token) — you pay subscription, not this.")
    print("Estimate; Claude Code sessions of the terminal's account only (not claude.ai chat).")
    if excluded:
        print(f"Excluded {excluded / 1e6:.1f}M tok from Claude Desktop sessions of another or unknown "
              f"account (--all-accounts to include).")


def watch(args):
    """Live TUI: re-queries usage every N seconds and redraws; each read is saved to the
    database (deduped) so watching also builds history. Ctrl-C quits."""
    import random
    import time

    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    # No connection held across ticks: DuckDB allows one writer process, and a watch left open
    # for hours used to lock out the scheduled collect (and burn/trends/plot). Each tick opens,
    # writes and closes; meta writes do the same.
    def remember_interval(value: float) -> None:
        c = _db_retry(2)
        if c is not None:
            _meta_set(c, "watch_interval", str(value))
            c.close()

    tz = _resolve_tz()  # resolved once, before Live(screen=True) takes over — any invalid-tz
                       # warning must print here, never inside render() (would corrupt the TUI)
    _price_table()  # same for an invalid prices.json: warn now; the load is cached while the file is unchanged
    show_bar = getattr(args, "usage", False)
    base = float(args.interval)
    cur = base  # adaptive poll interval: grows on 403/errors, eases back on sustained success
    c0 = _db_retry(2)
    learned = _meta_get(c0, "watch_interval")
    if c0 is not None:
        c0.close()
    if learned and learned[1] < 7200:  # reuse an interval learned safe within the last 2h
        try:
            cur = max(base, min(float(learned[0]), 300.0))
        except (ValueError, TypeError):
            pass
    ok_streak = 0

    def color(pct: float) -> str:
        return "red" if pct >= 90 else "yellow" if pct >= 70 else "green"

    def render(cached=None):
        """cached=(rows, age_s) renders the last known snapshot without touching the network —
        the instant first frame; the fetch happens on the next loop pass. The endpoint can take
        30s+ (timeout+retry), and before this the terminal stayed blank the whole time."""
        if cached is None:
            try:
                rows, _ts = _snapshot()  # network first, lock-free; persists via its own short write
            except FetchError as e:
                return Panel(Text(f"{e}\nbacking off — next try in ~{cur:.0f}s", style="red"),
                             title="cmon watch — error", border_style="red"), False
        else:
            rows = cached[0]
        con = _db_retry(5)  # None when collect holds the lock longer: show % without history
        try:
            return frame(con, rows, cached)
        finally:
            if con is not None:
                con.close()

    def frame(con, rows, cached):
        now_utc = datetime.now(UTC)
        t = Table(expand=True, header_style="bold")
        t.add_column("Window", ratio=None if show_bar else 1)
        if show_bar:
            t.add_column("Usage", ratio=1)
        t.add_column("%", justify="right")
        t.add_column("resets in", justify="right")
        t.add_column("rate", justify="right")
        t.add_column("projection", justify="right")
        proj_src = ""
        for key, lbl, pct, reset, act in rows:
            rate = _rate(con, key) if con is not None else None
            rem_h = ((datetime.fromisoformat(reset) - now_utc).total_seconds() / 3600
                     if reset else None)
            proj = "-"
            if rate and rem_h and rem_h > 0:
                p, _eta, src = _project(con, pct, rate, rem_h, now_utc, tz, key)
                proj_src = proj_src or src
                proj = f"{min(p, 999):.0f}%"
            cells = [lbl + (" ●" if act else "")]
            if show_bar:
                cells += [Text(bar(pct, 28), style=color(pct)), f"{pct:.0f}"]
            else:  # without the bar the % cell carries the color cue
                cells.append(Text(f"{pct:.0f}", style=color(pct), justify="right"))
            t.add_row(*cells, fmt_eta(reset), f"{rate:.1f}%/h" if rate else "-", proj)
        body = [t]
        if note := PROJ_NOTE_WATCH.get(proj_src):
            body.append(Text(note, style="dim"))
        now_local = now_utc.astimezone(tz)
        if cached is not None:  # no scan/burn/alerts on the cached frame: keep it instant
            body.append(Text(f"{now_local:%H:%M:%S} · cached {cached[1]:.0f}s ago · updating…",
                             style="dim"))
            return Panel(Group(*body), title="cmon watch", border_style="cyan"), True
        if con is None:
            body.append(Text(f"{now_local:%H:%M:%S} · history busy (another cmon is writing) · ^C quits",
                             style="dim"))
            return Panel(Group(*body), title="cmon watch", border_style="cyan"), True
        win = _session_window_start(rows, now_utc)
        scan_logs(con, since=win, quiet=True)
        _log_forecasts(con, rows, tz, now_utc)  # deduped internally to FORECAST_EVERY_S
        _reconcile_forecasts(con)
        _refresh_projection(con, rows, now_utc, tz, quiet=True)  # quiet: stderr would tear the TUI
        bs = _burn_summary(_burn_rows(con, win))
        if bs:
            tok, cost, mix = bs
            body.append(Text(f"burn 5h (logs): {tok / 1e6:.2f}M tok · $ {cost:.2f} · {mix}",
                             style="cyan"))
        alerts = _alerts(rows, con, tz)
        if alerts:
            body.append(Text("\n".join("⚠ " + m for m in alerts), style="bold red"))
        body.append(Text(f"{now_local:%H:%M:%S} · ~{cur:.0f}s · recording · ^C quits",
                         style="dim"))
        return Panel(Group(*body), title="cmon watch", border_style="cyan"), True

    got = _read_cache()
    if got and got[1] < 600:  # fresh enough to be an honest first frame
        panel, _ok = render(cached=got)
    else:
        panel = Panel(Text("connecting…", style="dim"), title="cmon watch", border_style="cyan")
    with Live(panel, console=Console(), screen=True, refresh_per_second=4) as live:
        try:
            while True:
                panel, ok = render()
                live.update(panel)
                if ok:
                    ok_streak += 1
                    if ok_streak >= 5 and cur > base:  # stable again → ease back toward base
                        cur = max(base, cur / 1.5)
                        remember_interval(cur)
                        ok_streak = 0
                else:  # 403/blocked/error → back off (cap 5 min), remember for next session
                    cur = min(cur * 1.8, 300.0)
                    ok_streak = 0
                    remember_interval(cur)
                # jitter breaks the exact robotic cadence Cloudflare bot-detection flags
                time.sleep(cur * random.uniform(0.85, 1.15))
        except KeyboardInterrupt:
            pass


AGENT = "com.cmon.collect"  # macOS LaunchAgent / base name of the units


def _sched_cmd() -> list[str]:
    """Command that scheduler runs. Interpreter and script absolute + --db
    absolute: independent of PATH/cwd/env, which are minimal in launchd/cron/systemd."""
    return [sys.executable, os.path.abspath(__file__), "--db", os.path.abspath(DB),
            "collect", "--alert"]


def _install_macos(cmd, secs, logdir, dry):
    from xml.sax.saxutils import escape
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{AGENT}.plist")
    args_xml = "".join(f"    <string>{escape(x)}</string>\n" for x in cmd)
    content = ('<?xml version="1.0" encoding="UTF-8"?>\n'
               '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
               '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
               '<plist version="1.0"><dict>\n'
               f'  <key>Label</key><string>{AGENT}</string>\n'
               f'  <key>ProgramArguments</key><array>\n{args_xml}  </array>\n'
               f'  <key>StartInterval</key><integer>{secs}</integer>\n'
               '  <key>RunAtLoad</key><true/>\n'
               f'  <key>StandardOutPath</key><string>{logdir}/collect.out.log</string>\n'
               f'  <key>StandardErrorPath</key><string>{logdir}/collect.err.log</string>\n'
               '</dict></plist>\n')
    if dry:
        print(f"[dry-run] would write {plist}:\n{content}[dry-run] launchctl unload/load -w {plist}")
        return
    os.makedirs(os.path.dirname(plist), exist_ok=True)  # absent on a fresh account
    with open(plist, "w", encoding="utf-8") as f:
        f.write(content)
    subprocess.run(["launchctl", "unload", plist], capture_output=True)
    r = subprocess.run(["launchctl", "load", "-w", plist], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"launchctl load failed: {r.stderr.strip()}")
    print(f"✓ LaunchAgent installed: {plist}\n  logs in {logdir}. Uninstall: cmon uninstall")


def _install_linux(cmd, interval_min, dry):
    import shlex
    import shutil
    exec_line = " ".join(shlex.quote(x) for x in cmd)
    if shutil.which("systemctl"):
        d = os.path.expanduser("~/.config/systemd/user")
        service = (f"[Unit]\nDescription=cmon collect\n\n[Service]\nType=oneshot\n"
                   f"ExecStart={exec_line}\n")
        timer = (f"[Unit]\nDescription=cmon collect timer\n\n[Timer]\nOnBootSec=2min\n"
                 f"OnUnitActiveSec={interval_min}min\nPersistent=true\n\n"
                 f"[Install]\nWantedBy=timers.target\n")
        if dry:
            print(f"[dry-run] {d}/cmon-collect.service:\n{service}\n{d}/cmon-collect.timer:\n{timer}\n"
                  "[dry-run] systemctl --user daemon-reload && enable --now cmon-collect.timer")
            return
        os.makedirs(d, exist_ok=True)
        with open(f"{d}/cmon-collect.service", "w") as f:
            f.write(service)
        with open(f"{d}/cmon-collect.timer", "w") as f:
            f.write(timer)
        subprocess.run(["systemctl", "--user", "daemon-reload"])
        r = subprocess.run(["systemctl", "--user", "enable", "--now", "cmon-collect.timer"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"systemctl failed: {r.stderr.strip()}")
        print(f"✓ systemd timer installed ({interval_min}min). View: systemctl --user list-timers")
    else:
        _cron(f"*/{interval_min} * * * * {exec_line}", dry)


def _cron(line, dry, remove=False):
    """Add/remove a crontab line marked with '# cmon'. Fallback without systemd."""
    tag = "# cmon-collect"
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    kept = [ln for ln in cur.splitlines() if tag not in ln]
    new = kept if remove else kept + [f"{line}  {tag}"]
    if dry:
        print("[dry-run] crontab would become:\n" + "\n".join(new))
        return
    subprocess.run(["crontab", "-"], input="\n".join(new) + "\n", text=True)
    print("✓ crontab updated." if not remove else "✓ entry removed from crontab.")


def _install_windows(cmd, interval_min, dry):
    # A '"' can't appear in a valid Windows path anyway; reject it rather than emit a
    # broken schtasks /tr line (secperf F5) — matches the escaped Linux/macOS install paths.
    if any('"' in x for x in cmd):
        sys.exit("Refusing to schedule: an argument contains '\"', which breaks schtasks "
                 "/tr quoting. Use a --db path without double-quotes.")
    tr = " ".join(f'"{x}"' for x in cmd)
    a = ["schtasks", "/create", "/tn", "cmon-collect", "/tr", tr,
         "/sc", "minute", "/mo", str(interval_min), "/f"]
    if dry:
        print("[dry-run] " + subprocess.list2cmdline(a))
        return
    r = subprocess.run(a, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"schtasks failed: {r.stderr.strip()}")
    print(f"✓ Task 'cmon-collect' scheduled ({interval_min}min).")


def install(args):
    """Schedule 'cmon collect --alert' on OS native scheduler. --dry-run only shows."""
    logdir = CMON_HOME
    if not args.dry_run:
        _private_dir(logdir)
    cmd = _sched_cmd()
    m = args.interval
    print(f"Scheduling every {m}min · database {os.path.abspath(DB)}\n  {' '.join(cmd)}")
    if sys.platform == "darwin":
        _install_macos(cmd, m * 60, logdir, args.dry_run)
    elif sys.platform.startswith("linux"):
        _install_linux(cmd, m, args.dry_run)
    elif sys.platform.startswith("win"):
        _install_windows(cmd, m, args.dry_run)
    else:
        sys.exit(f"OS not supported for install: {sys.platform}")
    if not args.dry_run:
        print("Background token: uses OS vault or Claude Code credentials; "
              "shell 'CLAUDE_OAUTH_TOKEN' is NOT inherited. Run 'cmon token set' if needed.")


def uninstall(args):
    """Remove scheduling created by install."""
    if sys.platform == "darwin":
        plist = os.path.expanduser(f"~/Library/LaunchAgents/{AGENT}.plist")
        subprocess.run(["launchctl", "unload", plist], capture_output=True)
        if os.path.exists(plist):
            os.remove(plist)
        print("✓ LaunchAgent removed.")
    elif sys.platform.startswith("linux"):
        import shutil
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "--now", "cmon-collect.timer"],
                           capture_output=True)
            d = os.path.expanduser("~/.config/systemd/user")
            for n in ("cmon-collect.timer", "cmon-collect.service"):
                p = f"{d}/{n}"
                if os.path.exists(p):
                    os.remove(p)
            subprocess.run(["systemctl", "--user", "daemon-reload"])
            print("✓ systemd timer removed.")
        else:
            _cron("", dry=False, remove=True)
    elif sys.platform.startswith("win"):
        subprocess.run(["schtasks", "/delete", "/tn", "cmon-collect", "/f"], capture_output=True)
        print("✓ Task removed.")
    else:
        sys.exit(f"OS not supported: {sys.platform}")


# --- doctor: what's wrong with this installation, and the fix for each item ---
DOCTOR_VERSION = 1  # schema of 'doctor --json'; additive changes keep it
DOCTOR_LOCK_WAIT_S = 2.0  # a scheduled collect holds the lock ~1 s: wait that out before calling it held
DOCTOR_TAGS = {"ok": "ok", "warn": "warn", "fail": "FAIL", "skip": "skip"}  # same columns as make doctor
UPDATE_FIX = "update cmon: uv tool upgrade cmon-cli, or make install in a fresh clone"


def _check(key: str, name: str, status: str, detail: str = "", fix: str | None = None) -> dict:
    return {"key": key, "name": name, "status": status, "detail": detail, "fix": fix}


def _doctor_token() -> dict:
    """Same resolution as 'token status'. The token itself never reaches the report, not even
    masked: assistants read this output, and the source is what tells them what to fix."""
    import time
    name = "token source found"
    try:
        src, tok, exp = _resolve_token()
    except Exception as e:
        return _check("token", name, "fail", f"token lookup failed: {_safe(e)}", "cmon token status")
    if not tok:
        return _check("token", name, "fail", "no token in CLAUDE_OAUTH_TOKEN, the OS vault or Claude Code's login",
                      "log in to Claude Code, or run: cmon token set")
    detail = src
    if exp is not None:
        left = exp / 1000 - time.time()
        if left <= 0:
            return _check("token", name, "warn", f"{src}: the access token has expired",
                          "run any prompt in Claude Code; it renews its own login")
        detail += f", expires in {_fmt_until(timedelta(seconds=left))}"
    if src.startswith("env "):
        detail += ", which scheduled collection doesn't inherit: cmon token set covers that"
    return _check("token", name, "ok", detail)


def _doctor_api(offline: bool) -> dict:
    """One fetch with the budget of 'status --live', which make doctor used before. Nothing is
    stored: a diagnosis shouldn't write history or the cache."""
    name = "usage API reachable and logged in"
    if offline:
        return _check("api", name, "skip", "--offline")
    try:
        rows = limits(fetch(retries=2, timeout=10, renew_wait=None))  # nor spend a request
    except FetchError as e:
        msg = str(e)
        if msg.startswith("403"):
            fix = f"{UPDATE_FIX} (the private endpoint may have changed)"
        elif msg.startswith(("401", "no token")) or "expired" in msg:
            fix = "run Claude Code once to log in, then: cmon token status"
        else:
            fix = "check the network connection, then run: cmon doctor"
        return _check("api", name, "fail", msg, fix)
    except Exception as e:  # a reply limits() can't read: the endpoint changed shape
        return _check("api", name, "fail", f"unexpected reply: {_safe(e)}", UPDATE_FIX)
    detail = ", ".join(f"{label} {pct:.0f}%" for _k, label, pct, _r, _a in rows)
    return _check("api", name, "ok", detail or "logged in; no limits in the reply")


def _doctor_run(cmd: list[str], raw: bool = False):
    """CompletedProcess, or None when the tool is missing or hangs. raw keeps the output as bytes."""
    try:
        return subprocess.run(cmd, capture_output=True, text=not raw, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None


def _sched_issue(argv: list[str]) -> tuple[str, str] | None:
    """(status, detail) when the scheduled command can't run or feeds another database, else
    None. A clone deleted after 'uv run cmon install' leaves a job pointing at nothing."""
    if len(argv) < 2:
        return "fail", "the scheduled command is empty"
    for path in argv[:2]:
        if os.path.isabs(path) and not os.path.exists(path):
            return "fail", f"the scheduled command points to a missing file: {path}"
    if "--db" in argv[:-1]:
        target = os.path.abspath(argv[argv.index("--db") + 1])
        if os.path.normcase(target) != os.path.normcase(os.path.abspath(DB)):  # Windows ignores case
            return "warn", f"it collects into {target}, but this cmon reads {os.path.abspath(DB)}"
    return None


def _doctor_schedule_macos(name: str) -> dict:
    import plistlib
    plist = os.path.expanduser(f"~/Library/LaunchAgents/{AGENT}.plist")
    if not os.path.exists(plist):
        return _check("schedule", name, "warn", "not scheduled", "cmon install")
    try:
        with open(plist, "rb") as f:
            data = plistlib.load(f)
        argv = [str(a) for a in data.get("ProgramArguments") or []]
    except Exception as e:
        return _check("schedule", name, "fail", f"unreadable {plist}: {_safe(e)}", "cmon install")
    r = _doctor_run(["launchctl", "print", f"gui/{os.getuid()}/{AGENT}"])
    if r is None:
        return _check("schedule", name, "warn", "could not run launchctl to check the LaunchAgent")
    if r.returncode != 0:
        return _check("schedule", name, "warn", f"{plist} exists but isn't loaded", "cmon install")
    if issue := _sched_issue(argv):
        return _check("schedule", name, *issue, fix="cmon install")
    every = data.get("StartInterval")
    return _check("schedule", name, "ok", f"LaunchAgent {AGENT}" +
                  (f", every {every // 60} min" if isinstance(every, int) and every >= 60 else ""))


def _doctor_schedule_linux(name: str) -> dict:
    import shlex
    import shutil
    timer = os.path.expanduser("~/.config/systemd/user/cmon-collect.timer")
    if shutil.which("systemctl") and os.path.exists(timer):
        r = _doctor_run(["systemctl", "--user", "is-active", "cmon-collect.timer"])
        if r is None or r.stdout.strip() != "active":
            return _check("schedule", name, "warn", "the systemd timer exists but isn't active", "cmon install")
        try:
            with open(timer.removesuffix(".timer") + ".service", encoding="utf-8") as f:
                line = next((ln for ln in f if ln.startswith("ExecStart=")), "")
            argv = shlex.split(line.removeprefix("ExecStart="))
        except (OSError, ValueError) as e:
            return _check("schedule", name, "fail", f"unreadable cmon-collect.service: {_safe(e)}", "cmon install")
        if issue := _sched_issue(argv):
            return _check("schedule", name, *issue, fix="cmon install")
        return _check("schedule", name, "ok", "systemd timer cmon-collect.timer")
    r = _doctor_run(["crontab", "-l"])
    lines = r.stdout.splitlines() if r is not None and r.returncode == 0 else []
    if line := next((ln for ln in lines if "# cmon-collect" in ln), None):
        fields = line.split("# cmon-collect")[0].split(None, 5)
        try:
            argv = shlex.split(fields[5]) if len(fields) == 6 else []
        except ValueError:
            argv = []
        if issue := _sched_issue(argv):
            return _check("schedule", name, *issue, fix="cmon install")
        return _check("schedule", name, "ok", "crontab entry # cmon-collect")
    return _check("schedule", name, "warn", "not scheduled", "cmon install")


def _schtasks_argv(raw) -> list[str] | None:
    """The task's command from `schtasks /query /xml` output, as argv, or None when it can't be read
    for sure. Bytes, because the tool may write UTF-16 or the console code page: a path decoded with
    the wrong guess would read as a deleted clone. Only UTF-16 and strict UTF-8 (ASCII included) are
    trusted. The arguments are the quoted words _install_windows wrote, which can't hold a quote."""
    import re
    from xml.sax.saxutils import unescape
    if not isinstance(raw, bytes):
        return None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    else:
        encoding = "utf-16-le" if b"\x00" in raw else "utf-8-sig"
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        return None
    m = re.search(r"<Exec>.*?<Command>(.*?)</Command>\s*(?:<Arguments>(.*?)</Arguments>)?", text, re.S)
    if not m:
        return None
    entities = {"&quot;": '"', "&apos;": "'"}
    command = unescape(m.group(1), entities).strip()
    args = unescape(m.group(2) or "", entities)
    words = [a or b for a, b in re.findall(r'"([^"]*)"|(\S+)', args)]
    return [command.strip('"'), *words] if command else None


def _doctor_schedule_windows(name: str) -> dict:
    r = _doctor_run(["schtasks", "/query", "/tn", "cmon-collect", "/xml"], raw=True)
    if r is None:
        return _check("schedule", name, "warn", "could not run schtasks to check the task")
    if r.returncode != 0:
        return _check("schedule", name, "warn", "not scheduled", "cmon install")
    argv = _schtasks_argv(r.stdout)
    if argv is None:
        return _check("schedule", name, "ok", "Task Scheduler task cmon-collect; its command couldn't be read")
    if issue := _sched_issue(argv):
        return _check("schedule", name, *issue, fix="cmon install")
    return _check("schedule", name, "ok", "Task Scheduler task cmon-collect")


def _doctor_schedule(platform: str | None = None) -> dict:
    """Looks where 'cmon install' puts the job on each OS. Not scheduled is a warning, not a
    failure: background collection is optional for the CLI alone."""
    name = "background collection scheduled"
    platform = platform or sys.platform
    if platform == "darwin":
        return _doctor_schedule_macos(name)
    if platform.startswith("linux"):
        return _doctor_schedule_linux(name)
    if platform.startswith("win"):
        return _doctor_schedule_windows(name)
    return _check("schedule", name, "skip", f"no scheduler support on {platform}")


def _doctor_schema(con) -> dict:
    name = "database schema is current"
    keep = f"nothing to do; if you may go back to an older cmon, copy {os.path.abspath(DB)} first"
    try:
        version = None
        if _table_exists(con, "meta") and "key" in _table_columns(con, "meta"):
            row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            version = row[0] if row else None
        if version is None:
            if not any(_table_exists(con, t) for t in _SCHEMA_TABLES):
                return _check("schema", name, "warn", "empty database; the next collect creates the tables",
                              "cmon collect")
            return _check("schema", name, "warn", f"no schema version; the next write migrates it to "
                          f"v{SCHEMA_VERSION}", keep)
        try:
            v = int(version)
        except (TypeError, ValueError):
            return _check("schema", name, "fail", f"invalid schema version {version!r}",
                          "restore a copy of the database, or move it aside to start a new one")
        if v > SCHEMA_VERSION:
            return _check("schema", name, "fail", f"schema v{v} is newer than this cmon reads "
                          f"(v{SCHEMA_VERSION})", UPDATE_FIX)
        if v < SCHEMA_VERSION:
            return _check("schema", name, "warn", f"schema v{v}; the next write migrates it to "
                          f"v{SCHEMA_VERSION}", keep)
        _validate_current_schema(con)
        return _check("schema", name, "ok", f"v{v}")
    except Exception as e:
        return _check("schema", name, "fail", _safe(e, 300),
                      "restore a copy of the database, or move it aside to start a new one")


def _doctor_snapshot(con) -> dict:
    name = "last snapshot is recent"
    fix = "cmon collect (prints the error, if any)" + (
        f"; background logs: {CMON_HOME}/collect.err.log" if sys.platform == "darwin" else "")
    try:
        last = con.execute("SELECT max(observed_at) FROM snapshots WHERE provider='claude'").fetchone()[0]
    except Exception:
        return _check("snapshot", name, "skip", "not checked: the schema predates this cmon")
    if last is None:
        return _check("snapshot", name, "warn", "no snapshots yet", fix)
    age = datetime.now(UTC) - last
    detail = f"{_fmt_until(age)} ago"
    if age > timedelta(minutes=GUARD_STALE_MIN):  # three missed 20-min collections, as guard reads it
        return _check("snapshot", name, "warn", detail, fix)
    return _check("snapshot", name, "ok", detail)


def _doctor_db() -> list[dict]:
    """Lock, schema and last snapshot, through one read-only connection: doctor never creates,
    migrates or writes the database, so it's safe on a file an older cmon still uses."""
    import re
    import time

    import duckdb
    lock, schema, snap = "database not locked", "database schema is current", "last snapshot is recent"
    path = os.path.abspath(DB)
    if not os.path.exists(path):
        return [_check("lock", lock, "skip", "no database yet"),
                _check("schema", schema, "skip", "no database yet"),
                _check("snapshot", snap, "warn", f"no database yet at {path}",
                       "cmon collect (cmon install schedules it)")]
    deadline = time.monotonic() + DOCTOR_LOCK_WAIT_S
    while True:
        try:
            con = duckdb.connect(path, read_only=True)
            break
        except Exception as e:
            msg = str(e)
            if not re.search(r"\block\b", msg, re.IGNORECASE):  # a word, so "block" isn't a lock
                return [_check("lock", lock, "skip", "not checked: the database doesn't open"),
                        _check("schema", schema, "fail", f"can't open {path}: {_safe(msg, 300)}",
                               f"if a newer cmon wrote it, {UPDATE_FIX}; else restore a copy of the file"),
                        _check("snapshot", snap, "skip", "not checked: the database doesn't open")]
            if time.monotonic() >= deadline:
                pid = re.search(r"PID (\d+)", msg)
                who = f"PID {pid.group(1)}" if pid else "another process"
                return [_check("lock", lock, "warn", f"held by {who}",
                               "read commands still work; it frees when that cmon watch or collect ends"),
                        _check("schema", schema, "skip", "not checked: the database is locked"),
                        _check("snapshot", snap, "skip", "not checked: the database is locked")]
            time.sleep(0.25)
    try:
        return [_check("lock", lock, "ok", "free"), _doctor_schema(con), _doctor_snapshot(con)]
    finally:
        con.close()


def _doctor_sync_dir(cfg: dict) -> dict:
    name = "sync_dir reachable"
    raw = cfg.get("sync_dir")
    if not raw:
        return _check("sync_dir", name, "skip", "not set")
    unset = "reconnect the synced folder, or: cmon config clear sync_dir"
    if not isinstance(raw, str):
        return _check("sync_dir", name, "fail", f"not a path: {raw!r}", unset)
    path = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(path):
        return _check("sync_dir", name, "fail", f"{path} is not an existing folder", unset)
    if not os.access(path, os.W_OK | os.X_OK):
        return _check("sync_dir", name, "fail", f"{path} is not writable", unset)
    return _check("sync_dir", name, "ok", path)


def _doctor_read_json(path: str) -> tuple[bool, object, str | None]:
    """(present, data, error) for a hand-edited JSON file. NaN and Infinity are refused, as
    the menu bar's decoder refuses them."""
    def refuse(token):
        raise ValueError(f"{token} is not valid JSON")
    try:
        with open(path, encoding="utf-8") as f:
            return True, json.load(f, parse_constant=refuse), None
    except FileNotFoundError:
        return False, None, None
    except json.JSONDecodeError as e:
        return True, None, f"not valid JSON: {e.msg} at line {e.lineno}, column {e.colno}"
    except RecursionError:
        return True, None, "not valid JSON: nested too deeply"
    except (OSError, UnicodeDecodeError, ValueError) as e:
        return True, None, f"unreadable: {_safe(e)}"


def _doctor_config() -> dict:
    """cmon reads a broken config.json as empty, in silence: every preference falls back to its
    default. Values are held to what 'config set' accepts."""
    name = "config.json is valid"
    present, data, err = _doctor_read_json(CONFIG)
    if not present:
        return _check("config", name, "ok", "not present; defaults apply")
    if err or not isinstance(data, dict):
        return _check("config", name, "fail", err or "not a JSON object",
                      f"fix {CONFIG}, or delete it to get the defaults")
    problems, unknown = [], sorted(k for k in data if k not in CONFIG_KEYS)
    for key in sorted(k for k in data if k in CONFIG_KEYS):
        value = data[key]
        if not isinstance(value, str) or not value:
            problems.append(f"{key}: {value!r} is not a non-empty string")
        elif key != "sync_dir":  # whether the folder exists is the sync_dir check's job
            try:
                CONFIG_VALIDATORS[key](value)
            except ValueError as e:
                problems.append(str(e))
    if problems:
        if unknown:
            problems.append(f"unknown keys, ignored: {', '.join(unknown)}")
        return _check("config", name, "fail", "; ".join(p.rstrip(".") for p in problems),
                      "cmon config set <key> <value>, or: cmon config clear <key>")
    if unknown:
        return _check("config", name, "warn", f"unknown keys, ignored: {', '.join(unknown)}",
                      f"remove them from {CONFIG}")
    return _check("config", name, "ok", f"{len(data)} preference(s)")


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_whole(v) -> bool:
    """What Swift decodes as Int: 30 and 30.0 pass, 30.5 and anything past Int64 don't."""
    if isinstance(v, float) and not (math.isfinite(v) and v.is_integer()):
        return False
    return _is_number(v) and -2 ** 63 <= v < 2 ** 63


def _is_rule(v) -> bool:
    return (isinstance(v, dict) and _finite(v.get("every_s"))
            and all(v.get(k) is None or _finite(v[k]) for k in ("reset_within_min", "usage_above_pct")))


# A Double field: json.load reads 1e400 as inf without the parse_constant hook seeing it, and
# cmon Bar's decoder refuses any number past what a Double holds, so _finite, not _is_number.
BAR_FIELDS = {  # key -> (test, what it must be), as cmon Bar's Settings decoder reads them
    "segments": (lambda v: isinstance(v, list) and all(isinstance(s, str) for s in v), "a list of strings"),
    "separator": (lambda v: isinstance(v, str), "a string"),
    "hide_empty": (lambda v: isinstance(v, bool), "true or false"),
    "reset_above_percent": (_finite, "a number"),
    "reset_within_min": (_finite, "a number"),
    "refresh": (lambda v: isinstance(v, list) and all(_is_rule(r) for r in v),
                "a list of rules, each with a number every_s"),
    "stale_minutes": (_is_whole, "a whole number"),
    "cmon": (lambda v: isinstance(v, str), "a string"),
    "watch_command": (lambda v: isinstance(v, str), "a string"),
}


def _doctor_bar() -> dict:
    """Held to cmon Bar's decoder, not just JSON syntax: a wrong type makes the app drop the
    whole file for its defaults. null and unknown keys are fine there, so they are here."""
    name = "bar.json is valid"
    path = os.path.join(CMON_HOME, "bar.json")
    fix = f"fix {path}, or delete it to get the defaults"
    present, data, err = _doctor_read_json(path)
    if not present:
        return _check("bar", name, "ok", "not present; cmon Bar writes the defaults on first run")
    if err or not isinstance(data, dict):
        return _check("bar", name, "fail", err or "not a JSON object", fix)
    problems = [f"{key} must be {want}" for key, (test, want) in BAR_FIELDS.items()
                if data.get(key) is not None and not test(data[key])]
    if problems:
        return _check("bar", name, "fail", "; ".join(problems), fix)
    return _check("bar", name, "ok")


def _doctor_lines(c: dict) -> list[str]:
    head = f"  {DOCTOR_TAGS[c['status']]:<6}{c['name']}"
    if c["status"] in ("ok", "skip"):
        return [f"{head} ({c['detail']})" if c["detail"] else head]
    lines = [head]
    if c["detail"]:
        lines.append(f"        {c['detail']}")
    if c["fix"]:
        lines.append(f"        -> {c['fix']}")
    return lines


def doctor(args):
    """Every check runs, then exit 1 if any failed. A warning is something to know about that
    doesn't stop cmon from working (no schedule, a stale snapshot, a held lock)."""
    checks = [_doctor_token(), _doctor_api(args.offline), _doctor_schedule(), *_doctor_db(),
              _doctor_sync_dir(_read_config()), _doctor_config(), _doctor_bar()]
    failed = sum(c["status"] == "fail" for c in checks)
    warned = sum(c["status"] == "warn" for c in checks)
    if args.json:
        print(json.dumps({"version": DOCTOR_VERSION, "ok": not failed, "checks": checks}, indent=2))
    else:
        for c in checks:
            print("\n".join(_doctor_lines(c)))
        notes = f"{warned} warning(s)" if warned else ""
        if failed:
            print(f"\n{failed} problem(s) found" + (f", {notes}." if notes else "."))
        else:
            print(f"\nNo problems, {notes}." if notes else "\nAll good.")
    if failed:
        sys.exit(1)


def main():
    p = argparse.ArgumentParser(
        prog="cmon", description=__doc__.splitlines()[0],
        epilog="Token: env CLAUDE_OAUTH_TOKEN → OS vault (cmon token set) → "
               "Claude Code credentials. See 'cmon token --help'.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", help="DuckDB database path (overrides CMON_DB)")
    sub = p.add_subparsers(dest="cmd", required=True)
    pn = sub.add_parser("now", help="current usage + reset + rate/projection (--advice for pacing tips)")
    pn.add_argument("--advice", action="store_true",
                    help="append pacing tips: per-window targets, model mix, Claude Sonnet advice")
    pn.add_argument("--no-ai", action="store_true", help="with --advice: local projections only, skip Claude")
    ps = sub.add_parser("status", help="single line for statusline/tmux/prompt (reads local cache)")
    ps.add_argument("--live", action="store_true", help="query API instead of local cache")
    ps.add_argument("--json", action="store_true", help="versioned JSON for the menu bar/scripts")
    pg = sub.add_parser("guard", help="exit 1 if a window is at or above --max percent, 3 if there's no fresh "
                                      "data, else 0 (reads local cache; for scripts and Claude Code hooks)")
    pg.add_argument("--window", default="session",
                    help="window to check: session (default; alias 5h), weekly_all (alias weekly) or a "
                         "scoped model such as fable")
    pg.add_argument("--max", type=_guard_number(100), required=True, metavar="N",
                    help="percent at which the guard fails (exit 1)")
    pg.add_argument("--stale-min", type=_guard_number(), default=GUARD_STALE_MIN, metavar="MIN",
                    help=f"cache older than MIN minutes counts as no data (exit 3; default {GUARD_STALE_MIN})")
    pg.add_argument("-q", "--quiet", action="store_true", help="no explanation on stderr")
    pg.add_argument("--json", action="store_true",
                    help="print {window, percent, max, resets_at, age_s, result} on stdout")
    sub.add_parser("statusline", help="line for Claude Code's statusLine: plan from the local cache plus this "
                                      "session's cost and points (reads its JSON on stdin; never the API or DB)")
    ptr = sub.add_parser("trends", help="consumption history: per-label summary + per-cycle peaks/anomaly")
    ptr.add_argument("--since", help="filter the summary from '24h', '7d' or ISO date")
    ptr.add_argument("--json", action="store_true", help="JSON output of the summary")
    ptr.add_argument("--scoreboard", action="store_true",
                     help=f"per weekly cycle (last {SCOREBOARD_CYCLES}): peak, percent left at the reset, hours "
                          "the 5h window sat at 100 percent and 5h cycles that reached it, instead of the "
                          "summary (--json prints a list; --since doesn't apply)")
    pb = sub.add_parser("burn", help="tokens & estimated US$ from local Claude Code logs")
    pb.add_argument("--by", choices=["model", "surface", "day", "project", "session", "device"],
                    help="group by model (default), surface (terminal/vscode/app/sdk), day, project, session or "
                         "device (see 'cmon sync')")
    pb.add_argument("--since",
                    help="window: '24h', '7d', '30d' (default; with --plan, the current cycle), ISO date, "
                         "or 'all' for everything")
    pb.add_argument("--surface", metavar="CLIENT",
                    help="only these clients, comma-separated: terminal, vscode, app, sdk or a raw entrypoint")
    pb.add_argument("--device", metavar="NAME", help="only these devices, comma-separated (see 'cmon sync')")
    pb.add_argument("--plan", nargs="?", const="weekly_all", metavar="WINDOW",
                    help="also split the official percent of WINDOW across groups: weekly (default), 5h, "
                         "or a scoped model such as fable")
    pb.add_argument("--json", action="store_true", help="JSON output")
    pb.add_argument("--all-accounts", action="store_true",
                    help="include Claude Desktop sessions not tied to the terminal's account")
    pb.add_argument("--cache", action="store_true",
                    help="cache efficiency instead of totals: hit rate, cache rewritten after more than 1h "
                         "idle by project and session, and /compact candidates (estimate; not with --by "
                         "or --plan)")
    psy = sub.add_parser("sync", help="exchange usage rows with your other devices through a synced folder "
                                      "('cmon config set sync_dir …'); 'collect' does it by itself once set")
    psy.add_argument("--dir", help="sync folder for this run (default: config sync_dir)")
    sub.add_parser("keepalive", help="send one small Haiku request now, which opens a 5h window if none is running "
                                     "('cmon config set keepalive on' does this by itself)")
    pc = sub.add_parser("collect", help="save 1 snapshot to database")
    pc.add_argument("--force", action="store_true", help="save even with recent snapshot (bypass dedup)")
    pc.add_argument("--alert", action="store_true",
                    help="alerts (stderr + desktop notification + CMON_HOOK): rate hits 100%% "
                         "before reset, a window is within its lead of resetting "
                         "(CMON_ALERT_LEAD / CMON_ALERT_LEAD_WEEKLY min), or it reached a percent "
                         "set in config alert_at")
    pw = sub.add_parser("watch", help="live TUI with current usage, recording each read (Ctrl-C quits)")
    pw.add_argument("-n", "--interval", type=int, default=75, help="seconds between updates (default 75)")
    pw.add_argument("-u", "--usage", action="store_true", help="show the Usage bar column")
    pwa = sub.add_parser("wait", help="block until window resets (or --at N%%), then notify")
    pwa.add_argument("--window", default="session", help="window to watch (default session = 5h; e.g., weekly_all)")
    pwa.add_argument("--at", type=float, help="instead of reset, wait for usage to reach N%%")
    pwa.add_argument("-n", "--interval", type=int, default=60, help="seconds between checks (default 60)")
    pbt = sub.add_parser("backtest", help="score past projections against what actually happened")
    pbt.add_argument("--since", help="only forecasts made after '24h', '7d' or an ISO date")
    pbt.add_argument("--replay", action="store_true",
                     help="score the existing history instead of live forecasts: rebuilds each "
                          "past prediction from the data available back then (no waiting)")
    pbt.add_argument("--json", action="store_true", help="JSON output")
    ptu = sub.add_parser("tune", help="fit the projection's parameters to your own history")
    ptu.add_argument("--show", action="store_true", help="print the active parameters and exit")
    ptu.add_argument("--reset", action="store_true", help="restore the built-in defaults")
    pin = sub.add_parser("install", help="schedule 'collect --alert' on OS scheduler (background collection)")
    pin.add_argument("-i", "--interval", type=int, default=20, help="minutes between collections (default 20)")
    pin.add_argument("--dry-run", action="store_true", help="show what it would do, don't install")
    sub.add_parser("uninstall", help="remove scheduling created by install")
    pdr = sub.add_parser("doctor", help="check token, API, background collection, database, sync_dir and "
                                        "settings files; each problem comes with its fix (exit 1 if any fails)")
    pdr.add_argument("--offline", action="store_true", help="skip the one API call")
    pdr.add_argument("--json", action="store_true", help="{version, ok, checks[]} for assistants and scripts")
    pim =sub.add_parser("import", help="merge history from other cmon databases (e.g. old ./usage.duckdb)")
    pim.add_argument("paths", nargs="+", metavar="PATH", help="source .duckdb files (opened read-only)")
    pp = sub.add_parser("plot", help="generate charts -> PNG (trajectory, pace-vs-target, burn)")
    pp.add_argument("-o", "--out", default=None,
                    help="PNG path (default: usage_YYMMDD_HHMMSS.png)")
    pp.add_argument("--since", default="30d",
                    help="burn panel window: '24h', '7d', '30d' (default), ISO date, or 'all'")

    pt = sub.add_parser("token", help="manage OAuth token securely (cross-platform)",
                        description="Stores token in OS native vault (Keychain on macOS, "
                                    "Credential Manager on Windows, Secret Service on Linux).")
    ta = pt.add_subparsers(dest="action", required=True)
    ta.add_parser("set", help="save token to OS vault (hidden input; accepts pipe)")
    ta.add_parser("status", help="show token source, masked")
    ta.add_parser("clear", help="remove saved token from vault")

    pcfg = sub.add_parser("config", help="manage persisted user preferences (~/.cmon/config.json)",
                          description="Currently supports: timezone (used to display timestamps "
                                      "locally instead of UTC), quiet_hours (hours projections skip), "
                                      "keepalive (on: open a new 5h window when the last one ends), "
                                      "sync_dir (folder shared with your other devices), device_name "
                                      "(this machine's label there) and alert_at (percents that "
                                      "'collect --alert' notifies at, e.g. 'session=80,95 weekly=90').")
    cfa = pcfg.add_subparsers(dest="action", required=True)
    cfset = cfa.add_parser("set", help="set a preference")
    cfset.add_argument("key", choices=sorted(CONFIG_KEYS))
    cfset.add_argument("value", help="e.g. an IANA timezone name for 'timezone' (America/Sao_Paulo, UTC...)")
    cfget = cfa.add_parser("get", help="show a persisted preference")
    cfget.add_argument("key", choices=sorted(CONFIG_KEYS))
    cfa.add_parser("list", help="show all persisted preferences")
    cfclr = cfa.add_parser("clear", help="remove a preference (or --all)")
    cfclr.add_argument("key", nargs="?", choices=sorted(CONFIG_KEYS))
    cfclr.add_argument("--all", action="store_true", help="remove every persisted preference")

    args = p.parse_args()
    if _ENV_ERRORS and args.cmd != "guard":  # guard reports it as no data: its exit 1 means "over"
        sys.exit(f"cmon: {'; '.join(_ENV_ERRORS)}.")
    if args.db:
        global DB
        DB = args.db
    if args.cmd == "token":
        {"set": token_set, "status": token_status, "clear": token_clear}[args.action](args)
        return
    if args.cmd == "config":
        {"set": config_set, "get": config_get, "list": config_list,
         "clear": config_clear}[args.action](args)
        return
    try:
        {"now": now, "status": status, "guard": guard, "statusline": statusline, "trends": trends,
         "collect": collect,
         "burn": burn, "watch": watch, "wait": wait, "plot": plot,
         "backtest": backtest, "tune": tune, "install": install,
         "uninstall": uninstall, "import": import_db, "keepalive": keepalive, "sync": sync,
         "doctor": doctor}[args.cmd](args)
    except FetchError as e:
        sys.exit(f"cmon: {e}")


if __name__ == "__main__":
    main()
