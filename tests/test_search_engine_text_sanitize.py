"""Extracted text with lone surrogates must index instead of failing."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch

import numpy as np

from sahara.search.search_engine import EMBEDDING_DIM, SearchEngine
from sahara.storage.state_db import StateDB


class _FakeModel:
    """Stands in for fastembed; rejects non-UTF-8 text like the real tokenizer."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]):
        for text in texts:
            if not isinstance(text, str):
                raise TypeError("TextEncodeInput must be str")
            text.encode("utf-8")  # raises on a lone surrogate
        self.calls.append(list(texts))
        # Real dimension: where sqlite-vec loads (e.g. Linux CI), vec0 rejects others.
        return [np.zeros(EMBEDDING_DIM, dtype="float32") for _ in texts]


def _index(tmp_path: Path, text: str) -> tuple[_FakeModel, str | None, bool]:
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(b"%PDF-1.4")
    with StateDB(tmp_path / "state.db") as db:
        engine = SearchEngine(db)
        model = _FakeModel()
        engine._model = model
        with patch.object(engine.extractor, "extract", return_value=text):
            result = engine.index_file_with_result(doc, "", "doc.pdf")
        stored_hash = db.get_chunk_content_hash("", "doc.pdf")
    return model, stored_hash, result.indexed


def test_lone_surrogate_text_is_indexed(tmp_path: Path) -> None:
    model, stored_hash, indexed = _index(tmp_path, "bad \ud835 text")

    assert indexed
    assert model.calls
    for chunk in model.calls[0]:
        chunk.encode("utf-8")
    assert stored_hash is not None


def test_clean_text_keeps_its_content_hash(tmp_path: Path) -> None:
    text = "  Clean text — with ünïcödé and emoji 🙂.\n"
    _, stored_hash, indexed = _index(tmp_path, text)

    expected = hashlib.sha256(
        text.strip().encode("utf-8", errors="replace")
    ).hexdigest()
    assert indexed
    assert stored_hash == expected
