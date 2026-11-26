"""Indian amount-in-words → Decimal.

Handles what appears on Indian GST bills and in their OCR:
  "INR Twenty Seven Thousand Eight Hundred Ninety Six Only"
  "Rupees Thirteen Lakh Ninety Six Thousand ... and Forty Paise Only"
  "Indian Rupee One Thousand Three Hundred Twenty Eight and Forty paise Only"
  "One Hundred and Twenty Five" (British 'and' inside a number)
  "TwentySevenThousandEightHundred" / "twentyseventhousand" (OCR-merged words)
  "Thousend", "Palse", "Elght" (common OCR misspellings)

The parser is strict on purpose: when the words do not form a well-formed number
(e.g. "Twenty Thirty", "Five Six Hundred", an unreadable word between number
words) it returns None. A wrong number would make the WORDS_MISMATCH check
lie; None just means "no independent check available".
"""
from __future__ import annotations

import difflib
import re
from decimal import Decimal
from functools import lru_cache

UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine".split())}
TEENS = {w: i + 10 for i, w in enumerate(
    "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split())}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
        "seventy": 70, "eighty": 80, "ninety": 90}
SCALES = {"thousand": 10**3, "lakh": 10**5, "crore": 10**7, "million": 10**6, "billion": 10**9}

# Spelling variants and OCR misreads → canonical word.
ALIASES = {
    "fourty": "forty", "lakhs": "lakh", "lac": "lakh", "lacs": "lakh", "laks": "lakh",
    "crores": "crore", "thousands": "thousand", "hundreds": "hundred",
    "paisa": "paise", "palse": "paise", "pase": "paise", "paíse": "paise", "ps": "paise",
    "rupee": "rupees", "rs": "rupees", "inr": "rupees",
    "oniy": "only", "onty": "only", "onlv": "only",
    "slx": "six", "sixly": "sixty", "thousend": "thousand", "thousnad": "thousand",
    "hundrod": "hundred", "hundered": "hundred", "elght": "eight", "nlne": "nine",
    "flve": "five", "fve": "five", "tnree": "three", "seyen": "seven", "elevan": "eleven",
}
FILLER = {"rupees", "indian", "only", "and", "paise", "amount", "chargeable", "in", "words",
          "total", "tax", "the", "of", "sum", "point"}

NUMBER_WORDS = set(UNITS) | set(TEENS) | set(TENS) | set(SCALES) | {"hundred"}
VOCAB = NUMBER_WORDS | FILLER
_KNOWN = VOCAB | set(ALIASES)
_FUZZY_TARGETS = sorted(NUMBER_WORDS | {"rupees", "paise", "only", "indian"})


def _canon(tok: str) -> str:
    return ALIASES.get(tok, tok)


@lru_cache(maxsize=4096)
def _segment(run: str) -> tuple[str, ...] | None:
    """Split an OCR-merged run like "twentyseventhousand" into known words.

    Dynamic programming, preferring the split with the fewest pieces. Returns None
    when the run cannot be fully covered by known words.
    """
    n = len(run)
    best: list[tuple[str, ...] | None] = [None] * (n + 1)
    best[0] = ()
    for i in range(1, n + 1):
        for j in range(max(0, i - 9), i):
            prev = best[j]
            piece = run[j:i]
            if prev is None or piece not in _KNOWN or len(piece) < 2:
                continue
            cand = prev + (piece,)
            if best[i] is None or len(cand) < len(best[i]):
                best[i] = cand
    return best[n]


def tokenize(text: str) -> list[str]:
    """Words → canonical lowercase tokens; unreadable words come back prefixed with '?'."""
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)  # CamelCase merges
    s = s.replace("&", " and ")
    out: list[str] = []
    for raw in re.findall(r"[A-Za-zíÍ]+", s):
        t = raw.lower()
        if t in _KNOWN:
            out.append(_canon(t))
            continue
        seg = _segment(t)
        if seg:
            out.extend(_canon(p) for p in seg)
            continue
        close = difflib.get_close_matches(t, _FUZZY_TARGETS, n=1, cutoff=0.8) if len(t) >= 4 else []
        out.append(close[0] if close else "?" + t)
    return out


def _parse_number(tokens: list[str]) -> int | None:
    """Indian/Western number words (no filler) → int, or None if malformed."""
    if not tokens:
        return None
    if tokens == ["zero"]:
        return 0
    total, group = 0, 0
    last = None            # 'unit' | 'teen' | 'tens' | 'hundred' | 'scale'
    last_scale = None
    for t in tokens:
        if t in UNITS and t != "zero":
            if last in ("unit", "teen"):
                return None
            group += UNITS[t]
            last = "unit"
        elif t in TEENS:
            if last in ("unit", "teen", "tens"):
                return None
            group += TEENS[t]
            last = "teen"
        elif t in TENS:
            if last in ("unit", "teen", "tens"):
                return None
            group += TENS[t]
            last = "tens"
        elif t == "hundred":
            if last not in ("unit", "teen") or group >= 100:
                return None
            group *= 100
            last = "hundred"
        elif t in SCALES:
            scale = SCALES[t]
            if group == 0 or (last_scale is not None and scale >= last_scale):
                return None
            total += group * scale
            group, last, last_scale = 0, "scale", scale
        else:
            return None
    return total + group


def _numeric_run(tokens: list[str]) -> list[str] | None:
    """Drop British 'and' inside a number; any other non-number word makes it unreadable."""
    out = []
    for t in tokens:
        if t == "and":
            continue
        if t not in NUMBER_WORDS:
            return None
        out.append(t)
    return out


def words_to_amount(text: str | None) -> Decimal | None:
    """Parse an amount written in words. Returns Decimal with 2 places, or None."""
    if not text:
        return None
    toks = tokenize(text)
    if "only" in toks:
        toks = toks[: toks.index("only")]
    # Drop leading words before the first number word ("Amount Chargeable (in words) INR ...").
    start = next((i for i, t in enumerate(toks) if t in NUMBER_WORDS), None)
    if start is None:
        return None
    toks = toks[start:]
    while toks and toks[-1] in ("rupees", "and"):
        toks.pop()

    rupee_toks, paise_toks = toks, []
    if "paise" in toks:
        p = toks.index("paise")
        after = [t for t in toks[p + 1:] if t != "and"]
        if after:                                     # "... and Paise Forty"
            rupee_toks, paise_toks = toks[:p], after
        else:                                         # "... and Forty Paise"
            before = toks[:p]
            sep = max((i for i, t in enumerate(before) if t in ("and", "rupees")), default=None)
            if sep is None:
                if any(t in SCALES or t == "hundred" for t in before):
                    return None                       # cannot tell rupees from paise
                rupee_toks, paise_toks = [], before   # "Forty Paise"
            else:
                rupee_toks, paise_toks = before[:sep], before[sep + 1:]
    # "Rupees" may sit between rupee words and "and ... paise"; drop it from the rupee part.
    rupee_toks = [t for t in rupee_toks if t != "rupees"]

    rupee_run = _numeric_run(rupee_toks)
    if rupee_run is None:
        return None
    rupees = _parse_number(rupee_run) if rupee_run else 0
    if rupees is None:
        return None
    paise = 0
    if paise_toks:
        paise_run = _numeric_run(paise_toks)
        paise = _parse_number(paise_run) if paise_run else None
        if paise is None or paise > 99:
            return None
    return (Decimal(rupees) + Decimal(paise) / 100).quantize(Decimal("0.01"))


def words_to_paise(text: str | None) -> int | None:
    v = words_to_amount(text)
    return None if v is None else int(v * 100)
