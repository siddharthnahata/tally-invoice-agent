"""Validation + Firm Check + triage (build step 3).

For every bill it produces:
  flags       validation flags (tagged "src": "validate"; replaced on every run, extraction
              flags are kept);
  firm_check  rows {check, result ok|fail|warn|na, detail} shown in the dashboard panel.
              Every "fail" has a matching severity-"block" flag, so a ✗ disables Yes until
              the user overrides it with a note;
  triage      "blocked" | "needs_review" | "auto_ok".

auto_ok is deliberately hard to earn ("zero false auto_ok" matters more than OCR accuracy):
no warning or block of any kind, and EVERY key field confirmed by a second, independent
reading, e.g. the total by the amount in words, the taxable value by qty × rate, the date by
the e-invoice ack date, GSTINs by their check digit. auto_ok never approves anything; it
only says "nothing found to question". The user still says Yes per bill.

Rule 3: the printed figures are recorded as printed. Validation never rewrites an amount;
if components and total disagree by more than ₹1.00 the bill is blocked (BILL_ARITH_ERROR).
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any

from . import gstin as G
from . import money

PRINTED = {"qr", "ocr", "words", "template", "user"}
_ACCEPTED = re.compile(r"^(ai_suggestion|agent_vision|system_suggestion)_\d+_accepted$")


def sources(b: dict) -> dict:
    """field_sources with accepted suggestions shown as "user": the user looked at the scan
    and clicked Accept, which is the same confirmation as typing the value."""
    return {k: ("user" if isinstance(v, str) and _ACCEPTED.match(v) else v)
            for k, v in (b.get("field_sources") or {}).items()}
CORE_AMOUNTS = ("taxable_total", "cgst", "sgst", "igst", "cess", "total")


def _flag(code: str, severity: str, msg: str) -> dict:
    return {"code": code, "severity": severity, "msg": msg, "src": "validate"}


def _p(v) -> int | None:
    return money.to_paise(v) if v not in (None, "") else None


def _d(s: str | None) -> date | None:
    if not s:
        return None
    s = s.replace("-", "")
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except (ValueError, IndexError):
        return None


def _norm_name(s: str | None) -> str:
    s = (s or "").lower()
    s = re.sub(r"\b(m/s|messrs)\b", " ", s)
    s = re.sub(r"\b(private|pvt)\b", "pvt", s)
    s = re.sub(r"\b(limited|ltd)\b", "ltd", s)
    return re.sub(r"[^a-z0-9]", "", s)


# form labels OCR may return in place of the name ("Consignee (Ship to)", "Dispatch Doc No")
_NAME_LABELS = re.compile(r"(?i)\b(c[o0]n\w*gn\w*|ship\s*to|bill\s*to|buyer|dis?pa?t?c?h\s*d[o0][ce]\w*(\s*n[o0])?|"
                          r"m/s|messrs|name|details?)\b|\(.*?\)|[:.]")


def clean_name(s: str | None) -> str | None:
    t = re.sub(r"\s+", " ", _NAME_LABELS.sub(" ", s or "")).strip()
    return t if sum(c.isalpha() for c in t) >= 4 else None


def name_score(bill_name: str | None, firm_names: list[str]) -> float | None:
    """Best fuzzy match of the buyer name against the firm's names (0..1).
    The buyer line often carries the address after the name, so the bill name is also
    compared on a prefix the length of the firm name."""
    b = _norm_name(clean_name(bill_name))
    if not b:
        return None
    best = 0.0
    for n in firm_names:
        f = _norm_name(n)
        if not f:
            continue
        best = max(best, SequenceMatcher(None, b, f).ratio(), SequenceMatcher(None, b[:len(f)], f).ratio())
    return round(best, 3)


def firm_values(profile: dict) -> dict:
    return {k: v.get("value") for k, v in profile["fields"].items()}


# ------------------------------------------------------------------------- checks

def line_value(i: dict) -> int:
    """qty × rate less the discount % column (Tally's DISCOUNT), in paise."""
    gross = money.mul(Decimal(i["qty"]), Decimal(i["rate"]))
    d = i.get("discount")
    return gross - money.pct(gross, Decimal(str(d))) if d not in (None, "", "0", "0.00") else gross


def arithmetic(b: dict) -> list[dict]:
    out = []
    tax, cg, sg, ig, ce, tot = (_p(b.get(k)) for k in CORE_AMOUNTS)
    if tax is None or tot is None:
        return out
    comps = tax + (cg or 0) + (sg or 0) + (ig or 0) + (ce or 0)
    diff = tot - comps
    ro_printed = _p(b.get("round_off"))
    src = sources(b)
    reasons = []
    if abs(diff) > 100:
        out.append(_flag("BILL_ARITH_ERROR", "block",
                         f"taxable + taxes = {money.fmt(comps)} but the bill total is {money.fmt(tot)}: "
                         f"difference {money.fmt(diff)} is more than ₹1.00, so it cannot go to round-off. "
                         "Check the scan (a misread amount?) or ask the supplier."))
        return out
    if abs(diff) > 50:
        reasons.append(f"total {money.fmt(tot)} is not taxable + taxes ({money.fmt(comps)}) rounded to the rupee; "
                       f"round-off would be {money.fmt(diff)}")
    if src.get("round_off") in PRINTED and ro_printed is not None and ro_printed != diff:
        out.append(_flag("ROUND_OFF_MISMATCH", "warn", f"printed round-off {money.fmt(ro_printed)} ≠ "
                                                       f"total − components {money.fmt(diff)}"))
    # tax vs printed rate, per item when every item carries rate and taxable
    items = b.get("items") or []
    # the GST base is the lines plus charges taxed with them (freight, cartage); a charge without
    # its own rate takes the goods' rate when all lines share one
    rates = {str(i.get("gst_rate")) for i in items}
    one_rate = next(iter(rates)) if len(rates) == 1 else None
    base = [(i.get("taxable"), i.get("gst_rate")) for i in items] + \
        [(c.get("amount"), c.get("gst_rate") or one_rate) for c in b.get("charges") or []]
    if items and all(t and r for t, r in base):
        exp_half = sum(money.pct(money.to_paise(t), Decimal(str(r)) / 2) for t, r in base)
        exp_full = sum(money.pct(money.to_paise(t), Decimal(str(r))) for t, r in base)
        if ig:
            if abs(ig - exp_full) > 10:
                reasons.append(f"IGST {money.fmt(ig)} ≠ rate × taxable ({money.fmt(exp_full)})")
        elif cg is not None or sg is not None:
            for name, v in (("CGST", cg), ("SGST", sg)):
                if v is not None and abs(v - exp_half) > 10:
                    reasons.append(f"{name} {money.fmt(v)} ≠ rate × taxable ({money.fmt(exp_half)})")
    if reasons:
        out.append(_flag("BILL_ARITH_ERROR", "warn",
                         "the bill's own maths does not add up: " + "; ".join(reasons)
                         + ". The printed figures are kept (rule 3); the difference "
                         f"({money.fmt(diff)}) goes to round-off."))
    if cg is not None and sg is not None and cg != sg:
        out.append(_flag("CGST_SGST_DIFFER", "warn", f"CGST {money.fmt(cg)} ≠ SGST {money.fmt(sg)}"))
    for i in items:
        if i.get("qty") and i.get("rate") and i.get("taxable"):
            qr = line_value(i)
            if abs(qr - money.to_paise(i["taxable"])) > 100:
                disc = f" less {i['discount']}%" if i.get("discount") not in (None, "", "0", "0.00") else ""
                out.append(_flag("QTY_RATE_MISMATCH", "warn", f"{i['qty']} × {i['rate']}{disc} = {money.fmt(qr)}, "
                                                              f"line taxable {i['taxable']}"))
    lines = [_p(i.get("taxable")) for i in items]
    if items and all(x is not None for x in lines):
        s_lines = sum(lines) + sum(_p(c.get("amount")) or 0 for c in b.get("charges") or [])
        if abs(s_lines - tax) > 100:
            out.append(_flag("ITEMS_SUM_MISMATCH", "warn", f"line items{' + charges' if b.get('charges') else ''} "
                             f"add up to {money.fmt(s_lines)}, taxable value is {money.fmt(tax)}"))
    tax_sum = sum(_p(b.get(k)) or 0 for k in ("cgst", "sgst", "igst", "cess"))
    if b.get("total_in_words_value") and _p(b["total_in_words_value"]) != tot             and _p(b["total_in_words_value"]) != tax_sum:   # the tax-in-words line read as the total's: no check
        out.append(_flag("WORDS_MISMATCH", "warn", f"total in words {b['total_in_words_value']} ≠ total "
                                                   f"{money.fmt(tot)}"))
    return out


def required(b: dict) -> list[dict]:
    out = []
    for key, label in (("invoice_no", "invoice number"), ("invoice_date", "invoice date"),
                       ("taxable_total", "taxable value"), ("total", "invoice total")):
        if b.get(key) in (None, ""):
            out.append(_flag(f"MISSING_{key.upper()}", "block", f"{label} not read; enter it from the scan"))
    if not (b.get("seller") or {}).get("gstin"):
        out.append(_flag("MISSING_SELLER_GSTIN", "block", "seller GSTIN not read; enter it from the scan"))
    elif not G.is_valid(b["seller"]["gstin"]):
        rep = G.repair(b["seller"]["gstin"])
        if rep and rep.changed:
            b.setdefault("_repair_suggestions", []).append(
                ("seller.gstin", rep.gstin, f"{b['seller']['gstin']} fails its check digit; the only OCR-type "
                 f"correction that validates is {rep.gstin} ({', '.join(f'{o}→{n} at {p}' for p, o, n in rep.changes)}"
                 "). Accept only if the scan shows it."))
        out.append(_flag("SELLER_GSTIN_INVALID", "block",
                         f"seller GSTIN {b['seller']['gstin']} fails validation ({G.check(b['seller']['gstin']).code});"
                         " it is not corrected automatically"))
    if all(_p(b.get(k)) in (None, 0) for k in ("cgst", "sgst", "igst")) and b.get("taxable_total") and b.get("total") \
            and _p(b["total"]) != _p(b["taxable_total"]):
        out.append(_flag("TAX_NOT_READ", "block", "no CGST/SGST/IGST read although the total exceeds the taxable "
                                                  "value"))
    inferred = sorted(k for k, v in sources(b).items() if v == "inferred")
    if inferred:
        out.append(_flag("AMOUNT_UNCONFIRMED", "block", ", ".join(inferred) + " not found printed on the bill "
                         "(inferred); confirm each from the scan (Change) or override with a note"))
    return out


def holder_types(b: dict) -> list[dict]:
    """PAN 4th character not on the published list: the GSTIN still passes its check digit
    (that only proves the 15 characters are consistent), so this is most likely an OCR misread."""
    out = []
    for role in ("seller", "buyer"):
        g = (b.get(role) or {}).get("gstin")
        if g and G.is_valid(g):
            letter, meaning = G.pan_holder_type(g)
            if meaning is None:
                out.append(_flag(f"{role.upper()}_PAN_HOLDER_TYPE", "warn",
                                 f"{role} GSTIN {g}: PAN 4th character '{letter}' is not a known holder type "
                                 f"({', '.join(G.PAN_HOLDER_TYPES)}); likely OCR misread, check the scan"))
    return out


def _dmy(s: str | None) -> date | None:
    """Portal dates are dd/mm/yyyy or dd-mm-yyyy; ISO also accepted."""
    if not s:
        return None
    s = str(s).strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return date.fromisoformat(s)
        d, m, y = re.split(r"[/-]", s)
        return date(int(y), int(m), int(d))
    except ValueError:
        return None


def registration_status(b: dict) -> tuple[list[dict], dict | None]:
    """Map a GST-portal lookup of the seller (gstp, see docs/HANDOFF_GST_PORTAL.md) to flags.

    b["seller_status"] = {"status_class": "active"|"cancelled"|"suspended"|..., "cancelled_on": date,
                          "checked_at": ...}. active = ok; cancelled = block only if cancelled on or
    before the bill date (after it, the bill itself is still valid); suspended/other = warn."""
    st = b.get("seller_status")
    if not st:
        return [], None
    cls = (st.get("status_class") or "").lower()
    when = _dmy(st.get("cancelled_on"))
    bill_dt = _d(b.get("invoice_date"))
    if cls == "active":
        return [], {"check": "Seller registration", "result": "ok", "detail": "active on the GST portal"}
    if cls == "cancelled":
        if when and bill_dt and when <= bill_dt:
            f = _flag("SELLER_GSTIN_CANCELLED", "block", f"seller GSTIN cancelled on {when}, on or before the "
                      f"bill date {bill_dt}: no input tax credit on this bill")
            return [f], {"check": "Seller registration", "result": "fail", "detail": f["msg"], "code": f["code"]}
        if when and bill_dt:
            return ([_flag("SELLER_GSTIN_CANCELLED_LATER", "info", f"seller GSTIN cancelled on {when}, after the "
                           f"bill date {bill_dt}")],
                    {"check": "Seller registration", "result": "ok", "detail": f"cancelled later ({when})"})
        f = _flag("SELLER_GSTIN_STATUS", "warn", "seller GSTIN is cancelled but the cancellation date or bill "
                  "date is unknown: check on the portal")
        return [f], {"check": "Seller registration", "result": "warn", "detail": f["msg"], "code": f["code"]}
    f = _flag("SELLER_GSTIN_STATUS", "warn", f"seller GSTIN status on the portal: {cls or 'unknown'}")
    return [f], {"check": "Seller registration", "result": "warn", "detail": f["msg"], "code": f["code"]}


def firm_check(b: dict, firm: dict, today: date) -> tuple[list[dict], list[dict], list[dict]]:
    """Returns (rows, flags, suggestions)."""
    rows, flags, sugg = [], [], []
    fg = firm.get("gstin")
    firm_sc = firm.get("state_code") or (fg[:2] if fg else None)

    def row(check, result, detail, code=None, severity=None):
        rows.append({"check": check, "result": result, "detail": detail, **({"code": code} if code else {})})
        if code:
            flags.append(_flag(code, severity or ("block" if result == "fail" else "warn"), f"{check}: {detail}"))

    # 1 buyer GSTIN
    bg = (b.get("buyer") or {}).get("gstin")
    sg = (b.get("seller") or {}).get("gstin")
    if bg and sg and G.normalize(bg) == G.normalize(sg):
        row("Buyer GSTIN", "fail", f"buyer GSTIN {bg} is the seller's GSTIN; a bill's buyer cannot be its seller",
            "BUYER_GSTIN_IS_SELLER")
    elif not bg:
        row("Buyer GSTIN", "fail", "not read from the bill; check the scan that the bill is addressed to "
            f"{fg}", "BUYER_GSTIN_UNREADABLE")
    elif not G.is_valid(bg):
        sk = G.suggest_known(bg, fg)
        rep = G.repair(bg)
        if not sk and rep and rep.changed:
            sugg.append(("buyer.gstin", rep.gstin, f"{bg} fails its check digit; the only OCR-type correction that "
                         f"validates is {rep.gstin}. Accept only if the scan shows it."))
        detail = f"printed/read as {bg}: fails the GSTIN check digit ({G.check(bg).code})"
        if sk:
            detail += f"; one character away from your GSTIN {sk} (suggested, not applied)"
            sugg.append(("buyer.gstin", sk, f"Buyer GSTIN reads {bg}, which fails its check digit. It differs from "
                                            f"the locked firm GSTIN {sk} in one character (likely a handwriting/OCR "
                                            "slip). Accept only if the bill is clearly addressed to this firm."))
        row("Buyer GSTIN", "fail", detail, "BUYER_GSTIN_INVALID")
    else:
        rel = G.relation(bg, fg)
        if rel == "same":
            row("Buyer GSTIN", "ok", f"{bg} = firm GSTIN")
        elif any(f["code"] == "GSTIN_OCR_REPAIRED" and f["msg"].startswith("buyer") for f in b.get("flags", [])):
            # an OCR-repaired read that is not this firm proves nothing about the bill
            row("Buyer GSTIN", "fail", f"OCR read a GSTIN that only validates after repair ({bg}) and is not this "
                f"firm's ({fg}); read it from the scan", "BUYER_GSTIN_DOUBTFUL")
        elif rel == "other_registration":
            row("Buyer GSTIN", "fail", f"{bg} is your PAN but another registration ({G.state_name(bg)}); the credit "
                "belongs to that GSTIN, not this session's", "BUYER_OTHER_REGISTRATION")
        else:
            row("Buyer GSTIN", "fail", f"{bg} is not this firm (different PAN)", "BUYER_NOT_FIRM")
    # 2 buyer name
    names = [n for n in (firm.get("legal_name"), firm.get("trade_name"), firm.get("company_name")) if n]
    sc = name_score((b.get("buyer") or {}).get("name"), names)
    if sc is None:
        row("Buyer name", "na", "not read")
    elif sc >= 0.85:
        row("Buyer name", "ok", f"matches {names[0]} ({sc:.0%})")
    else:
        row("Buyer name", "warn", f"'{clean_name(b['buyer']['name'])}' vs {names[0]} ({sc:.0%} < 85%)",
            "BUYER_NAME_MISMATCH")
    # 3 buyer state
    if bg and G.state_code(bg):
        if bg[:2] == firm_sc:
            row("Buyer state", "ok", f"{G.state_name(bg)}")
        else:
            row("Buyer state", "fail", f"buyer GSTIN state {G.state_name(bg)} ≠ firm state "
                f"{G.state_name(firm_sc)}", "BUYER_STATE_MISMATCH")
    # 4 supply type: decided from seller state vs firm state, then the taxes must agree
    sg_ = (b.get("seller") or {}).get("gstin")
    cg, s_, ig = (_p(b.get(k)) or 0 for k in ("cgst", "sgst", "igst"))
    if sg_ and G.state_code(sg_) and firm_sc:
        local = sg_[:2] == firm_sc
        kind = "intra-state (CGST+SGST)" if local else "inter-state (IGST)"
        if local and ig:
            row("Supply type", "fail", f"seller and firm both in {G.state_name(firm_sc)}: expected CGST+SGST, "
                f"bill charges IGST {money.fmt(ig)}", "SUPPLY_TYPE_MISMATCH")
        elif not local and (cg or s_):
            row("Supply type", "fail", f"seller in {G.state_name(sg_)}, firm in {G.state_name(firm_sc)}: expected "
                "IGST, bill charges CGST/SGST", "SUPPLY_TYPE_MISMATCH")
        else:
            row("Supply type", "ok", kind)
    else:
        row("Supply type", "na", "seller state unknown")
    # 5 own sales bill
    if sg_ and fg and G.normalize(sg_) == G.normalize(fg):
        row("Own sales bill", "fail", "seller GSTIN is this firm: this is your own sales invoice, not a purchase",
            "OWN_SALES_BILL")
    elif sg_ and G.relation(sg_, fg) == "other_registration":
        row("Own sales bill", "warn", f"seller is your own registration in {G.state_name(sg_)} (branch transfer?)",
            "SELLER_IS_OWN_BRANCH")
    else:
        row("Own sales bill", "ok", "seller is a different party")
    # 6 FY / 7 period / books
    dt = _d(b.get("invoice_date"))
    fy0 = _d(firm.get("fy_start"))
    if dt and fy0:
        fy1 = date(fy0.year + 1, fy0.month, fy0.day) - timedelta(days=1)
        if dt > today:
            row("Financial year", "fail", f"invoice date {dt} is in the future", "FUTURE_DATE")
        elif not (fy0 <= dt <= fy1):
            row("Financial year", "fail", f"{dt} is outside FY {fy0}..{fy1}", "OUTSIDE_FY")
        else:
            row("Financial year", "ok", f"FY {fy0.year}-{str(fy0.year + 1)[2:]}")
        bf = _d(firm.get("books_from"))
        if bf and dt < bf:
            row("Books", "fail", f"{dt} is before books begin ({bf})", "BEFORE_BOOKS")
        p0, p1 = _d(firm.get("current_period_from")), _d(firm.get("current_period_to"))
        if p0 and p1:
            if p0 <= dt <= p1:
                row("Current period", "ok", f"{p0}..{p1}")
            else:
                row("Current period", "warn", f"{dt} is outside Tally's current period {p0}..{p1} at lock time; "
                    "set the period with Alt+F2 before posting", "PERIOD_NOT_COVERED")
    else:
        row("Financial year", "na", "invoice date not read")
    # 8 consignee
    cgst_in = (b.get("consignee") or {}).get("gstin")
    if not cgst_in:
        row("Consignee", "na", "no consignee GSTIN on the bill")
    elif G.normalize(cgst_in) == G.normalize(fg or ""):
        row("Consignee", "ok", "goods delivered to this firm")
    else:
        row("Consignee", "warn", f"consignee GSTIN {cgst_in} is not this firm (goods delivered elsewhere?)",
            "CONSIGNEE_OTHER")
    # 9 place of supply
    pos = b.get("place_of_supply")
    if pos and firm.get("state") and str(pos).strip().lower() != str(firm["state"]).lower():
        row("Place of supply", "warn", f"{pos} ≠ firm state {firm['state']}", "PLACE_OF_SUPPLY_OTHER")
    return rows, flags, sugg


# ------------------------------------------------------------------------- triage

def corroborated(b: dict) -> list[str]:
    """Key fields WITHOUT a second independent confirmation (empty list = all confirmed)."""
    src, conf = sources(b), b.get("field_conf") or {}
    missing = []
    tot = _p(b.get("total"))
    # total: signed QR, or the amount in words agrees with the printed figure
    if not (src.get("total") == "qr" or (tot is not None and _p(b.get("total_in_words_value")) == tot)):
        missing.append("total")
    # taxable: a printed qty × rate gives it to the paisa (within 1 rupee for rounding)
    items = b.get("items") or []
    tx = _p(b.get("taxable_total"))
    # an AI-filled line never confirms an AI-filled taxable (one reading, not two)
    printed_item = all(i.get("qty") and i.get("rate")
                       and (i.get("sources") or {}).get("rate") not in ("derived", "ai")
                       and (i.get("sources") or {}).get("qty") not in ("derived", "ai") for i in items)
    qr_ok = tx is not None and items and printed_item and \
        abs(sum(line_value(i) for i in items) + sum(_p(c.get("amount")) or 0 for c in b.get("charges") or [])
            - tx) <= 100
    if not qr_ok:
        missing.append("taxable_total")
    # taxes: printed (not inferred) and, when present, the tax in words agrees
    for k in ("cgst", "sgst", "igst"):
        if _p(b.get(k)) and src.get(k) not in PRINTED - {"template"}:
            missing.append(k)
    taxsum = sum(_p(b.get(k)) or 0 for k in ("cgst", "sgst", "igst", "cess"))
    if b.get("tax_in_words_value") and abs(_p(b["tax_in_words_value"]) - taxsum) > 2:
        missing.append("tax_in_words")
    # invoice no: QR, or a confident OCR read that is the only number of that shape on the bill
    if not (src.get("invoice_no") == "qr" or (src.get("invoice_no") in ("ocr", "user")
                                               and conf.get("invoice_no", 0) >= 0.95)):
        missing.append("invoice_no")
    # date: QR, or read in the invoice-date field and equal to the e-invoice ack date
    # date: QR, or two independent reads agree (conf 0.99), or one read equal to the ack date
    if not (src.get("invoice_date") in ("qr", "user")
            or (src.get("invoice_date") == "ocr" and (conf.get("invoice_date", 0) >= 0.99
                                                     or (b.get("ack_date") and b["ack_date"] == b.get("invoice_date"))))):
        missing.append("invoice_date")
    for role in ("seller", "buyer"):
        g = (b.get(role) or {}).get("gstin")
        if not (g and G.is_valid(g) and src.get(f"{role}.gstin") in PRINTED):
            missing.append(f"{role}.gstin")
    return missing


def triage(b: dict, blockers: list[dict]) -> tuple[str, list[str]]:
    if blockers:
        return "blocked", [f["code"] for f in blockers]
    warns = [f["code"] for f in b.get("flags", []) if f.get("severity") == "warn"
             and f["code"] not in (b.get("overrides") or {})]
    unconfirmed = corroborated(b)
    if warns or unconfirmed:
        return "needs_review", warns + [f"unconfirmed:{x}" for x in unconfirmed]
    return "auto_ok", []


# ------------------------------------------------------------------------- run

def validate_bill(b: dict, firm: dict, today: date | None = None) -> dict:
    today = today or date.today()
    base_flags = [f for f in b.get("flags", []) if f.get("src") != "validate"]
    rows, fflags, sugg = firm_check(b, firm, today)
    sflags, srow = registration_status(b)
    if srow:
        rows.append(srow)
    from .layout import flags as layout_flags
    vflags = required(b) + arithmetic(b) + fflags + holder_types(b) + sflags + layout_flags(b)
    sugg += b.pop("_repair_suggestions", [])
    # extraction-time GSTIN warnings are superseded by the Firm Check rows
    superseded = {"BUYER_GSTIN_UNREADABLE"} if any(f["code"].startswith("BUYER_GSTIN") for f in fflags) else set()
    # ... and by a valid GSTIN now in the field (whoever put it there)
    for role, codes in (("seller", {"SELLER_GSTIN_UNREADABLE"}), ("buyer", {"BUYER_GSTIN_WAS_SELLER"})):
        g = (b.get(role) or {}).get("gstin")
        if g and G.is_valid(g):
            superseded |= codes
    flags = [f for f in base_flags if f["code"] not in superseded] + vflags
    out = dict(b, flags=flags, firm_check=rows)
    ov = b.get("overrides") or {}
    blockers = [f for f in flags if f.get("severity") == "block" and f["code"] not in ov]
    out["triage"], out["triage_reasons"] = triage(out, blockers)
    return {"bill": out, "suggestions": sugg}


def run_session(st, firm: dict | None = None, today: date | None = None) -> dict:
    """Validate every live bill in the shared state (actor: system)."""
    firm = firm or st.firm or firm_values(st.profile)
    st.firm = firm
    counts: dict[str, int] = {}
    existing = {(s["bill_id"], s["field"], str(s["value"])) for s in st.suggestions()}
    for b in st.bills():
        if b["status"] in ("posted",):
            continue
        clean = {k: v for k, v in b.items() if k not in ("status", "rev", "updated_at", "suggestions")}
        r = validate_bill(clean, firm, today)
        nb = r["bill"]
        if b["status"] == "skipped":
            nb["triage"], nb["triage_reasons"] = "blocked", ["DUPLICATE"]
        counts[nb["triage"]] = counts.get(nb["triage"], 0) + 1
        if nb != clean:
            st.update_from_system(b["id"], nb, "validated", {"triage": nb["triage"],
                                                              "flags": [f["code"] for f in nb["flags"]
                                                                        if f.get("src") == "validate"]})
        for field, value, reason in r["suggestions"]:
            if (b["id"], field, str(value)) not in existing:
                if not st.suggestions(b["id"], "pending") or all(s["field"] != field
                                                                 for s in st.suggestions(b["id"], "pending")):
                    st.suggest(b["id"], field, value, reason, actor="system", source="system")
    st.record_check("validate", True, {"counts": counts, "firm": firm}, summary=counts)
    return counts
