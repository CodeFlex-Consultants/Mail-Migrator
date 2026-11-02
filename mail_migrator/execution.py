"""Validated CLI execution modes and automatic migration policies."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .config import Settings
from .constants import MAX_PARALLEL_UPLOADS, DEFAULT_TARGET_BYTES, ADAPTIVE_BATCH_MAXIMUM, EMA_NEW_WEIGHT, EMA_OLD_WEIGHT
from .exceptions import ConfigurationError
from .types import Provider


class ExecutionMode(StrEnum):
    MIGRATE = "migrate"
    AUDIT = "audit"
    REPAIR = "repair"
    PREFLIGHT = "preflight"
    CONNECTIONS = "connections"
    PREVIEW = "preview"
    BACKUP = "backup"
    FORGET_PASSWORD = "forget_password"
    DEDUPE_DESTINATION = "dedupe_destination"


_MODE_FLAGS = {
    ExecutionMode.AUDIT: "verify",
    ExecutionMode.DEDUPE_DESTINATION: "dedupe_destination",
    ExecutionMode.REPAIR: "repair_missing",
    ExecutionMode.PREFLIGHT: "preflight",
    ExecutionMode.CONNECTIONS: "check_connections",
    ExecutionMode.PREVIEW: "dry_run",
    ExecutionMode.BACKUP: "backup_only",
    ExecutionMode.FORGET_PASSWORD: "forget_source_password",
}


def resolve_mode(args: Any) -> ExecutionMode:
    """An operation may have exactly one primary mode.

    Independent modifiers (parallelism, report output, source backup) are not
    modes. This check prevents a read-only diagnostic accidentally running a
    destructive or unrelated operation.
    """
    selected = [mode for mode, flag in _MODE_FLAGS.items() if getattr(args, flag, False)]
    if len(selected) > 1:
        names = ", ".join(f"--{_MODE_FLAGS[mode].replace('_', '-')}" for mode in selected)
        raise ConfigurationError(f"Conflicting execution modes: {names}")
    return selected[0] if selected else ExecutionMode.MIGRATE


@dataclass(frozen=True, slots=True)
class TransferStrategy:
    kind: str
    workers: int
    adaptive: bool


def choose_transfer_strategy(
    settings: Settings, *, parallel: str | None, multiappend_available: bool,
    disable_multiappend: bool = False,
) -> TransferStrategy:
    """Prefer server-side batching where available, otherwise adaptive workers.

    Explicit numeric --parallel selects a fixed worker count. An explicit
    --no-multiappend always disables the server batching optimisation.
    """
    if parallel is None or parallel == "auto":
        workers = MAX_PARALLEL_UPLOADS
        adaptive = True
    else:
        try:
            workers = int(parallel)
        except (TypeError, ValueError) as error:
            raise ConfigurationError("--parallel must be 'auto' or an integer from 1 to 10") from error
        if not 1 <= workers <= MAX_PARALLEL_UPLOADS:
            raise ConfigurationError(f"--parallel must be between 1 and {MAX_PARALLEL_UPLOADS}")
        adaptive = False
    if settings.destination.provider == Provider.GMAIL:
        return TransferStrategy("gmail", 1, False)
    if multiappend_available and not disable_multiappend and adaptive:
        return TransferStrategy("multiappend", 1, False)
    if workers == 1:
        return TransferStrategy("sequential", 1, False)
    return TransferStrategy("parallel", workers, adaptive)


class AutomaticSync:
    """Bound final incremental scans; require a quiet pass after initial copy."""

    def __init__(self, *, max_passes: int = 5, minimum_passes: int = 2) -> None:
        if max_passes < minimum_passes or minimum_passes < 1:
            raise ConfigurationError("Invalid automatic synchronisation bounds")
        self.max_passes = max_passes
        self.minimum_passes = minimum_passes
        self.completed = 0
        self.quiescent = False

    def record_pass(self, uploaded: int) -> bool:
        if uploaded < 0:
            raise ConfigurationError("Uploaded message count cannot be negative")
        self.completed += 1
        self.quiescent = uploaded == 0 and self.completed >= self.minimum_passes
        return not self.quiescent and self.completed < self.max_passes

    @property
    def exhausted(self) -> bool:
        return self.completed >= self.max_passes and not self.quiescent


class AdaptiveBatchSizer:
    """Fit the next IMAP FETCH within a target raw-payload budget.

    The initial batch comes from the user's existing configuration. Later
    batches use observed average message sizes, bounded to avoid oscillations
    or flooding memory with unusually large messages.
    """

    def __init__(self, initial: int, *, target_bytes: int = DEFAULT_TARGET_BYTES,
                 maximum: int = ADAPTIVE_BATCH_MAXIMUM) -> None:
        if not 1 <= initial <= maximum or target_bytes <= 0:
            raise ConfigurationError("Invalid adaptive batch settings")
        self.current = initial
        self.target_bytes = target_bytes
        self.maximum = maximum
        self._average_size: float = target_bytes / initial
        self._recent_ratios: list[float] = []
        self._ratio_history_limit = 3

    def observe(self, *, message_count: int, total_bytes: int) -> None:
        if message_count <= 0 or total_bytes < 0:
            raise ConfigurationError("Invalid observed message sizes")
        average = max(1.0, total_bytes / message_count)
        self._average_size = EMA_NEW_WEIGHT * average + EMA_OLD_WEIGHT * self._average_size
        desired = max(1, min(self.maximum, int(self.target_bytes / self._average_size)))
        ratio = total_bytes / (message_count * self.target_bytes / self.current)
        self._recent_ratios.append(ratio)
        if len(self._recent_ratios) > self._ratio_history_limit:
            self._recent_ratios.pop(0)
        if len(self._recent_ratios) < self._ratio_history_limit:
            self.current = max(1, min(self.maximum, max(self.current // 2, min(desired, self.current * 2))))
            return
        avg_ratio = sum(self._recent_ratios) / len(self._recent_ratios)
        if avg_ratio > 1.2:
            self.current = max(1, self.current // 2)
        elif avg_ratio < 0.7:
            self.current = min(self.maximum, max(self.current, desired))
        else:
            self.current = max(1, min(self.maximum, max(self.current // 2, min(desired, self.current * 2))))
