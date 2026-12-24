"""
Concept Extractor — extract concepts, entities, and relations from text.

Two modes:
1. Fast local extraction (match against existing graph nodes) — <10ms
2. Deep extraction via LLM (create new concepts) — ~2-5 seconds

All graph operations use raw SQLite. LLM calls routed through llm_provider
abstraction (ollama by default; openai/anthropic if configured via env).
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

import config
from config import get_triple_max_calls, get_triple_max_predict, get_triple_timeout_sec
from llm_provider import ProviderUnavailable
from secret_redaction import redact_secrets

OLLAMA_URL = "http://localhost:11434"
LOG = lambda msg: sys.stderr.write(f"[memory-extractor] {msg}\n")

# Input is split into chunks of at most this many chars (paragraph/sentence cuts).
EXTRACT_CHUNK_CHARS = 3000
# Upper bound on chunks per record; the rest of a huge text is ignored.
EXTRACT_MAX_CHUNKS = 12
# A cut-off answer is retried on halves only while the piece is longer than this.
EXTRACT_MIN_SPLIT_CHARS = 400
# How many times a piece may be halved after its answer was cut off.
EXTRACT_MAX_SPLIT_DEPTH = 3
# Evidence kept from an unparseable answer (chars from its end).
EXTRACT_TAIL_CHARS = 120
# HTTP statuses of a server that rejects the schema request but would answer plain.
_SCHEMA_REJECTED_STATUSES = frozenset({400, 404, 405, 415, 422, 501})
# One provider call may be retried once without the schema, so it can take this many timeouts.
EXTRACT_ATTEMPTS_PER_CALL = 2


class _CallBudget:
    """LLM calls and wall-clock time one record may use; keeps a record far below the queue's reclaim window."""

    def __init__(self, max_calls: int, seconds: float) -> None:
        self.calls_left = max_calls
        self.deadline = time.monotonic() + seconds
        self.exhausted = False

    def take(self) -> bool:
        if self.calls_left <= 0 or time.monotonic() >= self.deadline:
            self.exhausted = True
            return False
        self.calls_left -= 1
        return True


def record_budget_seconds() -> float:
    """Wall-clock budget of one record: every allowed call at the full timeout."""
    return get_triple_max_calls() * get_triple_timeout_sec()


def worst_case_record_seconds() -> float:
    """Longest a record can run: the budget, plus the one call in flight when it runs out."""
    return record_budget_seconds() + EXTRACT_ATTEMPTS_PER_CALL * get_triple_timeout_sec()


_EXTRACT_LIST_KEYS = (
    "concepts", "capabilities", "composable_with", "entities", "relations", "key_patterns",
)


def _object_schema(**properties: dict) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


_STR = {"type": "string"}
_STR_LIST = {"type": "array", "items": _STR}

# Result shape for schema-constrained decoding. Every property is required and
# every object closed, which is what OpenAI strict mode demands.
EXTRACTION_SCHEMA: dict = _object_schema(
    concepts={"type": "array", "items": _object_schema(
        name=_STR, category=_STR, strength={"type": "number"})},
    capabilities=_STR_LIST,
    composable_with=_STR_LIST,
    entities={"type": "array", "items": _object_schema(name=_STR, type=_STR)},
    relations={"type": "array", "items": _object_schema(source=_STR, target=_STR, type=_STR)},
    key_patterns=_STR_LIST,
)

# Module-level provider cache keyed by phase. Rebuilt on env change only via
# manual MCP restart (matches current Ollama-probe caching semantics).
_provider_cache: dict[str, Any] = {}


def _get_phase_provider(phase: str):
    """Return cached LLMProvider for phase, building it from env on first use."""
    from llm_provider import make_provider
    name = config.get_phase_provider(phase)
    cache_key = f"{phase}:{name}"  # the chain may resolve to another provider later
    cached = _provider_cache.get(cache_key)
    if cached is not None:
        return cached
    provider = make_provider(name)
    _provider_cache[cache_key] = provider
    return provider


def _now() -> str:
    """Return current UTC timestamp in ISO 8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id() -> str:
    """Generate a new UUID hex string."""
    return uuid.uuid4().hex


def _empty_extraction() -> dict[str, Any]:
    return {key: [] for key in _EXTRACT_LIST_KEYS}


def _split_at(text: str, limit: int) -> int:
    """Index at which to cut `text` so the head is <= limit, preferring paragraph then sentence ends."""
    window = text[:limit]
    floor = limit // 2
    for marker in ("\n\n", "\n", ". ", "? ", "! "):
        idx = window.rfind(marker)
        if idx >= floor:
            return idx + len(marker)
    idx = window.rfind(" ")
    return idx + 1 if idx >= floor else limit


def split_for_extraction(text: str, chunk_chars: int = EXTRACT_CHUNK_CHARS,
                         max_chunks: int = EXTRACT_MAX_CHUNKS) -> list[str]:
    """Cut `text` into chunks of at most `chunk_chars`, on paragraph/sentence boundaries."""
    chunks: list[str] = []
    rest = text.strip()
    while rest and len(chunks) < max_chunks:
        if len(rest) <= chunk_chars:
            chunks.append(rest)
            break
        cut = _split_at(rest, chunk_chars)
        chunks.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest and len(chunks) >= max_chunks:
        LOG(f"Deep extraction: text exceeds {max_chunks} chunks, ignoring the last {len(rest)} chars")
    return [c for c in chunks if c]


def _split_in_half(text: str) -> tuple[str, str]:
    cut = _split_at(text, len(text) // 2 + 1)
    return text[:cut].strip(), text[cut:].strip()


def _looks_cut_off(raw: str) -> bool:
    """True when an unparseable answer stops mid-way instead of ending with a brace or fence."""
    tail = raw.strip()
    return bool(tail) and not tail.endswith(("}", "```"))


def _parse_failure_message(raw: str, cut_off: bool) -> str:
    clean, _ = redact_secrets(raw)
    tail = " ".join(clean.split())[-EXTRACT_TAIL_CHARS:]
    return (
        "could not parse JSON from LLM response "
        f"(truncated={cut_off}, chars={len(raw)}, tail={tail!r})"
    )


def _name_key(item: Any) -> str:
    return str(item.get("name", "")).lower().strip() if isinstance(item, dict) else ""


def _normalise_extraction(parsed: dict) -> dict[str, Any]:
    """Keep the six list keys, lowercase concept names, default strength/category/type."""
    result: dict[str, Any] = {}
    for key in _EXTRACT_LIST_KEYS:
        val = parsed.get(key, [])
        result[key] = val if isinstance(val, list) else []

    for concept in result["concepts"]:
        if isinstance(concept, dict) and "name" in concept:
            concept["name"] = str(concept["name"]).lower().strip()
            concept.setdefault("strength", 0.8)
            concept.setdefault("category", "domain")

    valid_entity_types = {"person", "project", "company", "technology"}
    for entity in result["entities"]:
        if isinstance(entity, dict) and entity.get("type") not in valid_entity_types:
            entity["type"] = "technology"
    return result


def _strength(item: dict) -> float:
    try:
        return float(item.get("strength", 0.0))
    except (TypeError, ValueError):
        return 0.0


def _merge_into(target: dict[str, Any], part: dict[str, Any]) -> None:
    """Fold one piece's result into `target`: dedupe by name, keep max strength, union the rest."""
    by_name = {_name_key(c): c for c in target["concepts"] if _name_key(c)}
    for concept in part["concepts"]:
        key = _name_key(concept)
        if not key:
            continue
        known = by_name.get(key)
        if known is None:
            by_name[key] = concept
            target["concepts"].append(concept)
        elif _strength(concept) > _strength(known):
            known["strength"] = concept["strength"]

    known_entities = {_name_key(e) for e in target["entities"]}
    for entity in part["entities"]:
        key = _name_key(entity)
        if key and key not in known_entities:
            known_entities.add(key)
            target["entities"].append(entity)

    known_relations = {_relation_key(r) for r in target["relations"]}
    for relation in part["relations"]:
        key = _relation_key(relation)
        if key and key not in known_relations:
            known_relations.add(key)
            target["relations"].append(relation)

    for key in ("capabilities", "composable_with", "key_patterns"):
        seen = {str(v).lower().strip() for v in target[key]}
        for value in part[key]:
            norm = str(value).lower().strip()
            if norm and norm not in seen:
                seen.add(norm)
                target[key].append(value)


def _relation_key(relation: Any) -> tuple[str, str, str] | None:
    if not isinstance(relation, dict):
        return None
    return tuple(str(relation.get(k, "")).lower().strip() for k in ("source", "target", "type"))  # type: ignore[return-value]


def _schema_rejected(exc: Exception) -> bool:
    """True when a provider says it cannot do schema-constrained output (so a plain call may work)."""
    if isinstance(exc, NotImplementedError):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _SCHEMA_REJECTED_STATUSES
    text = str(exc).lower()
    return "not supported" in text or "unsupported" in text


_shared_extractors: dict[int, "ConceptExtractor"] = {}


def shared_extractor(db: sqlite3.Connection) -> "ConceptExtractor":
    """One extractor per connection, reused for the life of the process.

    The node-name cache lives on the instance. Callers that construct a fresh
    ConceptExtractor per save throw that cache away every time, so
    `_get_node_names` re-reads the whole `graph_nodes` table on every write —
    O(N) per save, O(N^2) over an ingest. Measured on BEAM: 25.6 msg/s at 15k
    nodes, 10.8 at 60k, 6.3 at 139k, on identical code.

    Keyed by connection identity so a second Store (tests, benchmarks) does not
    inherit another one's cache.
    """
    key = id(db)
    inst = _shared_extractors.get(key)
    if inst is None:
        inst = ConceptExtractor(db)
        _shared_extractors[key] = inst
    return inst


class ConceptExtractor:
    """Extract concepts, entities, and relations from text.

    Two modes:
    1. Fast local extraction (match against existing graph nodes) -- <10ms
    2. Deep extraction via Ollama (create new concepts) -- ~2-5 seconds
    """

    # Overridable via env; falls back to a model that's actually installed locally.
    import os as _os
    OLLAMA_MODEL: str = _os.environ.get("MEMORY_LLM_MODEL", "qwen2.5-coder:7b")

    EXTRACTION_PROMPT: str = """Analyze this content and extract structured information.
Return ONLY valid JSON, no explanation.

{{
  "concepts": [
    {{"name": "concept_name_lowercase", "category": "domain|pattern|technology", "strength": 0.9}}
  ],
  "capabilities": ["what this code/solution CAN DO"],
  "composable_with": ["what other systems this needs or works with"],
  "entities": [
    {{"name": "entity_name", "type": "person|project|company|technology"}}
  ],
  "relations": [
    {{"source": "entity_a", "target": "entity_b", "type": "relation_type"}}
  ],
  "key_patterns": ["architectural patterns used"]
}}

Content:
{content}"""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self._node_names_cache: dict[str, dict] | None = None
        self._cache_timestamp: float = 0
        # Providers that refused a schema request; they get plain calls from then on.
        self._schema_refused: set[str] = set()

    def extract_fast(self, text: str) -> dict:
        """Fast local extraction by matching against existing graph nodes.

        Tokenizes text, matches against node names. No LLM call.
        <10ms for typical inputs.

        Returns:
            {"concepts": [{"id": str, "name": str, "strength": float}],
             "entities": [{"id": str, "name": str, "type": str}]}
        """
        if not text:
            return {"concepts": [], "entities": []}

        node_cache = self._get_node_names()
        if not node_cache:
            return {"concepts": [], "entities": []}

        tokens = self._tokenize(text)
        concepts: list[dict] = []
        entities: list[dict] = []
        seen_ids: set[str] = set()

        for token in tokens:
            if token in node_cache:
                node = node_cache[token]
                nid = node["id"]
                if nid in seen_ids:
                    continue
                seen_ids.add(nid)

                entry = {"id": nid, "name": node["name"], "strength": 1.0}
                node_type = node.get("type", "")

                if node_type in ("person", "project", "company", "technology"):
                    entry["type"] = node_type
                    entities.append(entry)
                else:
                    concepts.append(entry)

        return {"concepts": concepts, "entities": entities}

    def extract_deep(self, text: str, strict: bool = False) -> dict:
        """Deep extraction via the LLM. Pure: reads and writes no graph rows.

        ~2-5 seconds depending on text length and model speed.

        Returns full extraction result with concepts, capabilities,
        composable_with, entities, relations, key_patterns.
        Returns empty structure on LLM failure, unless `strict`: then an
        unreachable provider raises ProviderUnavailable and an unparseable
        answer raises ValueError, so a durable queue can retry the item
        instead of recording an empty extraction as done.

        Safe to call from several threads at once; `link` is not.
        """
        empty: dict[str, Any] = {
            "concepts": [],
            "capabilities": [],
            "composable_with": [],
            "entities": [],
            "relations": [],
            "key_patterns": [],
        }

        if not text:
            return empty

        # Skip silently if no LLM is configured (no errors, no logs)
        try:
            from config import has_llm
            llm_ready = has_llm("triple")
        except Exception:
            llm_ready = True
        if not llm_ready:
            if strict:
                raise ProviderUnavailable("LLM unavailable")
            return empty

        result = _empty_extraction()
        budget = _CallBudget(get_triple_max_calls(), record_budget_seconds())
        for chunk in split_for_extraction(text):
            if budget.exhausted:
                break
            try:
                parts = self._extract_piece(chunk, 0, strict, budget)
            except ProviderUnavailable:
                if strict:
                    raise
                break
            for part in parts:
                _merge_into(result, part)

        if budget.exhausted:
            kept = sum(len(result[key]) for key in _EXTRACT_LIST_KEYS)
            if kept == 0 and strict:
                raise ValueError(
                    f"deep extraction used its budget of {get_triple_max_calls()} LLM calls "
                    "without extracting anything: budget_exhausted=True")
            LOG(f"Deep extraction: budget exhausted, keeping the partial result ({kept} items)")
            result["partial"] = True
            result["budget_exhausted"] = True

        LOG(
            f"Deep extraction: {len(result['concepts'])} concepts, "
            f"{len(result['entities'])} entities, {len(result['relations'])} relations"
        )
        return result

    def _extract_piece(self, piece: str, depth: int, strict: bool,
                       budget: _CallBudget | None = None) -> list[dict]:
        """Extract one piece of text; halves it and retries when the answer was cut off.

        Returns what was extracted so far once `budget` runs out.
        """
        if budget is not None and not budget.take():
            return []
        prompt = self.EXTRACTION_PROMPT.format(content=piece)
        raw_response = self._ollama_generate(prompt)
        if raw_response is None:
            LOG("Deep extraction failed: no response from LLM")
            raise ProviderUnavailable("no response from LLM")

        parsed = self._parse_json_response(raw_response)
        if isinstance(parsed, dict) and any(key in parsed for key in _EXTRACT_LIST_KEYS):
            return [_normalise_extraction(parsed)]

        cut_off = _looks_cut_off(raw_response)
        if cut_off and depth < EXTRACT_MAX_SPLIT_DEPTH and len(piece) > EXTRACT_MIN_SPLIT_CHARS:
            first, second = _split_in_half(piece)
            LOG(f"Deep extraction: answer cut off, retrying {len(piece)} chars as two halves")
            return (self._extract_piece(first, depth + 1, strict, budget)
                    + self._extract_piece(second, depth + 1, strict, budget))

        LOG("Deep extraction failed: could not parse JSON from response")
        if strict:
            raise ValueError(_parse_failure_message(raw_response, cut_off))
        return []

    def extract_and_link(
        self,
        text: str,
        knowledge_id: int | None = None,
        deep: bool = False,
    ) -> dict:
        """Extract concepts and optionally link to a knowledge record.

        Uses fast extraction by default, deep if requested.
        If knowledge_id provided, creates knowledge_nodes links.
        Creates new graph_nodes for concepts not yet in graph.
        Creates graph_edges for extracted relations.

        Returns extraction result.
        """
        if deep:
            result = self.extract_deep(text)
        else:
            result = self.extract_fast(text)
        return self.link(result, knowledge_id=knowledge_id)

    def link(self, result: dict, knowledge_id: int | None = None) -> dict:
        """Persist an extraction result: graph nodes, knowledge links, relation edges.

        Writes through this extractor's SQLite connection, so it must run on
        the thread that owns it.
        """
        # Ensure all concepts exist as graph nodes
        concept_node_ids: list[tuple[str, float]] = []
        for concept in result.get("concepts", []):
            if not isinstance(concept, dict):
                continue
            name = concept.get("name", "")
            if not name:
                continue
            strength = float(concept.get("strength", 0.8))
            category = concept.get("category", "domain")
            node_id = self._ensure_node(name, type=category)
            concept["id"] = node_id
            concept_node_ids.append((node_id, strength))

        # Ensure all entities exist as graph nodes
        entity_node_ids: list[tuple[str, float]] = []
        for entity in result.get("entities", []):
            if not isinstance(entity, dict):
                continue
            name = entity.get("name", "")
            if not name:
                continue
            etype = entity.get("type", "technology")
            node_id = self._ensure_node(name, type=etype)
            entity["id"] = node_id
            entity_node_ids.append((node_id, 1.0))

        # Link to knowledge record if provided
        if knowledge_id is not None:
            all_links = concept_node_ids + entity_node_ids
            for node_id, strength in all_links:
                try:
                    self.db.execute(
                        """INSERT OR REPLACE INTO knowledge_nodes
                           (knowledge_id, node_id, role, strength)
                           VALUES (?, ?, 'related', ?)""",
                        (knowledge_id, node_id, strength),
                    )
                except sqlite3.Error as exc:
                    LOG(f"Failed to link knowledge {knowledge_id} -> node {node_id}: {exc}")

        # Create graph edges for extracted relations (deep mode only)
        for relation in result.get("relations", []):
            if not isinstance(relation, dict):
                continue
            source_name = str(relation.get("source", "")).lower().strip()
            target_name = str(relation.get("target", "")).lower().strip()
            rel_type = str(relation.get("type", "related")).lower().strip()

            if not source_name or not target_name or source_name == target_name:
                continue

            source_id = self._ensure_node(source_name, type="concept")
            target_id = self._ensure_node(target_name, type="concept")

            try:
                # Check for existing edge
                existing = self.db.execute(
                    """SELECT id, weight FROM graph_edges
                       WHERE source_id = ? AND target_id = ? AND relation_type = ?""",
                    (source_id, target_id, rel_type),
                ).fetchone()

                if existing:
                    new_weight = min((existing[1] or 1.0) + 0.1, 10.0)
                    self.db.execute(
                        """UPDATE graph_edges
                           SET weight = ?, last_reinforced_at = ?,
                               reinforcement_count = reinforcement_count + 1
                           WHERE id = ?""",
                        (new_weight, _now(), existing[0]),
                    )
                else:
                    edge_id = _new_id()
                    self.db.execute(
                        """INSERT INTO graph_edges
                           (id, source_id, target_id, relation_type, weight, created_at)
                           VALUES (?, ?, ?, ?, 1.0, ?)""",
                        (edge_id, source_id, target_id, rel_type, _now()),
                    )
            except sqlite3.Error as exc:
                LOG(f"Failed to create edge {source_name} -> {target_name}: {exc}")

        try:
            self.db.commit()
        except sqlite3.Error as exc:
            LOG(f"Commit failed after extract_and_link: {exc}")

        # No blanket invalidation: every node created above was written into
        # the cache by `_ensure_node`, and the 60s TTL still picks up nodes
        # created by other writers.

        return result

    def _cache_put(self, name_lower: str, node_id: str, type: str) -> None:
        """Add a freshly created node to the warm cache.

        The alternative — dropping the whole cache — turns the next save into a
        full re-read of `graph_nodes`. Because almost every save creates at
        least one node, that made the cache never survive a single save and
        the write path O(N) per save, O(N²) overall: measured ingest fell from
        25.6 to 10.8 messages/second between a 5.7k and a 38k record store.
        """
        if self._node_names_cache is not None and name_lower:
            self._node_names_cache[name_lower] = {
                "id": node_id,
                "name": name_lower,
                "type": type,
            }

    def _get_node_names(self) -> dict[str, dict]:
        """Cache of all graph node names for fast matching.

        Refreshed at most every 60s, and kept up to date in between by
        `_cache_put`, so a node this process creates is visible immediately
        while nodes written by another process arrive within the TTL.
        """
        now = time.monotonic()
        if self._node_names_cache is not None and (now - self._cache_timestamp) < 60:
            return self._node_names_cache

        cache: dict[str, dict] = {}
        try:
            # Names with a colon can never equal a token from _tokenize, which
            # has none; that leaves out the "save:<id>:<time>" event node every
            # save adds, so the refresh no longer grows with the store (1.7 s
            # per refresh at 1M records).
            try:
                rows = self.db.execute(
                    "SELECT id, name, type FROM graph_nodes INDEXED BY idx_graph_nodes_matchable "
                    "WHERE status = 'active' AND instr(name, ':') = 0"
                ).fetchall()
            except sqlite3.OperationalError:  # before migration 037
                rows = self.db.execute(
                    "SELECT id, name, type FROM graph_nodes WHERE status = 'active' AND instr(name, ':') = 0"
                ).fetchall()
            for row in rows:
                name_lower = row[1].lower().strip() if row[1] else ""
                if name_lower:
                    cache[name_lower] = {
                        "id": row[0],
                        "name": row[1],
                        "type": row[2],
                    }
        except sqlite3.Error as exc:
            LOG(f"Failed to load node names: {exc}")
            return cache

        self._node_names_cache = cache
        self._cache_timestamp = now
        LOG(f"Node cache refreshed: {len(cache)} nodes")
        return cache

    def _tokenize(self, text: str) -> set[str]:
        """Tokenize text into words, bigrams, and trigrams (lowercased)."""
        # Extract words (at least 2 chars, alphanumeric + hyphens/underscores)
        words = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9][\w-]{1,}", text.lower())
        tokens: set[str] = set()

        for word in words:
            clean = word.strip("-_")
            if len(clean) >= 2:
                tokens.add(clean)

        # Bigrams from consecutive words
        for i in range(len(words) - 1):
            bigram = f"{words[i]} {words[i + 1]}"
            tokens.add(bigram)

        # Trigrams from consecutive words
        for i in range(len(words) - 2):
            trigram = f"{words[i]} {words[i + 1]} {words[i + 2]}"
            tokens.add(trigram)

        return tokens

    def _ollama_generate(self, prompt: str) -> str | None:
        """Run triple-extraction completion through the configured LLM provider.

        Name kept for backward compat with tests that monkeypatch this method.
        Provider selected via MEMORY_TRIPLE_PROVIDER / MEMORY_LLM_PROVIDER;
        defaults to Ollama at localhost:11434.

        Returns response text, or None on provider/network failure (caller
        treats None as "skip this batch"). If the provider is configured but
        unavailable (e.g. missing API key) we degrade to None rather than
        raising, mirroring the old Ollama behavior.

        When the phase provider resolves to `ollama` we stay on the inlined
        urllib path below so existing monkeypatches on
        `ingestion.extractor.urllib.request.urlopen` keep working.
        """
        phase_provider = config.get_phase_provider("triple")

        if phase_provider != "ollama":
            try:
                provider = _get_phase_provider("triple")
            except Exception as exc:  # noqa: BLE001 — unknown provider name etc.
                LOG(f"LLM provider init failed: {exc}")
                return None
            if not provider.available():
                LOG(f"LLM provider '{getattr(provider, 'name', '?')}' unavailable; skipping")
                return None
            model = config.get_phase_model("triple")
            try:
                return self._complete_with_schema(provider, prompt, model)
            except urllib.error.URLError as exc:
                LOG(f"LLM request failed: {exc}")
                return None
            except (json.JSONDecodeError, OSError, RuntimeError) as exc:
                LOG(f"LLM response error: {exc}")
                return None

        # Legacy Ollama path — preserves behavior on backward-compat default.
        try:
            try:
                return self._ollama_post(prompt, EXTRACTION_SCHEMA)
            except urllib.error.HTTPError as exc:
                if not _schema_rejected(exc):
                    raise
                LOG(f"Ollama rejected the schema (HTTP {exc.code}); retrying as plain text")
                return self._ollama_post(prompt, None)
        except urllib.error.URLError as exc:
            LOG(f"Ollama request failed: {exc}")
            return None
        except (json.JSONDecodeError, OSError) as exc:
            LOG(f"Ollama response error: {exc}")
            return None

    def _ollama_post(self, prompt: str, schema: dict | None) -> str:
        """One /api/generate call; `schema` constrains decoding via the `format` field."""
        body: dict[str, Any] = {
            "model": self.OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": 0.1,
                "num_predict": get_triple_max_predict(),
            },
        }
        if schema is not None:
            body["format"] = schema
        req = urllib.request.Request(
            f"{OLLAMA_URL}/api/generate",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=get_triple_timeout_sec()) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("response", "")

    def _complete_with_schema(self, provider: Any, prompt: str, model: str | None) -> str:
        """Schema-constrained completion; plain `complete` when the provider cannot do it."""
        kwargs = {
            "model": model,
            "max_tokens": get_triple_max_predict(),
            "temperature": 0.1,
            "timeout": get_triple_timeout_sec(),
        }
        key = f"{getattr(provider, 'name', type(provider).__name__)}:{model}"
        structured = getattr(provider, "complete_structured", None)
        if structured is not None and key not in self._schema_refused:
            try:
                return structured(prompt, EXTRACTION_SCHEMA, **kwargs)
            except Exception as exc:  # noqa: BLE001 — only a schema refusal falls through
                if not _schema_rejected(exc):
                    raise
                LOG(f"LLM provider refused the schema ({exc}); using plain completion")
                self._schema_refused.add(key)
        return provider.complete(prompt, **kwargs)

    def _parse_json_response(self, text: str) -> dict | None:
        """Extract and parse JSON from LLM response, handling markdown fences."""
        # Try direct parse first
        text = text.strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Try extracting from markdown code fences
        fence_match = re.search(r"```(?:json)?\s*\n?(.*?)\n?\s*```", text, re.DOTALL)
        if fence_match:
            try:
                return json.loads(fence_match.group(1).strip())
            except json.JSONDecodeError:
                pass

        # Try finding first { ... } block
        brace_match = re.search(r"\{.*\}", text, re.DOTALL)
        if brace_match:
            try:
                return json.loads(brace_match.group(0))
            except json.JSONDecodeError:
                pass

        return None

    def _ensure_node(self, name: str, type: str, **kwargs: Any) -> str:
        """Get or create graph node. Returns node_id."""
        name_clean = name.lower().strip()
        if not name_clean:
            raise ValueError("Node name cannot be empty")

        # Check cache first for fast path
        cache = self._get_node_names()
        if name_clean in cache:
            node_id = cache[name_clean]["id"]
            # Touch: update last_seen_at and mention_count
            try:
                self.db.execute(
                    """UPDATE graph_nodes
                       SET last_seen_at = ?, mention_count = mention_count + 1
                       WHERE id = ?""",
                    (_now(), node_id),
                )
            except sqlite3.Error:
                pass
            return node_id

        # Check DB directly (cache might be stale)
        try:
            row = self.db.execute(
                "SELECT id FROM graph_nodes WHERE name = ? AND type = ?",
                (name_clean, type),
            ).fetchone()
            if row:
                node_id = row[0]
                self.db.execute(
                    """UPDATE graph_nodes
                       SET last_seen_at = ?, mention_count = mention_count + 1
                       WHERE id = ?""",
                    (_now(), node_id),
                )
                return node_id
        except sqlite3.Error as exc:
            LOG(f"DB check for node '{name_clean}' failed: {exc}")

        # Create new node
        node_id = _new_id()
        now = _now()
        try:
            self.db.execute(
                """INSERT INTO graph_nodes
                   (id, type, name, source, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, 'auto', ?, ?)""",
                (node_id, type, name_clean, now, now),
            )
            self._cache_put(name_clean, node_id, type)
            LOG(f"Created node: '{name_clean}' ({type}) -> {node_id}")
        except sqlite3.IntegrityError:
            # Race condition: node was created between check and insert
            row = self.db.execute(
                "SELECT id FROM graph_nodes WHERE name = ? AND type = ?",
                (name_clean, type),
            ).fetchone()
            if row:
                return row[0]
            raise
        except sqlite3.Error as exc:
            LOG(f"Failed to create node '{name_clean}': {exc}")
            raise

        return node_id
