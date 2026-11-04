"""Console logging and the scan progress bar."""

from __future__ import annotations

import logging
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Optional, TextIO

LOGGER_NAME = "bughunter"


def configure_logging(verbosity: int = 1, stream: Optional[TextIO] = None) -> logging.Logger:
    """Set up the package logger; ``verbosity`` 0=warnings, 1=info, 2=debug."""
    logger = logging.getLogger(LOGGER_NAME)
    level = {0: logging.WARNING, 1: logging.INFO}.get(verbosity, logging.DEBUG)
    logger.setLevel(level)
    logger.handlers.clear()
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    logger.addHandler(handler)
    logger.propagate = False
    return logger


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


@dataclass
class Progress:
    """Terminal progress bar with a one-line status suffix.

    ``advance`` is called once per completed unit of work; ``log`` prints
    free-form lines above the bar without disturbing it.
    """

    total: int
    label: str = "scan"
    quiet: bool = False
    width: int = 32
    stream: TextIO = field(default_factory=lambda: sys.stderr)
    started_at: float = field(default_factory=time.monotonic)
    done: int = 0
    note: str = ""
    _last_render: float = 0.0

    def advance(self, step: int = 1, note: str = "") -> None:
        self.done = min(self.done + step, self.total)
        if note:
            self.note = note
        self.render(force=step == self.total)

    def log(self, message: str) -> None:
        """Print a log line above the bar so the bar never jumps mid-sentence."""
        if self.quiet:
            self.stream.write(message + "\n")
            return
        self._clear_line()
        self.stream.write(message + "\n")
        self.render(force=True)

    def render(self, force: bool = False) -> None:
        if self.quiet:
            return
        now = time.monotonic()
        if not force and now - self._last_render < 0.08:
            return
        self._last_render = now
        ratio = (self.done / self.total) if self.total else 1.0
        filled = int(round(ratio * self.width))
        bar = "#" * filled + "-" * (self.width - filled)
        elapsed = time.monotonic() - self.started_at
        suffix = f" {self.note}" if self.note else ""
        text = f"[{bar}] {self.done}/{self.total} {ratio:4.0%} {elapsed:5.1f}s {self.label}{suffix}"
        self._clear_line()
        self.stream.write(text[: max(self.stream_width() - 1, 20)])
        self.stream.flush()

    def finish(self) -> None:
        if not self.quiet:
            self.render(force=True)
            self.stream.write("\n")
            self.stream.flush()

    def _clear_line(self) -> None:
        if not self.quiet:
            self.stream.write("\r\033[K")

    @staticmethod
    def stream_width() -> int:
        return getattr(sys.stderr, "width", 100) or 100


class NullProgress:
    """Stand-in used when a caller does not want progress output."""

    def advance(self, step: int = 1, note: str = "") -> None:
        pass

    def log(self, message: str) -> None:
        pass

    def render(self, force: bool = False) -> None:
        pass

    def finish(self) -> None:
        pass


def fmt_bytes(value: Any) -> str:
    """Human-readable byte count for logs and reports."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB"):
        if number < 1024 or unit == "GB":
            return f"{number:.1f} {unit}" if unit != "B" else f"{int(number)} B"
        number /= 1024
    return f"{number:.1f} GB"
