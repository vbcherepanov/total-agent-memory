"""Excluded-tag filtering applied where candidates are chosen, not after they were cut.

Tags are stored as a JSON array string, so a whole tag is the quoted text
``"tag"``; the predicate matches that, which keeps ``disaster-recovery`` out of
the reach of the excluded ``recovery``. The same SQL runs on SQLite and PostgreSQL.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence

from config import has_excluded_tag

LIKE_ESCAPE = "!"
# A tier whose source cannot filter in SQL asks for a wider window until its quota
# is filled; the window grows by this factor up to the cap below.
REFILL_GROWTH = 4
REFILL_MAX_WINDOW = 5000
ID_BATCH = 400


def _like_pattern(tag: str) -> str:
    escaped = tag.strip().lower()
    for char in (LIKE_ESCAPE, "%", "_"):
        escaped = escaped.replace(char, LIKE_ESCAPE + char)
    return f'%"{escaped}"%'


def excluded_tags_predicate(excluded: Sequence[str], column: str = "k.tags") -> tuple[str, list[str]]:
    """SQL condition that is true for rows carrying none of `excluded`, with its parameters.

    Empty `excluded` gives ``("1=1", [])`` so callers can always add the condition.
    """
    patterns = [_like_pattern(tag) for tag in excluded if tag.strip()]
    if not patterns:
        return "1=1", []
    clauses = " OR ".join(f"lower(COALESCE({column}, '')) LIKE ? ESCAPE '{LIKE_ESCAPE}'" for _ in patterns)
    return f"NOT ({clauses})", patterns


def excluded_ids(db: sqlite3.Connection, ids: Sequence[int], excluded: Sequence[str]) -> set[int]:
    """The subset of knowledge `ids` whose tags hit `excluded`."""
    if not ids or not excluded:
        return set()
    hit: set[int] = set()
    unique = list(dict.fromkeys(ids))
    for offset in range(0, len(unique), ID_BATCH):
        batch = unique[offset:offset + ID_BATCH]
        rows = db.execute(
            f"SELECT id, tags FROM knowledge WHERE id IN ({','.join('?' for _ in batch)})", batch,
        ).fetchall()
        hit.update(int(row[0]) for row in rows if has_excluded_tag(row[1], tuple(excluded)))
    return hit


def fill_quota(
    fetch: Callable[[int], list[tuple[int, float]]],
    quota: int,
    db: sqlite3.Connection,
    excluded: Sequence[str],
) -> list[tuple[int, float]]:
    """Ranked `(id, score)` hits of `fetch(window)` without excluded rows, widening the window until
    `quota` rows are kept or the source ran out (it returned fewer rows than asked for).

    Used by tiers that rank outside SQL (representation vectors), where the exclusion cannot be
    part of the query.
    """
    window = quota
    while True:
        hits = fetch(window)
        dropped = excluded_ids(db, [kid for kid, _ in hits], excluded)
        kept = [(kid, score) for kid, score in hits if kid not in dropped]
        if len(kept) >= quota or len(hits) < window or window >= REFILL_MAX_WINDOW:
            return kept[:quota]
        window = min(window * REFILL_GROWTH, REFILL_MAX_WINDOW)
