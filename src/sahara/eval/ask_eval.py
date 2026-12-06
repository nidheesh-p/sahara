"""Answer-level evaluation for `sahara ask` on "latest/current X" questions (GitHub #161).

Indexes a small fictional corpus and checks, per case, that ask

* offline: resolves the expected value from the expected file, or flags the
  question as ambiguous and lists every expected candidate (no model needed);
* live (optional): the provider's answer text contains the expected value and
  cites the expected file, or lists every candidate when the case is ambiguous.

The offline check runs in the test suite; the live check needs a configured
answer provider and is opt-in (see tests/test_ask_latest_value.py).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sahara.search.ask_engine import AskEngine, AskResult
from sahara.search.search_engine import EMBEDDING_DIM, SearchEngine
from sahara.storage.state_db import StateDB

__all__ = [
    "AskCase",
    "bag_of_words_embed",
    "index_corpus",
    "load_ask_cases",
    "run_ask_eval",
    "score_answer",
    "score_result",
]

STORAGE_PREFIX = "ask-eval"


@dataclass(frozen=True)
class AskCase:
    id: str
    question: str
    owner_name: str
    expect_value: str | None = None
    expect_path: str | None = None
    expect_ambiguous: bool = False
    expect_candidates: tuple[str, ...] = ()


def load_ask_cases(path: Path) -> list[AskCase]:
    cases = []
    for raw in json.loads(path.read_text(encoding="utf-8")):
        case = AskCase(
            id=raw["id"],
            question=raw["question"],
            owner_name=raw.get("owner_name", ""),
            expect_value=raw.get("expect_value"),
            expect_path=raw.get("expect_path"),
            expect_ambiguous=bool(raw.get("expect_ambiguous", False)),
            expect_candidates=tuple(raw.get("expect_candidates", ())),
        )
        if case.expect_ambiguous == bool(case.expect_value):
            raise ValueError(f"{case.id}: give expect_value or expect_ambiguous, not both")
        cases.append(case)
    return cases


def bag_of_words_embed(texts: list[str]) -> list[Any]:
    """Deterministic stand-in for the embedding model, so the eval needs no download."""
    import numpy as np

    vectors = []
    for text in texts:
        vec = np.zeros(EMBEDDING_DIM, dtype=np.float32)
        for word in text.lower().split():
            vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % EMBEDDING_DIM] += 1.0
        vectors.append(vec)
    return vectors


def index_corpus(
    db: StateDB,
    corpus_dir: Path,
    embed: Callable[[list[str]], list[Any]] | None = bag_of_words_embed,
) -> SearchEngine:
    """Index every .txt file under ``corpus_dir`` and return the search engine."""
    engine = SearchEngine(db)
    if embed is not None:
        engine._embed = embed  # type: ignore[method-assign,assignment]
    for path in sorted(corpus_dir.rglob("*.txt")):
        relative = path.relative_to(corpus_dir).as_posix()
        if not engine.index_file(path, STORAGE_PREFIX, relative, force=True):
            raise RuntimeError(f"could not index {relative}")
    return engine


def score_result(case: AskCase, result: AskResult) -> list[str]:
    """Offline check on the resolved candidates. Returns the failures, [] when it passes."""
    failures = []
    values = [c["value"] for c in result.candidates]
    if case.expect_ambiguous:
        if not result.ambiguous:
            failures.append(f"expected ambiguous, resolved to {values[:1]}")
        missing = [v for v in case.expect_candidates if v not in values]
        if missing:
            failures.append(f"candidates missing {missing}; got {values}")
        return failures
    if result.ambiguous or not result.candidates:
        return [f"expected {case.expect_value}, got ambiguous={result.ambiguous} {values}"]
    best = result.candidates[0]
    if best["value"] != case.expect_value:
        failures.append(f"expected {case.expect_value}, resolved {best['value']}")
    if case.expect_path and best["relative_path"] != case.expect_path:
        failures.append(f"expected citation {case.expect_path}, got {best['relative_path']}")
    if case.expect_path and result.sources and result.sources[0]["relative_path"] != case.expect_path:
        failures.append(f"expected top source {case.expect_path}, got {result.sources[0]['relative_path']}")
    return failures


def score_answer(case: AskCase, answer: str | None) -> list[str]:
    """Live check on the provider's answer text. Returns the failures."""
    if not answer:
        return ["no answer"]
    if case.expect_ambiguous:
        missing = [v for v in case.expect_candidates if v not in answer]
        return [f"answer does not list {missing}"] if missing else []
    failures = []
    if case.expect_value and case.expect_value not in answer:
        failures.append(f"answer lacks {case.expect_value}")
    if case.expect_path and Path(case.expect_path).name not in answer:
        failures.append(f"answer does not cite {case.expect_path}")
    return failures


def run_ask_eval(
    cases: Sequence[AskCase],
    db: StateDB,
    corpus_dir: Path,
    *,
    provider: str = "none",
    embed: Callable[[list[str]], list[Any]] | None = bag_of_words_embed,
    **engine_kwargs: Any,
) -> list[tuple[AskCase, AskResult, list[str]]]:
    """Run every case; with a provider, the answer text is scored too."""
    search = index_corpus(db, corpus_dir, embed)
    outcomes = []
    for case in cases:
        engine = AskEngine(
            search, provider=provider, owner_name=case.owner_name, db=db, **engine_kwargs
        )
        result = engine.ask(case.question)
        failures = score_result(case, result)
        if provider != "none":
            failures += score_answer(case, result.answer)
        outcomes.append((case, result, failures))
    return outcomes
