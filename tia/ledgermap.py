"""Seller -> Tally ledger mapping, and the "Will post as" preview shown before approval.

PREVIEW ONLY. The voucher builder (build step 7) produces the real XML. The preview uses the
same sign rules (debits = purchase + input tax; credit = party for the printed total;
round-off on whichever side balances it) and must balance to the paisa, otherwise it shows
UNBALANCED and Yes stays disabled.

Party ledgers match by GSTIN (LEDGSTREGDETAILS); tax ledgers match by GSTDUTYHEAD, never by name.
"""
from __future__ import annotations

import re
from decimal import Decimal

from . import gstin as G
from . import money

HEADS = {"cgst": "CGST", "sgst": "SGST/UTGST", "igst": "IGST", "cess": "Cess"}


def _norm_name(s: str | None) -> str:
    s = re.sub(r"\b(m/s|messrs)\b", "", (s or "").lower())
    s = re.sub(r"\b(private|pvt)\b", "pvt", s)
    s = re.sub(r"\b(limited|ltd)\b", "ltd", s)
    return re.sub(r"[^a-z0-9]", "", s)


def supply_type(seller_gstin: str | None, firm_state_code: str | None) -> str | None:
    """Decided from seller state vs firm state (not from which taxes OCR happened to read)."""
    if not seller_gstin or not firm_state_code or not G.state_code(seller_gstin):
        return None
    return "local" if seller_gstin[:2] == firm_state_code else "interstate"


def party_match(seller: dict, ledgers: dict[str, dict]) -> dict:
    g = (seller.get("gstin") or "").upper()
    by_gstin = [n for n, l in ledgers.items() if g and l.get("gstin") == g]
    if len(by_gstin) == 1:
        name = by_gstin[0]
        led = ledgers[name]
        led_state = led.get("gst_state") or led.get("mailing_state") or ""
        want = G.state_name(g) or ""
        state_ok = None if not led_state else led_state.lower() == want.lower()
        return {"status": "exists", "ledger": name, "match": "gstin", "parent": led.get("parent"),
                "ledger_state": led_state or None, "gstin_state": want or None, "state_ok": state_ok}
    if len(by_gstin) > 1:
        return {"status": "ambiguous", "candidates": by_gstin, "match": "gstin"}
    want = _norm_name(seller.get("name"))
    by_name = [n for n in ledgers if want and _norm_name(n) == want]
    if by_name:
        led = ledgers[by_name[0]]
        return {"status": "name_only", "ledger": by_name[0], "match": "name", "ledger_gstin": led.get("gstin") or None,
                "msg": "a ledger with this name exists but its GSTIN is "
                       + (f"{led['gstin']}" if led.get("gstin") else "blank") + "; it will not be used automatically"}
    return {"status": "create", "ledger": seller.get("name") or g, "match": None,
            "gstin_state": G.state_name(g) if g else None,
            "msg": "will be created as a Sundry Creditor after you confirm (rule 6)"}


def tax_ledgers(ledgers: dict[str, dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {h: [] for h in HEADS.values()}
    for n, l in ledgers.items():
        if l.get("duty_head") in out:
            out[l["duty_head"]].append(n)
    return out


def purchase_ledgers(ledgers: dict[str, dict]) -> list[str]:
    return sorted(n for n, l in ledgers.items() if (l.get("parent") or "").lower() == "purchase accounts")


def purchase_for(rate: str | None, stype: str | None, candidates: list[str]) -> dict:
    """Best-guess purchase ledger by rate + local/interstate in its name; the user confirms in step 7."""
    if not rate:
        return {"status": "unknown", "msg": "GST rate not read"}
    r = Decimal(rate).normalize()
    rx = re.compile(rf"(?<![\d.]){re.escape(str(r))}\s*%")
    hits = [n for n in candidates if rx.search(n)]
    if stype:
        side = [n for n in hits if (("inter" in n.lower() or "igst" in n.lower()) == (stype == "interstate"))]
        hits = side or hits
    if len(hits) == 1:
        return {"status": "exists", "ledger": hits[0]}
    if hits:
        return {"status": "ambiguous", "candidates": hits}
    label = f"Purchase @{r}% {'Interstate' if stype == 'interstate' else 'Local'}"
    return {"status": "create", "ledger": label, "msg": "no purchase ledger for this rate; will ask before creating"}


def _rates(bill: dict) -> list[str]:
    return sorted({str(i["gst_rate"]) for i in bill.get("items") or [] if i.get("gst_rate")})


def mapping(bills: list[dict], ledgers: dict[str, dict] | None, firm: dict) -> dict:
    """Ledgers tab: one row per seller, plus tax / purchase / round-off mapping."""
    led = ledgers or {}
    sellers: dict[str, dict] = {}
    for b in bills:
        if b.get("status") in ("skipped", "rejected"):
            continue
        s = b.get("seller") or {}
        key = (s.get("gstin") or s.get("name") or "?").upper()
        row = sellers.setdefault(key, {"seller": s.get("name"), "gstin": s.get("gstin"), "bills": [],
                                       "supply": supply_type(s.get("gstin"), firm.get("state_code")),
                                       "rates": set()})
        row["bills"].append(b["id"])
        row["rates"].update(_rates(b))
    taxes = tax_ledgers(led)
    purch = purchase_ledgers(led)
    rows = []
    for key, r in sellers.items():
        r["rates"] = sorted(r["rates"])
        r["party"] = party_match({"gstin": r["gstin"], "name": r["seller"]}, led) if ledgers is not None else \
            {"status": "not_checked", "msg": "refresh from Tally to check"}
        r["purchase"] = [{"rate": x, **purchase_for(x, r["supply"], purch)} for x in r["rates"]] \
            if ledgers is not None else []
        rows.append(r)
    round_off = firm.get("round_off_ledger") or next((n for n in led if re.search(r"round(ed|ing)?\s*off", n, re.I)),
                                                     None)
    return {"checked": ledgers is not None, "sellers": rows,
            "tax": {h: {"ledgers": v, "status": "ok" if len(v) == 1 else ("missing" if not v else "ambiguous")}
                    for h, v in taxes.items()},
            "purchase_ledgers": purch, "round_off": round_off}


def will_post_as(bill: dict, ledgers: dict[str, dict] | None, firm: dict, voucher_type: str | None = None) -> dict:
    """Dr/Cr lines for the preview. Amounts are the bill's printed figures, never recomputed."""
    s = bill.get("seller") or {}
    stype = supply_type(s.get("gstin"), firm.get("state_code"))
    led = ledgers or {}
    party = party_match(s, led) if ledgers is not None else {"status": "not_checked", "ledger": s.get("name")}
    taxes = tax_ledgers(led)
    lines, problems = [], []

    def p(key):
        v = bill.get(key)
        return money.to_paise(v) if v not in (None, "") else 0

    total = p("total")
    if not total:
        problems.append("total not read")
    rates = _rates(bill)
    pur = purchase_for(rates[0] if len(rates) == 1 else None, stype, purchase_ledgers(led)) if rates else \
        {"status": "unknown", "msg": "GST rate not read"}
    if len(rates) > 1:
        problems.append("several GST rates: item-wise split arrives in step 7")
    lines.append({"ledger": pur.get("ledger") or "(purchase ledger?)", "dr": p("taxable_total"), "status": pur["status"]})
    for key, head in HEADS.items():
        amt = p(key)
        if amt:
            names = taxes.get(head) or []
            lines.append({"ledger": names[0] if len(names) == 1 else f"(input {head} ledger?)", "dr": amt,
                          "status": "exists" if len(names) == 1 else ("ambiguous" if names else "missing"),
                          "head": head})
    if stype == "local" and p("igst"):
        problems.append("IGST on a local purchase (seller and firm are in the same state)")
    if stype == "interstate" and (p("cgst") or p("sgst")):
        problems.append("CGST/SGST on an interstate purchase (seller is in another state)")
    ro = p("round_off")
    if ro:
        lines.append({"ledger": firm.get("round_off_ledger") or "(round off ledger?)", "dr": ro, "status": "exists"
                      if firm.get("round_off_ledger") else "missing"})
    lines.insert(0, {"ledger": party.get("ledger") or "(party?)", "dr": -total, "status": party["status"]})
    signed = [ln["dr"] for ln in lines]
    diff = sum(signed)
    balanced = diff == 0
    if not balanced:
        problems.append(f"UNBALANCED by {money.fmt(abs(diff))}: printed components do not add up to the printed total")
    out_lines = [{"ledger": ln["ledger"], "side": "Dr" if ln["dr"] > 0 else "Cr",
                  "amount": money.fmt(abs(ln["dr"])), "status": ln["status"], **({"head": ln["head"]} if "head"
                                                                                 in ln else {})}
                 for ln in lines if ln["dr"]]
    return {"voucher_type": voucher_type or firm.get("default_purchase_voucher_type"),
            "date": bill.get("invoice_date"), "reference": bill.get("invoice_no"), "supply": stype,
            "lines": out_lines, "balanced": balanced, "problems": problems, "preview_only": True}
