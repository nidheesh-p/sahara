"""Question analysis and per-document signals for `sahara ask` (GitHub #161).

Pure functions, no I/O. They turn a question such as "What is my latest
passport number?" into extra search queries and a field label, and read from
document text the signals the answer model needs to pick the right value
when the library holds many similar ones: the document's date, whether it
names the owner, and the candidate values written next to the field label.

All of it is heuristic. It ranks and annotates; it never hides a source.
"""

from __future__ import annotations

import datetime as _dt
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

__all__ = [
    "Candidate",
    "DocumentDate",
    "ask_queries",
    "document_date",
    "extract_candidates",
    "field_label",
    "is_about_owner",
    "is_recency_question",
    "names_owner",
    "owner_tokens",
    "resolve_candidates",
    "value_label",
]

_WORD_RE = re.compile(r"[A-Za-z0-9#]+")
_STOPWORDS = frozenset(
    "a an and are am at be can could did do does find for from get give have how i in "
    "is it its me mine my of on our please say show tell that the this to was we "
    "were what whats when where which who whom whose why with you your".split()
)
_RECENCY_WORDS = frozenset(
    "latest current currently newest new recent recently most last renewed now "
    "present valid active updated".split()
)
_NUMBER_WORDS = frozenset({"number", "no", "num", "nr", "id", "#", "numbers"})
# Field nouns worth keyword forms ("passport No") even without "number".
_ID_NOUNS = frozenset(
    "passport visa licence license ssn account policy membership member pan "
    "aadhaar vin tin ein iban routing permit card ticket booking confirmation "
    "receipt invoice".split()
)

_MONTHS = {
    m: i
    for i, names in enumerate(
        (
            ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
            ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
            ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for m in names
}
_MONTH_RE = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_ISO_DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_DMY_NAME_RE = re.compile(rf"(?<!\d)(\d{{1,2}})[\s\-/]*({_MONTH_RE})\.?[\s\-/,]*((?:19|20)\d{{2}})(?!\d)", re.I)
_MDY_NAME_RE = re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+((?:19|20)\d{{2}})(?!\d)", re.I)
_NUMERIC_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})[/.\-](\d{1,2})[/.\-]((?:19|20)\d{2})(?!\d)")
_PATH_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
# A date this close after one of these words is an expiry or validity end, not
# when the document was made: an old passport's expiry must not make it "new".
_EXPIRY_RE = re.compile(r"\b(?:expir\w*|exp\b\.?|valid\s+(?:until|till|thru|through|to)|"
                        r"ends?|ending)\W{0,3}[^\n\d]{0,20}$", re.I)
# Identifier-like token: up to three letters, then a digit, then 4-14 more.
_VALUE_RE = re.compile(r"\b([A-Z]{0,3}\d[A-Z0-9]{4,14})\b")


@dataclass(frozen=True)
class DocumentDate:
    date: _dt.date | None
    source: str  # "text", "path", "file modified" or "unknown"

    def label(self) -> str:
        if self.date is None:
            return "unknown"
        return f"{self.date.isoformat()} (from {self.source})"


@dataclass(frozen=True)
class Candidate:
    value: str
    storage_prefix: str
    relative_path: str
    document_date: _dt.date | None
    date_source: str
    owner_named: bool | None  # None when no owner name is configured
    superseded: bool = False  # labelled old/previous where it was found

    def as_dict(self) -> dict:
        return {
            "value": self.value,
            "storage_prefix": self.storage_prefix,
            "relative_path": self.relative_path,
            "document_date": self.document_date.isoformat() if self.document_date else None,
            "date_source": self.date_source,
            "owner_named": self.owner_named,
            "superseded": self.superseded,
        }


# ---------------------------------------------------------------------------
# Question analysis
# ---------------------------------------------------------------------------


def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD_RE.findall(text)]


def is_recency_question(question: str) -> bool:
    """True when the question asks for the latest/current version of something."""
    words = set(_words(question))
    return bool(words & _RECENCY_WORDS) or "most recent" in question.lower()


_FIRST_PERSON = frozenset({"my", "me", "mine", "i", "our", "ours", "we"})
_RELATIONS = frozenset(
    "son sons daughter daughters wife wifes husband spouse partner child children kid "
    "kids father mother dad mom mum parent parents brother sister sibling siblings "
    "grandfather grandmother grandson granddaughter uncle aunt nephew niece cousin "
    "dependant dependent".split()
)
_POSSESSOR_RE = re.compile(r"\b([A-Za-z]+)['’]s\b")


def _possessors(question: str) -> set[str]:
    """Names before "'s": {"ana"} in "What is Ana's passport number?"."""
    return {m.group(1).lower() for m in _POSSESSOR_RE.finditer(question)}


def is_about_owner(question: str) -> bool:
    """True for first-person questions that name nobody else.

    "my passport number" is about the owner; "my son's passport number",
    "my wife's visa" and "Ana's passport" are not.
    """
    words = set(_words(question))
    others = (words & _RELATIONS) | (_possessors(question) - _FIRST_PERSON)
    return bool(words & _FIRST_PERSON) and not others


def field_label(question: str) -> tuple[str, ...]:
    """The words naming the field asked about, e.g. ("passport", "number").

    Question words, pronouns, recency words, relations ("son") and possessors
    ("Ana's") are dropped, as are one-letter tokens. Empty when nothing is left.
    """
    skip = _possessors(question) | _RELATIONS
    return tuple(
        w for w in _words(question)
        if w not in _STOPWORDS and w not in _RECENCY_WORDS and w not in skip
        and (len(w) > 1 or w == "#")
    )


def _label_base(label: Sequence[str]) -> tuple[str, ...]:
    """The field noun(s) before the number word: ("passport",).

    "passport number in the household records" gives ("passport",); a label
    with no number word ("passport",) is returned whole.
    """
    words = list(label)
    for i, word in enumerate(words):
        if word in _NUMBER_WORDS:
            before = tuple(words[:i])
            after = tuple(w for w in words[i + 1:] if w not in _NUMBER_WORDS)
            return before or after[:1]
    return tuple(words)


# Nouns that are identifiers in themselves ("my SSN"), so no "number" is needed.
_INTRINSIC_IDS = frozenset("ssn pan aadhaar vin tin ein iban".split())


def _asks_for_identifier(label: Sequence[str]) -> bool:
    """Worth adding "<noun> No" / "<noun> Number" query forms."""
    return bool(set(label) & _NUMBER_WORDS) or bool(set(_label_base(label)) & _ID_NOUNS)


def _asks_for_value(label: Sequence[str]) -> bool:
    """Asks for an identifier value: "passport number", "my SSN", not "where is my passport"."""
    return bool(set(label) & _NUMBER_WORDS) or bool(set(_label_base(label)) & _INTRINSIC_IDS)


def value_label(question: str) -> tuple[str, ...]:
    """The field noun(s) of an identifier question ("passport",), else ()."""
    label = field_label(question)
    return _label_base(label) if _asks_for_value(label) else ()


def ask_queries(question: str, limit: int = 4) -> list[str]:
    """Search queries for one question: the question, keyword forms, the label.

    "What is my latest passport number?" gives
    ["What is my latest passport number?", "passport No", "passport Number",
     "passport number"] minus case-insensitive duplicates.
    """
    queries = [question.strip()]
    label = field_label(question)
    base = _label_base(label)
    if base and _asks_for_identifier(label):
        stem = " ".join(base)
        queries += [f"{stem} No", f"{stem} Number"]
    if label:
        queries.append(" ".join(label))
    seen: set[str] = set()
    unique: list[str] = []
    for query in queries:
        key = query.lower()
        if query and key not in seen:
            seen.add(key)
            unique.append(query)
    return unique[:limit]


# ---------------------------------------------------------------------------
# Document signals
# ---------------------------------------------------------------------------


def _safe_date(year: int, month: int, day: int) -> _dt.date | None:
    try:
        return _dt.date(year, month, day)
    except ValueError:
        return None


def _is_expiry(text: str, start: int) -> bool:
    return bool(_EXPIRY_RE.search(text[max(0, start - 40):start]))


def _text_dates(text: str) -> Iterable[_dt.date]:
    for m in _ISO_DATE_RE.finditer(text):
        if not _is_expiry(text, m.start()):
            d = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if d:
                yield d
    for m in _DMY_NAME_RE.finditer(text):
        if not _is_expiry(text, m.start()):
            d = _safe_date(int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1)))
            if d:
                yield d
    for m in _MDY_NAME_RE.finditer(text):
        if not _is_expiry(text, m.start()):
            d = _safe_date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)))
            if d:
                yield d
    for m in _NUMERIC_DATE_RE.finditer(text):
        if _is_expiry(text, m.start()):
            continue
        a, b, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        # dd/mm vs mm/dd: when both read as valid, take the earlier reading.
        readings = [d for d in (_safe_date(year, b, a), _safe_date(year, a, b)) if d]
        if readings:
            yield min(readings)


def document_date(
    relative_path: str,
    text: str,
    modified_ns: int | None = None,
    today: _dt.date | None = None,
) -> DocumentDate:
    """When a document was made, best guess.

    The newest past date in the text (expiry dates and future dates skipped),
    else a date or year in the path, else the file's modification time.
    """
    today = today or _dt.date.today()
    text_dates = [d for d in _text_dates(text) if d <= today]
    if text_dates:
        return DocumentDate(max(text_dates), "text")
    path_dates = [d for d in _text_dates(relative_path) if d <= today]
    if path_dates:
        return DocumentDate(max(path_dates), "path")
    years = [int(y) for y in _PATH_YEAR_RE.findall(relative_path) if int(y) <= today.year]
    if years:
        return DocumentDate(_dt.date(max(years), 1, 1), "path")
    if modified_ns:
        stamp = _dt.datetime.fromtimestamp(modified_ns / 1e9, tz=_dt.UTC).date()
        return DocumentDate(stamp, "file modified")
    return DocumentDate(None, "unknown")


def owner_tokens(owner_name: str) -> tuple[tuple[str, ...], ...]:
    """Each configured owner name (comma or semicolon separated) as word tuples."""
    names = []
    for name in re.split(r"[;,]", owner_name or ""):
        words = tuple(_words(name))
        if words:
            names.append(words)
    return tuple(names)


def names_owner(owner: Sequence[Sequence[str]], text: str) -> bool | None:
    """True when one owner name appears in ``text`` with its words close together.

    Word order is ignored so "KESTREL, MIRA" matches "Mira Kestrel", and a
    few words may sit between them ("Surname: KESTREL Given names: MIRA").
    A name with an initial ("M Kestrel") needs its words next to each other,
    so a stray "m" elsewhere never makes a relative's record the owner's.
    Returns None when no owner name is configured.
    """
    if not owner:
        return None
    positions: dict[str, list[int]] = {}
    for i, word in enumerate(_words(text)):
        positions.setdefault(word, []).append(i)
    for name in owner:
        if not all(w in positions for w in name):
            continue
        if len(name) == 1:
            return True
        span = len(name) - 1 if any(len(w) == 1 for w in name) else len(name) + 3
        for anchor in positions[name[0]]:
            picks = [anchor]
            for word in name[1:]:
                near = min(positions[word], key=lambda q, a=anchor: abs(q - a))
                picks.append(near)
            if max(picks) - min(picks) <= span:
                return True
    return False


# ---------------------------------------------------------------------------
# Candidate values
# ---------------------------------------------------------------------------


# Words that make a label name a superseded value: "Old Passport No".
_SUPERSEDED_RE = re.compile(
    r"\b(?:old|previous|former|prior|expired|cancell?ed|earlier|existing|lost)\b"
    r"[^\n\d:]{0,12}$",
    re.I,
)


def _label_pattern(base: Sequence[str]) -> re.Pattern[str]:
    """Field label, then a number word, ":" or "#", then the gap before a value.

    Accepted label forms: "Passport No:", "Passport/Travel Document Number:",
    "Number of Passport/Travel Document :". The gap holds no digit and at most
    one colon, and may cross one line break onto a line with no colon, so
    "Passport No. / No. du passeport\nP1234567" matches but
    "Passport number: ____ Phone: 5550142" does not.
    """
    stem = r"\W{1,3}".join(re.escape(w) for w in base)
    # An alternative document name: "/Travel Document", " or Travel Document".
    alt = r"[a-z]{2,12}(?:[ \t]+[a-z]{2,12})?"
    extra = rf"(?:[ \t]*/[ \t]*{alt}|[ \t]+or[ \t]+{alt})?"
    forward = rf"\b{stem}\b{extra}(?:\W{{0,3}}(?:no|number|num|nr)\b\.?|[ \t]*[:#])"
    reverse = rf"\b(?:no|number)\.?[ \t]+of[ \t]+{stem}\b{extra}[ \t]*[:#]?"
    return re.compile(
        rf"(?:{forward}|{reverse})"
        r"[^\d\n:]{0,40}?:?[^\d\n:]{0,20}?(?:\n[^\d\n:]{0,40}?)?(?=[A-Z]{0,3}\d)",
        re.I,
    )


def extract_candidates(
    question: str,
    text: str,
    owner: Sequence[Sequence[str]],
    owner_window: int = 600,
) -> list[tuple[str, bool | None, bool]]:
    """Values written next to the question's field label.

    Only for identifier questions ("... passport number?"). Returns
    ``(value, owner_named, superseded)`` per distinct value, first-seen order.
    ``owner_named`` says whether the owner's name appears within
    ``owner_window`` characters of the value (None when no owner is
    configured); ``superseded`` is True when every label for the value says it
    is old ("Old Passport No", "Previous passport number").
    """
    label = field_label(question)
    base = _label_base(label)
    if not base or not _asks_for_value(label):
        return []
    found: dict[str, list] = {}
    for m in _label_pattern(base).finditer(text):
        v = _VALUE_RE.match(text, m.end())
        if not v:
            continue
        value = v.group(1)
        if re.fullmatch(r"(?:19|20)\d{6}", value):  # a compact date, not an id
            continue
        if owner:
            window = text[max(0, m.start() - owner_window): v.end() + owner_window]
            named: bool | None = bool(names_owner(owner, window))
        else:
            named = None
        old = bool(_SUPERSEDED_RE.search(text[max(0, m.start() - 30): m.start()]))
        if value not in found:
            found[value] = [named, old]
        else:
            entry = found[value]
            entry[0] = (bool(entry[0]) or bool(named)) if owner else None
            entry[1] = entry[1] and old
    return [(value, named, old) for value, (named, old) in found.items()]


def resolve_candidates(candidates: Sequence[Candidate]) -> Candidate | None:
    """The one value a "latest/current" answer can safely give, or None.

    With an owner configured: the owner's candidates from the newest dated
    document, if they all carry the same value. Without one: a value only when
    every candidate carries the same value. Anything else is ambiguous.
    Values labelled old or previous never count.
    """
    candidates = [c for c in candidates if not c.superseded]
    if not candidates:
        return None
    if candidates[0].owner_named is None:
        values = {c.value for c in candidates}
        return candidates[0] if len(values) == 1 else None
    owned = [c for c in candidates if c.owner_named]
    if not owned:
        return None
    dated = [c for c in owned if c.document_date is not None]
    # A date read from the text or path beats a file's modification time,
    # which only says when the file was last copied or saved.
    printed = [c for c in dated if c.date_source in ("text", "path")]
    dated = printed or dated
    if not dated:
        return owned[0] if len({c.value for c in owned}) == 1 else None
    newest = max(c.document_date for c in dated)  # type: ignore[type-var]
    top = [c for c in dated if c.document_date == newest]
    return top[0] if len({c.value for c in top}) == 1 else None
