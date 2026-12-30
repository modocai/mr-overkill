"""Shared data models and Protocol definitions for overkill.

All modules depend on this file; it depends on nothing else in the package.
Protocols define DI contracts that enable parallel development of modules
in Wave 2 (retry, two_step_fix, loop_engine) without mutual imports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol

# ── Exceptions ────────────────────────────────────────────────────────


class BudgetTimeoutError(Exception):
    """Raised when a tool budget wait times out."""


# Both names run Antigravity CLI (agy); "gemini" reads as the model family.
GOOGLE_BACKENDS = frozenset({"gemini", "agy"})


def parse_reviewer_backends(value: str) -> list[str]:
    """Validate reviewer names and deduplicate in user-specified order.

    ``gemini`` and ``agy`` run the same CLI, so only the first one listed is
    kept rather than running the same review twice.
    """
    backends = [part.strip() for part in value.split(",")]
    if any(name not in {"claude", "codex", "gemini", "agy"} for name in backends):
        raise ValueError(
            "REVIEWER_BACKEND must be a comma-separated list of "
            f"'claude', 'codex', 'gemini', or 'agy', got {value!r}"
        )
    result: list[str] = []
    for name in dict.fromkeys(backends):
        if name in GOOGLE_BACKENDS and GOOGLE_BACKENDS & set(result):
            continue
        result.append(name)
    return result


# ── Enums ────────────────────────────────────────────────────────────


class _StrEnum(StrEnum):
    """Thin base so all project enums share a single parent."""


class ErrorClass(_StrEnum):
    """Classification of a CLI error for retry decisions."""

    TRANSIENT = "transient"
    PERMANENT = "permanent"
    UNKNOWN = "unknown"


class BudgetScope(_StrEnum):
    """Granularity of a budget check — determines the usage threshold."""

    MICRO = "micro"
    MODULE = "module"
    LAYER = "layer"
    FULL = "full"


class FinalStatus(_StrEnum):
    """Terminal states for a review/refactor loop run."""

    ALL_CLEAR = "all_clear"
    NO_DIFF = "no_diff"
    DRY_RUN = "dry_run"
    MAX_ITERATIONS_REACHED = "max_iterations_reached"
    AUTO_COMMIT_DISABLED = "auto_commit_disabled"
    USER_ABORTED = "user_aborted"
    CODEX_ERROR = "codex_error"
    CODEX_BUDGET_TIMEOUT = "codex_budget_timeout"
    CLAUDE_ERROR = "claude_error"
    CLAUDE_BUDGET_TIMEOUT = "claude_budget_timeout"
    AGY_ERROR = "agy_error"
    AGY_BUDGET_TIMEOUT = "agy_budget_timeout"
    GEMINI_ERROR = "gemini_error"
    GEMINI_BUDGET_TIMEOUT = "gemini_budget_timeout"
    PARSE_ERROR = "parse_error"
    STASH_ERROR = "stash_error"
    STASH_CONFLICT = "stash_conflict"
    REVIEW_FAILED = "review_failed"
    # Surviving reviewers found nothing, but at least one reviewer failed.
    REVIEW_INCOMPLETE = "review_incomplete"
    COMMIT_PUSH_ERROR = "commit_push_error"
    FINDINGS_UNFIXED = "findings_unfixed"


# ── Dataclasses ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class BudgetStatus:
    """Token-budget snapshot returned by a budget checker.

    Mirrors the JSON schema produced by check-claude-limit.sh and
    check-codex-limit.sh.
    """

    five_hour_used_pct: int | None
    seven_day_used_pct: int | None
    tokens_used: int  # weighted sum for local estimation (not raw count)
    # "oauth" | "local" | "cached" | "session_log"
    # | "apikey" | "no_data" | "synthetic" | "unknown"
    mode: str
    # "" means the checker has no tier concept; budget_report relies on it.
    tier: str  # "pro" | "max5" | "max20" | "unknown" | ""
    resets_at: str | None
    seven_day_resets_at: str | None = None
    estimated: bool = False
    # When the usage API returned these numbers (ISO 8601); None if it did not.
    fetched_at: str | None = None


@dataclass(frozen=True)
class CodeLocation:
    """Source location of a review finding."""

    file_path: str
    line_range: tuple[int, int] = (0, 0)


@dataclass(frozen=True)
class ReviewFinding:
    """A single finding from a code review."""

    title: str
    confidence_score: float = 0.0
    code_location: CodeLocation = field(default_factory=lambda: CodeLocation(""))
    body: str = ""


@dataclass(frozen=True)
class ReviewResult:
    """Parsed and normalised output of a code review."""

    findings: list[ReviewFinding] = field(default_factory=list)
    overall_correctness: str = "not reviewed"
    refactoring_plan: dict[str, object] | None = None


@dataclass(frozen=True)
class WorktreeSnapshot:
    """A single file's state in a worktree snapshot.

    Corresponds to one line of _snapshot_worktree output:
    ``<hash>\\t<mode>\\t<path>``
    """

    file_hash: str  # git hash-object result, or "DELETED"
    mode: str  # "100644", "100755", or "000000"
    path: str


@dataclass(frozen=True)
class ResumeState:
    """Detected resume state from a previous interrupted run.

    Mirrors the JSON produced by _resume_detect_state in common.sh.
    """

    status: str  # "completed" | "resumable" | "no_logs"
    resume_from: int
    reuse_review: bool
    prev_status: str | None = None


@dataclass
class LoopConfig:
    """Configuration for review_fix_loop / refactor loop.

    Combines CLI args, rc-file values, and runtime state into a single
    structured object that replaces scattered global variables.
    """

    # Branches
    current_branch: str
    target_branch: str

    # Iteration limits
    max_loop: int
    max_subloop: int = 4

    # Behaviour flags
    dry_run: bool = False
    fix_nits: bool = False
    auto_commit: bool = True
    resume: bool = False
    auto_approve: bool = False

    # CI trigger policy for iteration commits:
    #   "last-only" — default: append "[skip ci]" to iteration commits; push a
    #                 single empty "chore: trigger CI" commit only on ALL_CLEAR.
    #   "every"     — each commit triggers CI (pre-0.3 behaviour).
    #   "none"      — append "[skip ci]" to iteration commits; never emit a
    #                 trigger commit (forks / CI-less repos).
    ci_trigger_mode: str = "last-only"

    # Retry / budget
    retry_max_wait: int = 7200
    retry_initial_wait: int = 30
    reviewer_timeout: int = 1200  # Seconds per reviewer CLI call; 0 disables
    budget_scope: BudgetScope = BudgetScope.MICRO
    skip_budget_gate: bool = False
    diagnostic_log: bool = False

    # Paths
    log_dir: Path = field(default_factory=lambda: Path("logs"))
    prompts_dir: Path = field(default_factory=lambda: Path("prompts/active"))

    # PR
    pr_number: str | None = None

    # Reviewer backend
    reviewer_backend: str = "codex"  # Comma-separated reviewer backends

    fixer_backend: str = "claude"
    self_reviewer_backend: str | None = None  # None follows fixer_backend

    # Additional context for the reviewer
    reviewer_context: str = ""

    # Refactor-specific
    scope: str | None = None  # micro | module | layer | full
    skip_initial_no_diff: bool = False  # refactor: 1st iteration has no diff

    # Commit-scope review: review an already-merged commit instead of the
    # branch diff.  ``scope_commit`` doubles as the mode discriminator.
    scope_commit: str | None = None
    # Path of the scope artefact for whichever scope mode is active:
    # ``scope.diff`` for commit scope, ``wip.diff`` for WIP scope.
    scope_diff_file: Path | None = None
    # Whether commit_and_push may publish the branch.  Commit-scope runs
    # create a throwaway ``review/*`` branch and keep it local by default,
    # even if that branch already has an upstream from an earlier push.
    push_branch: bool = True

    # WIP scope: pull uncommitted working-tree changes into the review.  With
    # commits allowed the work is parked in a scaffolding commit that is torn
    # down afterwards; without them the reviewer gets a worktree diff instead.
    wip: bool = False
    wip_base: str | None = None  # HEAD before scaffolding — the unwind target
    wip_scaffold: str | None = None  # the scaffolding commit itself
    # Cleared when a run keeps the recorded metadata but scaffolds nothing, so
    # the unwind cannot mistake an unrelated HEAD for scaffolding of its own.
    wip_unwind: bool = True

    reviewer_models: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LoopResult:
    """Outcome of a complete review-fix loop run."""

    final_status: FinalStatus
    iterations_run: int
    summary_path: Path | None = None
    made_skipped_fix_commit: bool = False


# ── Protocols (DI contracts) ─────────────────────────────────────────


class RetryFn(Protocol):
    """Contract for a CLI-retry wrapper (e.g. retry_claude_cmd).

    Parameters
    ----------
    output_path : Path
        File to write command output to.
    label : str
        Human-readable label for logging (e.g. "fix opinion").
    cmd_args : list[str]
        Command and arguments to invoke.
    **kw
        Implementation-specific options (e.g. ``stdin``).

    Returns
    -------
    bool
        True on success, False on permanent failure / timeout.
    """

    def __call__(
        self,
        output_path: Path,
        label: str,
        cmd_args: list[str],
        **kw: object,
    ) -> bool: ...


class BudgetCheckFn(Protocol):
    """Contract for a pre-flight budget gate.

    Parameters
    ----------
    tool : str
        Tool identifier ("claude" or "codex").
    scope : BudgetScope
        Required budget scope (determines threshold).
    max_wait : int
        Maximum seconds to wait for budget recovery.

    Returns
    -------
    bool
        True if budget is sufficient (go), False on timeout (no-go).
    """

    def __call__(
        self,
        tool: str,
        scope: BudgetScope,
        max_wait: int,
    ) -> bool: ...


class FixFn(Protocol):
    """Contract for a two-step fix operation.

    Parameters
    ----------
    review_json : str
        Serialised review findings JSON.
    label : str
        Human-readable label for logging.
    **kw
        Implementation-specific options (prompts, session ids, etc.).

    Returns
    -------
    bool
        True on success, False on failure.
    """

    def __call__(
        self,
        review_json: str,
        label: str,
        **kw: object,
    ) -> bool: ...


class ResumeDetectorFn(Protocol):
    """Contract for detecting resume state from logs.

    Parameters
    ----------
    log_dir : Path
        Directory containing iteration log files.
    commit_pattern : str
        Git log search string for commit detection.

    Returns
    -------
    ResumeState
        Detected resume state.
    """

    def __call__(
        self,
        log_dir: Path,
        commit_pattern: str,
    ) -> ResumeState: ...
