"""Preview id of an import: a hash over the record set that would be stored.

A dry run prints the id; the real run can pass it back (``--expect-preview``)
and is refused when the source changed in between. The hash covers what the
store would receive: the effective project, type, tags, original time and the
text after private-block stripping and secret redaction, for every record that
survives the role / empty / short filters, in source order.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator

from importers.records import MIN_TEXT_CHARS, ImportRecord
from memory_core.timestamps import format_utc
from secret_redaction import redact_secrets, strip_private_blocks

PREVIEW_ID_CHARS = 16


class PreviewMismatchError(ValueError):
    """The record set differs from the one the preview described."""


class PreviewHasher:
    def __init__(self, kind: str, project: str, *, force_project: bool, min_chars: int = MIN_TEXT_CHARS) -> None:
        self._digest = hashlib.sha256(json.dumps([kind, project, force_project]).encode("utf-8"))
        self._kind = kind
        self._project = project
        self._force_project = force_project
        self._min_chars = min_chars

    def update(self, record: ImportRecord) -> None:
        text = record.text.strip()
        if not text or len(text) < self._min_chars:
            return
        redacted, _changed = redact_secrets(strip_private_blocks(text))
        project = self._project if self._force_project else (record.project or self._project)
        stamp = format_utc(record.occurred_at) if record.occurred_at is not None else ""
        line = json.dumps([project, record.knowledge_type, sorted(record.tags), stamp, redacted],
                          ensure_ascii=False)
        self._digest.update(line.encode("utf-8"))
        self._digest.update(b"\n")

    def tee(self, records: Iterable[ImportRecord]) -> Iterator[ImportRecord]:
        """Yield ``records`` unchanged while hashing them."""
        for record in records:
            self.update(record)
            yield record

    def hexdigest(self) -> str:
        return self._digest.hexdigest()[:PREVIEW_ID_CHARS]
