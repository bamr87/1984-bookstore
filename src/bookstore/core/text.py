"""Text normalization for titles and author names, and the similarity measures matching uses.

Scanned and hand-typed records are noisy ("Fride &prejudice.", "SELECTED ESSAYS", "Addison,
Joseph &"). These helpers turn them into display forms, sort keys and comparison keys, and say how
alike two strings are. They never invent words.
"""

from __future__ import annotations

import re
import unicodedata

from rapidfuzz import fuzz

_ARTICLES = ("the ", "a ", "an ")
_SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "nor", "of", "on", "or", "the", "to", "up", "vs", "with"}
_PUNCT = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")
# A final period that belongs to the word: an initial ("J.") or an abbreviation ("Jr.", "Vol.").
_KEEP_DOT = re.compile(r"(?:\b[A-Z]|\b(?:jr|sr|st|vol|ed|eds|inc|co|ltd|mr|mrs|dr|no|pp|ca|rev))\.$", re.IGNORECASE)
# Words that rarely appear in a person's name and often in a title or a publisher's name.
_NOT_NAME_WORDS = {
    "the", "of", "and", "in", "on", "a", "an", "to", "for", "with", "from", "down", "up", "abbey", "park",
    "essays", "selected", "collected", "poems", "stories", "letters", "history", "life", "works", "book",
    "books", "press", "publishing", "publishers", "penguin", "vintage", "classics", "edition", "volume",
    "vol", "complete", "guide", "introduction", "new", "world", "war", "love", "house", "night", "day",
}


def fold(value: str | None) -> str:
    """The comparison key: accents stripped, lower case, ``&`` read as ``and``, punctuation dropped."""
    if not value:
        return ""
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.replace("&", " and ").lower()
    value = _PUNCT.sub(" ", value)
    return _SPACES.sub(" ", value).strip()


def squash(value: str | None) -> str:
    """Collapse whitespace and trim stray punctuation at the ends (``"- Avon"`` -> ``"Avon"``)."""
    if not value:
        return ""
    # Whitespace is single spaces after the first line, so plain strips do what an anchored character class
    # would, in linear time (a class like ``[…]+$`` backtracks quadratically on a long run of its characters).
    value = _SPACES.sub(" ", str(value)).strip()
    value = value.lstrip(" -–—:;,./&*")
    value = value.rstrip(" -–—:;,/&*")
    if not _KEEP_DOT.search(value):
        value = re.sub(r"(?<!\.)\.$", "", value)
    return value.strip()


def smart_title(value: str | None) -> str:
    """Title-case text that arrived in ALL CAPS or all lower case; leave mixed case alone."""
    value = squash(value)
    if not value or not (value.isupper() or value.islower()):
        return value
    words = value.lower().split(" ")
    out = []
    for i, word in enumerate(words):
        if 0 < i < len(words) - 1 and word in _SMALL_WORDS:
            out.append(word)
        else:
            out.append(word[:1].upper() + word[1:])
    return " ".join(out)


def clean_title(value: str | None) -> str:
    return smart_title(value)


def sort_title(value: str | None) -> str:
    """The shelf-order key: folded, with a leading article moved out of the way."""
    key = fold(value)
    for article in _ARTICLES:
        if key.startswith(article) and len(key) > len(article):
            return key[len(article):]
    return key


def person_name(value: str | None) -> str:
    """Display form of a person's name: ``"Austen, Jane"`` -> ``"Jane Austen"``.

    Trailing joiners from split credits (``"Addison, Joseph &"``) are dropped, and run-together initials
    are spread out (``"Eliot, TS"`` -> ``"T. S. Eliot"``). Anything that does not look like ``Last, First``
    is returned squashed, case fixed, otherwise as given.
    """
    value = squash(value)
    if not value:
        return ""
    match = re.fullmatch(r"([^,]+),\s*([^,]+?)(?:,\s*(jr|sr|ii|iii|iv)\.?)?", value, flags=re.IGNORECASE)
    if match and len(match.group(1).split()) <= 3:
        last, first, suffix = match.group(1).strip(), match.group(2).strip(), match.group(3)
        if re.fullmatch(r"[A-Z]{2,3}", first) and re.search(r"[a-z]", last):
            # run-together initials after a surname in ordinary case: "Eliot, TS" is T. S. Eliot. (On a card typed
            # all in capitals, "WILSON, ED" may be a first name, so it stays.)
            first = " ".join(f"{c}." for c in first)
        value = f"{first} {last}" + (f" {suffix.title()}." if suffix else "")
    return smart_title(value)


def sort_name(name: str | None) -> str:
    """``"Jane Austen"`` -> ``"Austen, Jane"``; a single word stays as it is."""
    name = squash(name)
    parts = name.split()
    if len(parts) < 2 or "," in name:
        return name
    suffix = ""
    if parts[-1].rstrip(".").lower() in {"jr", "sr", "ii", "iii", "iv"} and len(parts) > 2:
        suffix = ", " + parts.pop()
    return f"{parts[-1]}, {' '.join(parts[:-1])}{suffix}"


def name_likeness(value: str | None) -> float:
    """How much ``value`` looks like a person's name, from 0 to 1. A heuristic, used only to spot
    records whose title and author were captured the wrong way round."""
    raw = squash(value)
    if not raw:
        return 0.0
    if re.fullmatch(r"[A-Za-z'\-]+,\s*[A-Za-z.'\- ]+", raw):
        return 0.95
    words = fold(raw).split()
    if not words or any(ch.isdigit() for ch in raw):
        return 0.05
    if any(w in _NOT_NAME_WORDS for w in words):
        return 0.15
    if 2 <= len(words) <= 4 and all(part[:1].isupper() for part in raw.split()):
        return 0.6
    if len(words) == 1:
        return 0.35
    return 0.3


_ORDINALS = {
    1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth", 6: "sixth", 7: "seventh", 8: "eighth", 9: "ninth",
    10: "tenth", 11: "eleventh", 12: "twelfth", 13: "thirteenth", 14: "fourteenth", 15: "fifteenth", 16: "sixteenth",
    17: "seventeenth", 18: "eighteenth", 19: "nineteenth", 20: "twentieth", 21: "twenty-first",
}
# Abbreviations a typist used to fit a title on a card, written with their period (so a word is never
# mistaken for one).
_ABBREVIATIONS = {
    "anc": "ancient", "amer": "american", "calif": "california", "hist": "history", "lib": "library", "cong": "congress",
    "natl": "national", "intl": "international", "soc": "society", "univ": "university", "inst": "institute",
    "dept": "department", "govt": "government", "mt": "mount", "st": "saint", "ft": "fort", "rev": "revised",
    "ed": "edition", "vol": "volume", "vols": "volumes", "eng": "english", "lit": "literature", "phil": "philosophy",
}


def expand(value: str | None) -> str:
    """A title with the typist's shortcuts spelled out: "17th" -> "seventeenth", "Anc." -> "ancient",
    "U.S." (or "US" after "of the"/"in the") -> "United States". For comparing, never for display."""
    if not value:
        return ""
    value = re.sub(r"\b(\d{1,2})\s*[\"']?\s*(?:st|nd|rd|th)?\b(?=\s*cent)",
                   lambda m: _ORDINALS.get(int(m.group(1)), m.group(0)) + " ", value, flags=re.I)
    value = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b", lambda m: _ORDINALS.get(int(m.group(1)), m.group(0)), value, flags=re.I)
    value = re.sub(r"\bU\.\s?S\.(?:A\.)?", "United States", value)
    value = re.sub(r"\b((?:of|in) the) US\b", r"\1 United States", value, flags=re.I)
    value = re.sub(r"\b([A-Za-z]{2,5})\.(?=\s|$)", lambda m: _ABBREVIATIONS.get(m.group(1).lower(), m.group(0)), value)
    return _SPACES.sub(" ", value).strip()


def similarity(a: str | None, b: str | None) -> float:
    """Title similarity from 0 to 1: whole-string agreement, order-insensitive, accents and case ignored,
    a typist's abbreviations spelled out.

    Partial matches are deliberately not rewarded on their own: "Park" is not "Mansfield Park".
    """
    fa, fb = fold(expand(a)), fold(expand(b))
    if not fa or not fb:
        return 0.0
    return max(fuzz.ratio(fa, fb), fuzz.token_sort_ratio(fa, fb)) / 100.0


def head_similarity(longer: str | None, shorter: str | None) -> float:
    """How well ``shorter`` matches the *start* of ``longer``, from 0 to 1, for a record that holds a title
    plus a subtitle or a note ("ART BEFORE COLUMBUS Art of Anct. Mexico" ~ "Art before Columbus").

    Only the beginning counts, a leading article and bracketed notes aside, so "Park" never matches
    "Mansfield Park"; the less of the longer one the shorter covers, the less it scores. A one-word head
    ("Style" for "STYLE An Anti-Textbook") is weak evidence, since many books share a first word: it
    scores at most 0.7, too little to accept a match on without review. Titles equal in length once the
    notes are gone compare whole.
    """
    def words(value: str | None) -> list[str]:
        return sort_title(expand(re.sub(r"[(\[].*?[)\]]", " ", value or ""))).split()

    long_words, short_words = words(longer), words(shorter)
    if not short_words or len(short_words) > len(long_words):
        return 0.0
    head = " ".join(long_words[: len(short_words)])
    coverage = len(short_words) / len(long_words)
    value = fuzz.ratio(head, " ".join(short_words)) / 100.0 * (0.9 + 0.1 * coverage)
    if len(short_words) == 1:   # only the same word, and never "War" or "Art" alone
        return value * 0.7 if len(short_words[0]) >= 4 and value >= 0.9 else 0.0
    return value


_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "ed", "eds", "comp", "trans", "tr"}


def _initials(a: list[str], b: list[str]) -> bool | None:
    """``r f heizer`` ~ ``robert fleming heizer``: True when the surnames agree and one side's given names
    are the other's initials, in order; False when they are initials that disagree ("j austen" against
    "henry austen"); None when initials do not come into it."""
    if len(a) < 2 or len(b) < 2 or fuzz.ratio(a[-1], b[-1]) < 90:
        return None
    for given, full in ((a[:-1], b[:-1]), (b[:-1], a[:-1])):
        if all(len(g) == 1 for g in given):
            return len(given) <= len(full) and all(g == f[0] for g, f in zip(given, full, strict=False))
    return None


def name_similarity(a: str | None, b: str | None) -> float:
    """Author similarity from 0 to 1. A surname on its own matches the full name ("Austen" ~ "Jane Austen");
    initials match the names they stand for ("Heizer, R.F." ~ "Robert Fleming Heizer")."""
    fa = " ".join(w for w in fold(person_name(a)).split() if w not in _SUFFIXES)
    fb = " ".join(w for w in fold(person_name(b)).split() if w not in _SUFFIXES)
    if not fa or not fb:
        return 0.0
    initials = _initials(fa.split(), fb.split())
    if initials is True:
        return 0.95
    if initials is False:
        return 0.6
    full = fuzz.token_sort_ratio(fa, fb) / 100.0
    subset = fuzz.token_set_ratio(fa, fb) / 100.0
    # token_set gives 1.0 when one name's tokens are a subset of the other's; trust that only when the
    # shorter side is the surname (the last token of the longer one), not a shared first name.
    short, long_ = sorted((fa.split(), fb.split()), key=len)
    if subset >= 0.99 and short and long_ and short[-1] != long_[-1]:
        subset = 0.7
    return max(full, subset * 0.97)
