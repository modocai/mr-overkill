"""Tests for Claude budget checker."""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mr_overkill.budget import BudgetScope, budget_sufficient
from mr_overkill.budget.claude import (
    UNKNOWN_TIER,
    _load_cache,
    _save_cache,
    check_local,
    check_token_budget,
    detect_tier,
)
from mr_overkill.models import BudgetStatus


class TestDetectTier:
    def test_no_telemetry_dir(self, tmp_path: Path) -> None:
        # Not "pro". Defaulting to the smallest plan turns "I don't know"
        # into a 995% reading on a max20 account.
        assert detect_tier(tmp_path / "nonexistent") is None

    def test_empty_telemetry_dir(self, tmp_path: Path) -> None:
        telemetry = tmp_path / "telemetry"
        telemetry.mkdir()
        assert detect_tier(telemetry) is None

    def test_telemetry_without_the_key(self, tmp_path: Path) -> None:
        """Regression: the shape the telemetry actually has now.

        ``user_attributes`` stopped appearing in these files, which is what
        made every lookup miss and every account look like ``pro``.
        """
        telemetry = tmp_path / "telemetry"
        telemetry.mkdir()
        (telemetry / "1p_failed_events.abc.json").write_text(
            json.dumps({
                "event_type": "ClaudeCodeInternalEvent",
                "event_data": {
                    "event_name": "tengu_event_loop_stall",
                    "client_timestamp": "2026-08-28T01:16:18.117Z",
                    "model": "claude-opus-5",
                    "auth": {"account_uuid": "f0689dd4"},
                },
            })
        )
        assert detect_tier(telemetry) is None

    def test_missing_tier_does_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """check_local() owns the warning for a missing tier, not this.

        Warning here too meant saying the same thing twice per agent
        invocation, and this version of it was wrong on the only path it
        fires from: the local estimate runs because OAuth already failed.
        """
        telemetry = tmp_path / "telemetry"
        telemetry.mkdir()

        with caplog.at_level("WARNING", logger="mr_overkill.budget.claude"):
            assert detect_tier(telemetry) is None

        assert caplog.records == []

    def test_unrecognised_tier_value(self, tmp_path: Path) -> None:
        # A plan the map has never heard of — "team", say — is not "pro".
        telemetry = tmp_path / "telemetry"
        telemetry.mkdir()
        (telemetry / "event.json").write_text(
            json.dumps({
                "event_data": {
                    "client_timestamp": "2026-01-01T00:00:00Z",
                    "user_attributes": {"rateLimitTier": "some_new_plan"},
                }
            })
        )
        assert detect_tier(telemetry) is None

    def test_pro_tier(self, tmp_path: Path) -> None:
        # The plain "default" plan is Pro. It used to resolve through the
        # catch-all rather than the map, so removing the catch-all dropped it.
        telemetry = tmp_path / "telemetry"
        telemetry.mkdir()
        (telemetry / "event.json").write_text(
            json.dumps({
                "event_data": {
                    "client_timestamp": "2025-01-01T00:00:00Z",
                    "user_attributes": {"rateLimitTier": "default"},
                }
            })
        )
        assert detect_tier(telemetry) == "pro"

    def test_max5_tier(self, tmp_path: Path) -> None:
        telemetry = tmp_path / "telemetry"
        telemetry.mkdir()
        (telemetry / "event.json").write_text(
            json.dumps({
                "event_data": {
                    "client_timestamp": "2025-01-01T00:00:00Z",
                    "user_attributes": json.dumps({
                        "rateLimitTier": "default_claude_max_5x"
                    }),
                }
            })
        )
        assert detect_tier(telemetry) == "max5"

    def test_max20_tier(self, tmp_path: Path) -> None:
        telemetry = tmp_path / "telemetry"
        telemetry.mkdir()
        (telemetry / "event.json").write_text(
            json.dumps({
                "event_data": {
                    "client_timestamp": "2025-01-01T00:00:00Z",
                    "user_attributes": {
                        "rateLimitTier": "default_claude_max_20x"
                    },
                }
            })
        )
        assert detect_tier(telemetry) == "max20"

    def test_picks_most_recent(self, tmp_path: Path) -> None:
        telemetry = tmp_path / "telemetry"
        telemetry.mkdir()
        # Older event: max5
        (telemetry / "old.json").write_text(
            json.dumps({
                "event_data": {
                    "client_timestamp": "2025-01-01T00:00:00Z",
                    "user_attributes": json.dumps({
                        "rateLimitTier": "default_claude_max_5x"
                    }),
                }
            })
        )
        # Newer event: max20
        (telemetry / "new.json").write_text(
            json.dumps({
                "event_data": {
                    "client_timestamp": "2025-06-01T00:00:00Z",
                    "user_attributes": json.dumps({
                        "rateLimitTier": "default_claude_max_20x"
                    }),
                }
            })
        )
        assert detect_tier(telemetry) == "max20"


class TestCheckLocal:
    def test_no_projects_dir(self, tmp_path: Path) -> None:
        status = check_local(tmp_path / "nonexistent")
        assert status.mode == "local"
        assert status.five_hour_used_pct == 0
        assert status.tokens_used == 0
        assert status.estimated is True

    def test_empty_projects_dir(self, tmp_path: Path) -> None:
        projects = tmp_path / "projects"
        projects.mkdir()
        status = check_local(projects)
        assert status.five_hour_used_pct == 0
        assert status.tokens_used == 0


class TestLocalEstimateWithoutATier:
    """Without a tier there is no denominator, so there is no percentage."""

    def _session(self, projects: Path, weighted_tokens: int) -> None:
        session = projects / "proj" / "session.jsonl"
        session.parent.mkdir(parents=True)
        session.write_text(json.dumps({
            "type": "assistant",
            "timestamp": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S"),
            "message": {
                "id": "msg_1",
                "usage": {"input_tokens": weighted_tokens, "output_tokens": 0},
            },
        }))

    def test_tokens_used_but_no_tier_reports_no_percentage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "mr_overkill.budget.claude.detect_tier", lambda *a, **k: None
        )
        projects = tmp_path / "projects"
        self._session(projects, 19_909_525)

        status = check_local(projects)

        # The incident: this used to be 995%, from a limit nobody verified.
        assert status.five_hour_used_pct is None
        assert status.tokens_used == 19_909_525
        assert status.tier == UNKNOWN_TIER

    def test_no_tokens_still_reports_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Nothing used needs no denominator, so an unknown tier costs nothing.
        monkeypatch.setattr(
            "mr_overkill.budget.claude.detect_tier", lambda *a, **k: None
        )
        projects = tmp_path / "projects"
        projects.mkdir()

        assert check_local(projects).five_hour_used_pct == 0

    def test_budget_gate_treats_no_percentage_as_go(self) -> None:
        # budget_sufficient's existing "no data — assume OK" branch is what
        # makes returning None safe rather than merely honest.
        status = BudgetStatus(
            five_hour_used_pct=None, seven_day_used_pct=None, tokens_used=1,
            mode="local", tier=UNKNOWN_TIER, resets_at=None, estimated=True,
        )
        assert budget_sufficient(BudgetScope.MICRO, status) is True


class TestCachedOAuthMerge:
    """A cached OAuth reading is real data; the local estimate may not be."""

    _CACHED = BudgetStatus(
        five_hour_used_pct=44, seven_day_used_pct=49, tokens_used=0,
        mode="oauth", tier="pro", resets_at=None, estimated=False,
    )

    def _run(
        self, local: BudgetStatus, monkeypatch: pytest.MonkeyPatch
    ) -> BudgetStatus:
        monkeypatch.setattr(
            "mr_overkill.budget.claude.check_oauth", lambda: None
        )
        monkeypatch.setattr(
            "mr_overkill.budget.claude._load_cache", lambda: self._CACHED
        )
        monkeypatch.setattr(
            "mr_overkill.budget.claude.check_local", lambda: local
        )
        tier = None if local.tier == UNKNOWN_TIER else local.tier
        monkeypatch.setattr(
            "mr_overkill.budget.claude.detect_tier", lambda *a, **k: tier
        )
        return check_token_budget()

    def test_a_percentageless_local_estimate_cannot_override_the_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The incident, end to end.

        OAuth was rate-limited, the tier could not be detected, and the local
        estimate's 995% replaced a cached 44% — while the log still said it
        was using cached OAuth data.
        """
        local = BudgetStatus(
            five_hour_used_pct=None, seven_day_used_pct=None,
            tokens_used=19_909_525, mode="local", tier=UNKNOWN_TIER,
            resets_at=None, estimated=True,
        )
        assert self._run(local, monkeypatch).five_hour_used_pct == 44

    def test_a_higher_trustworthy_local_estimate_still_wins(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The behaviour the merge exists for: a stale cache must not
        # under-report when the local estimate is usable.
        local = BudgetStatus(
            five_hour_used_pct=70, seven_day_used_pct=None, tokens_used=7,
            mode="local", tier="max20", resets_at=None, estimated=True,
        )
        status = self._run(local, monkeypatch)
        assert status.five_hour_used_pct == 70
        assert status.tokens_used == 7  # marks 5h as estimated in the report

    def test_a_lower_local_estimate_does_not_pull_the_cache_down(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        local = BudgetStatus(
            five_hour_used_pct=5, seven_day_used_pct=None, tokens_used=7,
            mode="local", tier="max20", resets_at=None, estimated=True,
        )
        assert self._run(local, monkeypatch).five_hour_used_pct == 44


class TestUsageLookupRateLimited:
    """The usage API answering 429 must cost little and say so accurately."""

    @pytest.fixture()
    def curl(self, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        """Fake keychain + usage API; set ``curl.return_value`` to the body."""
        body = MagicMock(return_value={
            "error": {"type": "rate_limit_error", "message": "Rate limited."}
        })

        def run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            if cmd[0] == "security":
                out = json.dumps({"claudeAiOauth": {"accessToken": "t"}})
            else:
                assert "\n%{http_code}" in cmd
                reply = body()
                # A str is a raw body plus status line, exactly as curl prints.
                out = reply if isinstance(reply, str) else f"{json.dumps(reply)}\n200"
            return subprocess.CompletedProcess(cmd, 0, out, "")

        monkeypatch.setattr("mr_overkill.budget.claude.subprocess.run", run)
        return body

    @pytest.fixture(autouse=True)
    def local(self, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        monkeypatch.setattr(
            "mr_overkill.budget.claude.detect_tier", lambda *a, **k: None
        )
        mock = MagicMock(return_value=BudgetStatus(
            five_hour_used_pct=None, seven_day_used_pct=None, tokens_used=1,
            mode="local", tier=UNKNOWN_TIER, resets_at=None, estimated=True,
        ))
        monkeypatch.setattr("mr_overkill.budget.claude.check_local", mock)
        return mock

    @staticmethod
    def _cache(minutes_old: float | None, *, expired: bool = False) -> None:
        now = datetime.now(tz=UTC)
        _save_cache(BudgetStatus(
            five_hour_used_pct=24, seven_day_used_pct=10, tokens_used=0,
            mode="oauth", tier=UNKNOWN_TIER,
            resets_at=(now + timedelta(hours=-1 if expired else 1)).isoformat(),
            seven_day_resets_at=(now + timedelta(days=1)).isoformat(),
            fetched_at=None if minutes_old is None
            else (now - timedelta(minutes=minutes_old)).isoformat(),
        ))

    def test_success_is_timestamped_and_reused(self, curl: MagicMock) -> None:
        resets = (datetime.now(tz=UTC) + timedelta(hours=1)).isoformat()
        curl.return_value = {"five_hour": {"utilization": 24, "resets_at": resets}}

        first = check_token_budget()
        second = check_token_budget()

        assert curl.call_count == 1
        assert first.fetched_at is not None
        assert second == first

    @pytest.mark.parametrize(
        ("minutes_old", "expired"), [(3, False), (1, True), (None, False), (-5, False)]
    )
    def test_reading_that_is_not_known_to_be_fresh_is_looked_up_again(
        self, curl: MagicMock, minutes_old: float | None, expired: bool
    ) -> None:
        self._cache(minutes_old, expired=expired)
        check_token_budget()
        assert curl.call_count == 1

    def test_429_pauses_lookups_then_resumes(
        self, curl: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._cache(3)
        check_token_budget()
        check_token_budget()
        assert curl.call_count == 1

        monkeypatch.setattr(
            "mr_overkill.budget.claude._RATE_LIMIT_PAUSE", timedelta(0)
        )
        check_token_budget()
        assert curl.call_count == 2

    @pytest.mark.parametrize(
        "body", ["", "<html>\nToo Many Requests\n</html>", '{"error": "slow down"}']
    )
    def test_http_429_pauses_whatever_the_body(
        self, curl: MagicMock, body: str
    ) -> None:
        curl.return_value = f"{body}\n429"
        self._cache(3)
        check_token_budget()
        check_token_budget()
        assert curl.call_count == 1

    @pytest.mark.parametrize("body", ["", "[]", '{"error": "boom"}'])
    def test_malformed_response_falls_back_without_pausing(
        self, curl: MagicMock, body: str
    ) -> None:
        curl.return_value = f"{body}\n500"
        self._cache(3)
        assert check_token_budget().mode == "cached"
        check_token_budget()
        assert curl.call_count == 2

    @pytest.mark.parametrize("expired", [False, True])
    @pytest.mark.parametrize(
        ("minutes_old", "level", "age"),
        [(3, "INFO", "from 3 min ago"), (45, "WARNING", "from 45 min ago"),
         (None, "WARNING", "of unknown age")],
    )
    def test_cached_weekly_figure_states_its_age_when_local_supplies_5h(
        self,
        curl: MagicMock,
        local: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        minutes_old: float | None,
        level: str,
        age: str,
        expired: bool,
    ) -> None:
        monkeypatch.setattr(
            "mr_overkill.budget.claude.detect_tier", lambda *a, **k: "max20"
        )
        local.return_value = BudgetStatus(
            five_hour_used_pct=70, seven_day_used_pct=None, tokens_used=7,
            mode="local", tier="max20", resets_at=None, estimated=True,
        )
        self._cache(minutes_old, expired=expired)
        with caplog.at_level(logging.INFO, logger="mr_overkill.budget.claude"):
            status = check_token_budget()

        assert (status.five_hour_used_pct, status.seven_day_used_pct) == (70, 10)
        assert caplog.records[-1].levelname == level
        assert age in caplog.records[-1].getMessage()

    def test_429_with_recent_cache_is_one_info_line_and_no_log_scan(
        self, curl: MagicMock, local: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._cache(3)
        with caplog.at_level(logging.INFO, logger="mr_overkill.budget.claude"):
            status = check_token_budget()

        assert (status.mode, status.five_hour_used_pct) == ("cached", 24)
        local.assert_not_called()
        assert [(r.levelname, r.getMessage()) for r in caplog.records] == [(
            "INFO",
            "Usage lookup rate-limited; using the reading from 3 min ago "
            "(24% used).",
        )]

    @pytest.mark.parametrize("minutes_old", [45, None])
    def test_old_or_undated_cache_warns(
        self,
        curl: MagicMock,
        caplog: pytest.LogCaptureFixture,
        minutes_old: float | None,
    ) -> None:
        self._cache(minutes_old)
        with caplog.at_level(logging.INFO, logger="mr_overkill.budget.claude"):
            assert check_token_budget().five_hour_used_pct == 24

        assert [r.levelname for r in caplog.records] == ["WARNING"]
        assert "Actual usage may be higher" in caplog.text

    def test_window_that_resets_during_a_failed_lookup_is_dropped(
        self, curl: MagicMock
    ) -> None:
        def reset_then_fail() -> str:
            self._cache(3, expired=True)
            return "\n500"

        curl.side_effect = reset_then_fail
        self._cache(3)
        status = check_token_budget()
        assert (status.five_hour_used_pct, status.seven_day_used_pct) == (None, 10)

    def test_429_without_cache_warns_and_uses_local(
        self, curl: MagicMock, local: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert check_token_budget().mode == "local"
        local.assert_called_once()
        assert "no cached 5-hour reading" in caplog.text

    def test_other_api_errors_still_warn_and_do_not_pause(
        self, curl: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        curl.return_value = {
            "error": {"type": "authentication_error", "message": "bad token"}
        }
        self._cache(3)
        check_token_budget()
        check_token_budget()
        assert curl.call_count == 2
        assert "authentication_error" in caplog.text

    def test_cache_written_by_an_older_version_loads(self) -> None:
        self._cache(None)
        from mr_overkill.budget import claude

        data = json.loads(claude._CACHE_PATH.read_text())
        del data["fetched_at"]
        claude._CACHE_PATH.write_text(json.dumps(data))
        loaded = _load_cache()
        assert loaded is not None
        assert loaded.fetched_at is None

    @pytest.mark.parametrize("content", ["null", "[]"])
    def test_non_object_cache_is_ignored_and_replaced(
        self, curl: MagicMock, content: str
    ) -> None:
        from mr_overkill.budget import claude

        claude._CACHE_PATH.write_text(content)
        resets = (datetime.now(tz=UTC) + timedelta(hours=1)).isoformat()
        curl.return_value = {"five_hour": {"utilization": 24, "resets_at": resets}}

        assert check_token_budget().five_hour_used_pct == 24
        assert _load_cache() is not None
