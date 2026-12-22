"""Build a separate API key environment for each agent process."""

from __future__ import annotations

import os
from pathlib import Path

# Map Overkill key suffixes to native child names in priority order.
_KEYS = {
    "claude": {"ANTHROPIC_API_KEY": "ANTHROPIC_API_KEY"},
    "codex": {"CODEX_API_KEY": "CODEX_API_KEY", "OPENAI_API_KEY": "CODEX_API_KEY"},
    "agy": {"GEMINI_API_KEY": "GEMINI_API_KEY", "GOOGLE_API_KEY": "GOOGLE_API_KEY"},
}


def agent_api_key(tool: str) -> dict[str, str]:
    """Resolve at most one explicit key for both subprocesses and budget gates."""
    for name, target in _KEYS.get(tool, {}).items():
        value = os.environ.get(f"OVERKILL_{name}", "").strip()
        if value:
            return {target: value}
    return {}


def agent_env(command: str) -> dict[str, str]:
    """Keep provider keys out of sibling agents without mutating os.environ."""
    env = os.environ.copy()
    for names in _KEYS.values():
        for name in names:
            env.pop(name, None)
            env.pop(f"OVERKILL_{name}", None)
    env.update(agent_api_key(Path(command).stem))
    return env
