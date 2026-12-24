"""
Reflection Digest Phase -- cleanup, deduplication, decay, contradiction resolution.

Phase 1 of the reflection pipeline. Cleans up stale knowledge,
merges duplicates, resolves contradictions, and prunes orphan graph nodes.
Runs synchronously since individual operations are fast.
"""

from __future__ import annotations

import json
import math
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

import config
from text_equivalence import TOKEN_RE, same_values

LOG = lambda msg: sys.stderr.write(f"[memory-reflection] {msg}\n")

# Candidate generation: a pair can only reach the SequenceMatcher check when
# its token sets overlap at least this much (prefix filtering is exact for it).
MIN_TOKEN_JACCARD = 0.6
# Tokens present in more rows than this cannot tell records apart and are not indexed
# (rows made only of such tokens are still caught when their text is identical).
MAX_POSTING_LENGTH = 100
# Texts longer than this are compared on their head; keeps SequenceMatcher bounded.
MAX_COMPARE_CHARS = 2000
MIN_LENGTH_RATIO = 0.5

_TOKEN_RE = TOKEN_RE


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(raw: str) -> datetime:
    """Parse a datetime string from DB, always returning UTC-aware datetime."""
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _new_id() -> str:
    return uuid.uuid4().hex


def _parse_json(val: str | None, default: list | dict | None = None) -> list | dict:
    """Safely parse a JSON string, returning default on failure."""
    if val is None:
        return default if default is not None else []
    try:
        return json.loads(val)
    except (json.JSONDecodeError, TypeError):
        return default if default is not None else []


def _blocked_candidates(indices: list[int], tokens: dict[int, frozenset[str]]) -> dict[int, set[int]]:
    """Map each index to the indices it may duplicate, via a prefix-filter inverted index."""
    doc_freq: dict[str, int] = {}
    for idx in indices:
        for tok in tokens[idx]:
            doc_freq[tok] = doc_freq.get(tok, 0) + 1
    postings: dict[str, list[int]] = {}
    for idx in indices:
        ordered = sorted(tokens[idx], key=lambda t: (doc_freq[t], t))
        prefix_len = len(ordered) - math.ceil(MIN_TOKEN_JACCARD * len(ordered)) + 1
        for tok in ordered[:prefix_len]:
            if doc_freq[tok] <= MAX_POSTING_LENGTH:
                postings.setdefault(tok, []).append(idx)
    candidates: dict[int, set[int]] = {}
    for members in postings.values():
        for pos, first in enumerate(members):
            for second in members[pos + 1:]:
                candidates.setdefault(first, set()).add(second)
                candidates.setdefault(second, set()).add(first)
    return candidates


def _is_duplicate(content_a: str, content_b: str, threshold: float) -> bool:
    """True when two texts say the same thing: similar wording, identical values and polarity."""
    len_a, len_b = len(content_a), len(content_b)
    if len_a == 0 or len_b == 0 or min(len_a, len_b) / max(len_a, len_b) < MIN_LENGTH_RATIO:
        return False
    if not same_values(content_a, content_b):
        return False
    return SequenceMatcher(
        None, content_a[:MAX_COMPARE_CHARS], content_b[:MAX_COMPARE_CHARS]
    ).ratio() >= threshold


class DigestPhase:
    """Phase 1: Clean up, deduplicate, decay, resolve contradictions."""

    DECAY_HALF_LIFE = 90  # days

    # Knowledge types that should NEVER decay
    IMMORTAL_TYPES = frozenset({"rule", "prohibition", "convention"})

    # Episode outcomes that resist decay when impact is high
    HIGH_IMPACT_THRESHOLD = 0.7

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def run(self) -> dict:
        """Run full digest. Returns stats dict."""
        stats: dict = {
            "duplicates_merged": 0,
            "decay": {"checked": 0, "archived": 0, "kept": 0},
            "contradictions_found": 0,
            "contradictions": [],
            "contradictions_resolved": 0,
            "orphan_nodes_removed": 0,
            "weak_edges_removed": 0,
        }

        try:
            stats["duplicates_merged"] = self.merge_duplicates()
        except Exception as e:
            LOG(f"merge_duplicates error: {e}")

        try:
            stats["decay"] = self.apply_intelligent_decay()
        except Exception as e:
            LOG(f"apply_intelligent_decay error: {e}")

        try:
            contradictions = self.find_contradictions()
            stats["contradictions_found"] = len(contradictions)
            # The heuristic has no model behind it and flags valid records, so by default the
            # pairs are only reported; MEMORY_DIGEST_RESOLVE_CONTRADICTIONS restores superseding.
            stats["contradictions"] = contradictions
            if config.get_digest_resolve_contradictions():
                for c in contradictions:
                    try:
                        self.resolve_contradiction(c["old_id"], c["new_id"])
                        stats["contradictions_resolved"] += 1
                    except Exception as e:
                        LOG(f"resolve_contradiction error for {c}: {e}")
        except Exception as e:
            LOG(f"find_contradictions error: {e}")

        try:
            stats["orphan_nodes_removed"] = self.cleanup_orphan_nodes()
        except Exception as e:
            LOG(f"cleanup_orphan_nodes error: {e}")

        try:
            stats["weak_edges_removed"] = self.cleanup_weak_edges()
        except Exception as e:
            LOG(f"cleanup_weak_edges error: {e}")

        LOG(f"Digest complete: {stats}")
        return stats

    def merge_duplicates(self, threshold: float = 0.85) -> int:
        """Supersede near-duplicate active records; the newest record always survives.

        Candidates come from token blocking (exact-text buckets plus a prefix-filter
        inverted index), not an all-pairs scan. A candidate pair is merged only when
        the character similarity reaches `threshold` AND the two texts carry the same
        values (numbers, versions, ids) and the same polarity ("100 rpm" and "500 rpm"
        are different facts). The older record is superseded by the newer one; recall
        counts move to the survivor, and records that already pointed at the
        superseded one are re-pointed so no chain ends in a dead record.
        Returns the number of superseded records.
        """
        rows = self.db.execute(
            """SELECT id, type, content, project, tags, confidence,
                      recall_count, created_at
               FROM knowledge
               WHERE status = 'active'
               ORDER BY project, type, created_at DESC, id DESC"""
        ).fetchall()

        if len(rows) < 2:
            return 0

        groups: dict[tuple[str, str], list[dict]] = {}
        for row in rows:
            key = (row["project"] or "general", row["type"])
            groups.setdefault(key, []).append(dict(row))

        merged = 0
        for group_rows in groups.values():
            for keep_idx, remove_idx in self._duplicate_pairs(group_rows, threshold):
                self._supersede_duplicate(group_rows[keep_idx], group_rows[remove_idx])
                merged += 1

        if merged > 0:
            self.db.commit()
            LOG(f"Merged {merged} duplicate knowledge records")

        return merged

    @staticmethod
    def _duplicate_pairs(group_rows: list[dict], threshold: float) -> list[tuple[int, int]]:
        """Return (keep_index, remove_index) pairs; `group_rows` is ordered newest first.

        A row is removed at most once and a removed row never acts as a survivor, so
        every pair points at a record that stays active.
        """
        removed: set[int] = set()
        pairs: list[tuple[int, int]] = []

        # Exact duplicates (after whitespace/case normalisation) collapse in O(n).
        seen: dict[str, int] = {}
        distinct: list[int] = []
        for idx, row in enumerate(group_rows):
            norm = " ".join((row["content"] or "").lower().split())
            if not norm:
                continue
            if norm in seen:
                pairs.append((seen[norm], idx))
                removed.add(idx)
            else:
                seen[norm] = idx
                distinct.append(idx)

        tokens = {idx: frozenset(_TOKEN_RE.findall(group_rows[idx]["content"].lower())) for idx in distinct}
        candidates = _blocked_candidates([i for i in distinct if tokens[i]], tokens)
        for idx in sorted(candidates):
            if idx in removed:
                continue
            for other in sorted(candidates[idx]):
                if other in removed or other <= idx:
                    continue
                if _is_duplicate(group_rows[idx]["content"], group_rows[other]["content"], threshold):
                    pairs.append((idx, other))
                    removed.add(other)
        return pairs

    def _supersede_duplicate(self, keep: dict, remove: dict) -> None:
        self.db.execute(
            """UPDATE knowledge
               SET status = 'superseded',
                   superseded_by = ?
               WHERE id = ?""",
            (keep["id"], remove["id"]),
        )
        # Records the removed one had superseded now point at the live survivor.
        self.db.execute(
            "UPDATE knowledge SET superseded_by = ? WHERE superseded_by = ? AND status = 'superseded'",
            (keep["id"], remove["id"]),
        )
        keep["recall_count"] = (keep["recall_count"] or 0) + (remove["recall_count"] or 0)
        self.db.execute(
            "UPDATE knowledge SET recall_count = ? WHERE id = ?",
            (keep["recall_count"], keep["id"]),
        )
        self.db.execute(
            """INSERT OR IGNORE INTO knowledge_nodes (knowledge_id, node_id, role, strength)
               SELECT ?, node_id, role, strength
               FROM knowledge_nodes WHERE knowledge_id = ?""",
            (keep["id"], remove["id"]),
        )

    def apply_intelligent_decay(self) -> dict:
        """
        Apply decay based on node type and usage patterns:
        - Rules/prohibitions: NEVER decay
        - High-impact episodes (impact > 0.7): NEVER decay
        - Skills: decay by usage (not used in 30+ days)
        - Episodes: impact-based (high impact = slower decay)
        - Facts/solutions: time-based with recall reinforcement

        Returns: {checked, archived, kept}
        """
        result = {"checked": 0, "archived": 0, "kept": 0}
        now = datetime.now(timezone.utc)

        # Process knowledge records
        rows = self.db.execute(
            """SELECT id, type, content, confidence, source, created_at,
                      last_confirmed, recall_count, last_recalled, tags
               FROM knowledge
               WHERE status = 'active'"""
        ).fetchall()

        for row in rows:
            result["checked"] += 1
            kid = row["id"]
            ktype = row["type"]
            confidence = row["confidence"] or 1.0

            # NEVER decay rules and prohibitions
            if ktype in self.IMMORTAL_TYPES:
                result["kept"] += 1
                continue

            # Check for high-impact tag
            tags = _parse_json(row["tags"])
            if "critical" in tags or "never-decay" in tags:
                result["kept"] += 1
                continue

            # Calculate age in days
            try:
                created = _parse_dt(row["created_at"])
                age_days = (now - created).days
            except (ValueError, AttributeError):
                result["kept"] += 1
                continue

            # Calculate effective age considering recalls
            recall_count = row["recall_count"] or 0
            last_recalled = row["last_recalled"]

            # Each recall effectively reduces perceived age
            effective_age = age_days
            if recall_count > 0 and last_recalled:
                try:
                    last_recall_dt = _parse_dt(last_recalled)
                    days_since_recall = (now - last_recall_dt).days
                    # Recalls reset the decay clock partially
                    effective_age = min(age_days, days_since_recall + (age_days // (recall_count + 1)))
                except (ValueError, AttributeError):
                    pass

            # Exponential decay: score = 2^(-t/half_life)
            decay_score = math.pow(2, -effective_age / self.DECAY_HALF_LIFE)

            # Apply confidence modifier (high confidence decays slower)
            adjusted_score = decay_score * (0.5 + 0.5 * confidence)

            # Source modifier: auto-saved content decays faster
            if row["source"] == "auto":
                adjusted_score *= 0.8

            # Archive threshold
            archive_threshold = 0.15
            if ktype in ("episode", "observation"):
                archive_threshold = 0.10  # episodes can live longer

            if adjusted_score < archive_threshold:
                self.db.execute(
                    "UPDATE knowledge SET status = 'archived' WHERE id = ?",
                    (kid,),
                )
                result["archived"] += 1
            else:
                result["kept"] += 1

        # Process episodes separately
        episode_rows = self.db.execute(
            """SELECT id, impact_score, outcome, timestamp
               FROM episodes"""
        ).fetchall()

        for row in episode_rows:
            result["checked"] += 1

            # High-impact and failure episodes never decay
            if (row["impact_score"] or 0) >= self.HIGH_IMPACT_THRESHOLD:
                result["kept"] += 1
                continue
            if row["outcome"] == "failure":
                result["kept"] += 1
                continue

            try:
                ts = _parse_dt(row["timestamp"])
                age_days = (now - ts).days
            except (ValueError, AttributeError):
                result["kept"] += 1
                continue

            # Routine episodes decay after 180 days
            if row["outcome"] == "routine" and age_days > 180:
                # Don't delete episodes, just mark them
                # (episodes don't have status field, so we skip actual archival)
                result["archived"] += 1
            else:
                result["kept"] += 1

        if result["archived"] > 0:
            self.db.commit()
            LOG(f"Decay: archived {result['archived']} of {result['checked']} records")

        return result

    def find_contradictions(self) -> list[dict]:
        """
        Find pairs of knowledge records that may contradict each other.
        Strategy: same project + same type + overlapping concepts + different content.
        Returns list of {old_id, new_id, reason}.
        """
        contradictions: list[dict] = []

        # Get active knowledge with their linked graph nodes
        rows = self.db.execute(
            """SELECT k.id, k.type, k.content, k.project, k.created_at,
                      k.confidence, k.recall_count,
                      GROUP_CONCAT(gn.name, '|') as concepts
               FROM knowledge k
               LEFT JOIN knowledge_nodes kn ON kn.knowledge_id = k.id
               LEFT JOIN graph_nodes gn ON kn.node_id = gn.id
               WHERE k.status = 'active'
               GROUP BY k.id
               ORDER BY k.project, k.type, k.created_at"""
        ).fetchall()

        if len(rows) < 2:
            return contradictions

        # Group by (project, type) for comparison
        groups: dict[tuple[str, str], list[dict]] = {}
        for row in rows:
            key = (row["project"] or "general", row["type"])
            entry = dict(row)
            entry["concept_set"] = set(
                (entry.get("concepts") or "").split("|")
            ) - {"", None}
            groups.setdefault(key, []).append(entry)

        for group_key, group_rows in groups.items():
            for i in range(len(group_rows)):
                for j in range(i + 1, len(group_rows)):
                    a = group_rows[i]
                    b = group_rows[j]

                    # Need overlapping concepts
                    if not a["concept_set"] or not b["concept_set"]:
                        continue
                    overlap = a["concept_set"] & b["concept_set"]
                    if not overlap:
                        continue

                    # Need at least 50% concept overlap
                    union = a["concept_set"] | b["concept_set"]
                    if len(overlap) / len(union) < 0.5:
                        continue

                    # Check content dissimilarity
                    sim = SequenceMatcher(
                        None, a["content"], b["content"]
                    ).ratio()

                    # Similar concepts but different content = potential contradiction
                    if 0.2 < sim < 0.6:
                        # Older record is the one to supersede
                        old, new = (a, b) if a["created_at"] < b["created_at"] else (b, a)
                        contradictions.append({
                            "old_id": old["id"],
                            "new_id": new["id"],
                            "reason": f"Same concepts ({', '.join(list(overlap)[:3])}) "
                                      f"but divergent content (sim={sim:.2f})",
                            "shared_concepts": list(overlap),
                        })

        LOG(f"Found {len(contradictions)} potential contradictions")
        return contradictions

    def resolve_contradiction(self, old_id: int, new_id: int) -> None:
        """Supersede old record with new one. Keep link for history."""
        # Check both exist and are active
        old = self.db.execute(
            "SELECT id, status FROM knowledge WHERE id = ?", (old_id,)
        ).fetchone()
        new = self.db.execute(
            "SELECT id, status FROM knowledge WHERE id = ?", (new_id,)
        ).fetchone()

        if not old or not new:
            LOG(f"resolve_contradiction: record not found (old={old_id}, new={new_id})")
            return
        if old["status"] != "active":
            return

        self.db.execute(
            """UPDATE knowledge
               SET status = 'superseded', superseded_by = ?
               WHERE id = ?""",
            (new_id, old_id),
        )

        # Create a 'supersedes' edge if both have graph nodes
        old_nodes = self.db.execute(
            "SELECT node_id FROM knowledge_nodes WHERE knowledge_id = ?",
            (old_id,),
        ).fetchall()
        new_nodes = self.db.execute(
            "SELECT node_id FROM knowledge_nodes WHERE knowledge_id = ?",
            (new_id,),
        ).fetchall()

        if old_nodes and new_nodes:
            # Create edge from new concept to old concept
            for on in old_nodes:
                for nn in new_nodes:
                    if on["node_id"] != nn["node_id"]:
                        try:
                            self.db.execute(
                                """INSERT OR IGNORE INTO graph_edges
                                   (id, source_id, target_id, relation_type, weight, context, created_at)
                                   VALUES (?, ?, ?, 'supersedes', 1.0, ?, ?)""",
                                (
                                    _new_id(),
                                    nn["node_id"],
                                    on["node_id"],
                                    f"Knowledge {new_id} supersedes {old_id}",
                                    _now(),
                                ),
                            )
                        except sqlite3.IntegrityError:
                            pass  # edge already exists

        self.db.commit()
        LOG(f"Resolved contradiction: {old_id} superseded by {new_id}")

    def cleanup_orphan_nodes(self) -> int:
        """Remove graph nodes with no edges and no knowledge links."""
        cursor = self.db.execute(
            """DELETE FROM graph_nodes
               WHERE id NOT IN (
                   SELECT DISTINCT source_id FROM graph_edges
                   UNION
                   SELECT DISTINCT target_id FROM graph_edges
               )
               AND id NOT IN (
                   SELECT DISTINCT node_id FROM knowledge_nodes
               )
               AND status = 'active'
               AND mention_count <= 1"""
        )
        self.db.commit()
        count = cursor.rowcount
        if count > 0:
            LOG(f"Removed {count} orphan graph nodes")
        return count

    def cleanup_weak_edges(self, min_weight: float = 0.1) -> int:
        """Remove edges below the minimum weight threshold."""
        cursor = self.db.execute(
            "DELETE FROM graph_edges WHERE weight < ?", (min_weight,)
        )
        self.db.commit()
        count = cursor.rowcount
        if count > 0:
            LOG(f"Removed {count} weak edges (weight < {min_weight})")
        return count
