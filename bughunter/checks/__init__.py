"""Check modules. Importing this package registers every check in the registry."""

from __future__ import annotations

from bughunter.checks import (  # noqa: F401  (import for side effects: registration)
    a11y,
    console,
    content,
    images,
    interactive,
    layout,
    links,
    performance,
    responsive,
    seo,
)
from bughunter.checks.base import (
    CheckContext,
    CheckEntry,
    PageSnapshot,
    entries_for,
    registry,
    run_check,
)

__all__ = [
    "CheckContext",
    "CheckEntry",
    "PageSnapshot",
    "entries_for",
    "registry",
    "run_check",
]
