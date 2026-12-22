"""API keys are opt-in, isolated by CLI and independent of the retry path."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mr_overkill.budget.claude import check_token_budget
from mr_overkill.cli_env import agent_env
from mr_overkill.retry import _run_command, call_timeout

NAMES = (
    "ANTHROPIC_API_KEY", "CODEX_API_KEY", "OPENAI_API_KEY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY",
)


@pytest.mark.parametrize("tool", ["claude", "codex", "agy"])
def test_use_saved_login_by_default(tool: str) -> None:
    with patch.dict(os.environ, {name: "ambient" for name in NAMES}, clear=True):
        os.environ["OVERKILL_ANTHROPIC_API_KEY"] = "  "
        assert agent_env(tool) == {}
        assert all(os.environ[name] == "ambient" for name in NAMES)


@pytest.mark.parametrize(
    ("tool", "target", "source"),
    [
        ("claude", "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
        ("codex", "CODEX_API_KEY", "CODEX_API_KEY"),
        ("agy", "GEMINI_API_KEY", "GEMINI_API_KEY"),
    ],
)
@pytest.mark.parametrize("timeout", [0, 10])
def test_only_selected_api_key_reaches_agent(
    tmp_path: Path, tool: str, target: str, source: str, timeout: int,
) -> None:
    executable = tmp_path / tool
    executable.symlink_to(sys.executable)
    env = {name: "ambient" for name in NAMES}
    env.update({f"OVERKILL_{name}": f"test-{name}" for name in NAMES})
    with patch.dict(os.environ, env), call_timeout(timeout):
        result = _run_command(
            [str(executable), "-c",
             "import os; print({k:v for k,v in os.environ.items() "
             f"if k.removeprefix('OVERKILL_') in {NAMES!r}}})"],
            stdout=subprocess.PIPE, text=True, check=False,
        )
        assert result.returncode == 0
        assert result.stdout.strip() == str({target: f"test-{source}"})
        assert all(os.environ[k] == value for k, value in env.items())


def test_aliases_and_unrelated_env() -> None:
    with patch.dict(os.environ, {
        "OVERKILL_OPENAI_API_KEY": "test-openai",
        "OVERKILL_GOOGLE_API_KEY": "test-google",
        "PATH": "bin",
    }, clear=True):
        assert agent_env("codex") == {"PATH": "bin", "CODEX_API_KEY": "test-openai"}
        assert agent_env("agy") == {"PATH": "bin", "GOOGLE_API_KEY": "test-google"}


def test_claude_key_skips_plan_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OVERKILL_ANTHROPIC_API_KEY", "test")
    with patch("mr_overkill.budget.claude.check_oauth") as oauth:
        assert check_token_budget().mode == "apikey"
        oauth.assert_not_called()
