"""Claude Code token-budget checker.

Ports the five functions from ``check-claude-limit.sh``:
detect_tier, check_oauth, check_local, check_token_budget,
claude_budget_sufficient.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mr_overkill.budget import budget_sufficient
from mr_overkill.cli_env import agent_api_key
from mr_overkill.models import BudgetScope, BudgetStatus

logger = logging.getLogger(__name__)

def _sum_usage(usage: dict[str, int]) -> float:
    """Sum token usage with approximate rate-limit weights.

    Anthropic rate limits weight cache tokens differently:
    cache_creation ~0.25x, cache_read ~0.08x of full token cost.
    Returns float to avoid per-entry truncation; caller should round once.
    """
    return (
        usage.get("input_tokens", 0)
        + usage.get("output_tokens", 0)
        + usage.get("cache_creation_input_tokens", 0) * 0.25
        + usage.get("cache_read_input_tokens", 0) * 0.08
    )


# Approximate 5-hour token limits per tier.
# Derived from comparing local weighted-token sums against OAuth utilization
# percentages (e.g. 5.4M weighted tokens ≈ 60% → ~9-10M limit for max5).
# These are best-effort estimates; the authoritative value comes from OAuth.
_TIER_LIMITS: dict[str, int] = {
    "pro": 2_000_000,
    "max5": 10_000_000,
    "max20": 40_000_000,
}

_TIER_MAP: dict[str, str] = {
    "default": "pro",
    "default_claude_max_20x": "max20",
    "default_claude_max_5x": "max5",
}


# The gate runs before every agent call, so reuse a reading this recent
# instead of asking the usage API again.
_FRESH_FOR = timedelta(minutes=2)
# How long to leave the usage API alone after it answers 429.
_RATE_LIMIT_PAUSE = timedelta(minutes=5)
# Past this age a cached reading may be well below the real usage.
_STALE_AFTER = timedelta(minutes=30)

#: Reported in place of a tier that could not be determined.
UNKNOWN_TIER = "unknown"


def detect_tier(
    telemetry_dir: Path | None = None, *, warn: bool = True
) -> str | None:
    """Read rateLimitTier from Claude Code telemetry files.

    Returns ``'pro'``, ``'max5'``, ``'max20'``, or ``None`` when the tier
    cannot be determined.

    Pass ``warn=False`` from callers that only use the tier as a display
    label.  The warning below says the budget cannot be sized, which is only
    true where the tier is a denominator; on the OAuth path it is noise, and
    the budget gate re-checks per agent invocation, so it repeats.

    ``None`` rather than a default on purpose.  This value is only ever used
    as the denominator of a usage percentage, so guessing it does not degrade
    gracefully: guessing ``pro`` for a max20 account reports 995% where the
    truth is 49%, and the run blocks on a budget it has not used.  Telemetry
    formats change — ``user_attributes`` disappeared from the files once
    already — so not knowing has to be sayable.
    """
    if telemetry_dir is None:
        telemetry_dir = Path.home() / ".claude" / "telemetry"

    if not telemetry_dir.is_dir():
        logger.debug("No telemetry directory at %s — tier unknown.", telemetry_dir)
        return None

    best_ts = ""
    best_tier = ""

    for f in telemetry_dir.glob("*.json"):
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue

        # Try whole-file JSON first (pretty-printed), fall back to JSONL.
        try:
            entries = [json.loads(text)]
        except json.JSONDecodeError:
            entries = []
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

        for data in entries:
            if not isinstance(data, dict):
                continue
            event_data = data.get("event_data")
            if not isinstance(event_data, dict):
                continue

            ua = event_data.get("user_attributes")
            if isinstance(ua, str):
                try:
                    ua = json.loads(ua)
                except json.JSONDecodeError:
                    continue
            if not isinstance(ua, dict):
                continue

            tier_raw = ua.get("rateLimitTier", "")
            if not tier_raw:
                continue

            ts = str(
                event_data.get("client_timestamp")
                or event_data.get("timestamp")
                or ""
            )
            if ts >= best_ts:
                best_ts = ts
                best_tier = str(tier_raw)

    if not best_tier:
        # Debug, not a warning: the only caller that sizes a limit with this
        # is check_local(), which logs its own accurate message when the
        # missing tier actually costs it a percentage.
        logger.debug(
            "No rateLimitTier found in %s — cannot size the token limit.",
            telemetry_dir,
        )
        return None
    tier = _TIER_MAP.get(best_tier)
    if tier is None and warn:
        logger.warning(
            "Unrecognised rateLimitTier %r — cannot size the token limit.",
            best_tier,
        )
    return tier


def check_oauth() -> BudgetStatus | None:
    """Try OAuth-based budget check via macOS Keychain.

    Returns ``None`` on any failure (not macOS, no credentials, API error).
    """
    try:
        result = subprocess.run(
            [
                "security", "find-generic-password",
                "-s", "Claude Code-credentials", "-w",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0 or not result.stdout.strip():
            logger.debug("OAuth: keychain access failed (rc=%d)", result.returncode)
            return None

        creds = json.loads(result.stdout.strip())
        token = creds.get("claudeAiOauth", {}).get("accessToken")
        if not token:
            logger.debug("OAuth: no access token in credentials")
            return None

        resp = subprocess.run(
            [
                "curl",
                "-s",
                "--max-time",
                "10",
                "https://api.anthropic.com/api/oauth/usage",
                "-H",
                f"Authorization: Bearer {token}",
                "-H",
                "anthropic-beta: oauth-2025-04-20",
                "-w",
                "\n%{http_code}",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        body, _, http_status = resp.stdout.rpartition("\n")
        if http_status.strip() == "429":
            # Checked before the body, which may be empty or not JSON.
            logger.debug("OAuth: usage lookup rate-limited (HTTP 429)")
            _pause_usage_lookup()
            return None
        if resp.returncode != 0 or not body.strip():
            logger.debug("OAuth: API request failed (rc=%d)", resp.returncode)
            return None

        data = json.loads(body)
        if not isinstance(data, dict):
            logger.debug("OAuth: unexpected response shape")
            return None

        # Check for API error response (e.g. rate_limit_error)
        if "error" in data:
            err = data["error"]
            if not isinstance(err, dict):
                err = {"message": err}
            if err.get("type") == "rate_limit_error":
                # The usage lookup is limited, not Claude itself.
                # check_token_budget() reports it once it knows whether a
                # cached reading covers for it.
                logger.debug("OAuth: usage lookup rate-limited")
                _pause_usage_lookup()
                return None
            logger.warning(
                "OAuth: API error — %s: %s",
                err.get("type", "unknown"),
                err.get("message", ""),
            )
            return None

        five_hour = data.get("five_hour", {})
        utilization = five_hour.get("utilization")
        if utilization is None:
            logger.debug("OAuth: no utilization in response")
            return None

        # Only a label here: OAuth reports utilization directly, so an
        # unknown tier costs nothing on this path — hence warn=False.
        tier = detect_tier(warn=False) or UNKNOWN_TIER
        seven_day = data.get("seven_day")

        return BudgetStatus(
            five_hour_used_pct=round(utilization),
            seven_day_used_pct=round(seven_day["utilization"]) if seven_day else None,
            tokens_used=0,
            mode="oauth",
            tier=tier,
            resets_at=five_hour.get("resets_at"),
            seven_day_resets_at=seven_day.get("resets_at") if seven_day else None,
            estimated=False,
            fetched_at=datetime.now(tz=UTC).isoformat(),
        )
    except (
        subprocess.TimeoutExpired,
        json.JSONDecodeError,
        KeyError,
        OSError,
    ) as exc:
        logger.debug("OAuth: %s", exc)
        return None


def check_local(projects_dir: Path | None = None) -> BudgetStatus:
    """Estimate budget from local JSONL session logs.

    Scans files modified in the last 5 hours, sums token usage
    (deduplicating by message.id), and calculates percentage.

    ``five_hour_used_pct`` is ``None`` when tokens were used but the tier —
    and so the limit to measure them against — could not be determined.  A
    percentage from a guessed limit is worse than no percentage at all:
    ``budget_sufficient`` treats ``None`` as "assume OK", where a wrong number
    blocks the run outright.
    """
    tier = detect_tier()
    limit = _TIER_LIMITS.get(tier) if tier else None

    if projects_dir is None:
        projects_dir = Path.home() / ".claude" / "projects"

    cutoff = datetime.now(tz=UTC) - timedelta(hours=5)

    # Find JSONL files modified in the last 5 hours
    total_tokens: float = 0
    seen_ids: dict[str, dict[str, int]] = {}  # message_id → usage dict

    if projects_dir.is_dir():
        for jsonl_file in projects_dir.rglob("*.jsonl"):
            try:
                stat = jsonl_file.stat()
                mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
                if mtime < cutoff:
                    continue

                for line in jsonl_file.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    if entry.get("type") != "assistant":
                        continue

                    ts = entry.get("timestamp", "")
                    if ts < cutoff.strftime("%Y-%m-%dT%H:%M:%S"):
                        continue

                    message = entry.get("message", {})
                    usage = message.get("usage")
                    if not usage:
                        continue

                    msg_id = message.get("id", "")
                    if msg_id:
                        seen_ids[msg_id] = usage
                    else:
                        total_tokens += _sum_usage(usage)
            except OSError:
                continue

    # Sum deduplicated usage
    for usage in seen_ids.values():
        total_tokens += _sum_usage(usage)

    pct: int | None
    if total_tokens <= 0:
        # Nothing used needs no denominator.
        pct = 0
    elif limit:
        pct = int(total_tokens) * 100 // limit
    else:
        pct = None

    if pct is None:
        logger.warning(
            "Local estimate unavailable: %d weighted tokens over %d "
            "deduplicated messages, but no tier to size the limit against.",
            int(total_tokens),
            len(seen_ids),
        )
    else:
        logger.info(
            "Local estimate: %d%% (%d weighted tokens / %s limit, "
            "tier=%s, %d deduplicated messages)",
            pct,
            int(total_tokens),
            limit if limit else "unknown",
            tier or UNKNOWN_TIER,
            len(seen_ids),
        )

    return BudgetStatus(
        five_hour_used_pct=pct,
        seven_day_used_pct=None,
        tokens_used=int(total_tokens),
        mode="local",
        tier=tier or UNKNOWN_TIER,
        resets_at=None,
        seven_day_resets_at=None,
        estimated=True,
    )


_CACHE_PATH = Path.home() / ".cache" / "mr-overkill" / "claude-budget.json"


def _save_cache(status: BudgetStatus) -> None:
    """Persist a successful OAuth result to disk."""
    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(
            json.dumps(dataclasses.asdict(status)), encoding="utf-8",
        )
    except OSError:
        pass


def _load_cache() -> BudgetStatus | None:
    """Load the last successful OAuth result from disk.

    Returns ``None`` if both cached windows have expired.
    """
    try:
        data = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        now = datetime.now(tz=UTC)
        # Clear stale 5-hour data if that window has already reset.
        resets_at = data.get("resets_at")
        if not resets_at or now > datetime.fromisoformat(resets_at):
            data["five_hour_used_pct"] = None
            data["resets_at"] = None
        # Clear stale 7-day data if that window has already reset.
        seven_day_ra = data.get("seven_day_resets_at")
        if not seven_day_ra or now > datetime.fromisoformat(seven_day_ra):
            data["seven_day_used_pct"] = None
            data["seven_day_resets_at"] = None
        # Nothing useful remains.
        five_gone = data.get("five_hour_used_pct") is None
        seven_gone = data.get("seven_day_used_pct") is None
        if five_gone and seven_gone:
            return None
        data["mode"] = "cached"
        data["estimated"] = True
        for key in ("five_hour_used_pct", "seven_day_used_pct", "tokens_used"):
            val = data.get(key)
            if val is not None:
                data[key] = int(val)
        return BudgetStatus(**data)
    except (OSError, json.JSONDecodeError, TypeError, KeyError, ValueError):
        return None


def _age(timestamp: str | None) -> timedelta | None:
    """Time since *timestamp*, or ``None`` if missing, invalid or in the future."""
    if not timestamp:
        return None
    try:
        age = datetime.now(tz=UTC) - datetime.fromisoformat(timestamp)
    except (TypeError, ValueError):
        return None
    return age if age >= timedelta(0) else None


def _describe_age(age: timedelta | None) -> str:
    if age is None:
        return "of unknown age"
    minutes = int(age.total_seconds() // 60)
    return f"from {minutes} min ago" if minutes else "from under a minute ago"


def _pause_path() -> Path:
    return _CACHE_PATH.with_name("claude-usage-rate-limited-at")


def _pause_usage_lookup() -> None:
    """Record a 429 on disk, so other overkill processes back off too."""
    try:
        path = _pause_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(datetime.now(tz=UTC).isoformat(), encoding="utf-8")
    except OSError:
        pass


def _usage_lookup_paused() -> bool:
    try:
        age = _age(_pause_path().read_text(encoding="utf-8").strip())
    except (OSError, UnicodeDecodeError):
        return False
    return age is not None and age < _RATE_LIMIT_PAUSE


def _is_stale(age: timedelta | None) -> bool:
    return age is None or age > _STALE_AFTER


def _log_cached_use(cached: BudgetStatus) -> None:
    """Say which cached reading is used; warn only if it may be out of date."""
    age = _age(cached.fetched_at)
    stale = _is_stale(age)
    logger.log(
        logging.WARNING if stale else logging.INFO,
        "Usage lookup %s; using the reading %s (%d%% used).%s",
        "rate-limited" if _usage_lookup_paused() else "unavailable",
        _describe_age(age),
        cached.five_hour_used_pct,
        " Actual usage may be higher." if stale else "",
    )


def check_token_budget() -> BudgetStatus:
    """Get Claude budget status.

    Priority: recent OAuth reading → OAuth → max(cached OAuth, local) for 5h
    → local JSONL.  OAuth is skipped for a while after it answers 429.
    """
    if agent_api_key("claude"):
        return BudgetStatus(
            five_hour_used_pct=None, seven_day_used_pct=None, tokens_used=0,
            mode="apikey", tier="", resets_at=None,
        )
    cached = _load_cache()
    if cached is not None and cached.five_hour_used_pct is not None:
        age = _age(cached.fetched_at)
        if age is not None and age < _FRESH_FOR:
            logger.debug("Reusing the usage reading %s.", _describe_age(age))
            return dataclasses.replace(cached, mode="oauth", estimated=False)

    result = None if _usage_lookup_paused() else check_oauth()
    if result is not None:
        _save_cache(result)
        # Run local estimate for calibration only when debug logging is active;
        # check_local() does a full rglob scan which is too expensive for the
        # normal OAuth fast path.
        if logger.isEnabledFor(logging.DEBUG):
            try:
                local = check_local()
                if local.five_hour_used_pct is not None:
                    logger.debug(
                        "Budget calibration: oauth=%d%% local=%d%% "
                        "(diff=%+dpp, %d weighted tokens, tier=%s)",
                        result.five_hour_used_pct or 0,
                        local.five_hour_used_pct,
                        (local.five_hour_used_pct) - (result.five_hour_used_pct or 0),
                        local.tokens_used,
                        local.tier,
                    )
            except Exception:
                logger.debug("Calibration check_local() failed", exc_info=True)
        return result

    # The lookup can take seconds; a cached window may have reset meanwhile.
    cached = _load_cache()
    if (
        cached is not None
        and cached.five_hour_used_pct is not None
        and detect_tier(warn=False) is None
    ):
        # check_local() reads every recent session log, and without a tier it
        # could not turn the total into a percentage to compare anyway.
        _log_cached_use(cached)
        return cached

    if _usage_lookup_paused() and (
        cached is None or cached.five_hour_used_pct is None
    ):
        logger.warning(
            "Usage lookup rate-limited and no cached 5-hour reading; falling "
            "back to local logs. Claude itself is not necessarily limited.",
        )
    local = check_local()

    if cached is not None:
        age = _age(cached.fetched_at)
        # The weekly figure always comes from the cache, and it gates runs too.
        weekly_level = (
            logging.WARNING
            if cached.seven_day_used_pct is not None and _is_stale(age)
            else logging.INFO
        )
        if cached.five_hour_used_pct is not None:
            # Prefer the higher of the two, so a stale cache cannot
            # under-report.  Only when the local estimate has a percentage at
            # all: without a known tier it has no denominator, and letting it
            # win then would replace a real reading with a guess — which is
            # how a 44% cache once became a 995% refusal.
            if (
                local.five_hour_used_pct is not None
                and local.five_hour_used_pct > cached.five_hour_used_pct
            ):
                logger.log(
                    weekly_level,
                    "Using cached OAuth budget data %s, 5-hour usage raised "
                    "from %d%% to the higher local estimate of %d%%.",
                    _describe_age(age),
                    cached.five_hour_used_pct,
                    local.five_hour_used_pct,
                )
                # tokens_used marks the 5-hour figure as a local estimate;
                # budget_report relies on it.
                return dataclasses.replace(
                    cached,
                    five_hour_used_pct=local.five_hour_used_pct,
                    tokens_used=local.tokens_used,
                )
            _log_cached_use(cached)
            return cached
        # 5-hour expired but 7-day still valid — merge 7-day into local.
        logger.log(
            weekly_level,
            "Cached OAuth 5-hour expired; using local estimate "
            "with cached 7-day data %s.",
            _describe_age(age),
        )
        return dataclasses.replace(
            local,
            seven_day_used_pct=cached.seven_day_used_pct,
            seven_day_resets_at=cached.seven_day_resets_at,
        )

    return local


def claude_budget_sufficient(
    scope: BudgetScope,
    status: BudgetStatus | None = None,
) -> bool:
    """Go/no-go for Claude at the given scope."""
    if status is None:
        status = check_token_budget()
    return budget_sufficient(scope, status)
