"""Product-line scoping for cross-product document evidence.

Company-wide knowledge sources (DingTalk doc search, shared knowledge bases)
return documents from other product lines — e.g. mikke LIVE docs surface for
SoulChill admin queries because both products have 直播间超管 concepts. This
service answers for the SoulChill product line only, so knowledge evidence
that positively identifies as another product must not enter the evidence
plane: not synthesis packs, not citations, not the answer basis line.
"""

from __future__ import annotations

import os
import re
from typing import Any

DEFAULT_FOREIGN_PRODUCT_MARKERS = "mikke"

# Document titles and the body head carry the product name; a bounded window
# keeps the scan cheap on large payloads while still covering title blocks.
_HEAD_WINDOW_CHARS = 8000
_TAIL_WINDOW_CHARS = 2000


def foreign_product_markers() -> tuple[str, ...]:
    """Comma-separated markers from FOREIGN_PRODUCT_MARKERS; empty disables."""
    raw = os.getenv("FOREIGN_PRODUCT_MARKERS", DEFAULT_FOREIGN_PRODUCT_MARKERS)
    return tuple(
        marker.strip().lower()
        for marker in raw.split(",")
        if marker.strip()
    )


def _marker_patterns(markers: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    patterns: list[re.Pattern[str]] = []
    for marker in markers:
        if re.fullmatch(r"[a-z0-9][a-z0-9 ._-]*", marker):
            # Word-boundary match so "mikke" does not fire inside unrelated
            # identifiers such as "mikkeify".
            patterns.append(re.compile(
                rf"(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])",
                re.IGNORECASE,
            ))
        else:
            patterns.append(re.compile(re.escape(marker), re.IGNORECASE))
    return tuple(patterns)


def foreign_marker_in_text(
    *texts: Any,
    markers: tuple[str, ...] | None = None,
) -> str:
    """Return the first foreign marker found in the given texts, or ''."""
    active = foreign_product_markers() if markers is None else markers
    if not active:
        return ""
    patterns = _marker_patterns(active)
    for value in texts:
        text = value if isinstance(value, str) else ""
        if not text:
            continue
        window = text[:_HEAD_WINDOW_CHARS]
        if len(text) > _HEAD_WINDOW_CHARS + _TAIL_WINDOW_CHARS:
            window += text[-_TAIL_WINDOW_CHARS:]
        for marker, pattern in zip(active, patterns):
            if pattern.search(window):
                return marker
    return ""


def foreign_marker_for_evidence(item: Any) -> str:
    """Detect another product's documents in knowledge-family evidence.

    Only the ``knowledge`` source family is checked: TeamLens-native product
    docs, code, logs and config are already scoped to SoulChill by their
    tools. Tool args are deliberately not scanned — a user asking about a
    foreign product does not make SoulChill results foreign.
    """
    if getattr(item, "source", "") != "knowledge":
        return ""
    metadata = getattr(item, "metadata", None) or {}
    content = getattr(item, "content", "") or ""
    return foreign_marker_in_text(
        getattr(item, "title", ""),
        metadata.get("entity_title"),
        metadata.get("display_excerpt"),
        metadata.get("source_url"),
        getattr(item, "source_uri", ""),
        content,
    )
