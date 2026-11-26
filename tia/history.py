"""Read-only: how a company booked a supplier's past purchases (for the agent to cite when proposing ledgers).

`tia tally history --supplier <GSTIN> [--company NAME | --session S]`:
  - month-chunked purchase-voucher exports over the last N months of Tally's current period, with the period
    check (every chunk's dates inside the month asked, else TALLY_PERIOD; never "no history" from a wrong period);
  - vouchers whose REFERENCE starts with an excluded prefix (CAL-, E2E- by default; state/learning.json
    "exclude_prefixes") are never used;
  - each voucher: mode, party, ledgers by role (purchase / tax by duty head / round-off / charges), stock lines
    (item, qty, rate, godown, purchase ledger), cost centres, freight treatment.
Nothing is written to Tally or to any session.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from . import gstin as G
from . import money
from .session import state_dir
from .tally.dupcheck import ALT_F2, _d, _s, month_chunks, month_end, month_start
from .tally.export import TallyError, TallySession

DEFAULT_EXCLUDE = ["CAL-", "E2E-"]
ROUND_RE = re.compile(r"round(ed|ing)?\s*off", re.I)


def exclude_prefixes() -> list[str]:
    p = state_dir() / "learning.json"
    if p.exists():
        try:
            v = json.loads(p.read_text("utf-8")).get("exclude_prefixes")
            if isinstance(v, list):
                return [str(x) for x in v]
        except ValueError:
            pass
    return list(DEFAULT_EXCLUDE)


def excluded(reference: str, prefixes: list[str]) -> bool:
    r = (reference or "").strip().upper()
    return any(r.startswith(p.upper()) for p in prefixes)


def window(period: tuple[str, str], months: int, books_from: str | None = None) -> tuple[str, str]:
    p_from, p_to = period
    end = _d(p_to)
    start = month_start(end)
    for _ in range(months - 1):
        start = month_start(start - timedelta(days=1))
    lo = max(_s(start), p_from, books_from or p_from)
    return lo, p_to


def classify(entry: dict, settings: dict, ledgers: dict, party: str) -> str:
    name = entry["ledger"]
    if name == party or entry.get("is_party") == "Yes":
        return "party"
    led, s = ledgers.get(name, {}), settings.get(name, {})
    if led.get("duty_head"):
        return "tax:" + led["duty_head"]
    if ROUND_RE.search(name):
        return "round_off"
    if s.get("affects_stock") or (led.get("parent") or s.get("parent")) == "Purchase Accounts":
        return "purchase"
    return "charge" if s.get("appropriate_for") or entry.get("appropriate_for") else "other"


def summarise(v: dict, settings: dict, ledgers: dict) -> dict:
    roles: dict[str, list] = {}
    for e in v["entries"]:
        r = classify(e, settings, ledgers, v["party"])
        if r == "party":
            continue
        roles.setdefault(r, []).append({"ledger": e["ledger"], "amount": money.fmt(-e["paise"]),
                                        **({"gst_base": e.get("appropriate_for") or settings.get(e["ledger"], {})
                                            .get("appropriate_for") or "no"} if r in ("charge", "other") else {})})
    items = [{"item": i["item"], "qty": (i["billed_qty"] or "").strip(), "rate": (i["rate"] or "").strip(),
              "discount": (i["discount"] or "").strip() or None, "value": i["amount"],
              "godown": (i["batches"][0] if i["batches"] else {}).get("godown"),
              "purchase_ledger": (i["accounts"][0] if i["accounts"] else {}).get("ledger")} for i in v["inventory"]]
    charges = roles.get("charge", []) + [o for o in roles.get("other", []) if "freight" in o["ledger"].lower()
                                         or "cartage" in o["ledger"].lower() or "transport" in o["ledger"].lower()]
    if not charges:
        freight = "no charge lines"
    elif items:
        freight = "own ledger" + (", in the GST base" if all(c.get("gst_base") == "GST" for c in charges)
                                  else ", NOT in the GST base") + "; not apportioned into stock by tia's reading"
    else:
        freight = "own ledger (accounting invoice)"
    return {"date": v["date"], "number": v["number"], "reference": v["reference"], "type": v["type"],
            "mode": v["mode"] or ("Item Invoice" if items else "Accounting Invoice"), "party": v["party"],
            "ledgers": roles, "items": items, "cost_centres": v.get("cost_centres", []), "freight": freight,
            "gst_status": v.get("gst_status"), "narration": (v.get("narration") or "")[:120]}


def history(ts: TallySession, company: str, supplier: str, *, months: int = 12, limit: int = 20,
            books_from: str | None = None) -> dict:
    g = G.normalize(supplier)
    if not G.is_valid(g):
        raise TallyError("BAD_GSTIN", f"{supplier} is not a valid GSTIN")
    p_from, p_to = ts.current_period(company)
    if not (p_from and p_to):
        raise TallyError("TALLY_PERIOD", f"Tally did not report its current period for {company!r}. {ALT_F2}")
    frm, to = window((p_from, p_to), months, books_from)
    ledgers = ts.ledgers(company)
    settings = ts.ledger_settings(company)
    party_ledgers = sorted(n for n, l in ledgers.items() if l.get("gstin") == g)
    prefixes = exclude_prefixes()
    found, skipped, chunks = [], 0, []
    for f, t in month_chunks(frm, to):
        vs = ts.item_vouchers(company, f, t, slug=f"history_{f[:6]}")
        outside = sorted({v["date"] for v in vs if not (f <= v["date"] <= t)})
        chunks.append({"from": f, "to": t, "vouchers": len(vs)})
        if outside:
            raise TallyError("TALLY_PERIOD", f"asked Tally for {f}..{t} but it returned vouchers dated "
                                             f"{outside[0]}..{outside[-1]}. {ALT_F2}", {"chunks": chunks})
        for v in vs:
            if v["optional"] or v["cancelled"] or v["deleted"]:
                continue
            gst = v["party_gstin"] or ledgers.get(v["party"], {}).get("gstin", "")
            if G.normalize(gst) != g:
                continue
            if excluded(v["reference"], prefixes):
                skipped += 1
                continue
            found.append(v)
    found.sort(key=lambda v: (v["date"], v["number"]), reverse=True)
    rows = [summarise(v, settings, ledgers) for v in found[:limit]]
    tally: dict[str, dict] = {}
    for r in rows:
        tally.setdefault("mode", {}).setdefault(r["mode"], 0)
        tally["mode"][r["mode"]] += 1
        for role, ls in r["ledgers"].items():
            for x in ls:
                tally.setdefault(role, {}).setdefault(x["ledger"], 0)
                tally[role][x["ledger"]] += 1
        for i in r["items"]:
            k = f"{i['item']} [{i['godown']}] via {i['purchase_ledger']}"
            tally.setdefault("items", {}).setdefault(k, 0)
            tally["items"][k] += 1
        tally.setdefault("freight", {}).setdefault(r["freight"], 0)
        tally["freight"][r["freight"]] += 1
        tally.setdefault("cost_centres", {}).setdefault("used" if r["cost_centres"] else "none", 0)
        tally["cost_centres"]["used" if r["cost_centres"] else "none"] += 1
    agree = {k: (len(v) == 1) for k, v in tally.items()}
    return {"ok": True, "company": company, "supplier": g, "party_ledgers": party_ledgers,
            "window": [frm, to], "period": [p_from, p_to], "chunks": len(chunks), "found": len(found),
            "shown": len(rows), "excluded_by_prefix": skipped, "exclude_prefixes": prefixes,
            "summary": tally, "consistent": agree, "vouchers": rows,
            "note": "Cite vouchers by date + number + reference when proposing. Where `consistent` is false, "
                    "precedents disagree: show the options and ask the user."}


def books_from_today() -> str:
    return _s(date.today())
