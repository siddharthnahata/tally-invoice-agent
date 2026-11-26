"""Template parser for Tally-printed GST e-invoices (ported from the prototype, which was
tuned on Kestrel Chemicals bills in the 58-page sample).

Changes from the prototype:
- money is Decimal/paise end to end (the prototype used floats);
- the prototype *computed* CGST/SGST and the total from the taxable value and stored them.
  Rule 3 forbids that. Here the arithmetic only SELECTS among numbers OCR actually read:
  each amount is tagged with where it came from (ocr / words / derived / inferred), and an
  'inferred' amount (not found printed) raises AMOUNT_INFERRED so the bill goes to review;
- template constants (GST rate, quantity/rate ranges, HSN, description) live in a Template,
  routed by seller GSTIN (parsers/registry.py), instead of being hard-coded;
- the invoice-number pattern accepts any FY suffix (not only '/26-27').

Positions are in a normalised page space of 1100 x 1800 (as in the prototype).
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from .. import money
from ..ocr import Word, line_text, lines
from ..words import words_to_amount
from .common import flag, gstin_candidates, num, page_marker, parse_date, tail_dates


@dataclass(frozen=True)
class Template:
    name: str
    seller_gstin: str
    seller_name: str
    gst_rate: str                         # total GST %, e.g. "5" (CGST 2.5 + SGST 2.5)
    hsn: str | None = None
    description: str | None = None
    unit: str = "MT"
    qty_range: tuple[int, int] = (10, 45)
    rate_range: tuple[int, int] = (700, 1100)
    taxable_range: tuple[int, int] = (5000, 200000)
    invoice_no: str = r"\d{3,5}/\d{2}-\d{2}"
    name_markers: tuple[str, ...] = ()     # seller name as OCR reads it (squashed, upper case)
    layout_markers: tuple[str, ...] = ()   # weak route: all must appear; seller is then only a guess
    einvoice: bool = True                  # seller issues IRP e-invoices (signed QR expected)


def _norm(words: list[Word]) -> list[tuple[float, float, str, float]]:
    W = max((w.x1 for w in words), default=1.0) or 1.0
    H = max((w.y1 for w in words), default=1.0) or 1.0
    return sorted(((w.x0 / W * 1100, w.y0 / H * 1800, w.text, w.conf) for w in words), key=lambda t: (t[1], t[0]))


def parse(words: list[Word], tpl: Template) -> dict:
    L = _norm(words)
    txt = [t for _, _, t, _ in L]
    full = "\n".join(txt)
    rowtxt = [line_text(r) for r in lines(words)]
    f: dict = {"seller": {"name": tpl.seller_name, "gstin": tpl.seller_gstin, "state_code": tpl.seller_gstin[:2]},
               "buyer": {}, "consignee": {}}
    src: dict = {"seller.name": "template", "seller.gstin": "template"}
    flags: list[dict] = []

    # ---- invoice no / dates
    conf: dict[str, float] = {}
    inv = [(m.group(0), c) for _, _, t, c in L for m in [re.search(tpl.invoice_no, t)] if m]
    if inv:
        f["invoice_no"], conf["invoice_no"] = inv[0]
        src["invoice_no"] = "ocr"
        if len({v for v, _ in inv}) > 1:
            flags.append(flag("INVOICE_NO_AMBIGUOUS", "warn", "several invoice numbers read: "
                              + ", ".join(sorted({v for v, _ in inv}))))
    ds = [(y, x, parse_date(t), c) for x, y, t, c in L if parse_date(t)]
    ack = [d for y, x, d, _ in ds if x < 400 and y < 400]
    invd = [(d, c) for y, x, d, c in ds if x > 800 and y < 450]
    # independent reads of the invoice date: (a) the text after the invoice number
    # ("2388/26-27 dt. 28-Oct-26"), (b) the 'Dated' column on the right (often glued to the
    # e-way bill no). Agreement of two reads is what lets a date count as confirmed.
    after_no = [d for _, _, t, _ in L for m in [re.search(tpl.invoice_no, t)] if m
                for d in tail_dates(t[m.end():])[:1]]
    right = [d for x, y, t, _ in L if x > 650 and y < 480 for d in tail_dates(t)[-1:]]
    reads = [d for d, _ in invd] + after_no + right
    if ack:
        f["ack_date"] = ack[0]
    if reads:
        counts = Counter(reads)
        top, n = counts.most_common(1)[0]
        f["invoice_date"] = top
        src["invoice_date"] = "ocr"
        conf["invoice_date"] = 0.99 if n >= 2 else (invd[0][1] if invd and invd[0][0] == top else 0.6)
        f["invoice_date_reads"] = sorted(set(reads))
        if len(counts) > 1:
            flags.append(flag("INVOICE_DATE_AMBIGUOUS", "warn", "invoice date read differently: "
                              + ", ".join(sorted(counts)) + f" (using {top}); check the scan"))
    elif len(ds) > 1:
        f["invoice_date"], conf["invoice_date"] = ds[1][2], 0.5
        src["invoice_date"] = "ocr_position_guess"

    # ---- ack no (15 digits), e-way bill (12 digits), IRN (64 hex)
    digs = [re.sub(r"\D", "", t) for t in txt]
    f["ack_no"] = next((d for d in digs if len(d) == 15), None)
    ew = [(x, y, t) for x, y, t, _ in L if 700 < x < 850 and y < 450 and len(re.sub(r"\D", "", t)) >= 11]
    f["eway_bill_no"] = re.sub(r"\D", "", ew[0][2]) if ew and len(re.sub(r"\D", "", ew[0][2])) == 12 else None
    irn_parts = [t for x, y, t, _ in L if y < 330 and 200 < x < 300 and re.fullmatch(r"[0-9a-zA-Z.\-]{15,}", t.replace(" ", ""))]
    irn = re.sub(r"[^0-9a-f]", "", "".join(irn_parts).lower())
    f["irn"] = irn if len(irn) == 64 else None
    if f["irn"]:
        src["irn"] = "ocr"

    # ---- buyer GSTIN: majority of the non-seller GSTINs (consignee + buyer usually repeat it)
    cands = [c for c in gstin_candidates(words) if c["gstin"][2:7] != tpl.seller_gstin[2:7]]
    if cands:
        counts = Counter(c["gstin"] for c in cands)
        best = max(counts, key=lambda g: (any(c["valid"] for c in cands if c["gstin"] == g), counts[g]))
        f["buyer"]["gstin"] = best
        f["buyer"]["state_code"] = best[:2]
        src["buyer.gstin"] = "ocr"
        valid_reads = {c["gstin"] for c in cands if c["valid"]}
        if len(valid_reads) > 1 or (len(counts) > 1 and not valid_reads):
            flags.append(flag("BUYER_GSTIN_OCR_DISAGREE", "warn",
                              "consignee/buyer GSTIN reads disagree: " + ", ".join(sorted(counts))))
        elif len(counts) > 1:  # one valid read; the others fail their check digit = OCR noise
            flags.append(flag("BUYER_GSTIN_OCR_NOISE", "info", f"{best} validates; other reads fail their check "
                              "digit: " + ", ".join(sorted(set(counts) - {best}))))
        if not any(c["valid"] for c in cands if c["gstin"] == best):
            flags.append(flag("BUYER_GSTIN_UNREADABLE", "warn", f"buyer GSTIN read as {best} fails validation"))

    # ---- vehicle
    v = re.search(r"\b([A-Z]{2}\s?\d{2}\s?[A-Z]{1,2}\s?\d{4})\b", full.upper().replace("RJ2I", "RJ21"))
    f["vehicle_no"] = v.group(1).replace(" ", "") if v else None

    # ---- amounts in words (independent evidence)
    # Two amounts are printed in words: "Amount Chargeable" (the total) and "Tax Amount". Which
    # row is which cannot be told from labels (OCR merges the table header "Taxable" into the
    # total row, or drops the "T" of "Tax Amount"), so they are told apart by value: the
    # invoice total is always larger than the tax on it.
    paise_rx = re.compile(r"pa[il1]s[ea]", re.I)
    in_words = [v for t in rowtxt if re.search(r"thousand|hundred|lakh", t, re.I)
                for v in [words_to_amount(t)] if v]
    in_words = sorted(set(in_words), reverse=True)
    total_words = tax_words = None
    if len(in_words) >= 2:
        total_words, tax_words = in_words[0], in_words[1]
    elif in_words:
        only = next(t for t in rowtxt if re.search(r"thousand|hundred|lakh", t, re.I) and words_to_amount(t))
        if paise_rx.search(only) or re.search(r"ax\s*amo", only, re.I):
            tax_words = in_words[0]
        else:
            total_words = in_words[0]
    if total_words is not None:
        f["total_in_words_value"] = money.fmt(money.to_paise(total_words))
    if tax_words is not None:
        f["tax_in_words_value"] = money.fmt(money.to_paise(tax_words))

    # ---- numbers on the page (paise)
    printed = [money.to_paise(n) for n in (num(t) for t in txt) if n is not None]
    printed_set = set(printed)
    qty = []
    for t in rowtxt:  # row text: OCR may return "21.840" and "MT" as separate boxes
        for m in re.finditer(r"(?<![\d,.])(\d{1,2})[.,](\d{3})\s*[MN][T7I]\b", t.replace(tpl.hsn or "\0", "")):
            if tpl.qty_range[0] <= int(m.group(1)) <= tpl.qty_range[1]:
                qty.append(Decimal(f"{m.group(1)}.{m.group(2)}"))
    lo_r, hi_r = tpl.rate_range[0] * 100, tpl.rate_range[1] * 100
    # the rate is printed with its unit ('815.00MT', OCR: '815.00M1'); those come first
    unit_rates = [int(m.group(1)) * 100 + int(m.group(2)) for t in rowtxt
                  for m in re.finditer(r"(?<![\d,.])(\d{3,4})[.,](\d{2})\s*/?\s*[MN][T7I1]\b", t)]
    rates = [p for p in unit_rates if lo_r <= p <= hi_r]
    rates += [p for p in printed if lo_r <= p <= hi_r and p not in rates]
    big = [p for p in printed if tpl.taxable_range[0] * 100 < p < tpl.taxable_range[1] * 100]
    half_rate = Decimal(tpl.gst_rate) / 2
    tw_p = money.to_paise(total_words) if total_words is not None else None
    xw_p = money.to_paise(tax_words) if tax_words is not None else None

    # ---- choose the taxable value: arithmetic SELECTS among printed numbers, never replaces them
    best = None
    for T in sorted(set(big), key=big.count, reverse=True):
        c = money.pct(T, half_rate)
        tot = money.round_to_rupee(T + 2 * c)
        qr_hit = any(abs(money.mul(q, Decimal(r) / 100) - T) <= 60 for q in qty for r in rates)
        score = (big.count(T) + (3 if xw_p is not None and abs(2 * c - xw_p) <= 2 else 0)
                 + (3 if tw_p is not None and abs(tw_p - tot) <= 100 else 0) + (2 if qr_hit else 0)
                 + (2 if c in printed_set else 0) + (2 if tot in printed_set else 0))
        if best is None or score > best[0]:
            best = (score, T, c, tot)
    if not best:
        flags.append(flag("AMOUNTS_NOT_FOUND", "warn", "taxable value / taxes / total not found"))
    else:
        _, T, c, tot = best
        f["taxable_total"] = money.fmt(T)
        src["taxable_total"] = "ocr"
        # CGST/SGST: printed value if OCR read it, else tax-in-words, else inferred (flagged)
        if c in printed_set:
            src["cgst"] = src["sgst"] = "ocr"
        elif xw_p is not None and abs(2 * c - xw_p) <= 2:
            src["cgst"] = src["sgst"] = "words"
        else:
            src["cgst"] = src["sgst"] = "inferred"
        f["cgst"] = f["sgst"] = money.fmt(c)
        f["igst"] = "0.00"
        f["cess"] = "0.00"
        # total: the PRINTED figure wins over our rounding (rule 3). Printed number that the
        # words confirm > printed number equal to our rounding > words alone > inferred.
        if tw_p is not None and tw_p in printed_set:
            tot, src["total"] = tw_p, "ocr"
        elif tot in printed_set:
            src["total"] = "ocr"
        elif tw_p is not None:
            tot, src["total"] = tw_p, "words"
        else:
            src["total"] = "inferred"
        f["total"] = money.fmt(tot)
        ro = tot - T - 2 * c
        f["round_off"] = money.fmt(ro)
        src["round_off"] = "ocr" if (ro != 0 and abs(ro) in printed_set) else "derived"
        inferred = [k for k in ("cgst", "total") if src[k] == "inferred"]
        if inferred:
            flags.append(flag("AMOUNT_INFERRED", "warn",
                              f"{', '.join(inferred)} not found printed; inferred from taxable × {tpl.gst_rate}% "
                              "— confirm against the scan"))
        pairs = [(q, r) for q in qty for r in rates if abs(money.mul(q, Decimal(r) / 100) - T) <= 60]
        rate_src = "ocr"
        if pairs:
            q, r = pairs[0]
        else:
            q = qty[0] if qty else None
            r = next((x for x in unit_rates if lo_r <= x <= hi_r), None)  # only a reading WITH its unit
            if r is None and q:
                # rate not printed/readable: taxable ÷ qty, tagged "derived". It proves nothing:
                # validate.corroborated() never counts a derived rate as a second reading.
                d = (Decimal(T) / 100 / q).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
                if lo_r <= int(d * 100) <= hi_r:
                    r, rate_src = int(d * 100), "derived"
            flags.append(flag("QTY_RATE_UNCONFIRMED", "warn", "qty × rate does not give the taxable value"
                              + (" (rate derived as taxable ÷ qty, not read)" if rate_src == "derived" else "")))
        f["items"] = [{"desc": tpl.description if tpl.description and re.search(r"lime\s*stone", full, re.I) else None,
                       "hsn": tpl.hsn if tpl.hsn and tpl.hsn in full else None,
                       "qty": f"{q:.3f}" if q is not None else None, "unit": tpl.unit,
                       "rate": money.fmt(r) if r is not None else None,
                       "taxable": money.fmt(T), "gst_rate": tpl.gst_rate,
                       "sources": {"qty": "ocr" if q is not None else None,
                                   "rate": rate_src if r is not None else None, "taxable": "ocr"}}]
        if total_words is not None and tw_p != tot:
            flags.append(flag("WORDS_MISMATCH", "warn", f"total in words ({total_words}) ≠ {money.fmt(tot)}"))
        if not (xw_p is not None and abs(2 * c - xw_p) <= 2):
            flags.append(flag("TAX_WORDS_UNCONFIRMED", "info", f"tax in words ({tax_words}) ≠ {money.fmt(2 * c)}"))

    if not f.get("invoice_no"):
        flags.append(flag("INVOICE_NO_NOT_READ", "warn", "invoice number not read"))
    if not f.get("invoice_date"):
        flags.append(flag("INVOICE_DATE_NOT_READ", "warn", "invoice date not read"))
    confs = [w.conf for w in words]
    return {"parser": f"tally_einvoice:{tpl.name}", "fields": f, "field_sources": src, "flags": flags,
            "field_conf": {k: round(v, 3) for k, v in conf.items()},
            "page_marker": page_marker(full), "has_totals": "total" in f,
            "ocr_mean_conf": round(sum(confs) / len(confs), 3) if confs else 0.0, "words": len(words)}
