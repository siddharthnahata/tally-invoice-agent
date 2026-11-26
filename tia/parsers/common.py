"""Helpers shared by the parsers: numbers, dates, GSTIN spotting, page markers, flags."""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from .. import gstin as G
from ..ocr import Word, line_text, lines

MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}
_OCR_DIGIT = str.maketrans({"O": "0", "o": "0", "D": "0", "l": "1", "I": "1"})


def flag(code: str, severity: str, msg: str) -> dict:
    return {"code": code, "severity": severity, "msg": msg}


def num(token: str) -> Decimal | None:
    """An amount printed with exactly two decimals: '27,896.00', '1.328,40' (OCR), '(0.40)', '-0.40'.

    Integers, percentages and dates are rejected on purpose: an amount on an invoice
    carries paise, and accepting bare integers would pick up quantities and codes.
    """
    t = token.replace(" ", "")
    if "%" in t or re.search(r"\d[-/]\d{1,2}[-/]\d", t):
        return None
    t = re.sub(r"^[^\d(\-]+", "", t.translate(_OCR_DIGIT))
    m = re.fullmatch(r"(\(|-)?(\d{1,3}(?:[.,]\d{2,3})*|\d+)[.,](\d{2})\)?(?:Cr|Dr)?", t)
    if not m:
        return None
    whole = re.sub(r"[.,]", "", m.group(2))
    v = Decimal(f"{whole}.{m.group(3)}")
    return -v if m.group(1) else v


def amounts_in(text: str) -> list[Decimal]:
    return [v for v in (num(tok) for tok in re.split(r"\s+", text)) if v is not None]


_DATE_PATTERNS = [
    (re.compile(r"\b(\d{1,2})\s*[-/. ]\s*([A-Za-z0-9]{3})[a-z]*\s*[-/. ]\s*(\d{2,4})\b"), "mon"),
    (re.compile(r"\b(\d{1,2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{2,4})\b"), "num"),
]


def _year(y: str) -> int:
    v = int(y)
    return v + 2000 if v < 100 else v


def parse_date(text: str) -> str | None:
    """First date in the text as YYYY-MM-DD ('08-Oct-26', '8 Oct 2026', '08/10/2026', '08.10.26')."""
    t = text.replace("0ct", "Oct").replace("Oc1", "Oct").replace("Ocl", "Oct").replace("0c1", "Oct")
    for rx, kind in _DATE_PATTERNS:
        for m in rx.finditer(t):
            try:
                if kind == "mon":
                    mon = MONTHS.get(m.group(2)[:3].lower().replace("0", "o"))
                    if not mon:
                        continue
                    d = date(_year(m.group(3)), mon, int(m.group(1)))
                else:
                    d = date(_year(m.group(3)), int(m.group(2)), int(m.group(1)))
            except ValueError:
                continue
            if 2017 <= d.year <= 2099:  # GST era
                return d.isoformat()
    return None


_TAIL_DATE = re.compile(r"(\d{1,2})\s*[-.]\s*([A-Za-z0-9]{2,3})\s*[-.]\s*(\d{2})(?![\d])")


def _fuzzy_month(t: str) -> int | None:
    t = t.lower()
    if t[:2] in ("oc", "0c", "0o", "oo"):
        return 10
    t = t.replace("0", "o").replace("1", "l")
    return MONTHS.get(t[:3]) if len(t) >= 3 else None


def tail_dates(text: str) -> list[str]:
    """Dates OCR glued to other text ('70168617305931-0c1-26', '2388/26-27d128-0ct-26').
    Unlike parse_date() no word boundary is needed before the day, so the day is the
    LAST one or two digits before the month; callers must corroborate (it may be wrong)."""
    out = []
    for m in _TAIL_DATE.finditer(text):
        mon = _fuzzy_month(m.group(2))
        if not mon:
            continue
        try:
            out.append(date(_year(m.group(3)), mon, int(m.group(1))).isoformat())
        except ValueError:
            continue
    return out


_GSTIN_CAND = re.compile(r"(?=([0-9OIDQSZBEGTL]{2}[A-Z0-9]{5}[0-9A-Z]{4}[A-Z0-9][0-9A-Z][Z2][0-9A-Z]))")
_GSTIN_LABELS = re.compile(r"GSTIN|UIN|GSTNO|GSTREGNO")


def spaced(text: str) -> str:
    """Re-insert spaces OCR dropped: 'TaxableValue4,258.00' -> 'Taxable Value 4,258.00',
    'CGST@9%383.22' -> 'CGST@9% 383.22'. Upper-case runs and codes ('INV123', GSTINs) are untouched."""
    t = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)
    return re.sub(r"(?<=[a-z:%])(?=[-(₹]?\d)", " ", t)


def _plausible(raw: str) -> bool:
    """State code and PAN digits must be mostly real digits ('LSDATED12102026' is not a GSTIN)."""
    return (sum(c.isdigit() for c in raw[:2]) >= 1 and sum(c.isalpha() for c in raw[2:7]) >= 3
            and sum(c.isdigit() for c in raw[7:11]) >= 3)


def gstin_candidates(words: list[Word]) -> list[dict]:
    """GSTIN-shaped strings, repaired only where safe. Invalid ones are kept raw, never 'fixed'."""
    out, seen = [], set()
    for row in lines(words):
        texts = [w.text for w in row]
        row_cands: list[dict] = []
        for i in range(len(texts)):
            for j in range(i, min(i + 2, len(texts))):
                norm = _GSTIN_LABELS.sub("", re.sub(r"[^A-Z0-9]", "", "".join(texts[i:j + 1]).upper()))
                for m in _GSTIN_CAND.finditer(norm):
                    raw = m.group(1)
                    if (round(row[i].cy), raw) in seen or not _plausible(raw):
                        continue
                    seen.add((round(row[i].cy), raw))
                    rep = G.repair(raw)
                    chk = G.check(rep.gstin if rep else raw)
                    row_cands.append({"raw": raw, "gstin": rep.gstin if rep else raw, "valid": chk.ok,
                                      "repaired": bool(rep and rep.changed), "changes": rep.changes if rep else [],
                                      "check": chk.code, "x": row[i].x0, "y": row[i].cy, "line": line_text(row)})
        valid = [c for c in row_cands if c["valid"]]
        for c in row_cands:  # an invalid read overlapping a valid GSTIN on the same row is noise
            if not c["valid"] and any(_overlap(c["raw"], v["raw"]) >= 8 for v in valid):
                continue
            if c["valid"] and any(o["gstin"] == c["gstin"] for o in out if abs(o["y"] - c["y"]) < 1):
                continue
            out.append(c)
    return out


def _overlap(a: str, b: str) -> int:
    from difflib import SequenceMatcher
    m = SequenceMatcher(None, a, b).find_longest_match(0, len(a), 0, len(b))
    return m.size


_PAGE_OF = re.compile(r"\bpage\s*[:\-]?\s*(\d{1,2})\s*(?:of|/)\s*(\d{1,2})\b", re.I)
_PAGE_ONLY = re.compile(r"\(\s*page\s*(\d{1,2})\s*\)", re.I)
_CONTINUED = re.compile(r"\b(continued|contd\.?)\b", re.I)


def page_marker(text: str) -> dict:
    m = _PAGE_OF.search(text)
    if m:
        return {"n": int(m.group(1)), "of": int(m.group(2)), "continued": bool(_CONTINUED.search(text))}
    m = _PAGE_ONLY.search(text)
    return {"n": int(m.group(1)) if m else None, "of": None, "continued": bool(_CONTINUED.search(text))}


def norm_invoice_no(s: str | None) -> str:
    return re.sub(r"\s+", "", (s or "").upper())
