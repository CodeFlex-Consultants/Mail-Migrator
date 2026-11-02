"""Always-on, batch-granular CLI progress with no persisted secrets or email bodies.

All progress counters refer to messages *observed during this pass*. The source
may change while a migration is running, so a percentage never claims the
entire remote mailbox is permanently synchronized.
"""
from __future__ import annotations

from dataclasses import dataclass
import sys
import time
from typing import TextIO
from collections.abc import Callable

from .constants import BYTES_PER_MIB, DIVISION_EPSILON


@dataclass(slots=True)
class FolderProgress:
    name: str
    total: int
    recorded: int
    processed: int = 0
    uploaded: int = 0
    existing: int = 0
    duplicates: int = 0
    uploaded_bytes: int = 0
    batches: int = 0
    started_at: float = 0.0


class ConsoleProgress:
    """A progress sink; IMAP operations and transfer decisions stay in the engine.

    The caller invokes ``batch_done`` only after that batch has committed and
    its uploads have been independently verified. Errors leave the last
    started batch visibly in progress, rather than falsely claiming success.
    """

    def __init__(self, *, output: TextIO | None = None, clock: Callable[[], float] = time.monotonic):
        self.output = output if output is not None else sys.stdout
        self.clock = clock
        self._folder: FolderProgress | None = None
        self.started_at = clock()

    def emit(self, message: str) -> None:
        print(message, file=self.output, flush=True)

    def stage(self, message: str) -> None:
        self.emit(f"[Stage] {message}")

    def journal(self, states: dict[str, int]) -> None:
        if states:
            self.emit("[Resume] Existing transfer states: " + ", ".join(
                f"{name}={value:,}" for name, value in sorted(states.items())))
        else:
            self.emit("[Resume] No existing transfer states for this mailbox pair")

    def pass_started(self, number: int, total: int) -> None:
        self.emit(f"[Sync] Pass {number}/{total}")

    def folder_started(self, source: str, destination: str, total: int, recorded: int) -> None:
        if self._folder is not None:
            raise RuntimeError("Previous folder progress was not finished")
        if not 0 <= recorded <= total:
            raise ValueError("Previously recorded count cannot exceed observed folder total")
        self._folder = FolderProgress(source, total, recorded, started_at=self.clock())
        self.emit(f"[Folder] {source!r} -> {destination!r}: "
                  f"{total:,} source messages, {recorded:,} previously recorded, "
                  f"{total-recorded:,} pending")

    def batch_started(self, size: int) -> None:
        folder = self._required_folder()
        self.emit(f"  [Batch {folder.batches + 1}] Checking {size:,} messages...")

    def batch_done(self, *, processed: int, uploaded: int, already_present: int,
                   source_duplicates: int, uploaded_bytes: int) -> None:
        folder = self._required_folder()
        if not (0 <= uploaded <= processed and 0 <= already_present <= processed
                and 0 <= source_duplicates <= processed):
            raise ValueError("Invalid progress counts")
        if uploaded + already_present + source_duplicates > processed:
            raise ValueError("Processed source messages counted more than once")
        folder.processed += processed
        folder.uploaded += uploaded
        folder.existing += already_present
        folder.duplicates += source_duplicates
        folder.uploaded_bytes += uploaded_bytes
        folder.batches += 1
        elapsed = max(self.clock() - folder.started_at, DIVISION_EPSILON)
        considered = min(folder.total, folder.recorded + folder.processed)
        percentage = (considered / folder.total * 100) if folder.total else 100.0
        self.emit(
            f"  [Batch {folder.batches} done] {considered:,}/{folder.total:,} ({percentage:.0f}%) "
            f"| uploaded {folder.uploaded:,} | already in destination {folder.existing:,} "
            f"| source duplicates {folder.duplicates:,} "
            f"| {folder.uploaded_bytes/BYTES_PER_MIB:.1f} MiB "
            f"| {folder.uploaded/elapsed:.1f} uploads/s "
            f"| {folder.uploaded_bytes/BYTES_PER_MIB/elapsed:.2f} MiB/s"
        )

    def folder_finished(self, *, partial: bool = False) -> None:
        folder = self._required_folder()
        considered = min(folder.total, folder.recorded + folder.processed)
        status = "paused/incomplete" if partial or considered < folder.total else "processed"
        self.emit(f"[Folder {status}] {folder.name!r}: {considered:,}/{folder.total:,} "
                  f"| uploaded {folder.uploaded:,} | already present {folder.existing:,} "
                  f"| source duplicates {folder.duplicates:,} "
                  f"| previously recorded {folder.recorded:,}")
        self._folder = None

    def folder_skipped(self, name: str, reason: str) -> None:
        self.emit(f"[Folder skipped] {name!r}: {reason}")

    def _format_batch_progress(self, operation: str, folder: str, scanned: int, total: int, details: str) -> None:
        pct = 100 * scanned / total if total else 100
        self.emit(f"  [{operation}] {folder!r}: {scanned:,}/{total:,} ({pct:.0f}%) | {details}")

    def audit_batch(self, folder: str, *, scanned: int, total: int, verified: int,
                    missing: int, unverifiable: int) -> None:
        self._format_batch_progress("Audit", folder, scanned, total,
                                    f"verified {verified:,} | missing {missing:,} | unverifiable {unverifiable:,}")

    def backup_batch(self, folder: str, *, scanned: int, total: int, written: int, existing: int) -> None:
        self._format_batch_progress("Backup", folder, scanned, total,
                                    f"saved {written:,} | already present {existing:,}")

    def cleanup_batch(self, folder: str, *, scanned: int, total: int, moved: int, unverified: int) -> None:
        self._format_batch_progress("Cleanup", folder, scanned, total,
                                    f"moved to Trash {moved:,} | not verified {unverified:,}")

    def finish(self, states: dict[str, int] | None = None) -> None:
        if self._folder is not None:
            folder = self._folder
            self.emit(f"[Interrupted] {folder.name!r}: latest confirmed batch covers "
                      f"{folder.recorded + folder.processed:,}/{folder.total:,} messages")
            self._folder = None
        if states is not None:
            self.journal(states)
        self.emit(f"[Elapsed] {self.clock() - self.started_at:.1f}s")

    def _required_folder(self) -> FolderProgress:
        if self._folder is None:
            raise RuntimeError("No active folder for progress reporting")
        return self._folder
