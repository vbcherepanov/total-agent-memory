"""Schema-constrained triple extraction, chunking and cut-off recovery."""

from __future__ import annotations

import json
import time
import sqlite3
import urllib.error

import pytest

import ingestion.extractor as ex
from llm_provider import ProviderUnavailable

pytestmark = pytest.mark.usefixtures("llm_enabled")


@pytest.fixture
def extractor():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    yield ex.ConceptExtractor(db)
    db.close()


def _answer(*concepts: str, strength: float = 0.9) -> str:
    return json.dumps({
        "concepts": [{"name": c, "category": "domain", "strength": strength} for c in concepts],
        "capabilities": [], "composable_with": [], "entities": [], "relations": [], "key_patterns": [],
    })


def _script(extractor, monkeypatch, answers):
    """Make _ollama_generate return `answers` in order (or call it when callable); records prompts."""
    prompts: list[str] = []
    queue = list(answers)

    def fake(prompt):
        prompts.append(prompt)
        nxt = queue.pop(0) if queue else _answer("extra")
        return nxt(prompt) if callable(nxt) else nxt

    monkeypatch.setattr(extractor, "_ollama_generate", fake)
    return prompts


# ── schema ────────────────────────────────────────────


def _objects(node):
    if isinstance(node, dict):
        if node.get("type") == "object":
            yield node
        for value in node.values():
            yield from _objects(value)
    elif isinstance(node, list):
        for value in node:
            yield from _objects(value)


def test_schema_is_openai_strict_compatible():
    props = ex.EXTRACTION_SCHEMA["properties"]
    assert set(props) == {"concepts", "capabilities", "composable_with", "entities", "relations", "key_patterns"}
    objects = list(_objects(ex.EXTRACTION_SCHEMA))
    assert len(objects) == 4
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert sorted(obj["required"]) == sorted(obj["properties"])


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


def test_ollama_inline_path_sends_the_schema(extractor, monkeypatch):
    sent = []

    def fake(req, timeout=None, **_):
        sent.append(json.loads(req.data.decode()))
        return _Resp({"response": "{}"})

    monkeypatch.setattr(ex.urllib.request, "urlopen", fake)
    assert extractor._ollama_generate("p") == "{}"
    assert sent[0]["format"] == ex.EXTRACTION_SCHEMA
    assert sent[0]["stream"] is False


def test_ollama_inline_path_falls_back_when_the_server_rejects_the_schema(extractor, monkeypatch):
    sent = []

    def fake(req, timeout=None, **_):
        body = json.loads(req.data.decode())
        sent.append(body)
        if "format" in body:
            raise urllib.error.HTTPError(req.full_url, 400, "bad format", {}, None)
        return _Resp({"response": "plain"})

    monkeypatch.setattr(ex.urllib.request, "urlopen", fake)
    assert extractor._ollama_generate("p") == "plain"
    assert ["format" in b for b in sent] == [True, False]


def test_ollama_inline_path_does_not_retry_on_a_server_error(extractor, monkeypatch):
    calls = []

    def fake(req, timeout=None, **_):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)

    monkeypatch.setattr(ex.urllib.request, "urlopen", fake)
    assert extractor._ollama_generate("p") is None
    assert len(calls) == 1


class _Provider:
    name = "fake"

    def __init__(self, structured=True, refuse_with=None):
        self.calls: list[tuple[str, dict]] = []
        self.refuse_with = refuse_with
        if structured:
            self.complete_structured = self._structured

    def available(self):
        return True

    def _structured(self, prompt, schema, **kwargs):
        self.calls.append(("structured", {"schema": schema, **kwargs}))
        if self.refuse_with:
            raise self.refuse_with
        return "S"

    def complete(self, prompt, **kwargs):
        self.calls.append(("complete", kwargs))
        return "P"


def _use_provider(monkeypatch, provider):
    monkeypatch.setattr(ex.config, "get_phase_provider", lambda phase: "openai")
    monkeypatch.setattr(ex.config, "get_phase_model", lambda phase: "m")
    monkeypatch.setattr(ex, "_get_phase_provider", lambda phase: provider)


def test_provider_path_sends_the_schema(extractor, monkeypatch):
    provider = _Provider()
    _use_provider(monkeypatch, provider)
    assert extractor._ollama_generate("p") == "S"
    kind, kwargs = provider.calls[0]
    assert kind == "structured" and kwargs["schema"] == ex.EXTRACTION_SCHEMA and kwargs["model"] == "m"


def test_provider_without_structured_output_gets_a_plain_call(extractor, monkeypatch):
    provider = _Provider(structured=False)
    _use_provider(monkeypatch, provider)
    assert extractor._ollama_generate("p") == "P"
    assert [c[0] for c in provider.calls] == ["complete"]


@pytest.mark.parametrize("error", [
    NotImplementedError("no"),
    RuntimeError("structured output is not supported by this model"),
    urllib.error.HTTPError("http://x", 400, "bad", {}, None),
])
def test_refused_schema_falls_back_and_is_remembered(extractor, monkeypatch, error):
    provider = _Provider(refuse_with=error)
    _use_provider(monkeypatch, provider)
    assert extractor._ollama_generate("p") == "P"
    assert extractor._ollama_generate("p") == "P"
    assert [c[0] for c in provider.calls] == ["structured", "complete", "complete"]


def test_other_provider_errors_are_not_masked_by_the_fallback(extractor, monkeypatch):
    provider = _Provider(refuse_with=urllib.error.URLError("down"))
    _use_provider(monkeypatch, provider)
    assert extractor._ollama_generate("p") is None
    assert [c[0] for c in provider.calls] == ["structured"]


# ── chunking and merge ────────────────────────────────


def test_short_text_is_one_call(extractor, monkeypatch):
    prompts = _script(extractor, monkeypatch, [_answer("redis")])
    result = extractor.extract_deep("short note about redis", strict=True)
    assert len(prompts) == 1 and [c["name"] for c in result["concepts"]] == ["redis"]


def test_split_prefers_paragraph_boundaries():
    text = "\n\n".join(f"paragraph {n} " + "x" * 800 for n in range(10))
    chunks = ex.split_for_extraction(text)
    assert all(len(c) <= ex.EXTRACT_CHUNK_CHARS for c in chunks)
    assert len(chunks) > 1
    assert all(c.startswith("paragraph") for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks).count("paragraph") == 10


def test_split_caps_the_chunk_count():
    chunks = ex.split_for_extraction("word " * 100000)
    assert len(chunks) == ex.EXTRACT_MAX_CHUNKS


def test_long_text_is_extracted_in_chunks_and_merged(extractor, monkeypatch):
    text = ". ".join(f"sentence number {n} " + "y" * 300 for n in range(60))
    assert len(text) > 2 * ex.EXTRACT_CHUNK_CHARS
    answers = [_answer("alpha", strength=0.4), _answer("ALPHA ", "beta", strength=0.9), _answer("beta", "gamma")]
    prompts = _script(extractor, monkeypatch, answers)
    result = extractor.extract_deep(text, strict=True)
    assert len(prompts) >= 3
    by_name = {c["name"]: c for c in result["concepts"]}
    assert {"alpha", "beta", "gamma"} <= set(by_name)
    assert len([c for c in result["concepts"] if c["name"] == "alpha"]) == 1
    assert by_name["alpha"]["strength"] == 0.9


def test_the_tail_of_a_long_text_is_extracted(extractor, monkeypatch):
    text = "start. " * 2000 + "TAIL-MARKER"
    prompts = _script(extractor, monkeypatch, [])
    extractor.extract_deep(text, strict=True)
    assert any("TAIL-MARKER" in p for p in prompts)


def test_merge_unions_relations_entities_and_lists():
    target = ex._empty_extraction()
    one = {"concepts": [], "capabilities": ["Cache"], "composable_with": [], "key_patterns": ["cqrs"],
           "entities": [{"name": "Redis", "type": "technology"}],
           "relations": [{"source": "a", "target": "b", "type": "uses"}]}
    two = {"concepts": [], "capabilities": ["cache", "queue"], "composable_with": [], "key_patterns": ["cqrs"],
           "entities": [{"name": "redis", "type": "company"}, {"name": "pg", "type": "technology"}],
           "relations": [{"source": "A", "target": "b", "type": "USES"}, {"source": "b", "target": "c", "type": "uses"}]}
    ex._merge_into(target, ex._normalise_extraction(one))
    ex._merge_into(target, ex._normalise_extraction(two))
    assert target["capabilities"] == ["Cache", "queue"]
    assert target["key_patterns"] == ["cqrs"]
    assert [e["name"] for e in target["entities"]] == ["Redis", "pg"]
    assert len(target["relations"]) == 2


# ── cut-off answers ───────────────────────────────────


def test_cut_off_answer_is_retried_on_halves(extractor, monkeypatch):
    text = ". ".join(f"fact {n} " + "z" * 60 for n in range(30))
    assert ex.EXTRACT_MIN_SPLIT_CHARS < len(text) <= ex.EXTRACT_CHUNK_CHARS
    cut = '{"concepts": [{"name": "alp'
    prompts = _script(extractor, monkeypatch, [cut, _answer("first"), _answer("second")])
    result = extractor.extract_deep(text, strict=True)
    assert len(prompts) == 3
    assert {c["name"] for c in result["concepts"]} == {"first", "second"}
    halves = [p.split("Content:\n", 1)[1] for p in prompts[1:]]
    assert all(len(h) < len(text) for h in halves)
    assert halves[0] + halves[1] != "" and text.startswith(halves[0])


def test_unrecoverable_cut_off_raises_with_evidence_and_redacted_tail(extractor, monkeypatch):
    secret = "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    cut = '{"concepts": [{"name": "x"}], "capabilities": ["' + "w" * 300 + f" key {secret}"
    _script(extractor, monkeypatch, [cut] * 50)
    text = ". ".join(f"fact {n} " + "z" * 60 for n in range(30))
    with pytest.raises(ValueError) as caught:
        extractor.extract_deep(text, strict=True)
    message = str(caught.value)
    assert message.startswith("could not parse JSON from LLM response")
    assert "truncated=True" in message and f"chars={len(cut)}" in message
    assert secret not in message and "tail=" in message
    assert len(message) < 500


def test_evidence_survives_the_queue_error_truncation(extractor, monkeypatch):
    from pathlib import Path
    from triple_extraction_queue import TripleExtractionQueue

    db = extractor.db
    root = Path(__file__).parent.parent
    db.executescript("CREATE TABLE knowledge (id INTEGER PRIMARY KEY, content TEXT, created_at TEXT);")
    db.executescript((root / "migrations" / "003_triple_extraction_queue.sql").read_text(encoding="utf-8"))
    db.execute("INSERT INTO knowledge VALUES (1, 'short', 't')")
    queue = TripleExtractionQueue(db)
    queue.enqueue(1)
    _script(extractor, monkeypatch, ['{"concepts": [{"name": "' + "q" * 400])
    queue.process_pending(lambda kid, text: extractor.extract_deep(text, strict=True), limit=1)
    error = db.execute("SELECT last_error FROM triple_extraction_queue").fetchone()[0]
    assert error.startswith("could not parse JSON from LLM response (truncated=True")
    assert "tail=" in error and error.endswith(")") and len(error) <= 500


def test_complete_but_invalid_answer_is_not_split(extractor, monkeypatch):
    text = ". ".join(f"fact {n} " + "z" * 60 for n in range(30))
    prompts = _script(extractor, monkeypatch, ["I could not do that }"])
    with pytest.raises(ValueError, match=r"truncated=False"):
        extractor.extract_deep(text, strict=True)
    assert len(prompts) == 1


def test_short_cut_off_piece_is_not_split(extractor, monkeypatch):
    prompts = _script(extractor, monkeypatch, ['{"concepts": ['])
    with pytest.raises(ValueError, match=r"truncated=True"):
        extractor.extract_deep("tiny text", strict=True)
    assert len(prompts) == 1


def test_split_depth_is_bounded(extractor, monkeypatch):
    text = ". ".join(f"fact {n} " + "z" * 60 for n in range(60))
    prompts = _script(extractor, monkeypatch, ['{"concepts": ['] * 200)
    with pytest.raises(ValueError):
        extractor.extract_deep(text, strict=True)
    assert len(prompts) <= 2 ** (ex.EXTRACT_MAX_SPLIT_DEPTH + 1)


@pytest.mark.parametrize("raw", ['["a list"]', "42", '"text"', "{}"])
def test_non_dict_or_empty_answers_are_a_parse_failure_not_a_crash(extractor, monkeypatch, raw):
    _script(extractor, monkeypatch, [raw])
    with pytest.raises(ValueError, match="could not parse JSON from LLM response"):
        extractor.extract_deep("some text", strict=True)
    _script(extractor, monkeypatch, [raw])
    assert extractor.extract_deep("some text")["concepts"] == []


def test_strict_no_response_raises_provider_unavailable_and_lenient_returns_empty(extractor, monkeypatch):
    _script(extractor, monkeypatch, [None])
    with pytest.raises(ProviderUnavailable):
        extractor.extract_deep("some text", strict=True)
    _script(extractor, monkeypatch, [None])
    assert extractor.extract_deep("some text") == ex._empty_extraction()


# ── per-record call budget ────────────────────────────

BUDGET_CALLS = 3
SECONDS_PER_MINUTE = 60
RECLAIM_SAFETY_FRACTION = 0.5
CHUNK_COUNT = 5


def _long_text() -> str:
    return "\n\n".join("x" * (ex.EXTRACT_CHUNK_CHARS - 500) for _ in range(CHUNK_COUNT))


def test_call_budget_keeps_the_partial_result(extractor, monkeypatch):
    monkeypatch.setenv("MEMORY_TRIPLE_MAX_CALLS", str(BUDGET_CALLS))
    prompts = _script(extractor, monkeypatch, [_answer(f"c{n}") for n in range(CHUNK_COUNT)])
    result = extractor.extract_deep(_long_text(), strict=True)
    assert len(prompts) == BUDGET_CALLS
    assert [c["name"] for c in result["concepts"]] == ["c0", "c1", "c2"]
    assert result["partial"] is True and result["budget_exhausted"] is True


def test_call_budget_not_reached_leaves_no_flag(extractor, monkeypatch):
    monkeypatch.setenv("MEMORY_TRIPLE_MAX_CALLS", str(CHUNK_COUNT))
    _script(extractor, monkeypatch, [_answer(f"c{n}") for n in range(CHUNK_COUNT)])
    result = extractor.extract_deep(_long_text(), strict=True)
    assert "partial" not in result and len(result["concepts"]) == CHUNK_COUNT


def test_strict_budget_exhausted_without_anything_raises(extractor, monkeypatch):
    monkeypatch.setenv("MEMORY_TRIPLE_MAX_CALLS", "1")
    cut = '{"concepts": [{"name": "' + "q" * 400
    prompts = _script(extractor, monkeypatch, [cut])
    with pytest.raises(ValueError, match="budget_exhausted=True"):
        extractor.extract_deep("y" * 2000, strict=True)
    assert len(prompts) == 1


def test_lenient_budget_exhausted_without_anything_returns_flagged_empty(extractor, monkeypatch):
    monkeypatch.setenv("MEMORY_TRIPLE_MAX_CALLS", "1")
    _script(extractor, monkeypatch, ['{"concepts": [{"name": "' + "q" * 400])
    result = extractor.extract_deep("y" * 2000)
    assert result["concepts"] == [] and result["budget_exhausted"] is True


def test_wall_clock_budget_stops_further_calls(extractor, monkeypatch):
    monkeypatch.setenv("MEMORY_TRIPLE_MAX_CALLS", "50")
    monkeypatch.setenv("MEMORY_TRIPLE_TIMEOUT_SEC", "0.001")
    prompts = _script(extractor, monkeypatch,
                      [lambda prompt: (time.sleep(0.05), _answer("slow"))[1] for _ in range(CHUNK_COUNT)])
    result = extractor.extract_deep(_long_text())
    assert len(prompts) < CHUNK_COUNT and result["budget_exhausted"] is True


def test_worst_case_record_time_stays_well_under_the_reclaim_window():
    from queue_retry import STALE_PROCESSING_MINUTES

    window = STALE_PROCESSING_MINUTES * SECONDS_PER_MINUTE
    assert ex.worst_case_record_seconds() <= window * RECLAIM_SAFETY_FRACTION
    # The most a record can ask for with the default settings, however the text splits.
    max_pieces = ex.EXTRACT_MAX_CHUNKS * (2 ** (ex.EXTRACT_MAX_SPLIT_DEPTH + 1) - 1)
    assert max_pieces > BUDGET_CALLS  # the budget, not the splitting, is what bounds a record
