"""Adaptive worker scaling strategies for parallel operations."""
from __future__ import annotations

from time import monotonic

from .constants import ADAPTIVE_GROWTH_THRESHOLD, ADAPTIVE_SHRINK_THRESHOLD, DEFAULT_ADAPTIVE_INTERVAL, DIVISION_EPSILON

ADAPTIVE_COOLDOWN_SECONDS = 10.0


class ThroughputBasedScaler:
    """Adaptive worker scaling based on throughput measurements.
    
    Adjusts worker count based on observed throughput trends:
    - Grows workers when throughput improves or is stable
    - Shrinks workers when throughput degrades
    - Halves workers on first error
    - Enforces cooldown period to prevent oscillation
    """
    
    def __init__(self, max_workers: int, initial_workers: int) -> None:
        self._max_workers = max_workers
        self._active_workers = initial_workers
        self._previous_throughput = 0.0
        self._last_adjustment_time = 0.0
    
    @property
    def active_workers(self) -> int:
        return self._active_workers
    
    def adjust(self, completed: int, duration: float, had_error: bool) -> None:
        """Adjust worker count based on observed throughput."""
        throughput = completed / max(duration, DIVISION_EPSILON)
        now = monotonic()
        
        if had_error:
            self._active_workers = max(1, self._active_workers // 2)
            self._last_adjustment_time = now
        elif now - self._last_adjustment_time >= ADAPTIVE_COOLDOWN_SECONDS:
            if self._previous_throughput == 0 or throughput >= self._previous_throughput * ADAPTIVE_GROWTH_THRESHOLD:
                self._active_workers = min(self._max_workers, self._active_workers + 1)
                self._last_adjustment_time = now
            elif throughput < self._previous_throughput * ADAPTIVE_SHRINK_THRESHOLD:
                self._active_workers = max(1, self._active_workers - 1)
                self._last_adjustment_time = now
        
        self._previous_throughput = throughput


class CompletionCountScaler:
    """Adaptive worker scaling based on completion count.
    
    Gradually increases worker count as completions accumulate:
    - Adds one worker every N completions
    - No shrinking mechanism
    - Stops at max_workers
    """
    
    def __init__(self, max_workers: int, initial_workers: int, interval: int = DEFAULT_ADAPTIVE_INTERVAL) -> None:
        self._max_workers = max_workers
        self._active_workers = initial_workers
        self._interval = interval
        self._next_adjustment_at = interval
    
    @property
    def active_workers(self) -> int:
        return self._active_workers
    
    def adjust_if_needed(self, completed: int) -> None:
        """Adjust worker count if completion threshold reached."""
        if completed >= self._next_adjustment_at:
            if self._active_workers < self._max_workers:
                self._active_workers += 1
            self._next_adjustment_at += self._interval
