"""Label/regex fallback parser for any GST invoice layout.

Best effort only: every value it finds is tagged source "ocr" and the page is always routed
to review. It never computes a tax or a total; amounts are taken only where printed.
"""
from __future__ import annotations

import re
from decimal import Decimal

from .. import gstin as G
from .. import money
from ..ocr import Word, line_text, lines
from ..words import words_to_amount
from .common import amounts_in, flag, gstin_candidates, page_marker, parse_date, spaced

SELLER_LABELS = re.compile(r"\b(seller|supplier|sold\s*by|from)\b", re.I)
BUYER_LABELS = re.compile(r"\b(buyer|bill(ed)?\s*to|party|details\s*of\s*receiver|recipient|purchaser|m/s)\b", re.I)
CONSIGNEE_LABELS = re.compile(r"\b(consignee|ship(ped)?\s*to|deliver(y|ed)\s*to)\b", re.I)
COMPANYISH = re.compile(r"\b(pvt|private|ltd|limited|llp|traders?|enterprises?|industries|agenc(y|ies)|"
                        r"chemicals?|electric(als)?|minerals?|stores?|sons|co\.?|corporation|works|udyog)\b", re.I)

AMOUNT_LABELS = [
    ("cgst", re.compile(r"\b(cgst|central\s*tax)\b", re.I)),
    ("sgst", re.compile(r"\b(sgst|utgst|state\s*tax)\b", re.I)),
    ("igst", re.compile(r"\b(igst|integrated\s*tax)\b", re.I)),
    ("cess", re.compile(r"\bcess\b", re.I)),
    ("round_off", re.compile(r"\b(round(ed|ing)?\s*off|rounding|r/o)\b", re.I)),
    ("taxable_total", re.compile(r"\b(taxable\s*(value|amount|amt)|sub\s*-?\s*total|assessable\s*value)\b", re.I)),
    ("total", re.compile(r"\b(grand\s*total|total\s*amount|invoice\s*(total|value|amount)|net\s*(amount|payable)|"
                         r"total)\b", re.I)),
]
INVOICE_NO = re.compile(r"\b(?:invoice|inv|bill)\s*\.?\s*(?:no|number|#)\.?\s*[:\-]?\s*([A-Za-z0-9][\w/\-]{0,24})?", re.I)
RATE_PCT = re.compile(r"@?\s*(\d{1,2}(?:\.\d{1,2})?)\s*%")


def _below(rows, idx, x, max_rows=2) -> str | None:
    """Text just below line idx, near x (values printed under their label in Tally layouts)."""
    for r in rows[idx + 1: idx + 1 + max_rows]:
        near = [w for w in r if abs(w.x0 - x) < 250]
        if near:
            return near[0].text
    return None


def _cluster(ws: list[Word], after: Word | None = None) -> str:
    """Leading run of words with no wide gap (stops before a second column on the same row).
    `after`: the label word the run must start next to."""
    out: list[Word] = []
    prev = after
    for w in ws:
        if prev is not None and w.x0 - prev.x1 > 2.5 * max(prev.h, 1.0):
            break
        out.append(w)
        prev = w
    return " ".join(w.text for w in out)


def _value_for_label(rows, i: int, rx) -> str | None:
    """Value printed after a label on the same row, else just below the label."""
    row = rows[i]
    end = next((k for k in range(len(row)) if rx.search(line_text(row[:k + 1]))), None)
    if end is None:
        return None
    same = _cluster(row[end + 1:], after=row[end]).strip(" :-")
    if len(same) > 3:
        return same
    for r in rows[i + 1: i + 3]:
        below = [w for w in r if w.x0 >= row[0].x0 - 30]
        if below and below[0].x0 - row[0].x0 < 200:
            return _cluster(below).strip(" :-") or None
    return None


def _role_of(cand: dict, rows_text: list[tuple[float, str]]) -> str | None:
    """Nearest label line above the GSTIN decides seller / buyer / consignee."""
    best = None
    for y, txt in rows_text:
        if y > cand["y"] + 1:
            break
        for role, rx in (("consignee", CONSIGNEE_LABELS), ("buyer", BUYER_LABELS), ("seller", SELLER_LABELS)):
            if rx.search(txt):
                best = role
                break
    return best


WORDS_SPAN = re.compile(r"(?:\b(?:INR|Rs\.?|Ru?p[a-z]{1,3}s?)\b)?[^:]*?\b(?:only|oniy|onl[yv])\b", re.I)  # OCR: "Rupaes", "Oniy"
TAX_LABEL = re.compile(r"\bta[xkr]\b|\btax|\bta[xkr]\s*a[mr]+[o0]?u?n?t", re.I)   # OCR: "Tar Arount (in wors)"
TOTAL_LABEL = re.compile(r"chargeable|grand\s*total|total\s*amount|net\s*amount", re.I)


def words_amounts(texts: list[str]) -> list[tuple[str, Decimal]]:
    """("total" | "tax", amount) for each amount written in words, in reading order.

    The label is judged only from the text BEFORE the words on the same line (or, if there is none, a label that
    ended the previous line). Text after "Only" belongs to the next block (e.g. the tax table's header
    "HSN/SAC Taxable … Total"), so it never makes the total's words look like the tax line."""
    out, carry = [], None
    for t in texts:
        m = WORDS_SPAN.search(t)
        if not m:
            low = t.lower()
            carry = ("tax" if TAX_LABEL.search(t) else "total") if ("word" in low or "wors" in low) else None
            continue
        v = words_to_amount(m.group(0))
        prefix = t[:m.start()]
        if TOTAL_LABEL.search(prefix):
            kind = "total"
        elif TAX_LABEL.search(prefix):
            kind = "tax"
        else:
            kind = carry or "total"
        carry = None
        if v is not None:
            out.append((kind, v))
    return out


def parse(words: list[Word], *, page_height: float | None = None) -> dict:
    rows = lines(words)
    texts = [spaced(line_text(r)) for r in rows]
    rows_text = [(sum(w.cy for w in r) / len(r), t) for r, t in zip(rows, texts)]
    full = "\n".join(texts)
    H = page_height or (max((w.y1 for w in words), default=1.0))
    fields: dict = {"seller": {}, "buyer": {}, "consignee": {}}
    src: dict = {}
    flags: list[dict] = []

    # ---- GSTINs and roles
    cands = gstin_candidates(words)
    for c in cands:
        c["role"] = _role_of(c, rows_text)
    seller = next((c for c in cands if c["role"] == "seller"), None) or (cands[0] if cands else None)
    buyers = [c for c in cands if c is not seller and c["role"] in ("buyer", None)]
    consignees = [c for c in cands if c is not seller and c["role"] == "consignee"]
    if seller:
        fields["seller"]["gstin"] = seller["gstin"]
        src["seller.gstin"] = "ocr"
    if buyers:
        fields["buyer"]["gstin"] = buyers[0]["gstin"]
        src["buyer.gstin"] = "ocr"
    elif consignees:  # Tally prints consignee first; buyer often repeats the same GSTIN
        fields["buyer"]["gstin"] = consignees[0]["gstin"]
        src["buyer.gstin"] = "ocr"
    if consignees:
        fields["consignee"]["gstin"] = consignees[0]["gstin"]
    for role in ("seller", "buyer"):
        g = fields[role].get("gstin")
        if g:
            fields[role]["state_code"] = G.state_code(g)
            c = next(x for x in cands if x["gstin"] == g)
            if c["repaired"]:
                flags.append(flag("GSTIN_OCR_REPAIRED", "info",
                                  f"{role} GSTIN read as {c['raw']}, repaired to {g} (check digit validates)"))
            if not c["valid"]:
                flags.append(flag(f"{role.upper()}_GSTIN_UNREADABLE", "warn",
                                  f"{role} GSTIN read as {g} fails validation ({c['check']}); not repaired"))

    # ---- names: company-like line near the top (seller), line after buyer label (buyer)
    top = [t for (y, t) in rows_text if y < 0.3 * H and COMPANYISH.search(t)
           and not re.search(r"gstin|invoice|irn|ack", t, re.I)]
    if top:
        fields["seller"]["name"] = top[0].strip()
        src["seller.name"] = "ocr"
    for i, t in enumerate(texts):
        if BUYER_LABELS.search(t):
            cand = _value_for_label(rows, i, BUYER_LABELS)
            if cand and not re.search(r"gstin|state|address", cand, re.I):
                fields["buyer"]["name"] = cand.strip()
                src["buyer.name"] = "ocr"
            break

    # ---- invoice number and date
    for i, (r, t) in enumerate(zip(rows, texts)):
        m = INVOICE_NO.search(t)
        if not m:
            continue
        val = m.group(1)
        if not val or val.lower() in ("date", "dated"):
            lab = next((w for w in r if re.search(r"inv|bill", w.text, re.I)), r[0])
            val = _below(rows, i, lab.x0)
        if val and re.search(r"\d", val):
            fields["invoice_no"] = val.strip(" .:")
            src["invoice_no"] = "ocr"
            break
    for t in texts:
        if re.search(r"\bdated?\b", t, re.I) and parse_date(t):
            fields["invoice_date"] = parse_date(t)
            src["invoice_date"] = "ocr"
            break
    if "invoice_date" not in fields and parse_date(full):
        fields["invoice_date"] = parse_date(full)
        src["invoice_date"] = "ocr"

    # ---- amounts: rightmost two-decimal amount on the labelled line, never computed
    rate_found: Decimal | None = None
    taxable_rx = dict(AMOUNT_LABELS)["taxable_total"]
    for key, rx in AMOUNT_LABELS:
        # the grand total is printed below any sub-total: scan bottom-up for "total"
        order = reversed(texts) if key == "total" else texts
        for t in order:
            if key == "total" and taxable_rx.search(t):
                continue
            if rx.search(t) and not re.search(r"in\s*words|rupees|only", t, re.I):
                vals = amounts_in(t)
                if vals:
                    fields[key] = money.fmt(money.to_paise(vals[-1]))
                    src[key] = "ocr"
                    if key == "cgst" and rate_found is None:
                        m = RATE_PCT.search(t)
                        rate_found = Decimal(m.group(1)) if m else None
                    if key == "igst" and rate_found is None:
                        m = RATE_PCT.search(t)
                        rate_found = Decimal(m.group(1)) / 2 if m else None
                    break

    # ---- amounts in words (independent check, never a source for the amounts themselves)
    for kind, v in words_amounts(texts):
        key = "tax_in_words_value" if kind == "tax" else "total_in_words_value"
        if key not in fields:
            fields[key] = money.fmt(money.to_paise(v))

    # ---- HSN and a single summary line (no table extraction in the generic parser)
    hsn = None
    if re.search(r"\bhsn|sac\b", full, re.I):
        hsn = next((m.group(0) for m in re.finditer(r"\b\d{8}\b|\b\d{6}\b|\b\d{4}\b", full)
                    if not re.fullmatch(r"(19|20)\d\d", m.group(0))), None)
    if fields.get("taxable_total"):
        item = {"desc": None, "hsn": hsn, "qty": None, "unit": None, "rate": None,
                "taxable": fields["taxable_total"],
                "gst_rate": str((rate_found * 2).normalize()) if rate_found is not None else None}
        fields["items"] = [item]
        flags.append(flag("ITEMS_SUMMARISED", "info", "line items not read; one summary line from the taxable total"))
    elif hsn:
        fields["items"] = [{"desc": None, "hsn": hsn, "qty": None, "unit": None, "rate": None, "taxable": None,
                            "gst_rate": None}]

    marker = page_marker(full)
    confs = [w.conf for w in words]
    mean_conf = sum(confs) / len(confs) if confs else 0.0
    if words and mean_conf < 0.80:
        flags.append(flag("HANDWRITTEN", "info", f"possibly handwritten or poor scan "
                                                 f"(mean OCR confidence {mean_conf:.2f})"))
    if not words:
        flags.append(flag("NO_TEXT", "warn", "no text read from this page"))
    return {"parser": "generic", "fields": fields, "field_sources": src, "flags": flags, "page_marker": marker,
            "has_totals": bool(fields.get("total") or fields.get("total_in_words_value")),
            "ocr_mean_conf": round(mean_conf, 3), "words": len(words), "gstin_candidates": cands}
