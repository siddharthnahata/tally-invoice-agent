"""Approved bills -> TallyPrime Purchase vouchers: the bill's Tally side, the builder, plan (dry run), post.

The tool is mechanical. Judgment (which ledger, which stock item) comes from the user in the dashboard, or from
the agent as a suggestion the user accepts. This module:
  - proposes a Tally side only where the answer is unique (exact GSTIN, unique duty head, unique stock item ...);
    anything ambiguous is left empty for the user / agent;
  - builds vouchers ONLY from the Tally side the user approved (snapshot in the approval, `review.tally`);
  - refuses a bill without a user approval event, or changed after it (digest in the approval event);
  - posts through every gate: per-mode calibration, ledger GST (no-GST ledgers refused), item-mode checks,
    firm re-check per batch, Tally duplicate check (month-chunked, period check), posted.jsonl;
  - reads every voucher back (lines, Dr/Cr, inventory, stock movement, not optional, GST status Included).

Bill amounts: `taxable_total` includes the charges (freight ...). Round-off = total - (taxable + taxes + cess),
at most ₹1.00 (rule 3). Item `discount` is the discount % column (Tally's DISCOUNT).
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from . import gstin as G
from . import ledgermap, money
from .setup import backup_status, require_backup
from .session import SessionError, firm_in_tally, require_locked, short_hash, state_dir, value
from .state import State
from .tally import masters as M
from . import trials as TR
from .tally import profile as PF
from .tally.calibrate import CalibrationGateError, fy_of
from .tally.client import DEFAULT_HOST, DEFAULT_PORT
from .tally.dupcheck import _d, _s, fetch_books, find_duplicates, month_end
from .tally.export import TallyError, TallySession
from .tally.verify import GST_STATUS_MESSAGES, gst_status_problem, gst_status_text
from .tally.voucher import (ItemPurchaseVoucher, Line, LineGst, PurchaseVoucher, StockLine, VoucherError,
                            import_xml)

MODES = ("accounting_invoice", "item_invoice")
SIDE_KEYS = ("mode", "voucher_type", "party_ledger", "purchase_ledger", "tax_ledgers", "round_off_ledger",
             "charge_ledgers", "items", "cost_centre")
HEAD_OF = {"cgst": "CGST", "sgst": "SGST/UTGST", "igst": "IGST", "cess": "Cess"}
BATCH = 25
VOLATILE = {"review", "status", "rev", "updated_at", "suggestions", "post", "copy_post", "portal", "portal_badges",
            "seller_status", "firm_check"}  # derived; the flags they cause stay in the digest
CHARGE_WORDS = ("freight", "cartage", "packing", "transport", "loading", "carriage", "forwarding", "delivery")


class PostError(SessionError):
    pass


# ------------------------------------------------------------------------------------------- Tally lists

def fetch_lists(ts: TallySession, company: str) -> dict:
    """Everything the Tally side needs, read-only. JSON-serialisable (stored as the `tally_lists` check)."""
    feats = ts.company_features(company)
    return {"ledgers": ts.ledgers(company), "settings": ts.ledger_settings(company), "gst": ts.ledger_gst(company),
            "stock": ts.stock_items(company) if feats.get("inventory_on") else {},
            "units": ts.units(company) if feats.get("inventory_on") else {},
            "godowns": ts.godowns(company) if feats.get("inventory_on") else [],
            "voucher_types": ts.voucher_types(company), "features": feats,
            "at": datetime.now().isoformat(timespec="seconds")}


def firm_of(profile: dict) -> dict:
    return {k: value(profile, k) for k in ("company_name", "company_guid", "gstin", "state", "state_code",
                                           "round_off_ledger", "default_purchase_voucher_type", "tally_host",
                                           "tally_port")}


def goods_not_in_stock(bill: dict, side: dict, L: dict) -> bool:
    """Goods with quantities booked as an accounting invoice in a company that keeps inventory."""
    return side.get("mode") == "accounting_invoice" and bool(L["features"].get("inventory_on")) and any(
        i.get("qty") and supply_of(i.get("hsn")) == "Goods" for i in bill.get("items") or [])


def not_stock_confirmation(guid: str | None, bill: dict) -> dict | None:
    from . import mapping
    return mapping.stock_treatment(guid or "", (bill.get("seller") or {}).get("gstin") or "")


def _ts(profile: dict, timeout: float = 60) -> TallySession:
    host = value(profile, "tally_host") or DEFAULT_HOST
    port = int(value(profile, "tally_port") or DEFAULT_PORT)
    return TallySession(host=host, port=port, timeout=timeout)


def refresh_lists(st: State, ts: TallySession | None = None) -> dict:
    lists = fetch_lists(ts or _ts(st.profile), value(st.profile, "company_name"))
    st.record_check("tally_lists", True, lists, summary={"ledgers": len(lists["ledgers"]),
                                                         "stock_items": len(lists["stock"])})
    return lists


def stored_lists(st: State) -> dict | None:
    c = st.checks().get("tally_lists")
    return c["result"] if c and c["ok"] else None


# ------------------------------------------------------------------------------------------- the Tally side

def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _p(v) -> int:
    return money.to_paise(v) if v not in (None, "") else 0


def bill_rates(bill: dict) -> list[str]:
    return sorted({str(Decimal(str(i["gst_rate"])).normalize()) for i in bill.get("items") or []
                   if i.get("gst_rate") not in (None, "")})


def bill_hsns(bill: dict) -> list[str]:
    return sorted({str(i["hsn"]).strip() for i in bill.get("items") or [] if i.get("hsn")})


def supply_of(hsn: str | None) -> str:
    return "Services" if (hsn or "").startswith("99") else "Goods"


def _unique(xs: list[str]) -> str | None:
    return xs[0] if len(xs) == 1 else None


def propose(bill: dict, L: dict, firm: dict) -> tuple[dict, dict]:
    """Auto Tally side: only unique answers, else None. Returns (side, why)."""
    led, sett, gst = L["ledgers"], L["settings"], L["gst"]
    s = bill.get("seller") or {}
    stype = ledgermap.supply_type(s.get("gstin"), firm.get("state_code"))
    side: dict = {k: None for k in SIDE_KEYS}
    why: dict = {}
    vts = [v["name"] for v in L["voucher_types"] if v["parent"] == "Purchase"]
    side["voucher_type"] = firm.get("default_purchase_voucher_type") if firm.get(
        "default_purchase_voucher_type") in vts else _unique(vts)
    pm = ledgermap.party_match(s, led)
    if pm["status"] == "exists":
        side["party_ledger"], why["party_ledger"] = pm["ledger"], "the only ledger with the seller's GSTIN"
    items = bill.get("items") or []
    rates, hsns = bill_rates(bill), bill_hsns(bill)
    goods = any(supply_of(h) == "Goods" for h in hsns) or not hsns
    item_mode = bool(L["features"].get("inventory_on")) and goods and items and all(i.get("qty") for i in items)
    side["mode"] = "item_invoice" if item_mode else "accounting_invoice"
    why["mode"] = ("company keeps inventory and every line has a quantity" if item_mode else
                   "no inventory, services, or a line without quantity")
    rate = rates[0] if len(rates) == 1 else None
    if item_mode:
        cands = [n for n, x in sett.items() if x["affects_stock"] and (x["parent"] or "") == "Purchase Accounts"]
        pur = ledgermap.purchase_for(rate, stype, cands) if rate else {"status": "unknown"}
        if pur["status"] == "exists":
            side["purchase_ledger"], why["purchase_ledger"] = pur["ledger"], "rate + local/interstate in its name"
    else:
        hsn = _unique(hsns)
        cands = [n for n, g in gst.items() if g["has_details"] and not g["affects_stock"]
                 and (g["parent"] or "") in M.PURCHASE_GROUPS and rate is not None
                 and Decimal(g["rates"].get("IGST") or "-1") == Decimal(rate)
                 and (hsn is None or g["hsn"] == hsn)
                 and g["type_of_supply"] == supply_of(hsn)]
        if len(cands) == 1:
            side["purchase_ledger"], why["purchase_ledger"] = cands[0], "the only GST-ready ledger with this rate/HSN"
    heads = {}
    for key, head in HEAD_OF.items():
        if _p(bill.get(key)):
            names = [n for n, x in led.items() if x.get("duty_head") == head]
            inp = [n for n in names if "input" in n.lower()]
            heads[head] = _unique(names) or _unique(inp)
    side["tax_ledgers"] = heads
    side["round_off_ledger"] = firm.get("round_off_ledger") if firm.get("round_off_ledger") in led else None
    ch = []
    for c in bill.get("charges") or []:
        words = [w for w in CHARGE_WORDS if w in (c.get("desc") or "").lower()] or ["freight"]
        hits = [n for n, x in sett.items() if x.get("appropriate_for") == "GST"
                and any(w in n.lower() for w in words)]
        ch.append(_unique(hits))
    side["charge_ledgers"] = ch
    stock = L["stock"]
    godowns = L["godowns"]
    gd = "Main Location" if "Main Location" in godowns else _unique(godowns)
    its = []
    for i in items:
        by_name = [n for n in stock if _norm(n) == _norm(i.get("desc"))]
        by_hsn = [n for n, x in stock.items() if i.get("hsn") and x["hsn"] == str(i["hsn"])]
        its.append({"stock_item": _unique(by_name) or _unique(by_hsn), "godown": gd,
                    "purchase_ledger": side["purchase_ledger"]})
    side["items"] = its if item_mode else []
    return side, why


def resolve(bill: dict, L: dict | None, firm: dict) -> dict:
    """The Tally side shown in the dashboard and approved: explicit values (bill["tally"], set by the user or by
    an accepted suggestion) over the auto proposal."""
    explicit = bill.get("tally") or {}
    fs = bill.get("field_sources") or {}
    auto, why = propose(bill, L, firm) if L else ({k: None for k in SIDE_KEYS}, {})
    side, sources = {}, {}
    for k in SIDE_KEYS:
        if k in explicit:
            side[k], sources[k] = explicit[k], fs.get(f"tally.{k}", "user")
        else:
            side[k], sources[k] = auto[k], ("auto" if auto[k] not in (None, [], {}) else "missing")
    if side["mode"] == "item_invoice" and "items" not in explicit:
        for it in side["items"] or []:
            if it.get("purchase_ledger") is None:
                it["purchase_ledger"] = side["purchase_ledger"]
    warnings = side_warnings(bill, side, L, firm) if L else [{"code": "TALLY_LISTS_NOT_LOADED", "severity": "block",
                                                             "msg": "the Tally lists are not loaded yet: search a "
                                                                    "ledger (it reads them) or ask the AI to run "
                                                                    "`tia tally lists`"}]
    return {"side": side, "sources": sources, "why": why, "warnings": warnings, "digest": side_digest(side)}


def side_digest(side: dict) -> str:
    return hashlib.sha256(json.dumps(side, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def bill_digest(bill: dict, side: dict) -> str:
    data = {k: v for k, v in bill.items() if k not in VOLATILE}
    raw = json.dumps({"bill": data, "side": side}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _w(code: str, msg: str, severity: str = "warn", field: str | None = None) -> dict:
    return {"code": code, "severity": severity, "msg": msg, **({"field": field} if field else {})}


def ledger_info(name: str, L: dict) -> dict:
    """What the dashboard shows on selecting a ledger: group, GSTIN, state, duty head, inventory, GST details."""
    l, s, g = L["ledgers"].get(name), L["settings"].get(name, {}), L["gst"].get(name, {})
    if l is None:
        return {"name": name, "exists": False}
    return {"name": name, "exists": True, "group": l["parent"], "gstin": l["gstin"] or None,
            "state": l["gst_state"] or l["mailing_state"] or None, "duty_head": l["duty_head"] or None,
            "affects_stock": s.get("affects_stock"), "gst_applicable": g.get("applicable") or None,
            "gst": {k: g.get(k) for k in ("type_of_supply", "taxability", "hsn", "rates")} if g.get("has_details")
            else None}


def side_warnings(bill: dict, side: dict, L: dict, firm: dict) -> list[dict]:
    """The agreed warnings: party GSTIN ≠ seller, wrong group, tax head vs supply type, inventory ledger in
    accounting mode, not in Tally (ledgers: will be created after confirmation; stock items: never)."""
    out = []
    led, sett = L["ledgers"], L["settings"]
    seller = G.normalize((bill.get("seller") or {}).get("gstin") or "")
    stype = ledgermap.supply_type(seller, firm.get("state_code"))

    def exists(name, field, what="ledger"):
        if name and name not in led:
            out.append(_w("NOT_IN_TALLY", f"{name!r}: not in Tally: will be created (after you confirm in chat)",
                          "info", field))
            return False
        return bool(name)
    if side["mode"] not in MODES:
        out.append(_w("MODE_MISSING", "choose accounting invoice or item invoice", "block", "mode"))
    p = side["party_ledger"]
    if not p:
        out.append(_w("PARTY_MISSING", "choose the party ledger", "block", "party_ledger"))
    elif exists(p, "party_ledger"):
        lg = led[p]["gstin"]
        if lg != seller:
            out.append(_w("PARTY_GSTIN_MISMATCH", f"{p!r} has GSTIN {lg or 'blank'}, the bill's seller is "
                          f"{seller or 'unread'}", "block", "party_ledger"))
        if led[p]["parent"] not in ("Sundry Creditors",):
            out.append(_w("WRONG_GROUP", f"{p!r} is under {led[p]['parent']}, not Sundry Creditors", "warn",
                          "party_ledger"))
    pur = side["purchase_ledger"]
    if not pur and side["mode"] == "accounting_invoice":
        out.append(_w("PURCHASE_LEDGER_MISSING", "choose the purchase/expense ledger", "block", "purchase_ledger"))
    elif pur and exists(pur, "purchase_ledger"):
        grp = led[pur]["parent"]
        if grp not in M.PURCHASE_GROUPS:
            out.append(_w("WRONG_GROUP", f"{pur!r} is under {grp}: not a purchase/expense group "
                          f"({', '.join(sorted(M.PURCHASE_GROUPS))})", "block", "purchase_ledger"))
        if side["mode"] == "accounting_invoice" and sett.get(pur, {}).get("affects_stock"):
            out.append(_w("LEDGER_AFFECTS_STOCK", f"{pur!r} affects inventory: in accounting mode the stock would "
                          "not move. Use item invoice, or a ledger that does not affect inventory", "block",
                          "purchase_ledger"))
        if side["mode"] == "accounting_invoice":
            g = L["gst"].get(pur, {})
            if g.get("applicable") != "Applicable":
                out.append(_w("LEDGER_GST_NOT_APPLICABLE", f"{pur!r} has GST applicability off: the purchase would "
                              "be outside the GST returns and the ITC lost. Choose a GST-ready ledger, or update this "
                              "ledger's GST details after confirming", "block", "purchase_ledger"))
            elif not g.get("has_details"):
                out.append(_w("LEDGER_GST_DETAILS_MISSING", f"{pur!r} takes its GST rate from the company/group: "
                              "not calibrated yet", "block", "purchase_ledger"))
            elif not g.get("hsn"):
                out.append(_w("LEDGER_HSN_BLANK", f"{pur!r} has no HSN/SAC: Tally's HSN summary will not show this "
                              "bill's codes. Posting needs this proven 'Included' on this Tally (test company first)",
                              "warn", "purchase_ledger"))
    if goods_not_in_stock(bill, side, L):
        ok = not_stock_confirmation(firm.get("company_guid"), bill)
        if ok:
            out.append(_w("GOODS_NOT_IN_STOCK", f"booked as expenses/consumables, not stock: you confirmed this for "
                          f"this supplier on {ok['at'][:10]} (bill {ok.get('invoice_no') or ok.get('bill')})",
                          "info", "mode"))
        else:
            out.append(_w("GOODS_NOT_IN_STOCK", "goods with quantities, booked as an accounting invoice: they will "
                          "not enter stock. If this supplier's goods are expenses/consumables (not stock), confirm "
                          "it once for this supplier; for stock items use item invoice", "block", "mode"))
    for head, name in (side["tax_ledgers"] or {}).items():
        if not name:
            out.append(_w("TAX_LEDGER_MISSING", f"choose the {head} ledger", "block", "tax_ledgers"))
            continue
        if not exists(name, "tax_ledgers"):
            continue
        dh = led[name].get("duty_head")
        if dh != head:
            out.append(_w("TAX_HEAD_MISMATCH", f"{name!r} has duty head {dh or 'none'}, the line is {head}",
                          "block", "tax_ledgers"))
        if stype == "local" and head == "IGST" or stype == "interstate" and head in ("CGST", "SGST/UTGST"):
            out.append(_w("TAX_HEAD_VS_SUPPLY", f"{head} on a {stype} purchase (seller state vs firm state)",
                          "warn", "tax_ledgers"))
    ro = side["round_off_ledger"]
    if _p(bill.get("total")) and not ro:
        out.append(_w("ROUND_OFF_LEDGER_MISSING", "choose the round-off ledger", "warn", "round_off_ledger"))
    elif ro:
        exists(ro, "round_off_ledger")
    for i, name in enumerate(side["charge_ledgers"] or []):
        if not name:
            out.append(_w("CHARGE_LEDGER_MISSING", f"choose the ledger for charge {i + 1}", "block", "charge_ledgers"))
        elif exists(name, "charge_ledgers"):
            if sett.get(name, {}).get("affects_stock"):
                out.append(_w("LEDGER_AFFECTS_STOCK", f"{name!r} affects inventory", "block", "charge_ledgers"))
            if sett.get(name, {}).get("appropriate_for") != "GST":
                out.append(_w("CHARGE_NOT_IN_GST_BASE", f"{name!r} is not set to 'Include in assessable value: GST' "
                              "in Tally: the charge would stay out of the GST base", "block", "charge_ledgers"))
    if side["mode"] == "item_invoice":
        items = bill.get("items") or []
        if len(side["items"] or []) != len(items):
            out.append(_w("ITEMS_NOT_MAPPED", f"{len(items)} bill lines, {len(side['items'] or [])} mapped", "block",
                          "items"))
        for n, (bi, it) in enumerate(zip(items, side["items"] or []), start=1):
            si = it.get("stock_item")
            if not si:
                out.append(_w("STOCK_ITEM_MISSING", f"line {n}: choose the stock item", "block", "items"))
            elif si not in L["stock"]:
                out.append(_w("STOCK_ITEM_NOT_IN_TALLY", f"line {n}: {si!r} is not in Tally; tia never creates stock "
                              "items: create it in Tally yourself or choose another", "block", "items"))
            else:
                unit = L["stock"][si]["unit"]
                if bi.get("unit") and _norm(bi["unit"]) != _norm(unit):
                    out.append(_w("UNIT_MISMATCH", f"line {n}: the bill says {bi['unit']}, {si!r} is kept in {unit}: "
                                  "unit conversion is not confirmed", "block", "items"))
            if not it.get("godown"):
                out.append(_w("GODOWN_MISSING", f"line {n}: choose the godown", "block", "items"))
            elif L["godowns"] and it["godown"] not in L["godowns"]:
                out.append(_w("GODOWN_NOT_IN_TALLY", f"line {n}: godown {it['godown']!r} is not in Tally (never "
                              "created by tia)", "block", "items"))
            pl = it.get("purchase_ledger")
            if not pl:
                out.append(_w("PURCHASE_LEDGER_MISSING", f"line {n}: choose the purchase ledger", "block", "items"))
            elif pl in sett and not sett[pl]["affects_stock"]:
                out.append(_w("LEDGER_NOT_INVENTORY", f"line {n}: {pl!r} does not affect inventory", "block", "items"))
    if side.get("cost_centre"):
        out.append(_w("COST_CENTRE_NOT_CALIBRATED", "cost-centre allocation on import is not calibrated yet; clear "
                      "it, or allocate in Tally after posting", "block", "cost_centre"))
    return out


# ------------------------------------------------------------------------------------------- approval

def approval_problem(st: State, bill: dict) -> tuple[str, str] | None:
    """None when the bill carries a user approval event for exactly its current content and Tally side."""
    if bill["status"] != "approved":
        return "NOT_APPROVED", f"bill {bill['id']} is {bill['status']}, not approved"
    rv = bill.get("review") or {}
    eid = rv.get("event_id")
    ev = st.db.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone() if eid else None
    if not ev or ev["actor"] != "user" or ev["action"] != "approved" or ev["bill_id"] != bill["id"]:
        return "NO_APPROVAL_EVENT", f"bill {bill['id']} has no user approval event"
    pl = json.loads(ev["payload"] or "{}")
    if "tally" not in rv or not pl.get("digest"):
        return "NO_TALLY_SIDE_APPROVED", (f"bill {bill['id']} was approved without its Tally side; reopen and "
                                          "approve it again in the dashboard")
    if pl.get("rev") != bill["rev"] or bill_digest(bill, rv["tally"]) != pl["digest"]:
        return "EDITED_AFTER_APPROVAL", f"bill {bill['id']} changed after it was approved; approve it again"
    later = st.db.execute("SELECT action FROM events WHERE bill_id=? AND id>? AND action IN ('edited',"
                          "'suggestion_accepted','override','reopened','approval_revoked')", (bill["id"], eid)).fetchone()
    if later:
        return "EDITED_AFTER_APPROVAL", f"bill {bill['id']}: {later['action']} after the approval; approve it again"
    return None


# ------------------------------------------------------------------------------------------- builder

def narration(bill: dict, meta: dict) -> str:
    pages = ",".join(str(p) for p in bill.get("pages") or []) or "?"
    note = ((bill.get("review") or {}).get("note") or "").strip()
    return (f"Imported by tally-invoice-agent · PDF p.{pages} · firm {short_hash(meta)[:8]}"
            + (f" · note: {note}" if note else ""))


def build(bill: dict, side: dict, L: dict, profile: dict, meta: dict) -> PurchaseVoucher:
    """Voucher from the printed figures and the approved Tally side. Raises VoucherError (first problem)."""
    blocks = [w for w in side_warnings(bill, side, L, firm_of(profile))
              if w["severity"] == "block"]
    if blocks:
        raise VoucherError(blocks[0]["code"], blocks[0]["msg"])
    taxable, total = _p(bill.get("taxable_total")), _p(bill.get("total"))
    taxes = {head: _p(bill.get(k)) for k, head in HEAD_OF.items()}
    ro = money.round_off(bill.get("total"), bill.get("taxable_total"),
                         *[bill.get(k) for k in HEAD_OF if bill.get(k) not in (None, "")])
    if ro.severity == "block":
        raise VoucherError("BILL_ARITH", f"total − (taxable + taxes) = {ro.amount}: more than ₹1.00, cannot go to "
                                         "round-off (rule 3)")
    charges = bill.get("charges") or []
    ch_paise = [_p(c.get("amount")) for c in charges]
    lines: list[Line] = [Line(side["charge_ledgers"][i], a) for i, a in enumerate(ch_paise) if a]
    for head, amt in taxes.items():
        if amt:
            lines.append(Line(side["tax_ledgers"][head], amt))
    if ro.paise:
        if not side["round_off_ledger"]:
            raise VoucherError("ROUND_OFF_LEDGER_MISSING", f"round-off {ro.amount} needs a round-off ledger")
        lines.append(Line(side["round_off_ledger"], ro.paise))
    named = [side["party_ledger"], side.get("purchase_ledger")] + [l.ledger for l in lines] + \
        [it.get("purchase_ledger") for it in side.get("items") or []]
    missing = sorted({n for n in named if n and n not in L["ledgers"]})
    if missing:
        raise VoucherError("MASTERS_MISSING", f"not in Tally yet: {', '.join(missing)}. Create them with "
                                              "`tia tally masters --confirm` after the user confirms")
    party = L["ledgers"][side["party_ledger"]]
    common = dict(
        date=bill["invoice_date"].replace("-", ""), voucher_type=side["voucher_type"], reference=bill["invoice_no"],
        party_ledger=side["party_ledger"], party_gstin=party["gstin"],
        party_state=party["mailing_state"] or party["gst_state"] or party["place_of_supply"],
        place_of_supply=value(profile, "state"), total_paise=total, narration=narration(bill, meta),
        company_gstin=value(profile, "gstin"), company_state=value(profile, "state"),
        company_registration=value(profile, "gst_registration_name"),
        company_registration_type=value(profile, "gst_registration_type") or "Regular")
    if not side["voucher_type"] or not any(v["name"] == side["voucher_type"] and v["parent"] == "Purchase"
                                           for v in L["voucher_types"]):
        raise VoucherError("VOUCHER_TYPE", f"{side['voucher_type']!r} is not a voucher type under Purchase")
    if side["mode"] == "item_invoice":
        stock = []
        for bi, it in zip(bill["items"], side["items"]):
            si = L["stock"][it["stock_item"]]
            unit = si["unit"]
            dec = (L["units"].get(unit) or {}).get("decimals", 3)
            disc = Decimal(str(bi["discount"])) if bi.get("discount") not in (None, "", "0", "0.00") else None
            if bi.get("rate") in (None, "") or bi.get("taxable") in (None, ""):
                raise VoucherError("ITEM_INCOMPLETE", f"{bi.get('desc')}: rate and value are needed for an item line")
            stock.append(StockLine(it["stock_item"], Decimal(str(bi["qty"])), unit, Decimal(str(bi["rate"])),
                                   _p(bi["taxable"]), it["godown"], it["purchase_ledger"], disc, dec))
        if sum(s.amount_paise for s in stock) + sum(ch_paise) != taxable:
            raise VoucherError("ITEMS_SUM_MISMATCH", f"item values + charges = "
                               f"{money.fmt(sum(s.amount_paise for s in stock) + sum(ch_paise))}, taxable value is "
                               f"{money.fmt(taxable)}")
        v = ItemPurchaseVoucher(**common, lines=lines, stock=stock)
    else:
        rates, hsns = bill_rates(bill), bill_hsns(bill)
        if len(rates) != 1:
            raise VoucherError("RATE_NOT_SINGLE", f"accounting invoice needs one GST rate on the bill, found "
                                                  f"{rates or 'none'}")
        g = L["gst"].get(side["purchase_ledger"], {})
        if g.get("has_details") and not g.get("hsn"):
            hsn = ""                                   # the line follows the ledger, as the voucher screen does
        else:
            hsn = hsns[0] if len(hsns) == 1 else g.get("hsn") or ""
        gst = LineGst("ledger", g.get("taxability") or "Taxable", g.get("type_of_supply") or supply_of(hsn), hsn,
                      Decimal(rates[0]), ledger=side["purchase_ledger"])
        v = PurchaseVoucher(**common, lines=[Line(side["purchase_ledger"], taxable - sum(ch_paise), gst)] + lines)
    v.check_balanced()
    return v


def gate(v: PurchaseVoucher, side: dict, L: dict, profile: dict, bill: dict) -> str:
    """Every gate an import goes through; returns the XML. Raises VoucherError / CalibrationGateError.
    The posting conventions are tia's built-in profile (proven live); each install proves them again with trial
    posts on the restored copy (tia/trials.py), enforced in plan/post."""
    PF.check_mode(side["mode"], has_charges=bool(bill.get("charges")))
    if goods_not_in_stock(bill, side, L) and not not_stock_confirmation(value(profile, "company_guid"), bill):
        raise VoucherError("NOT_STOCK_UNCONFIRMED", "goods with quantities as an accounting invoice in an inventory "
                           "company: the user has not confirmed (dashboard, once per supplier) that this supplier's "
                           "goods are expenses/consumables, not stock")
    # The user's approved mode decides. Goods with quantities may be booked ledger-only into a ledger that does
    # NOT affect inventory (consumables, spares: user's choice, warned as GOODS_NOT_IN_STOCK before approval);
    # a ledger-only line into a ledger that affects inventory is still refused by check_mode.
    has_items = side["mode"] == "item_invoice"
    return import_xml(v, L["settings"], bill_has_items=has_items, ledger_gst=L["gst"],
                      blank_hsn_ok=blank_hsn_ok(profile))


def blank_hsn_ok(profile: dict) -> bool:
    """Accounting invoices into a GST ledger with a rate but no HSN/SAC: part of the built-in profile (read back
    Included live). Refused only if the optional advanced check failed on this install. The first such bill on
    each company is a trial post on the copy (mode accounting_blank_hsn)."""
    return PF.blank_hsn_ok()


def lines_of(v: PurchaseVoucher) -> list[dict]:
    out = [{"ledger": l.ledger, "dr": money.fmt(l.dr_paise) if l.dr_paise > 0 else "",
            "cr": money.fmt(-l.dr_paise) if l.dr_paise < 0 else ""} for l in v.all_lines()]
    for s in getattr(v, "stock", []):
        out.append({"ledger": f"{s.purchase_ledger} ← {s.item} {s.qty} {s.unit} @ {s.rate}"
                              + (f" less {s.discount_pct.normalize():f}%" if s.discount_pct else "")
                              + f" [{s.godown}]", "dr": money.fmt(s.amount_paise), "cr": ""})
    dr = sum(l.dr_paise for l in v.all_lines() if l.dr_paise > 0) + sum(s.amount_paise for s in getattr(v, "stock", []))
    cr = -sum(l.dr_paise for l in v.all_lines() if l.dr_paise < 0)
    out.append({"ledger": "TOTAL (Σ = 0)" if dr == cr else "TOTAL (UNBALANCED)", "dr": money.fmt(dr),
                "cr": money.fmt(cr)})
    return out


# ------------------------------------------------------------------------------------------- masters

def masters_needed(items: list[dict], L: dict, bills: dict[str, dict], profile: dict) -> list[dict]:
    """Ledgers named on an approved Tally side but not in Tally. Created only after the user confirms in chat."""
    need: dict[str, dict] = {}
    for it in items:
        side, b = it["side"], bills[it["bill"]]
        seller = b.get("seller") or {}
        if side.get("party_ledger") and side["party_ledger"] not in L["ledgers"]:
            g = G.normalize(seller.get("gstin") or "")
            need.setdefault(side["party_ledger"], {"name": side["party_ledger"], "kind": "party",
                                                   "parent": "Sundry Creditors", "gstin": g,
                                                   "state": G.state_name(g), "bills": []})["bills"].append(b["id"])
        for head, name in (side.get("tax_ledgers") or {}).items():
            if name and name not in L["ledgers"]:
                need.setdefault(name, {"name": name, "kind": "tax", "parent": "Duties & Taxes", "duty_head": head,
                                       "bills": []})["bills"].append(b["id"])
        if side.get("round_off_ledger") and side["round_off_ledger"] not in L["ledgers"]:
            need.setdefault(side["round_off_ledger"], {"name": side["round_off_ledger"], "kind": "round_off",
                                                       "parent": "Indirect Expenses", "bills": []})["bills"].append(b["id"])
        pur = side.get("purchase_ledger")
        if pur and pur not in L["ledgers"]:
            rates, hsns = bill_rates(b), bill_hsns(b)
            item = side.get("mode") == "item_invoice"
            need.setdefault(pur, {"name": pur, "kind": "purchase", "parent": "Purchase Accounts",
                                  "affects_stock": item, "rate": rates[0] if len(rates) == 1 else None,
                                  "hsn": hsns[0] if len(hsns) == 1 else None,
                                  "type_of_supply": supply_of(hsns[0] if hsns else None),
                                  "bills": []})["bills"].append(b["id"])
    return list(need.values())


def master_xml(m: dict, profile: dict) -> tuple[str, list[tuple[str, str]]]:
    """(XML, rows to show the user before creating). Raises MasterError when details are incomplete."""
    frm = (value(profile, "books_from") or "").replace("-", "")
    if m["kind"] == "party":
        if not (m.get("gstin") and G.is_valid(m["gstin"]) and m.get("state")):
            raise M.MasterError("BAD_PARTY_DETAILS", f"{m['name']}: a valid seller GSTIN is needed to create it")
        rows = [("Name", m["name"]), ("Under", "Sundry Creditors"), ("Bill-wise", "Yes"),
                ("GSTIN", m["gstin"]), ("Registration", "Regular"), ("State", m["state"])]
        return M.party_ledger(m["name"], m["gstin"], m["state"], applicable_from=frm), rows
    if m["kind"] == "tax":
        return M.tax_ledger(m["name"], m["duty_head"]), [("Name", m["name"]), ("Under", "Duties & Taxes"),
                                                        ("Type of duty", "GST"), ("Tax type", m["duty_head"])]
    if m["kind"] == "round_off":
        return M.plain_ledger(m["name"], "Indirect Expenses", no_gst=True), [
            ("Name", m["name"]), ("Under", "Indirect Expenses"), ("GST", "not applicable (round-off)")]
    if not m.get("rate") or not (m.get("hsn") or not m.get("affects_stock")):
        raise M.MasterError("BAD_GST_DETAILS", f"{m['name']}: the bill's GST rate (and HSN/SAC for a stock ledger) "
                                               "are needed to create a purchase ledger with GST details")
    gd = M.GstDetails(m["type_of_supply"], m.get("hsn") or "", Decimal(m["rate"]), frm)
    return (M.gst_ledger(m["name"], m["parent"], gd, affects_stock=m["affects_stock"]),
            M.describe_gst_ledger(m["name"], m["parent"], gd, affects_stock=m["affects_stock"]))


# ------------------------------------------------------------------------------------------- plan

def _selected(st: State, only: list[str] | None, tgt: dict | None = None) -> list[dict]:
    """Approved bills not yet posted to this target. A post to the TRIAL COPY keeps the bill approved (recorded
    as copy_post), so the same approved bill can later go to the live company."""
    bills = [b for b in st.bills() if b["status"] == "approved" and (not only or b["id"] in only)]
    if tgt and tgt["kind"] != "live":
        return [b for b in bills if not ((b.get("copy_post") or {}).get("mark") == tgt["mark"]
                                         and (b.get("copy_post") or {}).get("status") in ("posted", "unknown"))]
    return [b for b in bills if (b.get("post") or {}).get("status") not in ("posted", "unknown")]


def version_notice(ts: TallySession | None = None, company: str | None = None) -> str | None:
    v = PF.read_tally_version()
    rel = PF.read_release(ts, company)
    return PF.version_notice({**(v or {}), "release": rel} if rel else v)


def one_company_with_guid(ts: TallySession, guid: str) -> None:
    """Copy and live share the GUID: they must never be loaded together."""
    same = [c for c in ts.companies() if c["guid"] == guid]
    if len(same) > 1:
        raise PostError("COPY_AND_LIVE_LOADED", "two loaded companies have this company's GUID (the trial copy and "
                        "the live company?): shut one of them in TallyPrime (F1 > Shut Company), then run again",
                        {"loaded": [c["name"] for c in same]})


def trial_split(tgt: dict, guid: str, rows: list[tuple[dict, str]]) -> tuple[list, list, dict | None]:
    """rows: (bill, mode key) ready to post. Returns (post now, held/refused [(bill, code, msg)], trial or None).
    Copy/test: the first bill of a mode not yet proven on this company is posted ALONE. Live: every mode must have
    passed a trial on the copy."""
    if tgt["kind"] == "live":
        go, out = [], []
        for b, key in rows:
            if TR.proven(guid, key):
                go.append((b, key))
            else:
                out.append((b, "TRIAL_ON_COPY_REQUIRED", f"no passed trial post of {TR.MODE_TEXT[key]} on the trial "
                            "copy of this company yet: post this kind of bill on the copy first"))
        return go, out, None
    first = next(((b, key) for b, key in rows if not TR.proven(guid, key)), None)
    if not first:
        return rows, [], None
    held = [(b, "TRIAL_FIRST", f"waits: the trial post of {TR.MODE_TEXT[first[1]]} (bill {first[0]['id']}) goes "
             "first, alone, and the user checks it in the Day Book") for b, _ in rows if b is not first[0]]
    return [first], held, {"bill": first[0]["id"], "mode": first[1], "mode_text": TR.MODE_TEXT[first[1]]}


def plan(session: str, *, only: list[str] | None = None, ts: TallySession | None = None) -> dict:
    """Dry run: every approved bill's voucher (Dr/Cr, sum = 0), the gates, the target (TRIAL COPY / live), the trial
    post if one is due, and the masters to create. No writes to Tally; the Tally lists it reads are stored in the
    session (check `tally_lists`)."""
    with State(session) as st:
        profile, meta = require_locked(session)
        guid = value(profile, "company_guid")
        ts = ts or _ts(profile)
        L = refresh_lists(st, ts)
        tgt = TR.target(guid, L)
        out, items, ready_rows, masters_rows = [], [], [], []
        for b in _selected(st, only, tgt):
            row = {"bill": b["id"], "invoice_no": b.get("invoice_no"), "date": b.get("invoice_date"),
                   "seller": (b.get("seller") or {}).get("name"), "total": b.get("total"), "pages": b.get("pages")}
            bad = approval_problem(st, b)
            if bad:
                out.append({**row, "ready": False, "code": bad[0], "error": bad[1]})
                continue
            side = b["review"]["tally"]
            row["mode"] = side["mode"]
            row["trial_mode"] = TR.mode_key(b, side, L)
            items.append({"bill": b["id"], "side": side})
            try:
                v = build(b, side, L, profile, meta)
                row["lines"] = lines_of(v)
                gate(v, side, L, profile, b)
                row.update(ready=True, narration=v.narration)
                ready_rows.append((b, row["trial_mode"]))
            except (VoucherError, CalibrationGateError, M.MasterError) as e:
                row.update(ready=False, code=e.code, error=getattr(e, "message", str(e)))
                if e.code == "MASTERS_MISSING":
                    masters_rows.append((b, row["trial_mode"]))
            out.append(row)
        go, held, trial = trial_split(tgt, guid, ready_rows)
        by_id = {r["bill"]: r for r in out}
        for b, code, msg in held:
            r = by_id[b["id"]]
            if code == "TRIAL_ON_COPY_REQUIRED":
                r.update(ready=False, code=code, error=msg)
            else:
                r.update(held=True, code=code, note=msg)
        if trial:
            by_id[trial["bill"]]["trial"] = True
        bills = {b["id"]: b for b in st.bills()}
        need = masters_needed(items, L, bills, profile)
        for m in need:
            try:
                m["show"] = master_xml(m, profile)[1]
            except M.MasterError as e:
                m["error"] = f"{e.code}: {e.message}"
        ready = [r for r in out if r.get("ready")]
        now = [r for r in ready if not r.get("held")]
        stop = TR.stopper(guid)
        company = value(profile, "company_name")
        label = tgt["label"]
        question = f"Post {0 if stop else len(now)} voucher(s) to {company} ({label})? (yes/no)"
        with_masters = None
        creatable = [m for m in need if "error" not in m]
        if tgt["kind"] != "live" and creatable and not stop:
            go2, _, _ = trial_split(tgt, guid, ready_rows + masters_rows)
            with_masters = {
                "ledgers": [m["name"] for m in creatable], "will_post": len(go2),
                "question": f"Create these {len(creatable)} ledger(s) in {company} ({label}) and post {len(go2)} "
                            "voucher(s) there? (yes/no)",
                "command": f"tia tally post --session {session} --with-masters --confirm"}
        return {"ok": True, "session": session, "company": value(profile, "company_name"),
                "target": {k: tgt[k] for k in ("kind", "label")},
                "vouchers": out, "ready": len(ready), "refused": len(out) - len(ready),
                "ready_total": money.fmt(sum(_p(r["total"]) for r in ready)),
                "will_post": 0 if stop else len(now), "will_post_total": money.fmt(sum(_p(r["total"]) for r in now)),
                "trial": trial, "stopped_by_trial": stop, "question": question, "with_masters": with_masters,
                "by_mode": {m: sum(1 for r in ready if r.get("mode") == m) for m in MODES},
                "masters_to_create": need,
                "backup": backup_status(guid) if tgt["kind"] == "live" else
                {"ok": True, "message": f"{tgt['label']}: no backup needed"},
                "version_notice": version_notice(ts, value(profile, "company_name")), "writes": "none (dry run)"}


def create_masters(session: str, *, confirm: bool, ts: TallySession | None = None) -> dict:
    """Create the ledgers the plan lists (never stock items or godowns). Needs --confirm after the user said yes."""
    p = plan(session, ts=ts)
    need = [m for m in p["masters_to_create"] if "error" not in m]
    if not confirm:
        return {"ok": True, "would_create": p["masters_to_create"], "writes": "none: add --confirm after the user "
                                                                              "said yes to these masters"}
    profile, _ = require_locked(session)
    ts = ts or _ts(profile)
    firm_in_tally(ts, profile)
    company, guid = value(profile, "company_name"), value(profile, "company_guid")
    one_company_with_guid(ts, guid)
    if TR.target(guid, {"ledgers": ts.ledgers(company)})["kind"] == "live":
        require_backup(company, guid)                              # BACKUP_REQUIRED / _TOO_OLD
    done = []
    for m in need:
        xml, _rows = master_xml(m, profile)
        r = ts.import_xml(f"create_master_{m['name']}", M.import_envelope(company, "All Masters", xml))
        done.append({"name": m["name"], "kind": m["kind"], "ok": r["ok"], "created": r["created"],
                     "line_errors": r["line_errors"]})
    with State(session) as st:
        refresh_lists(st, ts)
        with st.tx():
            st._event("system", "masters_created", None, {"masters": done})
    return {"ok": all(d["ok"] for d in done), "created": done,
            "skipped": [m for m in p["masters_to_create"] if "error" in m]}


# ------------------------------------------------------------------------------------------- post

def _posted_path() -> Path:
    return state_dir() / "posted.jsonl"


def _posted_keys(tgt: dict | None = None) -> set:
    """Keys already posted to this target: live entries for the live company, this copy mark's entries for the
    copy (a copy and the live company share the GUID)."""
    p = _posted_path()
    if not p.exists():
        return set()
    out = set()
    for x in p.read_text("utf-8").splitlines():
        if not x.strip():
            continue
        e = json.loads(x)
        live = e.get("target", "live") == "live"
        if (tgt is None or tgt["kind"] == "live") == live and (live or e.get("mark") == tgt["mark"]):
            out.add(tuple(e["key"]))
    return out


def _key(guid: str, v: PurchaseVoucher) -> tuple:
    return (guid, v.party_gstin, v.reference.upper(), fy_of(v.date))


def _qty(text: str) -> Decimal | None:
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", text or "")
    return Decimal(m.group(0).replace(",", "")) if m else None


def readback(v: PurchaseVoucher, got: list[dict]) -> list[str]:
    """Problems with the voucher as Tally stored it (empty = verified)."""
    mine = [x for x in got if x["reference"] == v.reference and x["party"] == v.party_ledger]
    if len(mine) != 1:
        return [f"found {len(mine)} vouchers with REFERENCE {v.reference} for {v.party_ledger} (expected 1)"]
    x, probs = mine[0], []
    if x["optional"] or x["cancelled"]:
        probs.append("voucher is optional/cancelled in Tally")
    want: dict[str, int] = {}
    for l in v.all_lines():
        want[l.ledger] = want.get(l.ledger, 0) + l.amount_paise
    for s in getattr(v, "stock", []):
        want[s.purchase_ledger] = want.get(s.purchase_ledger, 0) - s.amount_paise
    have: dict[str, int] = {}
    for e in x["entries"]:
        have[e["ledger"]] = have.get(e["ledger"], 0) + e["paise"]
        if e["paise"] and (e["isdeemedpositive"] == "Yes") != (e["paise"] < 0):
            probs.append(f"{e['ledger']}: ISDEEMEDPOSITIVE={e['isdeemedpositive']} with AMOUNT {e['amount']}")
    for led in sorted(set(want) | set(have)):
        if want.get(led, 0) != have.get(led, 0):
            probs.append(f"{led}: sent {money.fmt(want.get(led, 0))}, Tally has {money.fmt(have.get(led, 0))}")
    if sum(have.values()) != 0:
        probs.append(f"Σ AMOUNT in Tally {money.fmt(sum(have.values()))}")
    stock = getattr(v, "stock", [])
    if len(x["inventory"]) != len(stock):
        probs.append(f"{len(x['inventory'])} inventory lines in Tally, {len(stock)} sent")
    for s, i in zip(stock, x["inventory"]):
        gd = (i["batches"][0] if i["batches"] else {}).get("godown")
        ac = (i["accounts"][0] if i["accounts"] else {}).get("ledger")
        if (i["item"], _qty(i["billed_qty"]), _qty(i["rate"]), i["paise"], gd, ac) != (
                s.item, s.qty, s.rate, -s.amount_paise, s.godown, s.purchase_ledger):
            probs.append(f"inventory {s.item}: Tally has {i['item']} {i['billed_qty']} @ {i['rate']} = {i['amount']} "
                         f"[{gd}] via {ac}")
    bad = gst_status_problem(x)
    if bad:
        probs.append(f"{bad}: {GST_STATUS_MESSAGES[bad]} ({gst_status_text(x)})")
    return probs


def post(session: str, *, confirm: bool, only: list[str] | None = None, ts: TallySession | None = None,
         with_masters: bool = False) -> dict:
    if not confirm:
        raise PostError("CONFIRM_REQUIRED", "posting writes to Tally: run `tia tally plan` first, ask the user "
                        "\"Post N vouchers to <Company>? (yes/no)\", and add --confirm only after they say yes")
    profile, meta = require_locked(session)
    company, guid = value(profile, "company_name"), value(profile, "company_guid")
    ts = ts or _ts(profile, timeout=120)
    firm_in_tally(ts, profile)                                     # FIRM_CHANGED_IN_TALLY stops everything
    one_company_with_guid(ts, guid)                                # copy and live never loaded together
    results: dict[str, dict] = {}
    masters_done = None
    if with_masters:          # TRIAL COPY: the plan's ledger list and the post under ONE yes; live: separate step
        if TR.target(guid, {"ledgers": ts.ledgers(company)})["kind"] == "live":
            raise PostError("MASTERS_SEPARATE_ON_LIVE", "on the live company new ledgers are created in their own step: "
                            "`tia tally masters` (show the list, the user's yes, --confirm), then post")
        TR.raise_if_stopped(guid)
        masters_done = create_masters(session, confirm=True, ts=ts)
        if not masters_done["ok"]:
            return {"ok": False, "code": "IMPORT_REJECTED", "company": company, "posted": 0,
                    "error": "Tally refused a ledger; nothing was posted", "masters": masters_done}
    with State(session) as st:
        L = refresh_lists(st, ts)
        tgt = TR.target(guid, L)                                   # TRIAL COPY (marker ledger) / test / live
        if tgt["kind"] == "live":
            require_backup(company, guid)                          # live company: a backup from the last 24 h
        TR.raise_if_stopped(guid)                                  # a trial waiting or failed: nothing posts
        todo = []
        for b in _selected(st, only, tgt):
            bad = approval_problem(st, b)
            if bad:
                results[b["id"]] = {"status": "refused", "code": bad[0], "error": bad[1]}
                continue
            side = b["review"]["tally"]
            try:
                v = build(b, side, L, profile, meta)
                xml = gate(v, side, L, profile, b)
            except (VoucherError, CalibrationGateError) as e:
                results[b["id"]] = {"status": "refused", "code": e.code, "error": getattr(e, "message", str(e))}
                continue
            todo.append((b, side, v, xml))
        go, held, trial = trial_split(tgt, guid, [(b, TR.mode_key(b, side, L)) for b, side, _, _ in todo])
        for b, code, msg in held:
            results[b["id"]] = {"status": "refused" if code == "TRIAL_ON_COPY_REQUIRED" else "held", "code": code,
                                "error": msg}
        keys = {b["id"]: k for b, k in go}
        todo = [t for t in todo if t[0]["id"] in keys]
        if not todo:
            return {"ok": not [r for r in results.values() if r["status"] != "held"], "company": company,
                    "target": tgt["label"], "posted": 0, "results": results, "message": "nothing to post"}
        # Tally duplicate check: REFERENCE + party GSTIN, month-chunked, period check (raises TALLY_PERIOD)
        books = fetch_books(ts, company, [v.date for _, _, v, _ in todo],
                            (value(profile, "books_from") or "").replace("-", "") or None, slug_prefix="prepost")
        done_keys = _posted_keys(tgt)
        ready = []
        for b, side, v, xml in todo:
            hits = find_duplicates(books["vouchers"], L["ledgers"], v.reference, v.party_gstin)
            if hits or _key(guid, v) in done_keys:
                results[b["id"]] = {"status": "refused", "code": "ALREADY_IN_TALLY",
                                    "error": "Tally already has " + ("; ".join(f"{h['date']} voucher {h['number']} ref "
                                                                                f"{h['reference']}" for h in hits)
                                                                     or "it (posted.jsonl)")}
                continue
            ready.append((b, side, v, xml))
        period_to = books["period"][1]
        stock_before = ts.stock_items(company, to_date=period_to) if any(
            isinstance(v, ItemPurchaseVoucher) for _, _, v, _ in ready) else {}
        posted = []
        for n in range(0, len(ready), BATCH):
            if n:
                firm_in_tally(ts, profile)                         # before every batch
            for b, side, v, xml in ready[n:n + BATCH]:
                try:
                    r = ts.import_xml(f"post_{b['id']}", M.import_envelope(company, "Vouchers", xml))
                except TallyError as e:                            # timeout: may have been applied; never retried
                    rec = {"status": "unknown", "code": e.code, "error": e.message, "at": _now()}
                    _record(st, tgt, b["id"], rec)
                    results[b["id"]] = rec
                    continue
                if not (r["ok"] and r["created"] == 1):
                    rec = {"status": "failed", "code": "IMPORT_REJECTED", "at": _now(),
                           "error": "; ".join(r["line_errors"]) or f"CREATED={r['created']} ERRORS={r['errors']} "
                                                                  f"EXCEPTIONS={r['exceptions']}"}
                    _record(st, tgt, b["id"], rec)
                    results[b["id"]] = rec
                    continue
                with _posted_path().open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"key": list(_key(guid, v)), "company": company, "reference": v.reference,
                                        "date": v.date, "total": money.fmt(v.total_paise),
                                        "lastvchid": r.get("lastvchid"), "session": session, "bill": b["id"],
                                        "firm_profile_sha256": meta["firm_profile_sha256"], "source": "post",
                                        "target": "live" if tgt["kind"] == "live" else "copy", "mark": tgt["mark"],
                                        "at": _now()}, ensure_ascii=False) + "\n")
                posted.append((b, side, v, r))
        # read-back: one re-export per month touched
        months = sorted({v.date[:6] for _, _, v, _ in posted})
        got: list[dict] = []
        for m in months:
            d = _d(m + "01")
            got += ts.item_vouchers(company, _s(d), _s(month_end(d)), slug=f"readback_{m}")
        stock_after = ts.stock_items(company, to_date=period_to) if stock_before else {}
        moved: dict[str, Decimal] = {}
        for _, _, v, _ in posted:
            for s in getattr(v, "stock", []):
                moved[s.item] = moved.get(s.item, Decimal(0)) + s.qty
        stock_rows = {}
        for item, q in moved.items():
            q0 = _qty((stock_before.get(item) or {}).get("closing", "")) or Decimal(0)
            q1 = _qty((stock_after.get(item) or {}).get("closing", "")) or Decimal(0)
            stock_rows[item] = {"before": str(q0), "after": str(q1), "expected": str(q0 + q), "ok": q1 == q0 + q}
        for b, side, v, r in posted:
            probs = readback(v, got)
            for s in getattr(v, "stock", []):
                if not stock_rows[s.item]["ok"]:
                    sr = stock_rows[s.item]
                    probs.append(f"stock {s.item}: {sr['before']} -> {sr['after']}, expected {sr['expected']}")
            rec = {"status": "posted", "at": _now(), "lastvchid": r.get("lastvchid"), "mode": side["mode"],
                   "readback": {"ok": not probs, "problems": probs},
                   "stock": {s.item: stock_rows[s.item] for s in getattr(v, "stock", [])}}
            _record(st, tgt, b["id"], rec)
            results[b["id"]] = rec
        trial_out = None
        if trial:
            trial_out = _trial_result(tgt, guid, trial, todo, results, session, company)
    done = [r for r in results.values() if r["status"] != "held"]
    ok_n = sum(1 for r in done if r["status"] == "posted" and r["readback"]["ok"])
    return {"ok": all(r["status"] == "posted" and r["readback"]["ok"] for r in done),
            "company": company, "target": tgt["label"],
            "posted": sum(1 for r in done if r["status"] == "posted"),
            "verified": ok_n, "held": sum(1 for r in results.values() if r["status"] == "held"),
            "results": results, "stock": stock_rows, "trial": trial_out, "masters": masters_done,
            "version_notice": version_notice(ts, company)}


def _record(st: State, tgt: dict, bill_id: str, rec: dict) -> None:
    if tgt["kind"] == "live":
        st.record_post(bill_id, rec)
    else:
        st.record_copy_post(bill_id, {**rec, "target": tgt["label"], "mark": tgt["mark"]})


def _trial_result(tgt: dict, guid: str, trial: dict, todo: list, results: dict, session: str, company: str) -> dict:
    """Record the trial post: awaiting the user's Day Book check when the deep read-back passed, failed otherwise."""
    b, side, v, _ = next(t for t in todo if t[0]["id"] == trial["bill"])
    r = results[b["id"]]
    from .tally.caldates import human
    rec = {"bill": b["id"], "session": session, "company": company, "target_label": tgt["label"],
           "reference": v.reference, "party": v.party_ledger, "date": v.date, "date_human": human(v.date),
           "total": money.fmt(v.total_paise), "mode": side["mode"], "at": _now(),
           "stock_lines": [{"item": s.item, "qty": f"{s.qty} {s.unit}", "godown": s.godown}
                           for s in getattr(v, "stock", [])]}
    if r["status"] == "posted" and r["readback"]["ok"]:
        rec.update(status="awaiting_user", readback="ok: amounts, Dr/Cr, inventory, stock movement, GST status "
                                                     "Included")
    else:
        why = r.get("error") or "; ".join(r.get("readback", {}).get("problems") or [])
        rec.update(status="failed", reason=f"{r['status']}: {why}")
    TR.record_trial(guid, trial["mode"], rec)
    out = {**trial, "status": rec["status"]}
    if rec["status"] == "awaiting_user":
        out["ask_user"] = TR.ask_user_text(rec)
        out["then"] = (f"`tia tally trial confirm --session {session} --bill {b['id']} --total <total the user read>`"
                       f" if they say it is right, or `tia tally trial fail --session {session} --bill {b['id']} "
                       "--reason \"<their words>\"`")
    else:
        out["stop"] = ("the trial post FAILED: nothing else posts for this company. Explain the problems to the "
                       "user in plain words; they decide (`tia tally trial reset` only after their yes)")
        out["problems"] = rec["reason"]
    return out


def reverify(session: str, bills: list[str], ts: TallySession | None = None) -> dict:
    """Read-only: re-export the months of already-posted bills and run the read-back again (after a read-back
    fix, or when the user corrected something in Tally). Never imports anything. The stock-movement figures of
    the original post are kept (there is no 'before' to compare with any more)."""
    if not bills:
        raise PostError("BAD_ARGUMENTS", "name the bills to re-check (--bill)")
    profile, meta = require_locked(session)
    ts = ts or _ts(profile)
    company = value(profile, "company_name")
    firm_in_tally(ts, profile)
    results = {}
    with State(session) as st:
        L = stored_lists(st) or refresh_lists(st, ts)
        todo = []
        for bid in bills:
            b = st.bill(bid)
            if b["status"] != "posted" or (b.get("post") or {}).get("status") != "posted":
                results[bid] = {"status": "refused", "code": "NOT_POSTED", "error": f"bill {bid} is {b['status']}"}
                continue
            todo.append((b, build(b, b["review"]["tally"], L, profile, meta)))
        got: list[dict] = []
        for m in sorted({v.date[:6] for _, v in todo}):
            d = _d(m + "01")
            got += ts.item_vouchers(company, _s(d), _s(month_end(d)), slug=f"reverify_{m}")
        for b, v in todo:
            probs = readback(v, got)
            rec = dict(b["post"], readback={"ok": not probs, "problems": probs, "rechecked_at": _now(),
                                            "previous": (b["post"].get("readback") or {}).get("problems")})
            st.record_post(b["id"], rec)
            results[b["id"]] = {"status": "posted", "readback": rec["readback"]}
    return {"ok": all(r["status"] == "posted" and r["readback"]["ok"] for r in results.values()),
            "company": company, "writes": "none to Tally", "results": results}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
