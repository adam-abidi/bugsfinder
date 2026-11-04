"""BugsFinder - automated website QA scanner producing crowd-test style reports."""

from __future__ import annotations

__version__ = "0.1.0"

#: What the product is called on screen. The import package and the command stay
#: ``bughunter``; this is the only place the brand is spelled.
DISPLAY_NAME = "BugsFinder"
TAGLINE = "Website QA scanner"

__all__ = ["DISPLAY_NAME", "TAGLINE", "__version__"]
