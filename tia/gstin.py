"""GSTIN format, mod-36 check digit, safe OCR repair and the GST state-code table.

Rule (CLAUDE.md #4): never invent a check digit. `repair()` only swaps characters
that OCR commonly confuses, only where the position type (digit vs letter) makes
the original read impossible, and accepts the result only when the check digit
that was printed on the bill then validates. The 15th character is never changed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

# Regular taxpayer GSTIN: 2-digit state + PAN (5 letters, 4 digits, 1 letter)
# + entity number (1-9, A-Z) + 'Z' + check character.
PATTERN = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

# D = must be a digit, A = must be a letter, N = entity number (1-9/A-Z),
# Z = literal 'Z', C = check character (never touched by repair).
SHAPE = "DDAAAAADDDDANZC"

STATES: dict[str, str] = {
    "01": "Jammu & Kashmir",
    "02": "Himachal Pradesh",
    "03": "Punjab",
    "04": "Chandigarh",
    "05": "Uttarakhand",
    "06": "Haryana",
    "07": "Delhi",
    "08": "Rajasthan",
    "09": "Uttar Pradesh",
    "10": "Bihar",
    "11": "Sikkim",
    "12": "Arunachal Pradesh",
    "13": "Nagaland",
    "14": "Manipur",
    "15": "Mizoram",
    "16": "Tripura",
    "17": "Meghalaya",
    "18": "Assam",
    "19": "West Bengal",
    "20": "Jharkhand",
    "21": "Odisha",
    "22": "Chhattisgarh",
    "23": "Madhya Pradesh",
    "24": "Gujarat",
    "25": "Daman & Diu",  # legacy code, merged into 26 in 2020
    "26": "Dadra & Nagar Haveli and Daman & Diu",
    "27": "Maharashtra",
    "28": "Andhra Pradesh (Before Division)",
    "29": "Karnataka",
    "30": "Goa",
    "31": "Lakshadweep",
    "32": "Kerala",
    "33": "Tamil Nadu",
    "34": "Puducherry",
    "35": "Andaman & Nicobar Islands",
    "36": "Telangana",
    "37": "Andhra Pradesh",
    "38": "Ladakh",
    "97": "Other Territory",
    "99": "Centre Jurisdiction",
}

# OCR confusions, applied only in the direction the position type demands.
LETTER_TO_DIGIT = {"O": "0", "D": "0", "Q": "0", "I": "1", "L": "1", "Z": "2",
                   "S": "5", "B": "8", "E": "8", "G": "6", "T": "7", "A": "4"}
DIGIT_TO_LETTER = {"0": "O", "1": "I", "2": "Z", "5": "S", "8": "B", "6": "G", "4": "A", "7": "T"}


def normalize(raw: str | None) -> str:
    """Upper-case and drop spaces, dots, dashes and other separators."""
    return re.sub(r"[^0-9A-Z]", "", (raw or "").upper())


def check_char(first14: str) -> str:
    """Mod-36 (Luhn mod N) check character for the first 14 characters."""
    if len(first14) != 14 or any(c not in CHARSET for c in first14):
        raise ValueError(f"need 14 characters from 0-9/A-Z, got {first14!r}")
    total = 0
    for i, c in enumerate(first14):
        v = CHARSET.index(c) * (2 if i % 2 else 1)
        total += v // 36 + v % 36
    return CHARSET[(36 - total % 36) % 36]


@dataclass(frozen=True)
class GstinCheck:
    gstin: str
    ok: bool
    code: str | None = None  # GSTIN_FORMAT | GSTIN_STATE | GSTIN_CHECKSUM
    msg: str = ""

    @property
    def state_code(self) -> str | None:
        return self.gstin[:2] if self.ok else None


def check(raw: str | None) -> GstinCheck:
    g = normalize(raw)
    if not g:
        return GstinCheck(g, False, "GSTIN_FORMAT", "GSTIN missing")
    if len(g) != 15:
        return GstinCheck(g, False, "GSTIN_FORMAT", f"GSTIN must be 15 characters, got {len(g)}")
    if not PATTERN.match(g):
        return GstinCheck(g, False, "GSTIN_FORMAT", f"{g} does not match the GSTIN pattern")
    if g[:2] not in STATES:
        return GstinCheck(g, False, "GSTIN_STATE", f"{g}: unknown state code {g[:2]}")
    expected = check_char(g[:14])
    if g[14] != expected:
        return GstinCheck(g, False, "GSTIN_CHECKSUM",
                          f"{g}: check character is {g[14]} but the first 14 characters need {expected}")
    return GstinCheck(g, True)


def is_valid(raw: str | None) -> bool:
    return check(raw).ok


@dataclass(frozen=True)
class Repair:
    gstin: str
    changes: list[tuple[int, str, str]] = field(default_factory=list)  # (1-based position, read, used)

    @property
    def changed(self) -> bool:
        return bool(self.changes)


# All OCR readings a character may stand for, by position type. Used only together with the
# printed check digit: a repair is accepted when EXACTLY ONE combination validates.
DIGIT_ALTERNATIVES = {"O": "0", "D": "0", "Q": "0", "U": "0", "I": "1", "L": "1", "J": "1", "Z": "2",
                      "S": "5", "B": "8", "E": "8", "G": "6", "T": "7", "A": "4"}
LETTER_ALTERNATIVES = {"0": "ODQ", "1": "IL", "2": "Z", "5": "S", "8": "B", "6": "G", "4": "A", "7": "T"}
# letters OCR confuses with other letters. Kept to round shapes on purpose: every extra
# alternative raises the chance (~1 in 36 per combination) that a WRONG reading passes the
# mod-36 check digit. A repaired GSTIN is therefore only "confirmed" when it equals a known
# one (the firm, a seller template, a Tally ledger); see validate.corroborated().
LETTER_LOOKALIKES = {"O": "OQD", "Q": "QO", "D": "DO"}


def repair(raw: str | None, max_changes: int = 3) -> Repair | None:
    """Fix digit/letter OCR confusions by position type.

    Returns a Repair whose gstin validates (changes may be empty when the input was
    already valid), or None when no safe repair exists. Never alters the check
    character, never fills in missing characters. When a character has several possible
    readings (a '0' in a letter slot may be O, D or Q), every combination is tried and the
    repair is accepted only if exactly one of them validates; two or more = ambiguous = None.
    """
    g = normalize(raw)
    if len(g) != 15:
        return None
    if check(g).ok:
        return Repair(g, [])
    options: list[list[str]] = []
    for c, kind in zip(g, SHAPE):
        if kind == "D" and not c.isdigit():
            options.append([DIGIT_ALTERNATIVES.get(c, c)])
        elif kind == "A" and c.isdigit():
            options.append(list(LETTER_ALTERNATIVES.get(c, c)))
        elif kind == "A":
            options.append(list(LETTER_LOOKALIKES.get(c, c)))
        elif kind == "N" and c in "IL":  # entity number: 1-9 or A-Z; I/L may be a 1
            options.append([c, "1"])
        elif kind == "Z" and c == "2":
            options.append(["Z"])
        else:
            options.append([c])

    from itertools import product
    hits: set[str] = set()
    for combo in product(*options):
        cand = "".join(combo)
        if check(cand).ok:
            hits.add(cand)
            if len(hits) > 1:
                return None  # ambiguous: refuse rather than choose
    if not hits:
        return None
    fixed = hits.pop()
    changes = [(i + 1, g[i], fixed[i]) for i in range(15) if g[i] != fixed[i]]
    return Repair(fixed, changes) if len(changes) <= max_changes else None


def state_code(gstin: str | None) -> str | None:
    g = normalize(gstin)
    return g[:2] if len(g) >= 2 and g[:2] in STATES else None


def state_name(code_or_gstin: str | None) -> str | None:
    return STATES.get((code_or_gstin or "")[:2])


# 4th character of the PAN = status of the holder.
# Source (fetched 2026-11-24): Protean eGov Technologies (formerly NSDL e-Gov, the PAN
# service provider), "PAN card number 10 characters meaning",
# https://www.proteantech.in/articles/pan-card-number-10-characters-meaning
# It lists exactly these ten and calls them "a few common ones", so the list is not proven
# complete; the Income Tax Department pages could not be fetched (HTTP 403). Hence an
# unknown letter is only ever a WARNING ("likely OCR misread"), never a block.
# 'E' (sometimes quoted for LLPs) is NOT on the source list: LLPs are under 'F'.
PAN_HOLDER_TYPES = {
    "P": "Individual", "C": "Company", "H": "Hindu Undivided Family (HUF)",
    "F": "Firm / Limited Liability Partnership (LLP)", "A": "Association of Persons (AOP)",
    "T": "Trust", "B": "Body of Individuals (BOI)", "L": "Local Authority",
    "J": "Artificial Juridical Person", "G": "Government",
}


def pan_holder_type(gstin: str | None) -> tuple[str | None, str | None]:
    """(letter, meaning) for the PAN inside a GSTIN; meaning is None for an unknown letter."""
    g = normalize(gstin)
    if len(g) != 15:
        return None, None
    return g[5], PAN_HOLDER_TYPES.get(g[5])


def pan(gstin: str | None) -> str | None:
    g = normalize(gstin)
    return g[2:12] if len(g) == 15 else None


def relation(bill_gstin: str | None, firm_gstin: str | None) -> str | None:
    """How a GSTIN on a bill relates to the locked firm GSTIN (both must validate).

    "same"               identical registration
    "other_registration" same PAN, different registration (another state, or another
                         registration in the same state): the bill belongs to a sibling
                         branch, not to this session's registration
    "unrelated"          different PAN
    None                 either GSTIN fails validation, so no claim can be made
    """
    a, b = normalize(bill_gstin), normalize(firm_gstin)
    if not (is_valid(a) and is_valid(b)):
        return None
    if a == b:
        return "same"
    return "other_registration" if pan(a) == pan(b) else "unrelated"


def suggest_known(raw: str | None, known: str | None) -> str | None:
    """Suggest a known, valid GSTIN for a misread one (e.g. handwritten "...Q1Z5").

    Returns `known` only when `raw` fails validation, `known` validates, both are 15
    characters and they differ in exactly one position. This is a suggestion for the
    user to accept, never an automatic fix: nothing is computed, only a GSTIN the
    user has already confirmed (the locked firm GSTIN) is offered.
    """
    r, k = normalize(raw), normalize(known)
    if len(r) != 15 or len(k) != 15 or is_valid(r) or not is_valid(k):
        return None
    return k if sum(x != y for x, y in zip(r, k)) == 1 else None


def same_state(a: str | None, b: str | None) -> bool | None:
    """True for intra-state (CGST+SGST), False for inter-state (IGST), None if unknown."""
    sa, sb = state_code(a), state_code(b)
    if sa is None or sb is None:
        return None
    return sa == sb
