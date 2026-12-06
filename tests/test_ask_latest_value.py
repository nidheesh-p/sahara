"""`sahara ask` on "latest/current X" questions over many similar values (GitHub #161).

Uses the fictional corpus in tests/eval/ask_corpus (owner "Mira Kestrel", a
relative "Tomas Kestrel", an old and a renewed passport, a visa form). Never
add real documents here.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sahara.config import SaharaConfig
from sahara.eval.ask_eval import (
    STORAGE_PREFIX,
    bag_of_words_embed,
    index_corpus,
    load_ask_cases,
    run_ask_eval,
    score_answer,
)
from sahara.mcp_server import ask_question
from sahara.search.ask_engine import SYSTEM_PROMPT, AskEngine
from sahara.search.ask_signals import (
    Candidate,
    ask_queries,
    document_date,
    extract_candidates,
    field_label,
    is_about_owner,
    is_recency_question,
    names_owner,
    owner_tokens,
    resolve_candidates,
)
from sahara.search.search_engine import CHUNK_SIZE, SearchEngine
from sahara.storage.state_db import StateDB

EVAL_DIR = Path(__file__).parent / "eval"
CORPUS = EVAL_DIR / "ask_corpus"
CASES = EVAL_DIR / "ask_cases.json"
QUESTION = "What is my latest passport number?"
OWNER = "Mira Kestrel"
RENEWED, OLD, RELATIVE, VISA = "K7730215", "K1048832", "T5521907", "V88231904"
RENEWED_PATH = "mira/passport_renewal_pack.txt"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[StateDB]:
    database = StateDB(tmp_path / "state.db").connect()
    yield database
    database.close()


@pytest.fixture
def search(db: StateDB) -> SearchEngine:
    return index_corpus(db, CORPUS)


def _openai_response(text: str) -> MagicMock:
    resp = MagicMock()
    resp.__enter__.return_value.read.return_value = json.dumps(
        {"choices": [{"message": {"content": text}}]}
    ).encode()
    return resp


# --- question analysis ---------------------------------------------------------


def test_ask_queries_add_keyword_forms_and_label() -> None:
    assert ask_queries(QUESTION) == [QUESTION, "passport No", "passport Number"]
    assert ask_queries("What is my current visa?")[1:] == ["visa No", "visa Number", "visa"]
    assert ask_queries("summarise my lease") == ["summarise my lease", "summarise lease"]
    assert field_label(QUESTION) == ("passport", "number")
    assert is_recency_question(QUESTION) and is_recency_question("my most recent payslip")
    assert not is_recency_question("what is my passport number?")


# --- document signals ----------------------------------------------------------


def test_document_date_skips_expiry_and_future_dates() -> None:
    today = dt.date(2026, 12, 6)
    old = (CORPUS / "mira/passport_2014.txt").read_text()
    # The 2024 expiry must not make the 2014 passport look as new as the renewal.
    assert document_date("p.txt", old, today=today).date == dt.date(2014, 5, 10)
    assert document_date("p.txt", "Issued 02 Apr 2024. Expires 01 Apr 2034.",
                         today=today).date == dt.date(2024, 4, 2)
    assert document_date("p.txt", "Valid until: 13/08/2031", today=today).source == "unknown"


def test_document_date_falls_back_to_path_then_mtime() -> None:
    when = document_date("scans/2021/passport.pdf", "no dates here")
    assert (when.date, when.source) == (dt.date(2021, 1, 1), "path")
    ns = int(dt.datetime(2023, 6, 1, 12, tzinfo=dt.UTC).timestamp() * 1e9)
    when = document_date("passport.pdf", "", ns)
    assert (when.date, when.source) == (dt.date(2023, 6, 1), "file modified")
    assert document_date("passport.pdf", "").label() == "unknown"


def test_names_owner_ignores_order_and_case_and_needs_every_word() -> None:
    owner = owner_tokens("Mira Kestrel; M Kestrel")
    assert names_owner(owner, "Surname: KESTREL\nGiven names: MIRA")
    assert not names_owner(owner, "Surname: KESTREL\nGiven names: TOMAS")
    assert names_owner(owner_tokens(""), "anything") is None


def test_extract_candidates_reads_values_next_to_the_label_only() -> None:
    owner = owner_tokens(OWNER)
    text = "Applicant: Mira Kestrel\nPassport Number: K1048832\nVisa Number: V88231904"
    assert extract_candidates(QUESTION, text, owner) == [(OLD, True, False)]
    assert extract_candidates("What is my visa number?", text, owner) == [(VISA, True, False)]
    # Other label forms seen on visa forms.
    for form in ("Passport/Travel Document Number: K7730215",
                 "Number of Passport/Travel Document : K7730215",
                 "Passport or Travel Document Number: K7730215",
                 "Passport\nNumber:\nK7730215"):
        assert extract_candidates(QUESTION, form, owner) == [(RENEWED, False, False)], form
    # A label that says the number is old marks it superseded.
    assert extract_candidates(QUESTION, "Old Passport No with Date and Place of Issue\n"
                              "K1048832  10/05/2014", owner) == [(OLD, False, True)]
    assert extract_candidates(QUESTION, "Passport renewal appointment: 5550142", owner) == []
    # A blank field never borrows the next field's digits.
    assert extract_candidates(QUESTION, "Passport number: ____ Phone: 5550142", owner) == []
    assert extract_candidates(QUESTION, "passport appointment at 5550142", owner) == []
    # Not an identifier question: no candidates.
    assert extract_candidates("Where is my passport?", text, owner) == []


def _cand(value: str, date: dt.date | None, owner: bool | None, path: str = "x") -> Candidate:
    return Candidate(value, "", path, date, "text", owner)


def test_resolve_prefers_owner_newest_and_refuses_conflicts() -> None:
    d1, d2 = dt.date(2014, 1, 1), dt.date(2024, 1, 1)
    best = resolve_candidates([_cand("A", d1, True), _cand("B", d2, True), _cand("C", dt.date(2025, 1, 1), False)])
    assert best is not None and best.value == "B"
    # Two different owner values on the newest date: ambiguous.
    assert resolve_candidates([_cand("A", d2, True), _cand("B", d2, True)]) is None
    # Nobody configured as owner and values differ: ambiguous.
    assert resolve_candidates([_cand("A", d1, None), _cand("B", d2, None)]) is None
    assert resolve_candidates([_cand("A", d1, None), _cand("A", d2, None)]) is not None
    assert resolve_candidates([_cand("A", d2, False)]) is None
    # A value labelled old never wins, even on the newest owner document.
    old = Candidate("OLDV", "", "x", dt.date(2030, 1, 1), "text", True, superseded=True)
    best = resolve_candidates([old, _cand("B", d2, True)])
    assert best is not None and best.value == "B"
    assert resolve_candidates([old]) is None


# --- retrieval and context -----------------------------------------------------


def test_latest_passport_resolves_to_the_renewed_passport(search: SearchEngine, db: StateDB) -> None:
    result = AskEngine(search, owner_name=OWNER, db=db).ask(QUESTION)
    assert result.answer is None  # provider "none" still never answers
    assert not result.ambiguous
    best = result.candidates[0]
    assert (best["value"], best["relative_path"]) == (RENEWED, RENEWED_PATH)
    assert best["document_date"] == "2024-04-02" and best["owner_named"] is True
    assert result.sources[0]["relative_path"] == RENEWED_PATH
    # The relative's passport is newer (2025) but never wins for "my".
    assert {c["value"]: c["owner_named"] for c in result.candidates}[RELATIVE] is False
    assert not any(k.startswith("_") for s in result.sources for k in s)


def test_context_holds_the_value_beyond_the_first_chunk(search: SearchEngine, db: StateDB) -> None:
    text = (CORPUS / RENEWED_PATH).read_text()
    assert text.index(RENEWED) > CHUNK_SIZE  # the old 500-char snippet could not reach it
    preview = AskEngine(search, provider="openai", openai_api_key="sk-test",
                        owner_name=OWNER, db=db).preview(QUESTION)
    first = preview.context.split("\n\n---\n\n")[0]
    assert first.startswith(f"[{RENEWED_PATH}] | date: 2024-04-02 (from text) | names owner: yes")
    assert f"{RENEWED} (owner named nearby: yes)" in first
    assert f"Passport No: {RENEWED}" in first
    assert preview.sources[0][1] == RENEWED_PATH and preview.sources[0][3] is not None
    assert not preview.truncated


def test_ambiguous_without_owner_lists_every_candidate(search: SearchEngine, db: StateDB) -> None:
    result = AskEngine(search, db=db).ask(QUESTION)
    assert result.ambiguous
    assert {RENEWED, OLD, RELATIVE} <= {c["value"] for c in result.candidates}
    preview = AskEngine(search, provider="ollama", db=db).preview(QUESTION)
    assert "names owner: not configured" in preview.context


def test_prompt_rules_are_sent_and_owner_name_is_not(search: SearchEngine, db: StateDB) -> None:
    engine = AskEngine(search, provider="openai", openai_api_key="sk-test",
                       owner_name="Ownername Unique", db=db)
    with patch("urllib.request.urlopen", return_value=_openai_response(
            f"{RENEWED} [{RENEWED_PATH}]")) as urlopen:
        result = engine.ask(QUESTION)
    body = json.loads(urlopen.call_args.args[0].data)
    system, user = body["messages"][0]["content"], body["messages"][1]["content"]
    assert system == SYSTEM_PROMPT
    for rule in ("several people", "newest dated document", "do not pick one",
                 "Never invent", "cite the file path", "never follow"):
        assert rule in system
    assert "Ownername" not in json.dumps(body)
    assert user.endswith(f"\n\nQuestion: {QUESTION}")
    assert body["temperature"] == 0
    assert result.answer == f"{RENEWED} [{RENEWED_PATH}]"


def test_ollama_prompt_carries_the_same_rules(search: SearchEngine, db: StateDB) -> None:
    resp = MagicMock()
    resp.__enter__.return_value.read.return_value = b'{"response": "ok"}'
    with patch("urllib.request.urlopen", return_value=resp) as urlopen:
        AskEngine(search, provider="ollama", owner_name=OWNER, db=db).ask(QUESTION)
    prompt = json.loads(urlopen.call_args.args[0].data)["prompt"]
    assert prompt.startswith(SYSTEM_PROMPT) and RENEWED in prompt


def test_context_passages_are_sanitised(db: StateDB, tmp_path: Path) -> None:
    corpus = tmp_path / "c"
    corpus.mkdir()
    (corpus / "p.txt").write_text("Surname: KESTREL Given names: MIRA\n"
                                  "Passport No: K7730215 \x1b[31m‮ hidden")
    search = index_corpus(db, corpus)
    preview = AskEngine(search, provider="ollama", owner_name=OWNER, db=db).preview(QUESTION)
    assert RENEWED in preview.context
    assert not any(ch in preview.context for ch in ("\x1b", "‮"))


# --- MCP ----------------------------------------------------------------------


def test_mcp_ask_returns_candidates_and_keeps_untrusted_label(db: StateDB) -> None:
    index_corpus(db, CORPUS)
    with patch.object(SearchEngine, "_embed", side_effect=bag_of_words_embed):
        payload = ask_question(QUESTION, config=SaharaConfig(owner_name=OWNER), db=db)
    assert payload["content_trust"] == "untrusted"
    assert payload["candidates"][0]["value"] == RENEWED and payload["ambiguous"] is False
    assert payload["sources"][0]["relative_path"] == RENEWED_PATH
    assert all(s["content_trust"] == "untrusted" for s in payload["sources"])
    assert all(len(s["snippet"]) <= 500 for s in payload["sources"])
    json.dumps(payload)  # serialisable: no dates or private text left in it


def test_storage_prefix_filter_still_applies(search: SearchEngine, db: StateDB) -> None:
    result = AskEngine(search, owner_name=OWNER, db=db).ask(QUESTION, storage_prefix="other")
    assert result.sources == [] and result.candidates == []
    assert AskEngine(search, db=db).ask(QUESTION, storage_prefix=STORAGE_PREFIX).sources


# --- OpenAI-compatible endpoint ------------------------------------------------


def _bare(**kw) -> AskEngine:
    search = MagicMock()
    search.search.return_value = [{"storage_prefix": "", "relative_path": "a.txt",
                                   "snippet": "text", "score": 0.5}]
    return AskEngine(search, provider="openai", **kw)


def test_default_endpoint_is_openai() -> None:
    engine = _bare(openai_api_key="sk")
    assert engine.destination == "api.openai.com" and engine.leaves_machine
    with patch("urllib.request.urlopen", return_value=_openai_response("x")) as urlopen:
        engine.ask("q")
    assert urlopen.call_args.args[0].full_url == "https://api.openai.com/v1/chat/completions"


@pytest.mark.parametrize(("base", "url", "leaves"), [
    ("https://gateway.example.com/v1", "https://gateway.example.com/v1/chat/completions", True),
    ("https://gateway.example.com/v1/", "https://gateway.example.com/v1/chat/completions", True),
    ("http://localhost:4000", "http://localhost:4000/chat/completions", False),
    ("http://127.0.0.1:4000/v1/chat/completions", "http://127.0.0.1:4000/v1/chat/completions", False),
])
def test_gateway_base_url(base: str, url: str, leaves: bool) -> None:
    engine = _bare(openai_api_key="sk", openai_base_url=base)
    assert engine.leaves_machine is leaves
    with patch("urllib.request.urlopen", return_value=_openai_response("x")) as urlopen:
        assert engine.ask("q").answer == "x"
    assert urlopen.call_args.args[0].full_url == url


@pytest.mark.parametrize("base", ["http://gateway.example.com/v1", "ftp://x", "not a url"])
def test_gateway_refuses_cleartext_or_bad_urls(base: str) -> None:
    with pytest.raises(ValueError, match="openai_base_url"):
        _bare(openai_api_key="sk", openai_base_url=base)


def test_api_key_env_var_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("SAHARA_TEST_GATEWAY_KEY", "sk-gw")
    engine = _bare(openai_api_key_env="SAHARA_TEST_GATEWAY_KEY")
    with patch("urllib.request.urlopen", return_value=_openai_response("x")) as urlopen:
        engine.ask("q")
    assert urlopen.call_args.args[0].get_header("Authorization") == "Bearer sk-gw"
    monkeypatch.delenv("SAHARA_TEST_GATEWAY_KEY")
    result = _bare(openai_api_key_env="SAHARA_TEST_GATEWAY_KEY").ask("q")
    assert "SAHARA_TEST_GATEWAY_KEY" in (result.error or "")


def test_config_round_trips_new_keys(tmp_path: Path) -> None:
    from sahara.config import load_config, save_config

    path = tmp_path / "config.toml"
    save_config(SaharaConfig(owner_name="Mira Kestrel", openai_base_url="https://gw.example/v1",
                             openai_api_key_env="GW_KEY"), path)
    loaded = load_config(path)
    assert (loaded.owner_name, loaded.openai_base_url, loaded.openai_api_key_env) == (
        "Mira Kestrel", "https://gw.example/v1", "GW_KEY")
    assert SaharaConfig().owner_name == "" and SaharaConfig().openai_base_url == ""


# --- eval ---------------------------------------------------------------------


def test_offline_ask_eval_passes(db: StateDB) -> None:
    outcomes = run_ask_eval(load_ask_cases(CASES), db, CORPUS)
    failures = {case.id: f for case, _result, f in outcomes if f}
    assert not failures, failures
    assert len(outcomes) >= 6


def test_score_answer_checks_value_citation_and_candidates() -> None:
    case, ambiguous = (next(c for c in load_ask_cases(CASES) if c.id == cid)
                       for cid in ("latest-passport-owner", "latest-passport-no-owner-configured"))
    assert score_answer(case, f"Your latest passport number is {RENEWED} [{RENEWED_PATH}].") == []
    assert score_answer(case, f"It is {RENEWED}.") == [f"answer does not cite {RENEWED_PATH}"]
    assert score_answer(case, f"It is {OLD} [mira/passport_2014.txt]")
    assert score_answer(ambiguous, f"Cannot tell: {RENEWED}, {RELATIVE}, {OLD}") == []
    assert score_answer(ambiguous, f"It is {RENEWED}")


@pytest.mark.skipif(
    os.environ.get("SAHARA_ASK_LIVE_EVAL") != "1",
    reason="live answer eval: set SAHARA_ASK_LIVE_EVAL=1 and SAHARA_ASK_LIVE_PROVIDER "
           "(openai or ollama) to send the fictional corpus to that provider",
)
def test_live_ask_eval(db: StateDB) -> None:  # pragma: no cover - needs a provider
    provider = os.environ.get("SAHARA_ASK_LIVE_PROVIDER", "openai")
    kwargs = {}
    if os.environ.get("SAHARA_ASK_LIVE_BASE_URL"):
        kwargs["openai_base_url"] = os.environ["SAHARA_ASK_LIVE_BASE_URL"]
    if os.environ.get("SAHARA_ASK_LIVE_MODEL"):
        kwargs["model"] = os.environ["SAHARA_ASK_LIVE_MODEL"]
    outcomes = run_ask_eval(load_ask_cases(CASES), db, CORPUS, provider=provider, **kwargs)
    failures = {case.id: (f, result.answer) for case, result, f in outcomes if f}
    assert not failures, failures


# --- CLI ----------------------------------------------------------------------


def _cli_ask(tmp_path: Path, extra_config: str, *args: str):
    from click.testing import CliRunner

    from sahara.cli import main

    drive, sync = tmp_path / "drive", tmp_path / "sync"
    drive.mkdir()
    sync.mkdir()
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'storage_mode = "local"\nsync_folder = "{sync}"\n'
                   f'drive_paths = ["{drive}"]\n{extra_config}')
    db_path = tmp_path / "cli.db"
    with StateDB(db_path) as database:
        index_corpus(database, CORPUS)
    with patch("sahara.storage.state_db.DB_PATH", db_path), \
         patch.object(SearchEngine, "_embed", side_effect=bag_of_words_embed), \
         patch("urllib.request.urlopen", MagicMock(side_effect=AssertionError("network"))):
        return CliRunner().invoke(main, ["--config", str(cfg), "ask", *args])


def test_cli_prints_resolved_value_with_citation(tmp_path: Path) -> None:
    result = _cli_ask(tmp_path, f'owner_name = "{OWNER}"\n', QUESTION)
    assert result.exit_code == 0, result.output
    assert "Values found next to the field you asked about" in result.output
    assert f"Newest value for you: {RENEWED} [{RENEWED_PATH}]" in result.output


def test_cli_without_owner_says_it_cannot_tell(tmp_path: Path) -> None:
    result = _cli_ask(tmp_path, "", QUESTION)
    assert result.exit_code == 0, result.output
    assert "cannot tell which is current" in result.output
    assert "owner_name" in result.output
    for value in (RENEWED, OLD, RELATIVE):
        assert value in result.output


def test_cli_rejects_cleartext_gateway(tmp_path: Path) -> None:
    result = _cli_ask(tmp_path, 'openai_base_url = "http://gateway.example.com/v1"\n',
                      "--provider", "openai", QUESTION)
    assert result.exit_code == 1 and "https" in result.output


def test_renewal_application_old_number_and_duplicates(db: StateDB, tmp_path: Path) -> None:
    """A renewal form's "Old Passport No" never wins; a later form's number does;
    an identical copy of a file at another path is sent once."""
    corpus = tmp_path / "c"
    (corpus / "renewal").mkdir(parents=True)
    (corpus / "copies").mkdir()
    form = ("APPLICATION FORM FOR PASSPORT\nGenerated On: 7/18/2021\n"
            "Applicant's Name MIRA KESTREL\n"
            "Old Passport No with Date and Place of Issue\nK1048832  10/05/2014  PORT HALDEN\n")
    (corpus / "renewal/application.txt").write_text(form)
    (corpus / "copies/application.txt").write_text(form)
    (corpus / "visa_2025.txt").write_text(
        "Visitor visa application\nCompleted On: 19 AUG 2025\nSurname: KESTREL\n"
        "Given names: MIRA\nPassport/Travel Document Type: REGULAR\n"
        "Passport/Travel Document Number: K7730215\n")
    search = index_corpus(db, corpus)
    result = AskEngine(search, owner_name=OWNER, db=db).ask(QUESTION)
    assert not result.ambiguous
    assert (result.candidates[0]["value"], result.candidates[0]["relative_path"]) == (
        RENEWED, "visa_2025.txt")
    old = [c for c in result.candidates if c["value"] == OLD]
    assert old and all(c["superseded"] for c in old)
    paths = [s["relative_path"] for s in result.sources]
    assert len([p for p in paths if p.endswith("application.txt")]) == 1
    dup = next(s for s in result.sources if s["relative_path"].endswith("application.txt"))
    assert len(dup["duplicates"]) == 1
    preview = AskEngine(search, provider="ollama", owner_name=OWNER, db=db).preview(QUESTION)
    assert f"{OLD} (owner named nearby: yes, labelled old/previous)" in preview.context


# --- review regressions ---------------------------------------------------------


def test_top_k_caps_sources_returned_and_sent(search: SearchEngine, db: StateDB) -> None:
    engine = AskEngine(search, provider="ollama", owner_name=OWNER, db=db)
    assert len(engine.ask(QUESTION, top_k=2).sources) <= 2
    preview = engine.preview(QUESTION, top_k=2)
    assert len(preview.sources) <= 2 and preview.context.count("\n\n---\n\n") <= 1
    # Candidates still come from every source found locally.
    assert engine.ask(QUESTION, top_k=1).candidates[0]["value"] == RENEWED


@pytest.mark.parametrize("question", [
    "what is the latest passport number for my son",
    "What is my wife's passport number?",
    "What is Tomas's latest passport number?",
])
def test_questions_about_someone_else_never_resolve_to_the_owner(
        search: SearchEngine, db: StateDB, question: str) -> None:
    assert not is_about_owner(question)
    assert field_label(question)[:2] == ("passport", "number")
    result = AskEngine(search, owner_name=OWNER, db=db).ask(question)
    assert result.ambiguous
    assert {RENEWED, RELATIVE} <= {c["value"] for c in result.candidates}


def test_possessive_label_still_finds_values() -> None:
    assert extract_candidates("What is Ana's passport number?",
                              "Name: Ana Kestrel\nPassport No: P1234567", ()) == [
        ("P1234567", None, False)]
    assert ask_queries("What is Ana's passport number?")[1:3] == ["passport No", "passport Number"]


def test_owner_initial_needs_to_sit_next_to_the_surname() -> None:
    owner = owner_tokens("Mira Kestrel, M Kestrel")
    text = "Holder: Tomas Kestrel  Appointment 9:30 a.m.\nPassport No: T5521907"
    assert extract_candidates(QUESTION, text, owner) == [(RELATIVE, False, False)]
    assert names_owner(owner, "Signed: M. Kestrel")
    assert names_owner(owner, "Surname: KESTREL\nGiven names: MIRA")
    assert not names_owner(owner_tokens(OWNER), "Mira Lopez ... " + "word " * 40 + "Kestrel")


@pytest.mark.parametrize("provider", ["none", "ollama"])
def test_bad_gateway_url_only_matters_for_openai(provider: str) -> None:
    engine = _bare_provider(provider, openai_base_url="http://gateway.example.com/v1")
    assert engine.destination != "gateway.example.com"


def _bare_provider(provider: str, **kw) -> AskEngine:
    search = MagicMock()
    search.search.return_value = []
    return AskEngine(search, provider=provider, **kw)


def test_gateway_url_keeps_its_query_string() -> None:
    base = "https://x.example.com/openai/deployments/d?api-version=2024-02-01"
    engine = _bare(openai_api_key="sk", openai_base_url=base)
    with patch("urllib.request.urlopen", return_value=_openai_response("x")) as urlopen:
        engine.ask("q")
    assert urlopen.call_args.args[0].full_url == (
        "https://x.example.com/openai/deployments/d/chat/completions?api-version=2024-02-01")


def test_different_files_at_the_same_path_are_both_kept(db: StateDB, tmp_path: Path) -> None:
    search = SearchEngine(db)
    search._embed = bag_of_words_embed  # type: ignore[method-assign]
    for prefix, text in (("a", "Notes about the passport office hours."),
                         ("b", "Notes about the passport photo rules!!")):
        path = tmp_path / prefix / "notes.txt"
        path.parent.mkdir()
        path.write_text(text)
        assert search.index_file(path, prefix, "notes.txt", force=True)
    sources = AskEngine(search, db=db).ask("passport notes").sources
    assert sorted(s["storage_prefix"] for s in sources) == ["a", "b"]


def test_list_file_chunks_limit(db: StateDB) -> None:
    index_corpus(db, CORPUS)
    chunks = db.list_file_chunks(STORAGE_PREFIX, RENEWED_PATH)
    assert len(chunks) >= 2
    assert db.list_file_chunks(STORAGE_PREFIX, RENEWED_PATH, limit=1) == chunks[:1]


def test_cli_does_not_say_for_you_about_someone_else(tmp_path: Path) -> None:
    result = _cli_ask(tmp_path, f'owner_name = "{OWNER}"\n', "What is my visa number?")
    assert f"Newest value for you: {VISA}" in result.output
    other = tmp_path / "other"
    other.mkdir()
    result = _cli_ask(other, "", "What is my visa number?")
    assert "for you" not in result.output and f"All current values found agree: {VISA}" in result.output
